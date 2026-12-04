"""Sorta.Fit bounce runner -- moves rejected PRs back for rework.

Port of runners/bounce.sh. Extracts PR URL -> skips if rework is already
awaiting re-review -> checks whether the PR is rejected (CHANGES_REQUESTED on
GitHub, or Sorta's own ``Code Review — Changes Requested`` card comment) ->
only then counts bounces: if >= MAX_BOUNCES escalate, else transition back to
the code lane. A PR that is not rejected is never escalated, so a card whose
last allowed rework was approved flows on to merge.

Every bounce (and escalation) clears the card's stored approval-gate
decisions: the code is about to change, so an approval for the old version
must not carry over.

In addition to the review-rejection pass over ``runner_bounce_from``, this
runner does a second pass over ``runner_merge_from`` to proactively detect
PRs that GitHub reports as ``CONFLICTING``. Conflicting PRs first get a single
``gh pr update-branch`` attempt (handles the common stale-branch case
without human involvement); if that fails, the card is bounced to the
rework lane with a distinct ``Conflict bounced by Sorta.Fit`` marker so the
two failure modes (review rejection vs merge conflict) escalate on
independent counters.
"""
from __future__ import annotations

import json
import re
import subprocess

from sortafit.comment_thread import (
    CODE_REVIEW_RE,
    FEEDBACK_MAX_CHARS,
    REWORK_PUSHED_RE,
    last_review_comment,
)
from sortafit.events import log_event
from sortafit.failure_classifier import FailureCategory, classify_failure
from sortafit.runners.base import BaseRunner
from sortafit.runner_lib import check_pr_review_state, runner_transition
from sortafit.utils import extract_pr_url, find_gh, log_info, log_step, log_warn

# Approval-gate checkpoints whose decisions are invalidated by a bounce.
_GATED_CHECKPOINTS = ("pre-pr", "pre-merge")


