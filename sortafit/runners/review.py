"""Sorta.Fit review runner -- reviews PR diffs and posts feedback to GitHub.

Port of runners/review.sh. Extracts PR URL from card comments -> gets diff via
gh pr diff -> filters noise files -> smart-truncates by whole files -> renders
review.md -> runs Claude -> parses VERDICT line -> posts review to GitHub ->
posts to card comments -> transitions.

A review without a recognisable verdict is a failed run: nothing is posted
(no GitHub review, no ``Code Review —`` card comment), so the next cycle
reviews the PR again instead of leaving the card stuck behind a verdict-less
marker.
"""
from __future__ import annotations

import os
import re
import subprocess
import tempfile
from fnmatch import fnmatch
from pathlib import Path

from sortafit.comment_thread import (
    CODE_REVIEW_RE,
    REWORK_PUSHED_RE,
    last_bot_comment_matches,
)
from sortafit.runners.base import BaseRunner, ClaudeRateLimited
from sortafit.utils import (
    extract_pr_url,
    find_gh,
    log_error,
    log_info,
    log_step,
    log_warn,
)

MERGE_CONFLICT_PREFIX = "Sorta.Fit: PR has merge conflicts"

# The verdict line Claude is asked to end its review with. Tolerates the
# markdown decoration models add around it -- ``VERDICT: APPROVE``,
# `` `VERDICT: APPROVE` ``, ``**VERDICT:** REQUEST_CHANGES``, ``> Verdict:
# request changes`` -- but must start its own line, so a verdict quoted in
# prose never counts.
_VERDICT_RE = re.compile(
    r"(?im)^[ \t>*_`#-]*verdict[ \t*_`]*:[ \t*_`]*"
    r"(approved?|request[ \t_-]*changes)[ \t*_`.!]*$"
)


def parse_verdict(review: str) -> str | None:
    """Return ``"APPROVE"``, ``"REQUEST_CHANGES"``, or ``None`` (no verdict).

    The last verdict line wins, matching the prompt's "verdict at the very
    end" instruction.
    """
    matches = list(_VERDICT_RE.finditer(review or ""))
    if not matches:
        return None
    token = matches[-1].group(1).upper()
    return "APPROVE" if token.startswith("APPROVE") else "REQUEST_CHANGES"


def strip_verdict_lines(review: str) -> str:
    """Remove verdict lines from the review body before it is posted."""
    return _VERDICT_RE.sub("", review or "").rstrip() + "\n"


def _temp_path(suffix: str) -> Path:
    fd, name = tempfile.mkstemp(suffix=suffix)
    os.close(fd)
    return Path(name)


# Files that add noise to reviews -- lock files, minified assets, source maps, snapshots
NOISE_PATTERNS = [
    "package-lock.json",
    "yarn.lock",
    "pnpm-lock.yaml",
    "Pipfile.lock",
    "poetry.lock",
    "Cargo.lock",
    "go.sum",
    "composer.lock",
    "*.min.js",
    "*.min.css",
    "*.map",
    "*.snap",
]


def parse_diff_files(raw_diff: str) -> list[tuple[str, str]]:
    """Split a unified diff into per-file chunks.

    Returns a list of (filename, chunk) tuples.
    """
    if not raw_diff.strip():
        return []

    chunks: list[tuple[str, str]] = []
    # Split on diff boundaries, keeping the delimiter
    parts = re.split(r"(?=^diff --git )", raw_diff, flags=re.MULTILINE)

    for part in parts:
        part = part.strip()
        if not part:
            continue
        # Extract filename from "diff --git a/path b/path"
        match = re.match(r"diff --git a/(.+?) b/(.+)", part)
        if match:
            filename = match.group(2)
            # Restore trailing newline for clean concatenation
            chunks.append((filename, part + "\n"))

    return chunks


def _is_noise(filename: str) -> bool:
    """Check if a filename matches any noise pattern."""
    basename = filename.rsplit("/", 1)[-1] if "/" in filename else filename
    return any(fnmatch(basename, pat) for pat in NOISE_PATTERNS)


