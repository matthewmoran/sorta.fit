"""Sorta.Fit code runner -- implements cards in isolated git worktrees.

Port of runners/code.sh. The most complex runner: for each card resolve the
target repo -> create branch slug -> setup_worktree -> render code.md (or the
smart-retry prompt after a bounce) -> run Claude in the worktree -> require
new commits (or earlier commits that were never shipped) -> pre-push
guardrails (protected paths, diff limits) -> optional ``code:pre-pr``
approval gate -> push branch -> create or update the PR -> transition ->
cleanup worktree.

All per-card state (resolved repo, branch, worktree) lives in a ``_CardRun``
passed explicitly between helpers, never on the runner instance, so parallel
workers (``MAX_CONCURRENT_CARDS > 1``) can never act on each other's repo.
Ref-updating git commands (fetch, push) are serialized per repository
(``runner_lib.repo_git_lock``) because those workers share one ``.git``.
"""
from __future__ import annotations

import os
import re
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

from sortafit.claude import CLAUDE_NONPROGRESS, get_last_blocker, get_last_stderr
from sortafit.comment_thread import (
    REWORK_PUSHED,
    CommentCollector,
    last_bot_comment_matches,
    latest_review_feedback,
    pending_bounce_comment,
)
from sortafit.deps import has_label_blockers
from sortafit.events import log_event
from sortafit.failure_classifier import classify_failure
from sortafit.runners.base import BaseRunner, ClaudeRateLimited
from sortafit.runner_lib import (
    BranchSyncError,
    SetupCommandError,
    WorktreeSetupError,
    claude_timeout_seconds,
    enforce_diff_limits,
    enforce_protected_paths,
    fetch_base_branch,
    is_deterministically_blocked,
    missing_write_permissions,
    repo_git_lock,
    resolve_chain_base,
    resolve_repo_label_and_path,
    setup_worktree,
    write_permission_error_message,
)
from sortafit.utils import (
    find_gh,
    log_error,
    log_info,
    log_step,
    log_warn,
    slugify,
)

# Placeholder text for {{REVIEW_FEEDBACK}} when the card has no pending
# review feedback (first attempt, or the last bounce was already reworked).
NO_REVIEW_FEEDBACK = "None -- this is the first attempt at this card."

# Implementation summaries persisted in an approval request are capped so a
# runaway Claude output cannot bloat ``.sorta/approvals/``.
_SUMMARY_MAX_CHARS = 20000

# Lines left behind by an unresolved merge conflict.
_CONFLICT_MARKER_RE = re.compile(r"(?m)^(?:<{7}|>{7})(?: |$)|^={7}$")

WORKTREE_FAILED_PREFIX = "Sorta.Fit: worktree creation failed"
PUSH_FAILED_PREFIX = "Sorta.Fit: push failed"

# ``run_claude`` reports a CLAUDE_TIMEOUT_MINUTES kill as exit 1 with this
# phrase in ``get_last_stderr()``.
_CLAUDE_TIMEOUT_PHRASE = "timed out after"

# The only branches the approved-commit fast path may push to (belt and
# braces: the branch name comes from a record on disk).
_CLAUDE_BRANCH_RE = re.compile(r"^claude/[A-Za-z0-9._\-]+(?:/[A-Za-z0-9._\-]+)*$")

# ``git push`` output when the remote branch has commits the pushed commit
# does not contain.
_NON_FAST_FORWARD_RE = re.compile(r"non-fast-forward|\(fetch first\)", re.IGNORECASE)


def is_claude_branch(branch: str) -> bool:
    """True for a well-formed ``claude/...`` branch name (never main/dev/...)."""
    return bool(branch) and ".." not in branch and bool(_CLAUDE_BRANCH_RE.match(branch))


def claude_timed_out(rc: int, stderr: str) -> bool:
    """True when ``run_claude`` failed because CLAUDE_TIMEOUT_MINUTES killed it."""
    return rc == 1 and _CLAUDE_TIMEOUT_PHRASE in (stderr or "")


def fail_claude_timeout(runner: BaseRunner, issue_key: str, stderr: str) -> str:
    """Park a card whose Claude run hit ``CLAUDE_TIMEOUT_MINUTES``.

    The next cycle would start from scratch and be killed at the same limit,
    so this is a deterministic failure: the card waits for the operator to
    raise the limit and reply with a ``---`` line.
    """
    seconds = claude_timeout_seconds(runner.config)
    limit = f"{seconds / 60:g} min" if seconds else "the configured limit"
    log_error(f"Claude timed out for {issue_key} ({limit}); parking the card.")
    runner._last_failure_category = "timeout"
    runner._last_failure_detail = (stderr or "").strip() or f"Claude timed out ({limit})"
    message = (
        f"Sorta.Fit: Claude timed out on {runner._timestamp()} — the run hit the "
        f"CLAUDE_TIMEOUT_MINUTES limit ({limit}) and was stopped before it "
        f"finished. Retrying would hit the same limit, so nothing more will run "
        f"for this card. If it genuinely needs longer, raise "
        f"CLAUDE_TIMEOUT_MINUTES in .env (or set it to 0 for no limit) — or "
        f"split the card — then reply on the card with a line starting with "
        f"`---` to retry."
    )
    if runner.config.dry_run:
        runner._dry_run_log(issue_key, "add_comment",
                            comment="Claude timed out (deterministic)")
    else:
        runner._fail_deterministic(issue_key, message)
    return "failed"


@dataclass(frozen=True)
class _CardRun:
    """Per-card routing state, passed explicitly (never stored on the runner)."""

    issue_key: str
    title: str
    repo_root: str
    repo_label: str
    branch_name: str
    effective_base: str
    pr_base: str


def _git(args: list[str], **kwargs) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *args], capture_output=True, text=True, encoding="utf-8",
        **kwargs,
    )


def _stdout(result) -> str:
    out = getattr(result, "stdout", "")
    return out.strip() if isinstance(out, str) else ""


def _temp_path(suffix: str) -> Path:
    """Create an empty temp file safely (no ``mktemp`` race) and return its path."""
    fd, name = tempfile.mkstemp(suffix=suffix)
    os.close(fd)
    return Path(name)


def fail_worktree_setup(runner: BaseRunner, issue_key: str, exc: Exception) -> str:
    """Fail a card whose worktree setup raised ``WorktreeSetupError``.

    The exception text is actionable (which command failed, which remote
    branch conflicts), so it is posted on the card -- deterministically,
    because the same setup fails the same way until a human steps in.
    """
    if isinstance(exc, SetupCommandError):
        category, what = "setup", "dependency setup failed"
    elif isinstance(exc, BranchSyncError):
        category, what = "branch_sync", "branch sync with origin failed"
    else:
        category, what = "worktree", "worktree setup failed"
    log_error(f"{what.capitalize()} for {issue_key}: {exc}")
    runner._last_failure_category = category
    runner._last_failure_detail = str(exc)
    if runner.config.dry_run:
        runner._dry_run_log(issue_key, "add_comment", comment=what)
    else:
        runner._fail_deterministic(
            issue_key,
            f"Sorta.Fit: {what} on {runner._timestamp()}.\n\n{exc}",
        )
    return "failed"


