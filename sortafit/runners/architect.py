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

import re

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

# Markdown structure used to find a Sorta section's own span.
_FENCE_RE = re.compile(r"^\s{0,3}(`{3,}|~{3,})")
_HEADING_RE = re.compile(r"^(\s{0,3})(#{1,6})(?=[ \t]|$)")
_RULE_RE = re.compile(r"^\s{0,3}-{3,}\s*$")
_SORTA_HEADING_RE = re.compile(r"^\s{0,3}#{1,2}[ \t].*\(Sorta\)\s*$")

# Headings inside a Sorta section are nested at least this deep, so the next
# ``#``/``##`` heading after the section always belongs to someone else.
_SECTION_BODY_MIN_LEVEL = 3


def _heading_levels(lines: list[str]) -> dict[int, int]:
    """``{line index: heading level}`` for ATX headings outside code fences."""
    levels: dict[int, int] = {}
    fence = ""
    for i, line in enumerate(lines):
        fence_match = _FENCE_RE.match(line)
        if fence:
            if fence_match and fence_match.group(1)[0] == fence[0] \
                    and len(fence_match.group(1)) >= len(fence):
                fence = ""
            continue
        if fence_match:
            fence = fence_match.group(1)
            continue
        heading = _HEADING_RE.match(line)
        if heading:
            levels[i] = len(heading.group(2))
    return levels


def _nest_headings(content: str) -> str:
    """Shift ``content``'s headings so the shallowest is level 3.

    Claude's plan/triage output uses ``##`` sub-headings; nesting them under
    the ``## ... (Sorta)`` heading keeps the section's end unambiguous (the
    next ``#``/``##`` heading) and is valid markdown structure.
    """
    lines = content.split("\n")
    levels = _heading_levels(lines)
    if not levels:
        return content
    shift = _SECTION_BODY_MIN_LEVEL - min(levels.values())
    if shift <= 0:
        return content
    for i, level in levels.items():
        new_level = min(6, level + shift)
        lines[i] = _HEADING_RE.sub(
            lambda m, n=new_level: f"{m.group(1)}{'#' * n}", lines[i], count=1,
        )
    return "\n".join(lines)


def _section_span(lines: list[str], heading_idx: int) -> tuple[int, int]:
    """``(start, end)`` line indexes of the Sorta section at ``heading_idx``.

    The section runs from its heading (and the ``---`` rule Sorta puts in
    front of it) up to the next ``#``/``##`` heading -- a human's section or
    another Sorta section, together with a ``---`` rule directly above it --
    or the end of the text. Sections written before sub-headings were
    nested start straight with a ``##`` sub-heading; those run to the next
    Sorta section or ``#`` heading instead (their old extent).
    """
    levels = _heading_levels(lines)
    following = sorted(i for i in levels if i > heading_idx)
    first_body = next(
        (i for i in range(heading_idx + 1, len(lines)) if lines[i].strip()), None,
    )
    legacy = (
        first_body is not None
        and levels.get(first_body, 99) <= 2
        and not _SORTA_HEADING_RE.match(lines[first_body])
    )

    end = len(lines)
    for i in following:
        if legacy:
            if levels[i] == 1 or _SORTA_HEADING_RE.match(lines[i]):
                end = i
                break
        elif levels[i] <= 2:
            end = i
            break

    if end < len(lines):
        # A ``---`` rule directly above the next heading belongs to it.
        j = end - 1
        while j > heading_idx and not lines[j].strip():
            j -= 1
        if j > heading_idx and _RULE_RE.match(lines[j]):
            end = j

    start = heading_idx
    j = heading_idx - 1
    while j >= 0 and not lines[j].strip():
        j -= 1
    if j >= 0 and _RULE_RE.match(lines[j]):
        start = j
    return start, end


def with_sorta_section(description: str, heading: str, content: str) -> str:
    """Return ``description`` with its Sorta-owned section set to ``content``.

    The section is ``---`` + ``heading`` + ``content`` (whose own headings
    are nested below the Sorta heading). An existing section is replaced in
    place -- only its own span (see ``_section_span``), so another Sorta
    section or a human's ``#``/``##`` section after it is kept. Otherwise the
    section is appended.
    """
    base = description or ""
    body = _nest_headings(content or "")
    section = f"---\n{heading}\n{body}"
    lines = base.split("\n")
    levels = _heading_levels(lines)
    heading_idx = next(
        (i for i in sorted(levels) if lines[i].strip() == heading.strip()), None,
    )
    if heading_idx is None:
        before, after = base.rstrip(), ""
    else:
        start, end = _section_span(lines, heading_idx)
        before = "\n".join(lines[:start]).rstrip()
        after = "\n".join(lines[end:]).strip("\n")
    parts = [before] if before else []
    parts.append(section)
    if after.strip():
        parts.append(after)
    return "\n\n".join(parts)


def retry_stranded_transition(runner: BaseRunner, issue_key: str, verb: str) -> str:
    """Finish an already-done card that is still in the runner's source lane.

    The description/comment were written on an earlier cycle but the move to
    ``RUNNER_<NAME>_TO`` failed (``runner_transition`` raises), so the
    "already done" guard would otherwise skip the card forever. Retries just
    the transition -- no Claude run. Returns ``"success"`` / ``"failed"``, or
    ``"skipped"`` when there is nothing to retry: no target lane, a target
    equal to the source lane, or no ``TRANSITION_TO_<id>`` mapping (the card
    is meant to stay put).
    """
    target = runner.to_status
    if not target or target == runner.from_status:
        return "skipped"
    safe_status = re.sub(r"[^a-zA-Z0-9_]", "_", target)
    transitions = getattr(runner.config, "adapter_transitions", None) or {}
    if not transitions.get(f"TRANSITION_TO_{safe_status}"):
        return "skipped"
    log_info(
        f"{issue_key} was already {verb} but is still in its source lane; "
        f"retrying the move to {target} (no Claude run)."
    )
    try:
        runner._transition(issue_key, verb)
    except Exception as exc:  # noqa: BLE001 — reported as a card failure
        runner._last_failure_category = "transition"
        runner._last_failure_detail = f"transition to {target} failed: {exc}"
        return "failed"
    return "success"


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
            outcome = retry_stranded_transition(self, issue_key, "architected")
            if outcome == "skipped":
                log_info(
                    f"Skipping {issue_key}: already architected and nothing new "
                    f"since (add a comment, e.g. a `---` note, to re-plan)."
                )
            return outcome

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
