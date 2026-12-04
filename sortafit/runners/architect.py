"""Sorta.Fit architect runner -- enriches refined specs with implementation plans.

Port of runners/architect.sh. Nearly identical to refine but appends
"## Architecture Plan (Sorta)" to the existing description instead of replacing it.
Also checks dependencies before processing.
"""
from __future__ import annotations

from sortafit.runners.base import BaseRunner, ClaudeRateLimited
from sortafit.utils import log_error, log_info, log_step, log_warn


class ArchitectRunner(BaseRunner):
    name = "architect"

    def process_card(self, issue_key: str) -> str:
        try:
            title = self.adapter.get_card_title(issue_key)
        except Exception:
            log_warn(f"Failed to fetch title for {issue_key}. Skipping.")
            return "skipped"

        # Dependency check
        if self._check_dependencies(issue_key):
            log_info(f"Skipping {issue_key}: blocked by unresolved dependencies.")
            return "skipped"

        try:
            description = self.adapter.get_card_description(issue_key)
        except Exception:
            log_warn(f"Failed to fetch description for {issue_key}. Skipping.")
            return "skipped"

        try:
            comments = self.adapter.get_card_comments(issue_key, for_prompt=True)
        except Exception:
            log_warn(f"Failed to fetch comments for {issue_key}. Skipping.")
            return "skipped"

        log_step(f"Architecting: {issue_key} -- {title}")

        rc, arch_plan = self._render_and_run_claude("architect.md", {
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
        if not arch_plan:
            log_warn(f"Empty architecture plan for {issue_key}. Skipping.")
            return "failed"

        # Append architecture plan to existing description
        updated_desc = (
            f"{description}\n\n---\n"
            f"## Architecture Plan (Sorta)\n"
            f"{arch_plan}"
        )

        if self.config.dry_run:
            log_info(f"[DRY-RUN] Would update description for {issue_key}")
            self._dry_run_log(issue_key, "update_description",
                              content_length=str(len(updated_desc)))
            log_info(f"[DRY-RUN] Would add architect comment to {issue_key}")
            self._dry_run_log(issue_key, "add_comment",
                              comment="Card architected by Sorta.Fit")
        else:
            self.adapter.update_description(issue_key, updated_desc)
            self.adapter.add_comment(
                issue_key,
                f"Card architected by Sorta.Fit on {self._timestamp()}. Ready for implementation.",
            )

        self._transition(issue_key, "architected")
        return "success"
