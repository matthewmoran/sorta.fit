"""Sorta.Fit merge runner -- merges approved PRs and transitions cards to Done.

Port of runners/merge.sh. Extracts PR URL -> checks APPROVED state ->
optional ``merge:pre-merge`` approval gate -> merges via gh pr merge ->
optional promotion PR to release branch. After merge, retargets child PRs in
dependency chains.

A ``pre-merge`` approval is single-use: it is cleared once the merge
succeeds. A rejection is re-requested when a human replies on the card after
the rejection notice; until then the card is skipped (only the cycle that
first posts the rejection counts as a failure). A failed merge is reported
once, not every cycle.
"""
from __future__ import annotations

import json
import re
import subprocess

from sortafit.comment_thread import last_bot_comment_matches
from sortafit.events import log_event
from sortafit.runners.base import BaseRunner
from sortafit.runner_lib import check_pr_review_state, resolve_repo_for_card
from sortafit.utils import extract_pr_url, find_gh, log_error, log_info, log_step, log_warn


MERGE_FAILED_PREFIX = "Sorta.Fit merge failed"


class MergeRunner(BaseRunner):
    name = "merge"

    def __init__(self, config, adapter) -> None:
        super().__init__(config, adapter)
        self._gh = find_gh()
        # Default for ``_retarget_child_prs`` before a card is resolved;
        # ``process_card`` reassigns this per-card via the resolver.
        self._repo_root = config.target_repo

        # Validate merge strategy
        if config.merge_strategy not in ("merge", "squash", "rebase"):
            raise ValueError(
                f"Invalid MERGE_STRATEGY: {config.merge_strategy} "
                f"(must be merge, squash, or rebase)"
            )

    def process_card(self, issue_key: str) -> str:
        try:
            title = self.adapter.get_card_title(issue_key)
        except Exception:
            log_warn(f"Failed to fetch title for {issue_key}. Skipping.")
            return "skipped"

        # Resolve the target repo for this card. ``_retarget_child_prs``
        # uses ``self._repo_root`` as the cwd for ``gh pr list``.
        self._repo_root = resolve_repo_for_card(
            issue_key, self.adapter, self.config,
        )

        try:
            comments = self.adapter.get_card_comments(issue_key)
        except Exception:
            log_warn(f"Failed to fetch comments for {issue_key}. Skipping.")
            return "skipped"

        # Find most recent PR URL in comments
        pr_url = extract_pr_url(comments)
        if not pr_url:
            log_info(f"{issue_key}: no PR URL in comments. Skipping.")
            return "skipped"

        # Check PR review decision
        if not check_pr_review_state(pr_url, "APPROVED"):
            log_info(f"{issue_key}: PR not approved. Skipping.")
            return "skipped"

        strategy = self.config.merge_strategy
        log_step(f"Merging: {issue_key} -- {title} (--{strategy})")

        # Approval gate (human-in-the-loop checkpoint). When configured for
        # ``merge:pre-merge`` we pause before invoking ``gh pr merge``;
        # the card returns ``"skipped"`` so the next cycle re-checks.
        if self._is_gate_configured("pre-merge"):
            self._reopen_answered_rejection(issue_key, comments)
            # Read before the gate marks it: only the cycle that first
            # notifies a rejection is a failure. Afterwards the card just
            # waits ("skipped": no pickup notice or failed event per cycle).
            already_notified = self._rejection_already_notified(issue_key)
            gate = self._check_approval_gate(
                issue_key, "pre-merge", context_url=pr_url,
            )
            if gate == "pending":
                return "skipped"
            if gate == "rejected":
                if already_notified:
                    log_info(
                        f"{issue_key}: pre-merge approval rejected; reply on the "
                        f"card to request again or run "
                        f"`sortafit approve {issue_key} pre-merge`."
                    )
                    return "skipped"
                return "failed"

        # Real work starts here: send the one-per-card "picked up" notice
        # before any merge / completion notice.
        self._mark_card_started(issue_key)

        if self.config.dry_run:
            log_info(f"[DRY-RUN] Would merge {pr_url} with --{strategy}")
            self._dry_run_log(issue_key, "pr_merge",
                              pr_url=pr_url, strategy=strategy)
            log_info(f"[DRY-RUN] Would add merge comment to {issue_key}")
            self._dry_run_log(issue_key, "add_comment",
                              comment=f"Merged by Sorta.Fit ({strategy})")
            log_event(
                "pr_merged", self.config,
                runner_name=self.name,
                card_key=issue_key,
                pr_url=pr_url,
                merge_strategy=strategy,
            )
            try:
                from sortafit.notifications import notify
                notify(
                    self.config, "card_completed",
                    card_key=issue_key, card_title=title,
                    runner_name=self.name, pr_url=pr_url,
                    merge_strategy=strategy,
                )
            except Exception:
                pass
        else:
            # Merge the PR
            try:
                result = subprocess.run(
                    [self._gh, "pr", "merge", pr_url, f"--{strategy}"],
                    capture_output=True, text=True, encoding="utf-8", timeout=120,
                )
                if result.returncode != 0:
                    merge_output = result.stdout + result.stderr
                    log_error(f"Merge failed for {issue_key}: {merge_output}")
                    self._last_failure_detail = merge_output.strip()[:500]
                    if last_bot_comment_matches(comments, MERGE_FAILED_PREFIX, contains=pr_url):
                        log_info(f"{issue_key}: merge failure already reported; not re-posting.")
                    else:
                        self.adapter.add_comment(
                            issue_key,
                            f"{MERGE_FAILED_PREFIX} on {self._timestamp()}. "
                            f"PR: {pr_url}. Error: {merge_output}",
                        )
                    return "failed"
            except Exception as exc:
                log_error(f"Merge failed for {issue_key}: {exc}")
                return "failed"

            log_event(
                "pr_merged", self.config,
                runner_name=self.name,
                card_key=issue_key,
                pr_url=pr_url,
                merge_strategy=strategy,
            )
            try:
                from sortafit.notifications import notify
                notify(
                    self.config, "card_completed",
                    card_key=issue_key, card_title=title,
                    runner_name=self.name, pr_url=pr_url,
                    merge_strategy=strategy,
                )
            except Exception:
                pass
            self.adapter.add_comment(
                issue_key,
                f"Merged by Sorta.Fit on {self._timestamp()}. PR: {pr_url} ({strategy})",
            )
            # Approvals are single-use: the gated merge is done.
            self._clear_approvals(issue_key)

        self._transition(issue_key, "merged")

        # Retarget child PRs in dependency chains
        if self.config.dry_run:
            if self.config.deps_chain_enabled:
                log_info(f"[DRY-RUN] Would retarget child PRs after merging {pr_url}")
                self._dry_run_log(issue_key, "retarget_child_prs", pr_url=pr_url)
        else:
            self._retarget_child_prs(pr_url, issue_key)

        # Promotion PR: if GIT_RELEASE_BRANCH is set and differs from GIT_BASE_BRANCH
        if self.config.dry_run:
            release = self.config.git_release_branch
            if release and release != self.config.git_base_branch:
                log_info(f"[DRY-RUN] Would create promotion PR: {self.config.git_base_branch} -> {release}")
                self._dry_run_log(issue_key, "create_promotion_pr",
                                  base=self.config.git_base_branch,
                                  release=release)
        else:
            self._create_promotion_pr()

        return "success"

    def _reopen_answered_rejection(self, issue_key: str, comments: str) -> None:
        """Turn a rejected ``pre-merge`` decision back into a fresh request
        when a human has replied on the card after the rejection notice."""
        try:
            from sortafit.approval_gate import human_replied_after_rejection
            from sortafit.approval_store import clear, read_decision
            record = read_decision(self.config.sorta_root, issue_key, "pre-merge")
            if record is None or record.status != "rejected":
                return
            if human_replied_after_rejection(comments, "pre-merge"):
                log_info(
                    f"{issue_key}: pre-merge rejection answered on the card; "
                    f"requesting a fresh approval."
                )
                clear(self.config.sorta_root, issue_key, "pre-merge")
        except Exception as exc:  # noqa: BLE001 — failure-tolerant boundary
            log_warn(f"Could not re-open pre-merge rejection for {issue_key}: {exc}")

    def _rejection_already_notified(self, issue_key: str) -> bool:
        """True when a stored ``pre-merge`` rejection was already posted."""
        try:
            from sortafit.approval_store import read_decision
            record = read_decision(self.config.sorta_root, issue_key, "pre-merge")
        except Exception:  # noqa: BLE001 — failure-tolerant boundary
            return False
        return record is not None and record.status == "rejected" and bool(record.notified)

    def _clear_approvals(self, issue_key: str) -> None:
        """Drop the card's stored gate decisions once the merge is done."""
        try:
            from sortafit.approval_store import clear
            for checkpoint in ("pre-merge", "pre-pr"):
                clear(self.config.sorta_root, issue_key, checkpoint)
        except Exception as exc:  # noqa: BLE001
            log_warn(f"Could not clear approval records for {issue_key}: {exc}")

    def _create_promotion_pr(self) -> None:
        """Create a promotion PR from base -> release branch if configured."""
        release = self.config.git_release_branch
        base = self.config.git_base_branch

        if not release or release == base:
            return

        # Check for existing promotion PR
        try:
            result = subprocess.run(
                [self._gh, "pr", "list",
                 "--base", release, "--head", base,
                 "--json", "number", "--jq", ".[0].number"],
                capture_output=True, text=True, encoding="utf-8", timeout=30,
                cwd=self._repo_root,
            )
            existing = result.stdout.strip()
            if existing and existing != "null":
                return  # Already exists
        except Exception:
            pass

        log_step(f"Opening promotion PR: {base} -> {release}")

        try:
            result = subprocess.run(
                [self._gh, "pr", "create",
                 "--base", release, "--head", base,
                 f"--title", f"Promote {base} -> {release}",
                 "--body", f"Automated promotion PR created by Sorta.Fit on {self._timestamp()}."],
                capture_output=True, text=True, encoding="utf-8", timeout=30,
                cwd=self._repo_root,
            )
            if result.returncode == 0 and result.stdout.strip():
                log_info(f"Promotion PR opened: {result.stdout.strip()}")
            else:
                log_warn(f"Failed to create promotion PR: {result.stderr}")
        except Exception as exc:
            log_warn(f"Failed to create promotion PR: {exc}")

    def _retarget_child_prs(self, merged_pr_url: str, issue_key: str) -> None:
        """Retarget child PRs that were based on the merged branch.

        After a dependency PR merges, any child PRs targeting the merged branch
        need to be retargeted to GIT_BASE_BRANCH since the parent's changes
        are now in the base branch.
        """
        if not self.config.deps_chain_enabled:
            return

        try:
            # Get the merged PR's head branch name
            result = subprocess.run(
                [self._gh, "pr", "view", merged_pr_url,
                 "--json", "headRefName", "--jq", ".headRefName"],
                capture_output=True, text=True, timeout=30,
            )
            merged_branch = result.stdout.strip()
            if not merged_branch:
                return

            # Find child PRs targeting the merged branch
            result = subprocess.run(
                [self._gh, "pr", "list",
                 "--base", merged_branch,
                 "--state", "open",
                 "--json", "url,number,headRefName"],
                capture_output=True, text=True, timeout=30,
                cwd=self._repo_root,
            )
            if result.returncode != 0 or not result.stdout.strip():
                return

            child_prs = json.loads(result.stdout.strip())
            if not child_prs:
                return

            base_branch = self.config.git_base_branch

            for child_pr in child_prs:
                child_url = child_pr.get("url", "")
                child_head = child_pr.get("headRefName", "")

                if not child_url:
                    continue

                # Retarget the child PR to the base branch
                edit_result = subprocess.run(
                    [self._gh, "pr", "edit", child_url, "--base", base_branch],
                    capture_output=True, text=True, timeout=30,
                )

                if edit_result.returncode == 0:
                    log_info(f"Retargeted child PR {child_url} from {merged_branch} to {base_branch}")
                else:
                    log_warn(f"Failed to retarget child PR {child_url}: {edit_result.stderr}")
                    continue

                log_event(
                    "dep_chain_retargeted", self.config,
                    runner_name=self.name,
                    child_pr=child_url,
                    old_base=merged_branch,
                    new_base=base_branch,
                )

                # Try to extract the child card key from the branch name
                child_key = self._extract_card_key(child_head)
                if child_key:
                    try:
                        self.adapter.add_comment(
                            child_key,
                            f"Sorta.Fit: PR retargeted to {base_branch} after dependency merged. "
                            f"A rebase onto {base_branch} may be beneficial.",
                        )
                    except Exception:
                        pass

        except Exception as exc:
            log_warn(f"Failed to retarget child PRs: {exc}")

    @staticmethod
    def _extract_card_key(branch_name: str) -> str:
        """Extract card key from a claude/* branch name.

        Accepts both legacy single-repo branches and the multi-repo,
        repo-segmented form added in TEAM-3:

        * ``claude/TEST-2-feature-title`` -> ``TEST-2``
        * ``claude/frontend/TEST-2-feature-title`` -> ``TEST-2``
        """
        match = re.match(
            r"claude/(?:[A-Za-z0-9._\-]+/)?([A-Za-z]+-\d+)",
            branch_name,
        )
        if match:
            return match.group(1)
        return ""