def prepare_diff(raw_diff: str, max_chars: int) -> str:
    """Filter noise files and smart-truncate a diff by whole files.

    1. Parse the diff into per-file chunks.
    2. Remove noise files (lock files, minified assets, etc.).
    3. If remaining files exceed max_chars, drop whole files from the end.
    4. Append a summary of anything that was filtered or dropped.
    """
    file_chunks = parse_diff_files(raw_diff)
    if not file_chunks:
        return raw_diff

    # Separate signal from noise
    signal: list[tuple[str, str]] = []
    noise_names: list[str] = []
    for filename, chunk in file_chunks:
        if _is_noise(filename):
            noise_names.append(filename)
        else:
            signal.append((filename, chunk))

    if not signal:
        names = ", ".join(noise_names)
        return f"[No reviewable files — all {len(noise_names)} files filtered out as noise: {names}]"

    # Build diff from signal files, dropping from the end if over limit
    # Reserve space for a potential summary footer
    summary_reserve = 200
    budget = max_chars - summary_reserve
    if budget < 0:
        budget = max_chars

    included: list[str] = []
    included_size = 0
    dropped_names: list[str] = []

    for filename, chunk in signal:
        if included_size + len(chunk) <= budget:
            included.append(chunk)
            included_size += len(chunk)
        else:
            # If this is the first file and it alone exceeds the budget,
            # include a truncated version rather than showing nothing
            if not included:
                truncated = chunk[:budget]
                # Try to cut at the last complete line
                last_newline = truncated.rfind("\n")
                if last_newline > 0:
                    truncated = truncated[:last_newline + 1]
                included.append(truncated)
                included_size += len(truncated)
                dropped_names.append(f"{filename} (truncated)")
            else:
                dropped_names.append(filename)

    result = "".join(included)

    # Build summary footer
    notes: list[str] = []
    if noise_names:
        names = ", ".join(noise_names)
        notes.append(f"Filtered out {len(noise_names)} noise file(s): {names}")
    if dropped_names:
        names = ", ".join(dropped_names)
        notes.append(f"Omitted {len(dropped_names)} file(s) to fit size limit: {names}")

    if notes:
        footer = "\n\n--- diff summary ---\n" + "\n".join(notes) + "\n"
        result += footer

    return result


