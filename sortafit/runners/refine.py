"""Sorta.Fit refine runner -- generates structured specs from raw cards.

Port of runners/refine.sh. Simplest runner: fetch card -> optional type filter ->
render refine.md -> run Claude -> update description -> add comment -> transition.

A card already refined by Sorta ("Card refined by Sorta.Fit" comment) is
skipped unless a human commented after that refinement (for example a ``---``
answer to an open question). This keeps a card whose ``RUNNER_REFINE_TO`` is
empty or unmapped -- so it stays in the lane -- from being re-refined every
cycle, while still re-running when there is new input.
"""
from __future__ import annotations

from sortafit.comment_thread import REFINED_MARKER, already_done
from sortafit.runners.architect import retry_stranded_transition
from sortafit.runners.base import BaseRunner, ClaudeRateLimited
from sortafit.utils import log_error, log_info, log_step, log_warn, matches_type_filter


class RefineRunner(BaseRunner):
    name = "refine"

    def process_card(self, issue_key: str) -> str:
        # Type filter
        filter_type = self.config.runner_refine_filter_type
        if filter_type:
            try:
                card_type = self.adapter.get_card_type(issue_key)
            except Exception:
                log_warn(f"Failed to fetch type for {issue_key}. Skipping.")
                return "skipped"
            if not matches_type_filter(card_type, filter_type):
                log_info(f"Skipping {issue_key} (type: {card_type}, filter: {filter_type})")
                return "skipped"

        try:
            title = self.adapter.get_card_title(issue_key)
        except Exception:
            log_warn(f"Failed to fetch title for {issue_key}. Skipping.")
            return "skipped"

        try:
            description = self.adapter.get_card_description(issue_key)
        except Exception:
            log_warn(f"Failed to fetch description for {issue_key}. Skipping.")
            return "skipped"

        try:
            full_comments = self.adapter.get_card_comments(issue_key)
            comments = self.adapter.get_card_comments(issue_key, for_prompt=True)
        except Exception:
            log_warn(f"Failed to fetch comments for {issue_key}. Skipping.")
            return "skipped"

        if already_done(full_comments, REFINED_MARKER):
            # A refined card still in this lane either is meant to stay (no
            # mapped RUNNER_REFINE_TO) or its move failed last cycle: retry
            # just the move in that case.
            outcome = retry_stranded_transition(self, issue_key, "refined")
            if outcome == "skipped":
                log_info(
                    f"Skipping {issue_key}: already refined and nothing new since "
                    f"(add a comment, e.g. a `---` answer, to refine again)."
                )
            return outcome

        log_step(f"Refining: {issue_key} -- {title}")

        rc, result = self._render_and_run_claude("refine.md", {
            "CARD_KEY": issue_key,
            "CARD_TITLE": title,
            "CARD_DESCRIPTION": description,
            "CARD_COMMENTS": comments,
        }, work_dir=self._resolve_work_dir(issue_key), card_key=issue_key)

        if rc == 2:
            raise ClaudeRateLimited()
        if rc != 0:
            log_error(f"Claude failed for {issue_key}, skipping")
            return "failed"
        if not result:
            log_error(f"Empty response for {issue_key}, skipping")
            return "failed"

        if self.config.dry_run:
            log_info(f"[DRY-RUN] Would update description for {issue_key}")
            self._dry_run_log(issue_key, "update_description",
                              content_length=str(len(result)))
            log_info(f"[DRY-RUN] Would add refinement comment to {issue_key}")
            self._dry_run_log(issue_key, "add_comment",
                              comment="Card refined by Sorta.Fit")
        else:
            self.adapter.update_description(issue_key, result)
            self.adapter.add_comment(
                issue_key,
                f"{REFINED_MARKER} on {self._timestamp()}. "
                f"Review and move to Agent lane when ready.",
            )

        self._transition(issue_key, "refined")
        return "success"
