"""Sorta.Fit triage runner -- analyzes bug reports and appends root-cause analysis.

Port of runners/triage.sh. Like refine but uses triage_filter_type and adds a
"## Triage Analysis (Sorta)" section to the existing description. The card's
comments (including human ``---`` answers) are part of the prompt.

A card that already carries this runner's analysis (and the matching
"Bug triaged by Sorta.Fit" comment) is skipped unless a human commented after
that; a re-triage replaces the previous Sorta section instead of stacking.
"""
from __future__ import annotations

from sortafit.comment_thread import TRIAGED_MARKER, already_done
from sortafit.runners.architect import (
    fresh_description,
    retry_stranded_transition,
    with_sorta_section,
)
from sortafit.runners.base import BaseRunner, ClaudeRateLimited
from sortafit.utils import log_error, log_info, log_step, log_warn, matches_type_filter

TRIAGE_HEADING = "## Triage Analysis (Sorta)"


class TriageRunner(BaseRunner):
    name = "triage"

    def process_card(self, issue_key: str) -> str:
        # Type filter (defaults to Bug in config)
        filter_type = self.config.runner_triage_filter_type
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

        if TRIAGE_HEADING in (description or "") and already_done(full_comments, TRIAGED_MARKER):
            outcome = retry_stranded_transition(self, issue_key, "triaged")
            if outcome == "skipped":
                log_info(
                    f"Skipping {issue_key}: already triaged and nothing new since "
                    f"(add a comment, e.g. a `---` note, to re-triage)."
                )
            return outcome

        log_step(f"Triaging: {issue_key} -- {title}")

        rc, triage = self._render_and_run_claude("triage.md", {
            "CARD_KEY": issue_key,
            "CARD_TITLE": title,
            "CARD_DESCRIPTION": description,
            "CARD_COMMENTS": comments if isinstance(comments, str) else "",
        }, work_dir=self._resolve_work_dir(issue_key), card_key=issue_key)

        if rc == 2:
            raise ClaudeRateLimited()
        if rc != 0:
            log_error(f"Claude failed for {issue_key}")
            return "failed"
        if not triage:
            log_warn(f"Empty triage for {issue_key}. Skipping.")
            return "failed"

        # Add (or replace) the triage section on the current description.
        current = description
        if not self.config.dry_run:
            current = fresh_description(self.adapter, issue_key, description)
        updated_desc = with_sorta_section(current, TRIAGE_HEADING, triage)

        if self.config.dry_run:
            log_info(f"[DRY-RUN] Would update description for {issue_key}")
            self._dry_run_log(issue_key, "update_description",
                              content_length=str(len(updated_desc)))
            log_info(f"[DRY-RUN] Would add triage comment to {issue_key}")
            self._dry_run_log(issue_key, "add_comment",
                              comment="Bug triaged by Sorta.Fit")
        else:
            self.adapter.update_description(issue_key, updated_desc)
            self.adapter.add_comment(
                issue_key,
                f"{TRIAGED_MARKER} on {self._timestamp()}.",
            )

        self._transition(issue_key, "triaged")
        return "success"