class BounceRunner(BaseRunner):
    name = "bounce"

    def __init__(self, config, adapter) -> None:
        super().__init__(config, adapter)
        self._gh = find_gh()
        self._max_bounces = config.max_bounces
        self._max_conflict_bounces = config.max_conflict_bounces
        self._escalate_to = config.runner_bounce_escalate
        self._to_architect = config.runner_bounce_to_architect

    def process_card(self, issue_key: str) -> str:
        try:
            title = self.adapter.get_card_title(issue_key)
        except Exception:
            log_warn(f"Failed to fetch title for {issue_key}. Skipping.")
            return "skipped"

        try:
            comments = self.adapter.get_card_comments(issue_key)
        except Exception:
            log_warn(f"Failed to fetch comments for {issue_key}. Skipping.")
            return "skipped"

        # Find most recent PR URL in comments
        pr_url = extract_pr_url(comments)
        if not pr_url:
            log_info(f"No PR URL for {issue_key}. Skipping.")
            return "skipped"

        # Count previous bounces
        bounce_count = len(re.findall(r"Bounced by Sorta", comments))

        # Skip if rework already pushed after last review (needs re-review, not bounce)
        # Primary check: compare last reviewed commit against PR HEAD
        if self._has_commits_after_last_review(pr_url):
            log_info(
                f"{issue_key}: new commits pushed after last review. "
                f"Needs re-review, not bounce."
            )
            return "skipped"

        # Fallback: check card comments for rework-after-review pattern
        lines = comments.splitlines()
        last_review_line = 0
        last_rework_line = 0
        for i, line in enumerate(lines, 1):
            if CODE_REVIEW_RE.search(line):
                last_review_line = i
            if REWORK_PUSHED_RE.search(line):
                last_rework_line = i

        if last_review_line and last_rework_line and last_rework_line > last_review_line:
            log_info(
                f"{issue_key}: rework already pushed after last review. "
                f"Needs re-review, not bounce."
            )
            return "skipped"

        # Check the PR review state
        should_bounce = False
        review_comments = ""

        if check_pr_review_state(pr_url, "CHANGES_REQUESTED"):
            should_bounce = True
            # Get review comments
            try:
                result = subprocess.run(
                    [self._gh, "pr", "view", pr_url, "--json", "reviews",
                     "--jq", "[.reviews[] | select(.state == \"CHANGES_REQUESTED\") | .body] | last"],
                    capture_output=True, text=True, encoding="utf-8", timeout=30,
                )
                if result.returncode == 0 and result.stdout.strip() and result.stdout.strip() != "null":
                    review_comments = result.stdout.strip()
            except Exception:
                pass
        else:
            # Fallback: check card comments for Sorta.Fit review verdict
            # This covers when the bot can't post a formal GitHub review
            # (e.g., can't review your own PR) and falls back to a comment.
            # The verdict is read from the header line; the classifier and
            # the bounce feedback get the whole review comment.
            last_review = last_review_comment(comments)
            header = last_review.splitlines()[0] if last_review else ""
            if header and re.search(
                r"Changes Requested|\bCritical\b|\bWarning\b",
                header, re.IGNORECASE,
            ):
                should_bounce = True
                review_comments = last_review

        if not should_bounce:
            log_info(f"{issue_key}: PR not rejected. Skipping.")
            return "skipped"

        # Only a rejected PR counts against the bounce budget.
        if bounce_count >= self._max_bounces:
            return self._escalate(issue_key, title, pr_url, comments, bounce_count)

        failure_category = classify_failure(review_body=review_comments)

        # Real work starts here: the "picked up" notice precedes the
        # bounce notice.
        self._mark_card_started(issue_key)

        log_step(
            f"Bouncing: {issue_key} -- {title} "
            f"(attempt {bounce_count + 1}/{self._max_bounces})"
        )

        category_label = failure_category.value.replace("_", " ").title()
        # The machine-readable marker for the code runner's smart retry goes
        # on the second line: boards that truncate long comments (Jira's
        # size limit) cut from the end, which used to drop it.
        bounce_msg = (
            f"Bounced by Sorta.Fit on {self._timestamp()} "
            f"(attempt {bounce_count + 1}/{self._max_bounces}). "
            f"Failure type: {category_label}. "
            f"PR review requested changes.\n"
            f"<!-- sortafit-retry-category: {failure_category.value} -->"
        )
        if review_comments and review_comments != "null":
            feedback = review_comments
            if len(feedback) > FEEDBACK_MAX_CHARS:
                feedback = (
                    feedback[:FEEDBACK_MAX_CHARS].rstrip()
                    + "\n\n[review truncated; see the PR for the full review]"
                )
            bounce_msg += f"\n\nReview feedback:\n{feedback}"

        if self.config.dry_run:
            log_info(f"[DRY-RUN] Would add bounce comment to {issue_key}")
            self._dry_run_log(issue_key, "add_comment",
                              comment=f"Bounced (attempt {bounce_count + 1}/{self._max_bounces})")
        else:
            self.adapter.add_comment(issue_key, bounce_msg)
            self._clear_approvals(issue_key)
        log_event(
            "bounce_triggered", self.config,
            runner_name=self.name,
            card_key=issue_key,
            bounce_count=str(bounce_count + 1),
            failure_category=failure_category.value,
        )
        try:
            from sortafit.notifications import notify
            notify(
                self.config, "card_bounced",
                card_key=issue_key, card_title=title,
                runner_name=self.name, pr_url=pr_url,
                bounce_count=bounce_count + 1, escalated=False,
            )
        except Exception:
            pass

        if failure_category == FailureCategory.REVIEW_REJECTION_LOGIC and self._to_architect:
            runner_transition(
                issue_key, self._to_architect, "bounced-to-architect",
                self.config, self.adapter,
            )
        else:
            self._transition(issue_key, "bounced")
        return "success"

    def _escalate(
        self, issue_key: str, title: str, pr_url: str, comments: str,
        bounce_count: int,
    ) -> str:
        """Escalate a card that was rejected again after MAX_BOUNCES reworks."""
        # Only escalate once
        if "Escalated by Sorta" in comments:
            log_info(f"{issue_key} already escalated. Skipping.")
            return "skipped"

        self._mark_card_started(issue_key)

        # Classify the failure for the escalation event
        escalation_category = self._classify_from_comments(pr_url, comments)

        log_warn(
            f"{issue_key} has bounced {bounce_count} times "
            f"(max: {self._max_bounces}). Escalating for human review."
        )
        category_label = escalation_category.value.replace("_", " ").title()
        if self.config.dry_run:
            log_info(f"[DRY-RUN] Would add escalation comment to {issue_key}")
            self._dry_run_log(issue_key, "add_comment",
                              comment=f"Escalated after {bounce_count} bounces")
        else:
            self.adapter.add_comment(
                issue_key,
                f"Escalated by Sorta.Fit on {self._timestamp()}. "
                f"This card has been bounced {bounce_count} times and needs human attention. "
                f"Last failure type: {category_label}. "
                f"PR: {pr_url}",
            )
            self._clear_approvals(issue_key)
        log_event(
            "bounce_escalated", self.config,
            runner_name=self.name,
            card_key=issue_key,
            bounce_count=str(bounce_count),
            max_bounces=str(self._max_bounces),
            failure_category=escalation_category.value,
        )
        try:
            from sortafit.notifications import notify
            notify(
                self.config, "card_bounced",
                card_key=issue_key, card_title=title,
                runner_name=self.name, pr_url=pr_url,
                bounce_count=bounce_count, escalated=True,
            )
        except Exception:
            pass

        if self._escalate_to:
            runner_transition(
                issue_key, self._escalate_to, "escalated",
                self.config, self.adapter,
            )

        return "success"

    def _clear_approvals(self, issue_key: str) -> None:
        """Drop stored approval-gate decisions for a card whose code is about
        to change (bounce or escalation). Best-effort."""
        try:
            from sortafit.approval_store import clear
            for checkpoint in _GATED_CHECKPOINTS:
                clear(self.config.sorta_root, issue_key, checkpoint)
        except Exception as exc:  # noqa: BLE001
            log_warn(f"Could not clear approval records for {issue_key}: {exc}")

    def _classify_from_comments(
        self, pr_url: str, comments: str = "",
    ) -> FailureCategory:
        """Classify the failure from available review data. Failure-tolerant."""
        try:
            result = subprocess.run(
                [self._gh, "pr", "view", pr_url, "--json", "reviews",
                 "--jq", "[.reviews[] | select(.state == \"CHANGES_REQUESTED\") | .body] | last"],
                capture_output=True, text=True, encoding="utf-8", timeout=30,
            )
            if result.returncode == 0 and result.stdout.strip() and result.stdout.strip() != "null":
                return classify_failure(review_body=result.stdout.strip())
        except Exception:
            pass
        review = last_review_comment(comments) if comments else ""
        if review:
            return classify_failure(review_body=review)
        if comments:
            return classify_failure(review_body=comments)
        return FailureCategory.UNKNOWN

    def run(self) -> int:
        """Run the standard review-rejection pass, then the merge-conflict pass."""
        cards_processed = super().run()
        cards_processed += self._run_merge_lane_pass()
        return cards_processed

    def _run_merge_lane_pass(self) -> int:
        """Scan ``runner_merge_from`` for PRs that GitHub flags as conflicting.

        For each conflicting card, attempt one ``gh pr update-branch`` to
        auto-resolve stale-branch conflicts; if that fails, bounce the card
        back to the rework lane (``runner_review_to_rejected``) with the
        ``Conflict bounced by Sorta.Fit`` marker. Cards that GitHub reports
        as mergeable or whose state is still ``UNKNOWN`` are left alone for
        the merge runner to handle.
        """
        merge_from = self.config.runner_merge_from
        if not merge_from:
            return 0

        log_info(
            f"Bounce: scanning {merge_from} for merge conflicts..."
        )

        try:
            issue_ids = self.adapter.get_cards_in_status(
                merge_from, self.max_cards, 0,
            )
        except Exception as exc:
            log_warn(f"Failed to fetch merge-lane cards: {exc}")
            return 0

        if not issue_ids:
            return 0

        cards_processed = 0
        for issue_id in issue_ids:
            try:
                issue_key = self.adapter.get_card_key(issue_id)
            except Exception:
                log_warn(
                    f"Failed to fetch key for issue {issue_id}. Skipping."
                )
                continue

            try:
                outcome = self._check_and_bounce_conflict(issue_key)
            except Exception as exc:
                log_warn(
                    f"Conflict-bounce check failed for {issue_key}: {exc}"
                )
                continue

            if outcome == "success":
                cards_processed += 1
        return cards_processed

    def _check_and_bounce_conflict(self, issue_key: str) -> str:
        """Conflict-detection logic for a single merge-lane card.

        Returns ``"success"`` when the card was bounced or escalated,
        ``"skipped"`` otherwise (mergeable, no PR URL, auto-rebase fixed
        the conflict, or already escalated).
        """
        try:
            comments = self.adapter.get_card_comments(issue_key)
        except Exception:
            log_warn(
                f"Failed to fetch comments for {issue_key}. Skipping."
            )
            return "skipped"

        pr_url = extract_pr_url(comments)
        if not pr_url:
            log_info(f"No PR URL for {issue_key}. Skipping.")
            return "skipped"

        if not self._pr_is_conflicting(pr_url):
            return "skipped"

        log_info(
            f"{issue_key}: PR reports conflicting. "
            f"Attempting gh pr update-branch..."
        )
        if self._attempt_auto_rebase(pr_url, issue_key):
            # Re-query — GitHub may need a moment but typically updates
            # mergeable status immediately after a successful rebase.
            if not self._pr_is_conflicting(pr_url):
                log_info(
                    f"{issue_key}: auto-rebase resolved conflict. "
                    f"Merge runner will pick it up next cycle."
                )
                return "skipped"

        # Conflict bounce path. Count only the conflict-specific marker so
        # the conflict counter stays independent of the review-bounce one.
        conflict_count = len(
            re.findall(r"Conflict bounced by Sorta", comments)
        )

        if conflict_count >= self._max_conflict_bounces:
            if "Conflict escalated by Sorta" in comments:
                log_info(
                    f"{issue_key} conflict already escalated. Skipping."
                )
                return "skipped"

            log_warn(
                f"{issue_key} hit conflict-bounce limit "
                f"({conflict_count}/{self._max_conflict_bounces}). "
                f"Escalating for human review."
            )
            escalate_msg = (
                f"Conflict escalated by Sorta.Fit on {self._timestamp()}. "
                f"This PR has bounced for merge conflicts {conflict_count} "
                f"times and needs human resolution. PR: {pr_url}"
            )
            if self.config.dry_run:
                log_info(
                    f"[DRY-RUN] Would add conflict-escalation comment to "
                    f"{issue_key}"
                )
                self._dry_run_log(
                    issue_key, "add_comment",
                    comment=(
                        f"Conflict escalated after {conflict_count} bounces"
                    ),
                )
            else:
                self.adapter.add_comment(issue_key, escalate_msg)
                self._clear_approvals(issue_key)

            log_event(
                "bounce_escalated", self.config,
                runner_name=self.name,
                card_key=issue_key,
                bounce_count=str(conflict_count),
                max_bounces=str(self._max_conflict_bounces),
                failure_category=FailureCategory.MERGE_CONFLICT.value,
            )

            if self._escalate_to:
                runner_transition(
                    issue_key, self._escalate_to, "conflict-escalated",
                    self.config, self.adapter,
                )
            return "success"

        log_step(
            f"Bouncing for conflict: {issue_key} "
            f"(attempt {conflict_count + 1}/{self._max_conflict_bounces})"
        )

        bounce_msg = (
            f"Conflict bounced by Sorta.Fit on {self._timestamp()} "
            f"(attempt {conflict_count + 1}/{self._max_conflict_bounces}). "
            f"Auto-rebase via gh pr update-branch failed; manual conflict "
            f"resolution needed. PR: {pr_url}\n\n"
            f"<!-- sortafit-retry-category: "
            f"{FailureCategory.MERGE_CONFLICT.value} -->"
        )

        if self.config.dry_run:
            log_info(
                f"[DRY-RUN] Would add conflict-bounce comment to {issue_key}"
            )
            self._dry_run_log(
                issue_key, "add_comment",
                comment=(
                    f"Conflict bounced "
                    f"(attempt {conflict_count + 1}/"
                    f"{self._max_conflict_bounces})"
                ),
            )
        else:
            self.adapter.add_comment(issue_key, bounce_msg)
            self._clear_approvals(issue_key)

        log_event(
            "bounce_triggered", self.config,
            runner_name=self.name,
            card_key=issue_key,
            bounce_count=str(conflict_count + 1),
            failure_category=FailureCategory.MERGE_CONFLICT.value,
        )

        # Route directly to the code-agent lane (RUNNER_BOUNCE_TO) so the
        # next code-runner cycle picks the card up. The rework-lane
        # round-trip used for review rejections doesn't fit here: the
        # bounce runner's review-rejection processor only forwards cards
        # whose PR is in CHANGES_REQUESTED state, so a conflict-bounced
        # card landing in the rework lane would just get stuck.
        target_lane = self.to_status
        if target_lane:
            runner_transition(
                issue_key, target_lane, "conflict-bounced",
                self.config, self.adapter,
            )
        else:
            log_info(
                f"{issue_key} conflict-bounced — RUNNER_BOUNCE_TO not set; "
                f"card stays in current lane."
            )
        return "success"

    def _pr_is_conflicting(self, pr_url: str) -> bool:
        """Return True iff GitHub reports the PR as CONFLICTING.

        GitHub returns ``UNKNOWN`` while it is still computing mergeability
        immediately after a push; treat that as not-conflicting to avoid
        bouncing a card on transient state.
        """
        try:
            result = subprocess.run(
                [self._gh, "pr", "view", pr_url,
                 "--json", "mergeable,mergeStateStatus"],
                capture_output=True, text=True, encoding="utf-8", timeout=30,
            )
            if result.returncode != 0:
                log_warn(
                    f"gh pr view failed for {pr_url}: "
                    f"{result.stderr.strip()[:200]}"
                )
                return False
            data = json.loads(result.stdout)
        except Exception as exc:
            log_warn(f"gh pr view raised for {pr_url}: {exc}")
            return False

        return data.get("mergeable") == "CONFLICTING"

    def _attempt_auto_rebase(self, pr_url: str, issue_key: str = "") -> bool:
        """Run ``gh pr update-branch`` once. Return True on success.

        ``update-branch`` pushes a merge commit to the PR branch, so in
        dry-run mode it is only recorded, never run (returns False: the
        conflict is treated as unresolved for the rest of the preview).
        """
        if self.config.dry_run:
            log_info(f"[DRY-RUN] Would run gh pr update-branch {pr_url}")
            self._dry_run_log(issue_key, "update_branch", pr_url=pr_url)
            return False
        try:
            result = subprocess.run(
                [self._gh, "pr", "update-branch", pr_url],
                capture_output=True, text=True, encoding="utf-8", timeout=60,
            )
        except Exception as exc:
            log_warn(f"gh pr update-branch raised for {pr_url}: {exc}")
            return False
        if result.returncode != 0:
            log_info(
                f"gh pr update-branch did not resolve {pr_url}: "
                f"{result.stderr.strip()[:200]}"
            )
            return False
        return True

    def _has_commits_after_last_review(self, pr_url: str) -> bool:
        """Check if the PR has commits pushed after the last CHANGES_REQUESTED review."""
        try:
            result = subprocess.run(
                [self._gh, "pr", "view", pr_url,
                 "--json", "reviews,commits"],
                capture_output=True, text=True, encoding="utf-8", timeout=30,
            )
            if result.returncode != 0:
                return False
            data = json.loads(result.stdout)
        except Exception:
            return False

        reviews = data.get("reviews", [])
        commits = data.get("commits", [])
        if not reviews or not commits:
            return False

        # Find the commit OID from the last CHANGES_REQUESTED review
        last_cr_oid = ""
        for review in reviews:
            if review.get("state") == "CHANGES_REQUESTED":
                last_cr_oid = (review.get("commit") or {}).get("oid", "")

        if not last_cr_oid:
            return False

        latest_oid = commits[-1].get("oid", "")
        return bool(latest_oid and latest_oid != last_cr_oid)