class ReviewRunner(BaseRunner):
    name = "review"

    def __init__(self, config, adapter) -> None:
        super().__init__(config, adapter)
        self._gh = find_gh()

    def _gh_review_env(self) -> dict[str, str] | None:
        """Return env dict with bot token for gh review calls, or None for default auth."""
        if self.config.gh_app_token:
            env = os.environ.copy()
            env["GH_TOKEN"] = self.config.gh_app_token
            return env
        return None

    def _has_merge_conflicts(self, pr_url: str) -> bool:
        """Check if a PR has merge conflicts via gh pr view."""
        try:
            result = subprocess.run(
                [self._gh, "pr", "view", pr_url, "--json", "mergeable", "--jq", ".mergeable"],
                capture_output=True, text=True, encoding="utf-8", timeout=30,
            )
            return result.stdout.strip() == "CONFLICTING"
        except Exception:
            return False

    def process_card(self, issue_key: str) -> str:
        try:
            comments = self.adapter.get_card_comments(issue_key)
        except Exception:
            log_warn(f"Failed to fetch comments for {issue_key}. Skipping.")
            return "skipped"

        # Find most recent PR URL in comments
        pr_url = extract_pr_url(comments)
        if not pr_url:
            log_info(f"No PR URL found for {issue_key}. Skipping.")
            return "skipped"

        # Check if already reviewed by Sorta.Fit (allow re-review after rework)
        if CODE_REVIEW_RE.search(comments):
            # Find line numbers of last review and last rework
            lines = comments.splitlines()
            last_review_line = 0
            last_rework_line = 0
            for i, line in enumerate(lines, 1):
                if CODE_REVIEW_RE.search(line):
                    last_review_line = i
                if REWORK_PUSHED_RE.search(line):
                    last_rework_line = i

            if last_review_line > 0:
                if last_rework_line == 0 or last_review_line > last_rework_line:
                    log_info(f"{issue_key} already reviewed. Skipping.")
                    return "skipped"
                log_info(f"{issue_key} has rework after last review. Re-reviewing.")

        # Check for merge conflicts before reviewing
        if self._has_merge_conflicts(pr_url):
            log_warn(f"{issue_key} has merge conflicts. Requesting conflict resolution.")
            if self.config.dry_run:
                self._dry_run_log(issue_key, "pr_review",
                                  pr_url=pr_url, review_event="request-changes",
                                  reason="merge_conflicts")
            elif last_bot_comment_matches(comments, MERGE_CONFLICT_PREFIX, contains=pr_url):
                log_info(f"{issue_key}: merge conflicts already reported; not re-posting.")
            else:
                self.adapter.add_comment(
                    issue_key,
                    f"{MERGE_CONFLICT_PREFIX} — resolve conflicts and push "
                    f"before review can proceed. PR: {pr_url} ({self._timestamp()})",
                )
            return "skipped"

        log_step(f"Reviewing: {issue_key} -- {pr_url}")

        # Get PR diff
        try:
            result = subprocess.run(
                [self._gh, "pr", "diff", pr_url],
                capture_output=True, text=True, encoding="utf-8", timeout=120,
            )
            pr_diff = result.stdout
            if result.returncode != 0:
                log_error(f"Failed to get diff for {pr_url}")
                return "skipped"
        except Exception as exc:
            log_error(f"Failed to get diff for {pr_url}: {exc}")
            return "skipped"

        if not pr_diff:
            log_warn(f"Empty diff for {pr_url}. Skipping.")
            return "skipped"

        # Filter noise and smart-truncate large diffs
        max_chars = self.config.review_max_diff_chars
        raw_len = len(pr_diff)
        pr_diff = prepare_diff(pr_diff, max_chars)
        if raw_len != len(pr_diff):
            log_info(f"Diff prepared: {raw_len} -> {len(pr_diff)} chars (limit {max_chars})")

        # Run Claude for review in the target repo so it loads the target
        # repo's CLAUDE.md / .claude / agents. Resolved here (after the skip
        # gates) so skipped cards don't pay for a label fetch in multi-repo mode.
        work_dir = self._resolve_work_dir(issue_key)
        rc, review = self._render_and_run_claude("review.md", {
            "CARD_KEY": issue_key,
            "PR_URL": pr_url,
            "PR_DIFF": pr_diff,
        }, work_dir=work_dir, card_key=issue_key)

        if rc == 2:
            raise ClaudeRateLimited()
        if rc != 0:
            log_error(f"Claude failed for review of {issue_key}")
            return "failed"
        if not review:
            log_warn(f"Empty review for {issue_key}. Skipping.")
            return "failed"

        # Parse the verdict line from Claude's output. Without one there is
        # nothing safe to post: a verdict-less "Code Review —" marker would
        # make later cycles think the PR was reviewed and leave it stuck.
        verdict = parse_verdict(review)
        if verdict is None:
            log_warn(
                f"Review for {issue_key} has no VERDICT line; not posting it. "
                f"The PR will be reviewed again next cycle."
            )
            self._last_failure_category = "no_verdict"
            self._last_failure_detail = "review output had no VERDICT line"
            return "failed"
        review_event = "approve" if verdict == "APPROVE" else "request-changes"

        # Strip verdict lines from review body before posting
        review_body = strip_verdict_lines(review)

        # Post to GitHub
        if self.config.dry_run:
            log_info(f"[DRY-RUN] Would post review ({review_event}) to {pr_url}")
            self._dry_run_log(issue_key, "pr_review",
                              pr_url=pr_url, review_event=review_event)
        else:
            log_info(f"Posting review ({review_event}) to {pr_url}...")

            review_body_file = _temp_path(".review.md")
            try:
                review_body_file.write_text(review_body, encoding="utf-8")

                bot_env = self._gh_review_env()
                post_result = subprocess.run(
                    [self._gh, "pr", "review", pr_url, f"--{review_event}", "--body-file", str(review_body_file)],
                    capture_output=True, text=True, encoding="utf-8",
                    env=bot_env,
                )
                if post_result.returncode != 0:
                    # Can't review -- fallback to comment with verdict marker
                    log_info("Review submission failed — posting as comment with verdict marker.")
                    fallback_prefix = ""
                    if review_event == "request-changes":
                        fallback_prefix = (
                            "**[CHANGES REQUESTED]** _(posted as comment because "
                            "the bot cannot submit a formal review on this PR)_\n\n"
                        )
                    elif review_event == "approve":
                        fallback_prefix = (
                            "**[APPROVED]** _(posted as comment because "
                            "the bot cannot submit a formal review on this PR)_\n\n"
                        )
                    fallback_file = _temp_path(".fallback.md")
                    try:
                        fallback_file.write_text(
                            fallback_prefix + review_body, encoding="utf-8",
                        )
                        subprocess.run(
                            [self._gh, "pr", "comment", pr_url, "--body-file", str(fallback_file)],
                            capture_output=True, text=True, encoding="utf-8",
                            env=bot_env,
                        )
                    finally:
                        fallback_file.unlink(missing_ok=True)
            finally:
                review_body_file.unlink(missing_ok=True)

        # Post full review to card so board watchers see everything
        verdict_label = "Approved" if review_event == "approve" else "Changes Requested"

        if self.config.dry_run:
            log_info(f"[DRY-RUN] Would add review comment to {issue_key}")
            self._dry_run_log(issue_key, "add_comment",
                              comment=f"Code Review — {verdict_label}")
        else:
            self.adapter.add_comment(
                issue_key,
                f"Code Review \u2014 {verdict_label} ({pr_url})\n\n{review_body}",
            )

        try:
            from sortafit.notifications import notify
            notify(
                self.config, "review_posted",
                card_key=issue_key, card_title="",
                runner_name=self.name, pr_url=pr_url,
                verdict=verdict_label,
            )
        except Exception:
            pass

        # Transition based on verdict — approved cards move forward, rejected stay/go back
        if review_event == "approve":
            self._transition(issue_key, "reviewed")
        else:
            rejected_status = self.config.runner_review_to_rejected
            if rejected_status:
                from sortafit.runner_lib import runner_transition
                runner_transition(issue_key, rejected_status, "review-rejected",
                                  self.config, self.adapter)
            else:
                log_info(f"{issue_key} review rejected — staying in current lane for bounce runner.")
        return "success"