class CodeRunner(BaseRunner):
    name = "code"
    supports_parallel = True

    def __init__(self, config, adapter) -> None:
        super().__init__(config, adapter)
        self._gh = find_gh()

    def run(self) -> int:
        """Override to clean up the worktree dir after the main loop.

        The pre-loop ``git fetch`` was removed — multi-repo routing means
        we don't yet know which repo to fetch until each card resolves.
        ``process_card`` does a per-card fetch against the resolved repo.
        """
        cards = super().run()

        # Clean up empty ``.worktrees`` bases. Worktrees now live under each
        # target repo, so sweep every repo this runner may have touched and
        # remove empty per-card shells (and the base itself when empty) so the
        # operator never sees stale directories inside their project.
        for root in self._candidate_repo_roots():
            try:
                base = Path(root) / ".worktrees"
                if not base.is_dir():
                    continue
                for child in base.iterdir():
                    if child.is_dir() and not any(child.iterdir()):
                        try:
                            child.rmdir()
                        except OSError:
                            pass
                if not any(base.iterdir()):
                    base.rmdir()
            except Exception:
                pass

        return cards

    # ------------------------------------------------------------------
    # Main flow
    # ------------------------------------------------------------------

    def process_card(self, issue_key: str) -> str:
        try:
            title = self.adapter.get_card_title(issue_key)
        except Exception:
            log_warn(f"Failed to fetch title for {issue_key}. Skipping.")
            return "skipped"

        # Resolve the target repo for this card before any git operation.
        # The resolver swallows adapter exceptions internally (logs a
        # warning and falls back to ``config.target_repo``), so a label
        # fetch failure routes the card to the default repo instead of
        # crashing the runner. The result stays local to this call.
        repo_label, repo_root = resolve_repo_label_and_path(
            issue_key, self.adapter, self.config,
        )

        # The unfiltered thread (bot comments included) carries the retry
        # marker, the review feedback, and the deterministic-block marker.
        try:
            full_comments = self._get_card_comments(issue_key)
        except Exception:
            full_comments = ""
        if not isinstance(full_comments, str):
            full_comments = ""

        # Deterministic-failure guard (failure modes 2-4). If a prior cycle
        # blocked this card for a reason that will repeat identically (missing
        # write permission, setup failure, non-progress, guardrail violation)
        # and no human has replied with a ``---`` note since, skip instead of
        # burning tokens re-running the same failure.
        if is_deterministically_blocked(full_comments):
            log_info(
                f"Skipping {issue_key}: previously blocked by a deterministic "
                f"failure; awaiting human input (reply with a `---` note to retry)."
            )
            return "skipped"

        # Write-permission precheck (failure mode 2). Headless ``claude -p`` has
        # no interactive approver, so a target repo that does not grant
        # Write/Edit produces a silent zero-commit run. Fail loudly and
        # deterministically with an actionable message instead.
        missing = missing_write_permissions(repo_root, self.config)
        if missing:
            log_error(
                f"Claude lacks {'/'.join(missing)} permission for "
                f"{repo_root}; failing {issue_key} loudly."
            )
            self._last_failure_category = "permissions"
            self._last_failure_detail = (
                f"Claude lacks {'/'.join(missing)} permission for "
                f"{repo_root} in headless mode."
            )
            self._fail_deterministic(
                issue_key,
                write_permission_error_message(repo_root, missing),
            )
            return "failed"

        # Two-layer dependency check:
        # 1. resolve_chain_base handles standard deps (blocks, parent) via branch chaining
        # 2. When chaining resolves, has_label_blockers catches label-based deps separately
        #    (_iter_blocking_deps intentionally skips labels; they need a dedicated check)
        # 3. When chaining doesn't apply, _check_dependencies catches all dep types
        chain_branch = resolve_chain_base(
            issue_key, self.adapter, self.config, repo_root,
            repo_label=repo_label,
        )

        if not chain_branch:
            if self._check_dependencies(issue_key):
                log_info(f"Skipping {issue_key}: blocked by unresolved dependencies.")
                return "skipped"
        else:
            if has_label_blockers(issue_key, self.adapter, self.config):
                log_info(f"Skipping {issue_key}: blocked by label-based dependencies despite chain availability.")
                return "skipped"

        effective_base = chain_branch or self.config.git_base_branch
        base_ref = f"origin/{chain_branch}" if chain_branch else None

        try:
            description = self._get_card_description(issue_key)
        except Exception:
            log_warn(f"Failed to fetch description for {issue_key}. Skipping.")
            return "skipped"

        # Prompt view of the thread: Sorta's bookkeeping comments stripped,
        # human comments (including ``---`` answers) kept.
        try:
            prompt_comments = self._get_card_comments(issue_key, for_prompt=True)
        except Exception:
            log_warn(f"Failed to fetch comments for {issue_key}. Skipping.")
            return "skipped"
        if not isinstance(prompt_comments, str):
            prompt_comments = ""

        branch_slug = slugify(title)
        # The repo label stays in the branch name (multi-repo) so two repos
        # never collide on a shared remote branch.
        if repo_label:
            branch_name = f"claude/{repo_label}/{issue_key}-{branch_slug}"
        else:
            branch_name = f"claude/{issue_key}-{branch_slug}"

        run = _CardRun(
            issue_key=issue_key,
            title=title,
            repo_root=repo_root,
            repo_label=repo_label,
            branch_name=branch_name,
            effective_base=effective_base,
            pr_base=effective_base,
        )

        # Approval-gate fast path: a stored ``code:pre-pr`` request decides
        # this cycle without re-running Claude (pending -> wait, rejected ->
        # fail, approved -> push + open the PR from the approved commit).
        if self._is_gate_configured("pre-pr") and not self.config.dry_run:
            outcome = self._pre_pr_fast_path(run, full_comments)
            if outcome is not None:
                return outcome

        log_step(f"Implementing: {issue_key} -- {title}")

        # Per-card fetch of origin/<base_branch> — runs after the dep
        # gates so cards that get skipped don't pay for a fetch, and
        # against the resolved repo so multi-repo cards refresh the
        # right remote before ``setup_worktree`` branches off. Serialized per
        # repository: parallel workers fetching the same repo at once make
        # all but one fail ("incorrect old value provided").
        log_info(f"Fetching latest {self.config.git_base_branch}...")
        fetch_result = fetch_base_branch(repo_root, self.config.git_base_branch)
        if fetch_result.returncode != 0:
            log_warn(
                f"Could not fetch origin/{self.config.git_base_branch} "
                f"for {issue_key}."
            )
            return "failed"

        # Worktrees are created under the resolved target repo so Claude runs
        # from the target, not sorta.fit.
        card_worktree_dir = str(Path(repo_root) / ".worktrees")
        try:
            card_worktree = setup_worktree(
                issue_key, branch_name, repo_root,
                card_worktree_dir, self.config,
                base_ref=base_ref,
            )
        except WorktreeSetupError as exc:
            # Setup failed with an actionable reason (dependency install,
            # or origin/<branch> conflicting with the local branch). Post it
            # and park the card: the same setup would fail every cycle.
            return fail_worktree_setup(self, issue_key, exc)
        except Exception:
            card_worktree = None

        if not card_worktree:
            log_error(f"Worktree creation failed for {issue_key}")
            self._last_failure_detail = "worktree creation failed"
            if self.config.dry_run:
                self._dry_run_log(issue_key, "add_comment",
                                  comment="worktree creation failed")
            elif last_bot_comment_matches(full_comments, WORKTREE_FAILED_PREFIX):
                log_info(f"{issue_key}: worktree failure already reported; not re-posting.")
            else:
                self.adapter.add_comment(
                    issue_key,
                    f"{WORKTREE_FAILED_PREFIX} on {self._timestamp()}.",
                )
            # The failed ``card_processed`` event is emitted by BaseRunner.
            return "failed"

        try:
            return self._implement(
                run, card_worktree, description, prompt_comments, full_comments,
            )
        finally:
            self._remove_worktree(card_worktree, repo_root)

    def _implement(
        self,
        run: _CardRun,
        worktree: str,
        description: str,
        prompt_comments: str,
        full_comments: str,
    ) -> str:
        """Run Claude in ``worktree`` and ship the result. Worktree cleanup is
        the caller's job (``finally``), so every exit path here — including
        exceptions — leaves no worktree behind."""
        issue_key = run.issue_key

        # Snapshot the branch before Claude runs. Success requires Claude to
        # add commits on top of this — commits from an earlier attempt (or the
        # base merge setup_worktree just made) never count as new work.
        pre_head = self._head_sha(worktree)
        prior_commits = self._count_commits(worktree, f"origin/{run.effective_base}..HEAD")

        # Rework context: only a bounce that has not been reworked yet counts,
        # so a stale marker from an earlier round never steers a new attempt.
        # Both come from the unfiltered thread — the prompt view strips them.
        pending_bounce = pending_bounce_comment(full_comments)
        review_feedback = latest_review_feedback(full_comments) if pending_bounce else ""

        retry_category = None
        if self.config.smart_retry and pending_bounce:
            from sortafit.retry import extract_retry_category
            retry_category = extract_retry_category(pending_bounce)

        if retry_category is not None:
            log_info(f"Smart retry for {issue_key}: category={retry_category.value}")
            rc, implementation_result = self._render_and_run_claude_retry(
                retry_category,
                {
                    "CARD_KEY": issue_key,
                    "CARD_TITLE": run.title,
                    "CARD_DESCRIPTION": description,
                    "CARD_COMMENTS": prompt_comments,
                    "BRANCH_NAME": run.branch_name,
                    "BASE_BRANCH": run.effective_base,
                    "WORKTREE": worktree,
                    "REVIEW_FEEDBACK": review_feedback or "(no review text was recorded)",
                },
                work_dir=worktree,
                card_key=issue_key,
            )
            log_event("smart_retry", self.config,
                      runner_name=self.name,
                      card_key=issue_key,
                      category=retry_category.value)
        else:
            rc, implementation_result = self._render_and_run_claude("code.md", {
                "CARD_KEY": issue_key,
                "CARD_TITLE": run.title,
                "CARD_DESCRIPTION": description,
                "CARD_COMMENTS": prompt_comments,
                "REVIEW_FEEDBACK": review_feedback or NO_REVIEW_FEEDBACK,
                "BRANCH_NAME": run.branch_name,
                "BASE_BRANCH": run.effective_base,
            }, work_dir=worktree, card_key=issue_key)

        if rc == 2:
            raise ClaudeRateLimited()

        if rc == CLAUDE_NONPROGRESS:
            # The model stalled (repeated the same message with no writes) —
            # e.g. pinned by a target-repo Stop hook it cannot satisfy. Surface
            # its own stated blocker and mark deterministic so the card isn't
            # retried until a human intervenes.
            blocker = get_last_blocker().strip()
            log_error(f"Claude made no progress on {issue_key}; aborting.")
            self._last_failure_category = "nonprogress"
            self._last_failure_detail = (
                blocker or "repeated identical output with no file writes"
            )
            detail = (
                f"Sorta.Fit: Claude made no progress on {self._timestamp()} — it "
                f"repeated the same message with no file writes, which usually "
                f"means it is blocked and cannot proceed unattended."
            )
            if blocker:
                detail += f"\n\nClaude's last message:\n{blocker}"
            if self.config.dry_run:
                self._dry_run_log(issue_key, "add_comment",
                                  comment="no progress (deterministic)")
            else:
                self._fail_deterministic(issue_key, detail)
            return "failed"

        stderr = get_last_stderr() if rc != 0 else ""
        if claude_timed_out(rc, stderr):
            # Killed by CLAUDE_TIMEOUT_MINUTES (normal or smart-retry run):
            # the next cycle would hit the same limit, so park the card.
            return fail_claude_timeout(self, issue_key, stderr)

        if rc != 0:
            log_error(f"Claude failed for {issue_key}")
            category = classify_failure(claude_exit_code=rc, claude_stderr=stderr)
            self._last_failure_category = category.value
            self._last_failure_detail = (stderr or "").strip() or f"Claude exited {rc}"
            if self.config.dry_run:
                self._dry_run_log(issue_key, "add_comment",
                                  comment="implementation failed")
            else:
                self.adapter.add_comment(
                    issue_key,
                    f"Sorta.Fit: implementation failed on {self._timestamp()}. "
                    f"Manual intervention needed.",
                )
            return "failed"

        new_commits = self._count_new_commits(worktree, run, pre_head)
        if new_commits == 0:
            # Earlier commits that never shipped (push failed, no PR was
            # opened, Claude timed out after committing, a dry-run cycle) are
            # still the card's work: ship them. Only a branch that is already
            # on origin with an open PR makes "no new commits" a no-op rework.
            if prior_commits == 0 or self._already_shipped(worktree, run):
                return self._fail_no_new_commits(run, prior_commits)
            log_info(
                f"No new commits for {issue_key}, but the branch has earlier "
                f"work that was never shipped; pushing it."
            )
        else:
            log_info(f"{new_commits} new commit(s) on branch.")

        if self.config.dry_run:
            return self._dry_run_ship(run)

        # Guardrails run before anything leaves the machine. Claude is told
        # not to push; the runner pushes only after these checks pass.
        base_ref = f"origin/{run.effective_base}"
        if self._guardrails_block(issue_key, run.repo_root, base_ref, run.branch_name):
            return "failed"

        gated = self._is_gate_configured("pre-pr")
        if gated:
            head_sha = self._head_sha(worktree)
            gate = self._check_approval_gate(
                issue_key, "pre-pr",
                head_sha=head_sha,
                context={
                    "branch": run.branch_name,
                    "summary": (implementation_result or "")[:_SUMMARY_MAX_CHARS],
                },
            )
            if gate == "pending":
                # Nothing is pushed until the approver signs off; the approved
                # commit stays on the local branch for the fast path.
                return "skipped"
            if gate == "rejected":
                return "failed"

        # ``push -u`` updates the shared remote-tracking ref and config.
        with repo_git_lock(run.repo_root):
            push_result = _git(["-C", worktree, "push", "-u", "origin", run.branch_name])
        if push_result.returncode != 0:
            log_error(f"Failed to push branch {run.branch_name} for {issue_key}")
            self._last_failure_detail = f"push of {run.branch_name} failed"
            self._report_push_failure(issue_key, run.branch_name, full_comments)
            return "failed"

        pr_url = self._open_or_update_pr(run, implementation_result)
        if not pr_url:
            self._last_failure_detail = "branch pushed but no PR could be opened"
            return "failed"

        if gated:
            self._clear_approval(issue_key, "pre-pr")

        # After push/PR, check if the PR has merge conflicts and resolve them.
        # The resolution is pushed under the same checks and gate as above.
        conflict = self._resolve_if_conflicting(
            issue_key, run.branch_name, run.effective_base, worktree,
            repo_root=run.repo_root, pr_url=pr_url,
            summary=(implementation_result or "")[:_SUMMARY_MAX_CHARS],
        )
        if conflict == "pending":
            # The PR is up; its conflict fix waits for a code:pre-pr approval.
            # The card stays in this lane so the approved fast path ships it.
            return "skipped"

        self._transition(issue_key, "implemented")
        return "success"

    # ------------------------------------------------------------------
    # Commit accounting
    # ------------------------------------------------------------------

    def _head_sha(self, cwd: str, ref: str = "HEAD") -> str:
        try:
            result = _git(["-C", cwd, "rev-parse", "--verify", "--quiet", ref])
        except Exception:
            return ""
        if getattr(result, "returncode", 1) != 0:
            return ""
        return _stdout(result)

    def _count_commits(self, cwd: str, *revs: str, no_merges: bool = False) -> int:
        args = ["-C", cwd, "rev-list", "--count"]
        if no_merges:
            args.append("--no-merges")
        try:
            result = _git([*args, *revs])
            return int(_stdout(result)) if result.returncode == 0 else 0
        except Exception:
            return 0

    def _already_shipped(self, worktree: str, run: _CardRun) -> bool:
        """True when the branch's work is on origin and a PR is open for it.

        "On origin" means every non-merge commit on the branch is either on
        ``origin/<branch>`` or already in the base (merge commits that
        ``setup_worktree`` made when syncing with base do not count as work).
        Expects ``setup_worktree`` to have fetched origin.
        """
        remote_ref = f"refs/remotes/origin/{run.branch_name}"
        if not self._head_sha(worktree, remote_ref):
            return False
        unshipped = self._count_commits(
            worktree, "HEAD", f"^{remote_ref}", f"^origin/{run.effective_base}",
            no_merges=True,
        )
        if unshipped > 0:
            return False
        return bool(self._find_open_pr(run.branch_name, run.repo_root))

    def _report_push_failure(self, issue_key: str, branch: str, full_comments: str) -> None:
        """Comment on a failed push -- once, not every cycle it repeats."""
        if last_bot_comment_matches(full_comments, PUSH_FAILED_PREFIX,
                                    contains=f"Branch: {branch}"):
            log_info(f"{issue_key}: push failure already reported; not re-posting.")
            return
        self.adapter.add_comment(
            issue_key,
            f"{PUSH_FAILED_PREFIX} on {self._timestamp()}. Branch: {branch}",
        )

    def _count_new_commits(self, worktree: str, run: _CardRun, pre_head: str) -> int:
        """Commits Claude added in this run (``pre_head..HEAD``).

        Falls back to ``origin/<base>..<branch>`` only when the pre-run HEAD
        could not be read.
        """
        if pre_head:
            cmd = ["-C", worktree, "log", f"{pre_head}..HEAD", "--oneline"]
        else:
            cmd = ["-C", run.repo_root, "log",
                   f"origin/{run.effective_base}..{run.branch_name}", "--oneline"]
        try:
            result = _git(cmd)
            return len([line for line in _stdout(result).splitlines() if line.strip()])
        except Exception:
            return 0

    def _fail_no_new_commits(self, run: _CardRun, prior_commits: int) -> str:
        issue_key = run.issue_key
        self._last_failure_detail = "Claude produced no new commits"
        if prior_commits > 0:
            # Rework that changed nothing: re-running the same prompt every
            # cycle would only burn tokens, so park the card for a human.
            log_warn(f"Rework for {issue_key} produced no new commits.")
            self._last_failure_category = "no_new_commits"
            message = (
                f"Sorta.Fit: rework produced no new commits on "
                f"{self._timestamp()} — the branch {run.branch_name} is "
                f"unchanged, so nothing was pushed. Review the feedback and "
                f"reply with a `---` note to retry."
            )
            if self.config.dry_run:
                self._dry_run_log(issue_key, "add_comment",
                                  comment="rework produced no new commits")
            else:
                self._fail_deterministic(issue_key, message)
            return "failed"

        log_warn(f"No commits on branch for {issue_key}.")
        if self.config.dry_run:
            self._dry_run_log(issue_key, "add_comment",
                              comment="no commits produced")
        else:
            self.adapter.add_comment(
                issue_key,
                f"Sorta.Fit: no commits produced on {self._timestamp()}. Review needed.",
            )
        return "failed"

    # ------------------------------------------------------------------
    # Guardrails
    # ------------------------------------------------------------------

    def _guardrails_block(
        self, issue_key: str, repo_root: str, base_ref: str, branch: str,
    ) -> bool:
        """Protected-path and diff-size checks. A violation is deterministic —
        rerunning Claude produces the same diff — so the card is parked with
        the block marker until a human replies."""
        collector = CommentCollector(self.adapter)
        blocked = enforce_protected_paths(
            repo_root, base_ref, branch, self.config, collector, issue_key, self.name,
        ) or enforce_diff_limits(
            repo_root, base_ref, branch, self.config, collector, issue_key, self.name,
        )
        if not blocked:
            return False
        message = "\n\n".join(collector.comments) or (
            f"Sorta.Fit: pre-push checks failed for {branch} on {self._timestamp()}."
        )
        self._last_failure_category = "guardrail"
        self._last_failure_detail = message
        self._fail_deterministic(
            issue_key,
            f"{message}\n\nNothing was pushed. Fix the branch (or adjust "
            f"GIT_PROTECTED_PATHS / MAX_DIFF_FILES / MAX_DIFF_LINES) and reply "
            f"with a `---` note to retry.",
        )
        return True

    # ------------------------------------------------------------------
    # Dry run
    # ------------------------------------------------------------------

    def _dry_run_ship(self, run: _CardRun) -> str:
        issue_key = run.issue_key
        log_info(f"[DRY-RUN] Would push branch {run.branch_name} to origin")
        self._dry_run_log(issue_key, "push", branch=run.branch_name)

        # Read-only check: see if a PR already exists from a previous
        # non-dry-run cycle so the report can distinguish pr_create vs pr_update.
        existing_pr = self._find_open_pr(run.branch_name, run.repo_root)
        if existing_pr:
            log_info(f"[DRY-RUN] Would update existing PR {existing_pr}")
            self._dry_run_log(issue_key, "pr_update",
                              pr_url=existing_pr, branch=run.branch_name)
        else:
            log_info(f"[DRY-RUN] Would create PR for {issue_key}")
            self._dry_run_log(issue_key, "pr_create",
                              branch=run.branch_name, base=run.pr_base)
            try:
                from sortafit.notifications import notify
                notify(
                    self.config, "pr_opened",
                    card_key=issue_key, card_title=run.title,
                    runner_name=self.name, pr_url="",
                )
            except Exception:
                pass
        self._transition(issue_key, "implemented")
        return "success"

    # ------------------------------------------------------------------
    # Approval gate (code:pre-pr)
    # ------------------------------------------------------------------

    def _check_approval_gate(
        self,
        issue_key: str,
        checkpoint: str,
        context_url: str = "",
        head_sha: str = "",
        context: dict | None = None,
    ) -> str:
        """Like ``BaseRunner._check_approval_gate`` but pins the request to a
        commit (``head_sha``) and stores ``context`` for the approved path.
        Fails closed (``"pending"``) on unexpected errors."""
        try:
            from sortafit.approval_gate import check_gate
            return check_gate(
                self.config, self.adapter,
                runner_name=self.name,
                card_key=issue_key,
                checkpoint=checkpoint,
                context_url=context_url,
                head_sha=head_sha,
                context=context,
            )
        except Exception as exc:  # noqa: BLE001 — failure-tolerant boundary
            log_warn(f"Approval gate check failed for {issue_key}/{checkpoint}: {exc}")
            return "pending"

    def _clear_approval(self, issue_key: str, checkpoint: str) -> None:
        """Approvals are single-use: drop the record once the action is done."""
        try:
            from sortafit.approval_store import clear
            clear(self.config.sorta_root, issue_key, checkpoint)
        except Exception as exc:  # noqa: BLE001
            log_warn(f"Could not clear approval record for {issue_key}/{checkpoint}: {exc}")

    def _pre_pr_fast_path(self, run: _CardRun, full_comments: str) -> str | None:
        """Decide a card that already has a ``code:pre-pr`` record.

        Returns the card outcome, or ``None`` to run the full implementation
        (no record, or a rejection a human has since replied to).
        """
        from sortafit.approval_gate import human_replied_after_rejection
        from sortafit.approval_store import read_decision

        issue_key = run.issue_key
        record = read_decision(self.config.sorta_root, issue_key, "pre-pr")
        if record is None:
            return None

        if record.status == "rejected":
            if human_replied_after_rejection(full_comments, "pre-pr"):
                log_info(
                    f"{issue_key}: pre-pr rejection answered by a human; "
                    f"re-implementing and requesting a fresh approval."
                )
                self._drop_rejected_conflict_fix(run, record)
                self._clear_approval(issue_key, "pre-pr")
                return None
            # Only the cycle that first notifies the rejection counts as a
            # failure; later cycles just wait (no pickup notice, no failed
            # event every cycle).
            first_notice = not record.notified
            gate = self._check_approval_gate(issue_key, "pre-pr")
            log_info(
                f"{issue_key}: pre-pr approval rejected; reply on the card to "
                f"retry or run `sortafit approve {issue_key} pre-pr`."
            )
            return "failed" if gate == "rejected" and first_notice else "skipped"

        if record.status == "pending":
            gate = self._check_approval_gate(issue_key, "pre-pr")
            if gate == "rejected":
                return "failed"
            if gate != "approved":
                log_info(
                    f"{issue_key}: pre-pr approval still pending; "
                    f"skipping Claude rerun this cycle."
                )
                return "skipped"
            record = read_decision(self.config.sorta_root, issue_key, "pre-pr")
            if record is None:
                return None

        return self._ship_approved_commit(run, record, full_comments)

    def _drop_rejected_conflict_fix(self, run: _CardRun, record) -> None:
        """Move the branch back to what the PR has when the rejected request
        was a conflict fix, so the rework does not carry the rejected merge."""
        context = record.context if isinstance(record.context, dict) else {}
        pushed_sha = context.get("pushed_sha", "")
        branch = context.get("branch") or run.branch_name
        if not context.get("conflict_fix") or not pushed_sha or not record.head_sha:
            return
        if not is_claude_branch(branch):
            return
        self._rollback_branch(run.repo_root, branch, record.head_sha, pushed_sha)

    def _rollback_branch(self, cwd: str, branch: str, from_sha: str, to_sha: str) -> bool:
        """Point ``branch`` back at ``to_sha`` -- only if it is still at
        ``from_sha`` (an unpushed commit the runner made itself). Never touches
        a branch that moved on, and never the remote."""
        if not from_sha or not to_sha or from_sha == to_sha:
            return False
        result = _git(["-C", cwd, "update-ref", f"refs/heads/{branch}", to_sha, from_sha])
        if result.returncode != 0:
            log_warn(
                f"Could not move {branch} back to {to_sha[:12]}: "
                f"{(result.stderr or '').strip()}"
            )
            return False
        log_info(f"Dropped unpushed commit {from_sha[:12]} from {branch}.")
        return True

    def _ship_approved_commit(
        self, run: _CardRun, record, full_comments: str = "",
    ) -> str | None:
        """Push the approved commit and open/update the PR — no Claude rerun.

        Returns ``None`` to fall back to the full implementation path (the
        approval was discarded and a fresh one will be requested).
        """
        issue_key = run.issue_key
        context = record.context if isinstance(record.context, dict) else {}
        branch = context.get("branch") or run.branch_name

        if not is_claude_branch(branch):
            # The branch comes from a record on disk; never push anything
            # but a ``claude/...`` branch from it.
            log_error(
                f"{issue_key}: approval record names branch {branch!r}, which is "
                f"not a claude/... branch; refusing to push."
            )
            self._clear_approval(issue_key, "pre-pr")
            self._last_failure_category = "guardrail"
            self._last_failure_detail = f"approved push to non-claude branch {branch!r} refused"
            self._fail_deterministic(
                issue_key,
                f"Sorta.Fit: refused to push the approved commit to `{branch}` on "
                f"{self._timestamp()} — Sorta only pushes `claude/...` branches. "
                f"The approval record was discarded; reply on the card with a "
                f"line starting with `---` to re-implement and request a fresh "
                f"approval.",
            )
            return "failed"

        local_sha = self._head_sha(run.repo_root, f"refs/heads/{branch}")

        if not local_sha:
            log_warn(
                f"{issue_key}: approved branch {branch} no longer exists locally; "
                f"re-implementing and requesting a fresh approval."
            )
            self._clear_approval(issue_key, "pre-pr")
            return None

        if not record.head_sha or local_sha != record.head_sha:
            # The branch moved since the request (or the record predates
            # commit pinning): the approval does not cover this code.
            log_warn(
                f"{issue_key}: approval covered "
                f"{record.head_sha[:12] or 'an unrecorded commit'} but {branch} is "
                f"now at {local_sha[:12]}; requesting a fresh approval."
            )
            self._clear_approval(issue_key, "pre-pr")
            if self._guardrails_block(
                issue_key, run.repo_root, f"origin/{run.effective_base}", branch,
            ):
                return "failed"
            # The new head holds more than a conflict fix, so a rejection of
            # it must not roll the branch back to the pre-fix commit.
            context = {k: v for k, v in context.items()
                       if k not in ("conflict_fix", "pushed_sha")}
            gate = self._check_approval_gate(
                issue_key, "pre-pr", head_sha=local_sha, context=context,
            )
            if gate == "rejected":
                return "failed"
            return "skipped"

        log_step(f"Shipping approved commit {local_sha[:12]} for {issue_key}")
        with repo_git_lock(run.repo_root):
            push_result = _git([
                "-C", run.repo_root, "push", "-u", "origin",
                f"{local_sha}:refs/heads/{branch}",
            ])
        if push_result.returncode != 0:
            output = f"{push_result.stdout or ''}\n{push_result.stderr or ''}"
            if _NON_FAST_FORWARD_RE.search(output):
                # Someone pushed to the PR branch since the approval. The
                # approved commit can never fast-forward it, so retrying would
                # fail every cycle: drop the approval and take the normal path
                # (setup_worktree merges origin/<branch>, the guardrails run,
                # and a fresh approval is requested for the synced commit).
                log_warn(
                    f"{issue_key}: origin/{branch} has commits the approved "
                    f"commit does not contain; discarding the approval and "
                    f"re-syncing the branch."
                )
                self._clear_approval(issue_key, "pre-pr")
                return None
            log_error(f"Failed to push approved commit for {issue_key}")
            self._last_failure_detail = f"push of approved commit to {branch} failed"
            self._report_push_failure(issue_key, branch, full_comments)
            return "failed"

        approved_run = _CardRun(
            issue_key=issue_key, title=run.title, repo_root=run.repo_root,
            repo_label=run.repo_label, branch_name=branch,
            effective_base=run.effective_base, pr_base=run.pr_base,
        )
        pr_url = self._open_or_update_pr(approved_run, context.get("summary", ""))
        if not pr_url:
            self._last_failure_detail = "approved commit pushed but no PR could be opened"
            return "failed"

        self._clear_approval(issue_key, "pre-pr")
        self._transition(issue_key, "implemented")
        return "success"

    # ------------------------------------------------------------------
    # Prompts
    # ------------------------------------------------------------------

    def _extract_latest_review(self, comments: str) -> str:
        """Most recent review feedback in the (unfiltered) comment thread."""
        return latest_review_feedback(comments)

    def _render_and_run_claude_retry(
        self,
        category,
        extra_vars: dict,
        work_dir: str,
        card_key: str = "",
    ) -> tuple[int, str]:
        """Render the composed retry prompt and run Claude against it."""
        from sortafit.retry import render_retry_prompt
        from sortafit.runner_lib import emit_claude_usage
        prompt = render_retry_prompt(self.config.sorta_root, category, **extra_vars)

        prompt_file = _temp_path(".prompt.md")
        result_file = _temp_path(".result.md")
        # run_claude writes the result only on success; never read a stale
        # empty file as a result.
        result_file.unlink(missing_ok=True)
        try:
            prompt_file.write_text(prompt, encoding="utf-8")
            # Same contract as BaseRunner._render_and_run_claude: starting
            # Claude is when the card counts as picked up, and the run gets
            # the CLAUDE_TIMEOUT_MINUTES limit.
            self._mark_card_started(card_key or None)
            log_event("claude_started", self.config, runner_name=self.name)
            from sortafit.claude import run_claude
            start = time.monotonic()
            rc = run_claude(
                prompt_file, result_file, work_dir, self.agent,
                api_key=self.config.anthropic_api_key,
                timeout_seconds=claude_timeout_seconds(self.config),
                disallowed_tools=self._claude_disallowed_tools(),
            )
            log_event("claude_completed", self.config,
                      runner_name=self.name,
                      duration_s=str(int(time.monotonic() - start)),
                      exit_code=str(rc))
            if rc == 0:
                emit_claude_usage(self.config, self.name, card_key=card_key)
            if rc == 2:
                from sortafit.claude import get_rate_limit_reset
                from sortafit.utils import set_rate_limited
                set_rate_limited(self.config.sorta_root, get_rate_limit_reset())
                return rc, ""
            if rc != 0:
                return rc, ""
            result_text = result_file.read_text(encoding="utf-8") if result_file.exists() else ""
            return 0, result_text
        finally:
            prompt_file.unlink(missing_ok=True)
            result_file.unlink(missing_ok=True)

    # ------------------------------------------------------------------
    # Conflict resolution
    # ------------------------------------------------------------------

    def _resolve_if_conflicting(
        self, issue_key: str, branch_name: str, base_branch: str, worktree: str,
        repo_root: str = "", pr_url: str = "", summary: str = "",
    ) -> str:
        """Check if the PR has merge conflicts. If so, merge the base branch
        locally, run Claude to resolve conflicts, verify the result, commit,
        and push the resolution as a separate commit. This keeps
        implementation and conflict resolution in distinct commits for human
        review. The push goes through the same protected-path and diff-size
        checks and ``code:pre-pr`` gate as the implementation push.

        Returns ``"none"`` (no conflict, or it could not be checked),
        ``"pushed"``, ``"blocked"`` (a check failed; nothing pushed),
        ``"pending"`` (waiting for approval) or ``"unresolved"`` (nothing
        pushed). Only ``"pending"`` holds the card back: otherwise the
        implementation PR is already up, so the card moves on.
        """
        cwd = repo_root or self.config.target_repo
        # Give GitHub a moment to compute mergeable state after push
        time.sleep(2)

        # Check mergeable state via gh
        try:
            result = subprocess.run(
                [self._gh, "pr", "list", "--head", branch_name,
                 "--state", "open", "--json", "mergeable", "--jq", ".[0].mergeable"],
                capture_output=True, text=True, encoding="utf-8", timeout=30,
                cwd=cwd,
            )
            mergeable = result.stdout.strip()
        except Exception:
            return "none"  # Can't check — skip silently

        if mergeable != "CONFLICTING":
            log_info(f"PR merges cleanly with {base_branch}.")
            return "none"

        log_warn(f"PR has merge conflicts with {base_branch}. Attempting resolution...")

        # Fetch latest base (worktrees share the repo's refs, so serialize
        # against other workers on the same repository).
        fetch_base_branch(cwd, base_branch)

        pre_merge_head = self._head_sha(worktree)

        # Start the merge — this will leave conflict markers in the worktree
        merge_result = _git(["-C", worktree, "merge", f"origin/{base_branch}", "--no-edit"])

        if merge_result.returncode == 0:
            # Merged cleanly locally (GitHub state may have been stale) — push the merge commit
            return self._ship_conflict_fix(
                issue_key, branch_name, base_branch, worktree, cwd,
                pre_merge_head, pr_url, summary,
            )

        # Verify we actually have conflicts (not some other merge failure)
        conflicted = [
            line.strip()
            for line in _stdout(_git(["-C", worktree, "diff", "--name-only", "--diff-filter=U"])).splitlines()
            if line.strip()
        ]
        if not conflicted:
            log_error(f"Merge with {base_branch} failed (not a conflict): {merge_result.stderr[:200]}")
            _git(["-C", worktree, "merge", "--abort"])
            return "unresolved"

        log_info(f"Conflicts in: {', '.join(conflicted)}")
        log_info(f"Running Claude to resolve conflicts for {issue_key}...")

        rc, _ = self._render_and_run_claude("resolve_conflicts.md", {
            "CARD_KEY": issue_key,
            "BRANCH_NAME": branch_name,
            "BASE_BRANCH": base_branch,
        }, work_dir=worktree, card_key=issue_key)

        if rc == 2:
            _git(["-C", worktree, "merge", "--abort"])
            # Don't raise — the implementation PR is already up, just log it
            log_warn(f"Rate limited during conflict resolution for {issue_key}. PR remains conflicting.")
            return "unresolved"

        if rc != 0:
            log_error(f"Claude failed to resolve conflicts for {issue_key}. PR remains conflicting.")
            _git(["-C", worktree, "merge", "--abort"])
            return "unresolved"

        merge_in_progress = bool(self._head_sha(worktree, "MERGE_HEAD"))

        # 1. No unmerged index entries may remain.
        unmerged = _stdout(_git(["-C", worktree, "diff", "--name-only", "--diff-filter=U"]))
        # 2. No conflict markers may remain in the files that conflicted.
        with_markers = self._files_with_conflict_markers(worktree, conflicted)
        if unmerged or with_markers:
            detail = unmerged.replace("\n", ", ") or ", ".join(with_markers)
            log_error(
                f"Unresolved conflicts remain after Claude for {issue_key} "
                f"({detail}). PR remains conflicting; nothing pushed."
            )
            if merge_in_progress:
                _git(["-C", worktree, "merge", "--abort"])
            return "unresolved"

        # 3. Conclude the merge (the prompt asks Claude to stage, not commit)
        #    and require a new commit before claiming success.
        if merge_in_progress:
            commit = _git(["-C", worktree, "commit", "--no-edit"])
            if commit.returncode != 0:
                log_error(f"Could not commit conflict resolution for {issue_key}.")
                _git(["-C", worktree, "merge", "--abort"])
                return "unresolved"
        post_head = self._head_sha(worktree)
        if not post_head or post_head == pre_merge_head:
            log_error(f"No conflict-resolution commit was created for {issue_key}. PR remains conflicting.")
            return "unresolved"

        return self._ship_conflict_fix(
            issue_key, branch_name, base_branch, worktree, cwd,
            pre_merge_head, pr_url, summary,
        )

    def _ship_conflict_fix(
        self, issue_key: str, branch_name: str, base_branch: str, worktree: str,
        cwd: str, pre_merge_head: str, pr_url: str, summary: str,
    ) -> str:
        """Push a merge of the base into the open PR branch, after the same
        checks and approval gate as the implementation push."""
        post_head = self._head_sha(worktree)
        base_ref = f"origin/{base_branch}"

        collector = CommentCollector(self.adapter)
        blocked = enforce_protected_paths(
            cwd, base_ref, branch_name, self.config, collector, issue_key, self.name,
        ) or enforce_diff_limits(
            cwd, base_ref, branch_name, self.config, collector, issue_key, self.name,
        )
        if blocked:
            # Drop the merge commit so the local branch matches the PR again
            # (a later rework must not carry it).
            self._rollback_branch(worktree, branch_name, post_head, pre_merge_head)
            reasons = "\n\n".join(collector.comments)
            self.adapter.add_comment(
                issue_key,
                f"Sorta.Fit: the PR conflicts with `{base_branch}` and the merge "
                f"Claude prepared was not pushed on {self._timestamp()}, because "
                f"it failed the pre-push checks:\n\n{reasons}\n\n"
                f"Resolve the conflict on the PR by hand.",
            )
            return "blocked"

        gated = self._is_gate_configured("pre-pr")
        if gated:
            gate = self._check_approval_gate(
                issue_key, "pre-pr",
                context_url=pr_url,
                head_sha=post_head,
                context={
                    "branch": branch_name,
                    "summary": summary,
                    "conflict_fix": True,
                    "pushed_sha": pre_merge_head,
                },
            )
            if gate == "pending":
                log_info(
                    f"{issue_key}: conflict resolution {post_head[:12]} waits for "
                    f"pre-pr approval before it is pushed."
                )
                return "pending"
            if gate == "rejected":
                self._rollback_branch(worktree, branch_name, post_head, pre_merge_head)
                return "unresolved"

        with repo_git_lock(cwd):
            push_result = _git(["-C", worktree, "push", "origin", branch_name])
        if push_result.returncode != 0:
            log_error(f"Failed to push conflict resolution for {issue_key}.")
            return "unresolved"
        if gated:
            self._clear_approval(issue_key, "pre-pr")
        log_info(f"Conflict resolution pushed for {issue_key}.")
        return "pushed"

    @staticmethod
    def _files_with_conflict_markers(worktree: str, files: list[str]) -> list[str]:
        found: list[str] = []
        for rel in files:
            path = Path(worktree) / rel
            try:
                text = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            if _CONFLICT_MARKER_RE.search(text):
                found.append(rel)
        return found

    # ------------------------------------------------------------------
    # Pull requests
    # ------------------------------------------------------------------

    def _pr_body(self, issue_key: str, title: str, implementation_result: str) -> str:
        return (
            f"## {issue_key}: {title}\n\n"
            f"### Implementation Notes\n"
            f"{implementation_result}\n\n"
            f"### Test Plan\n"
            f"- [ ] All tests pass\n"
            f"- [ ] Build succeeds\n"
            f"- [ ] Acceptance criteria met\n"
            f"- [ ] Manual QA\n\n"
            f"---\n"
            f"Automated by Sorta.Fit"
        )

    def _open_or_update_pr(self, run: _CardRun, implementation_result: str) -> str:
        pr_body_file = _temp_path(".pr-body.md")
        try:
            pr_body_file.write_text(
                self._pr_body(run.issue_key, run.title, implementation_result),
                encoding="utf-8",
            )
            return self._handle_pr(
                run.issue_key, run.title, run.branch_name, pr_body_file,
                pr_base=run.pr_base, repo_root=run.repo_root,
            )
        finally:
            pr_body_file.unlink(missing_ok=True)

    def _find_open_pr(self, branch_name: str, repo_root: str) -> str:
        try:
            result = subprocess.run(
                [self._gh, "pr", "list", "--head", branch_name,
                 "--state", "open", "--json", "url", "--jq", ".[0].url"],
                capture_output=True, text=True, encoding="utf-8", timeout=30,
                cwd=repo_root,
            )
            url = result.stdout.strip()
        except Exception:
            return ""
        return "" if url == "null" else url

    def _handle_pr(
        self, issue_key: str, title: str, branch_name: str, pr_body_file: Path,
        pr_base: str = "", repo_root: str = "",
    ) -> str:
        """Create or update a PR. Returns the PR URL ("" on failure)."""
        if not pr_base:
            pr_base = self.config.git_base_branch
        cwd = repo_root or self.config.target_repo

        existing_pr_url = self._find_open_pr(branch_name, cwd)
        if existing_pr_url:
            return self._update_existing_pr(issue_key, existing_pr_url, pr_body_file, cwd)
        return self._create_new_pr(
            issue_key, title, branch_name, pr_body_file, pr_base=pr_base, repo_root=cwd,
        )

    def _update_existing_pr(
        self, issue_key: str, pr_url: str, pr_body_file: Path, repo_root: str = "",
    ) -> str:
        """Rework case -- update existing PR."""
        cwd = repo_root or self.config.target_repo
        pr_edit_ok = False
        try:
            result = subprocess.run(
                [self._gh, "pr", "edit", pr_url, "--body-file", str(pr_body_file)],
                capture_output=True, text=True, encoding="utf-8", timeout=30,
                cwd=cwd,
            )
            pr_edit_ok = result.returncode == 0
        except Exception:
            log_warn(f"Failed to update PR body for {pr_url}")

        # Post rework comment
        try:
            subprocess.run(
                [self._gh, "pr", "comment", pr_url,
                 "--body", f"{REWORK_PUSHED} — ready for re-review"],
                capture_output=True, text=True, encoding="utf-8", timeout=30,
                cwd=cwd,
            )
        except Exception:
            log_warn(f"Failed to post rework comment on {pr_url}")

        # Both variants carry REWORK_PUSHED so the review and bounce runners
        # recognise the rework, and start with ``PR updated:`` so the PR URL
        # is found by ``extract_pr_url``.
        if pr_edit_ok:
            log_info(f"PR updated: {pr_url}")
            self.adapter.add_comment(
                issue_key,
                f"PR updated: {pr_url} — {REWORK_PUSHED} {self._timestamp()}",
            )
        else:
            log_warn("PR body update failed, but rework commits pushed to branch")
            self.adapter.add_comment(
                issue_key,
                f"PR updated: {pr_url} — {REWORK_PUSHED} {self._timestamp()} "
                f"(PR description could not be updated)",
            )
        log_event(
            "pr_updated", self.config,
            runner_name=self.name,
            card_key=issue_key, pr_url=pr_url,
        )
        return pr_url

    def _create_new_pr(
        self, issue_key: str, title: str, branch_name: str, pr_body_file: Path,
        pr_base: str, repo_root: str = "",
    ) -> str:
        """Create a new PR with retry (GitHub may not have indexed the pushed ref yet)."""
        cwd = repo_root or self.config.target_repo
        pr_url = ""
        pr_created = False

        for attempt in range(1, 4):
            try:
                result = subprocess.run(
                    [self._gh, "pr", "create",
                     "--title", f"{issue_key}: {title}",
                     "--body-file", str(pr_body_file),
                     "--base", pr_base,
                     "--head", branch_name],
                    capture_output=True, text=True, encoding="utf-8", timeout=60,
                    cwd=cwd,
                )
                if result.returncode == 0:
                    lines = [l.strip() for l in result.stdout.splitlines() if l.strip()]
                    pr_url = lines[-1] if lines else ""
                    pr_created = bool(pr_url)
                    if pr_created:
                        break
                else:
                    pr_url = result.stdout + result.stderr
            except Exception as exc:
                pr_url = str(exc)

            if attempt < 3:
                log_warn(f"PR creation attempt {attempt} failed for {issue_key}, retrying in 5s...")
                time.sleep(5)

        if not pr_created:
            log_error(f"PR creation failed for {issue_key} after 3 attempts: {pr_url}")
            self.adapter.add_comment(
                issue_key,
                f"Sorta.Fit: branch pushed but PR creation failed on {self._timestamp()}. "
                f"Branch: {branch_name}",
            )
            return ""

        log_info(f"PR created: {pr_url}")
        self.adapter.add_comment(
            issue_key,
            f"PR opened: {pr_url} — Sorta.Fit {self._timestamp()}",
        )
        log_event(
            "pr_opened", self.config,
            runner_name=self.name,
            card_key=issue_key, pr_url=pr_url,
        )
        try:
            from sortafit.notifications import notify
            notify(
                self.config, "pr_opened",
                card_key=issue_key, card_title=title,
                runner_name=self.name, pr_url=pr_url,
            )
        except Exception:
            pass
        return pr_url

    def _remove_worktree(self, worktree_path: str, repo_root: str = "") -> None:
        """Force-remove a git worktree."""
        cwd = repo_root or self.config.target_repo
        try:
            _git(["-C", cwd, "worktree", "remove", worktree_path, "--force"])
        except Exception:
            pass


__all__ = ["CodeRunner", "NO_REVIEW_FEEDBACK"]
