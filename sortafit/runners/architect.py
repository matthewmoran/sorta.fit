"""Sorta.Fit architect runner -- enriches refined specs with implementation plans.

Port of runners/architect.sh. Nearly identical to refine but adds an
"## Architecture Plan (Sorta)" section to the existing description instead of
replacing it. Also checks dependencies before processing.

A card that already carries this runner's plan (and the matching
"Card architected by Sorta.Fit" comment) is skipped unless something new
arrived after that comment: a human comment (e.g. a ``---`` answer) or a
bounce from code review. On a re-plan the previous Sorta plan section is
replaced, never stacked, and the latest review feedback is handed to Claude.
"""
from __future__ import annotations

from sortafit.comment_thread import (
    ARCHITECTED_MARKER,
    BOUNCE_PREFIXES,
    already_done,
    latest_review_feedback,
    pending_bounce_comment,
)
from sortafit.runners.base import BaseRunner, ClaudeRateLimited
from sortafit.utils import log_error, log_info, log_step, log_warn

ARCH_PLAN_HEADING = "## Architecture Plan (Sorta)"
NO_REVIEW_FEEDBACK = "None -- this card has not been bounced back from code review."


def with_sorta_section(description: str, heading: str, content: str) -> str:
    """Return ``description`` with its Sorta-owned section set to ``content``.

    The section starts at ``heading`` (plus the ``---`` rule Sorta puts in
    front of it) and runs to the end of the description, because Sorta
    always appends it last. An existing section is replaced; otherwise the
    section is appended.
    """
    base = description or ""
    idx = base.find(heading)
    if idx != -1:
        base = base[:idx].rstrip()
        if base.endswith("---"):
            base = base[:-3].rstrip()
    return f"{base}\n\n---\n{heading}\n{content}"


def fresh_description(adapter, issue_key: str, fallback: str) -> str:
    """Re-read the description right before writing it back.

    Claude can run for minutes; re-reading keeps edits a human made in the
    meantime instead of overwriting them with the copy read before the run.
    """
    try:
        adapter.clear_cache(issue_key)
    except Exception:
        pass
    try:
        current = adapter.get_card_description(issue_key)
    except Exception:
        return fallback
    return current if isinstance(current, str) else fallback


class ArchitectRunner(BaseRunner):
    name = "architect"

    def process_card(self, issue_key: str) -> str:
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
            # Unfiltered thread: completion marker, bounces, review feedback.
            full_comments = self.adapter.get_card_comments(issue_key)
            # Prompt view: human comments (including ``---`` answers).
            comments = self.adapter.get_card_comments(issue_key, for_prompt=True)
        except Exception:
            log_warn(f"Failed to fetch comments for {issue_key}. Skipping.")
            return "skipped"

        if (
            ARCH_PLAN_HEADING in (description or "")
            and already_done(full_comments, ARCHITECTED_MARKER,
                             reopen_prefixes=BOUNCE_PREFIXES)
        ):
            log_info(
                f"Skipping {issue_key}: already architected and nothing new since "
                f"(add a comment, e.g. a `---` note, to re-plan)."
            )
            return "skipped"

        # Dependency check
        if self._check_dependencies(issue_key):
            log_info(f"Skipping {issue_key}: blocked by unresolved dependencies.")
            return "skipped"

        # A card bounced here from code review gets the review that sent it.
        review_feedback = (
            latest_review_feedback(full_comments)
            if pending_bounce_comment(full_comments) else ""
        )

        log_step(f"Architecting: {issue_key} -- {title}")

        rc, arch_plan = self._render_and_run_claude("architect.md", {
            "CARD_KEY": issue_key,
            "CARD_TITLE": title,
            "CARD_DESCRIPTION": description,
            "CARD_COMMENTS": comments if isinstance(comments, str) else "",
            "REVIEW_FEEDBACK": review_feedback or NO_REVIEW_FEEDBACK,
        }, work_dir=self._resolve_work_dir(issue_key), card_key=issue_key)

        if rc == 2:
            raise ClaudeRateLimited()
        if rc != 0:
            log_error(f"Claude failed for {issue_key}, skipping")
            return "failed"
        if not arch_plan:
            log_warn(f"Empty architecture plan for {issue_key}. Skipping.")
            return "failed"

        # Add (or replace) the plan section on the current description. The
        # adapters only offer a whole-description update, so this is still a
        # read-modify-write; re-reading first narrows the window for lost edits.
        current = description
        if not self.config.dry_run:
            current = fresh_description(self.adapter, issue_key, description)
        updated_desc = with_sorta_section(current, ARCH_PLAN_HEADING, arch_plan)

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
                f"{ARCHITECTED_MARKER} on {self._timestamp()}. Ready for implementation.",
            )

        self._transition(issue_key, "architected")
        return "success"
