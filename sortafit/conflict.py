"""Sorta.Fit implicit conflict detection — parallel-dispatch serialization guard.

Detects pairs of cards that are likely to touch overlapping files when
processed in parallel, even when the board has no explicit dependency
link between them. The parallel scheduler (TEAM-6) consumes
``detect_conflicts(cards, adapter, config)`` before dispatching a batch:
for every returned ``(card_a, card_b, reason)`` tuple, the two cards
must run sequentially in the order produced.

File-footprint signal sources, in order of preference:

* ``description`` — paths/globs mentioned in the card description text
  (backtick-fenced paths and bare paths with extensions).
* ``architect_plan`` — the ``## Architecture Plan (Sorta)`` section
  appended by ``sortafit/runners/architect.py``. Prefers an explicit
  ``Files: <comma-separated paths/globs>`` line when present; otherwise
  falls back to the same path-extraction regex as the description.
* ``history`` — a stub interface (``extract_files_from_history``) that
  callers can later swap out for a richer source (e.g. reading
  ``events.jsonl`` for prior ``card_processed`` entries with file-list
  metadata, or ``git log --name-only`` of merged ``claude/<key>-*``
  branches). The default implementation returns an empty set so the
  feature degrades gracefully.

Pairs already covered by an explicit blocking dependency link
(via ``sortafit.deps._iter_blocking_deps``) are excluded so this layer
only catches *implicit* conflicts. Cross-project pairs are excluded.
Self-pairs (the same key appearing twice) are a no-op.

Toggle: ``config.conflict_prevention`` (``CONFLICT_PREVENTION``). When the
flag is ``False``, ``detect_conflicts`` short-circuits and returns an
empty list without emitting events.
"""
from __future__ import annotations

import re
from fnmatch import fnmatch

from sortafit.config import Config
from sortafit.deps import _iter_blocking_deps
from sortafit.events import log_event

# Regex for file-path-like tokens. Requires at least one path separator OR
# a recognizable file extension so that English words ("system", "config")
# are not picked up as paths. Accepts globs (`*`, `**`).
_FILE_PATTERN = re.compile(
    r"`?([A-Za-z0-9_./*\-]+(?:\.[A-Za-z0-9]{1,5}|/[A-Za-z0-9_./*\-]+))`?"
)

# Heading the architect runner appends to the card description.
_ARCHITECT_SECTION_HEADING = "## Architecture Plan (Sorta)"

# Optional explicit "Files:" contract requested in prompts/architect.md so
# downstream parsing is deterministic. Matches both bullet form
# ("- Files: ...") and bare form ("Files: ...").
_FILES_LINE_RE = re.compile(r"(?im)^\s*-?\s*Files:\s*(.+)$")


def extract_files_from_text(text: str) -> set[str]:
    """Extract file paths and glob patterns from free-form text.

    Recognizes backtick-fenced paths, bare relative paths with a file
    extension, and glob patterns (``*``, ``**``). Tokens without either
    a path separator or a file extension are rejected to avoid matching
    English words.
    """
    if not text:
        return set()
    found: set[str] = set()
    for match in _FILE_PATTERN.finditer(text):
        token = match.group(1).strip("`")
        if not token:
            continue
        if "/" not in token and "." not in token:
            continue
        # Strip trailing punctuation that often follows a path in prose.
        token = token.rstrip(".,;:)")
        if token:
            found.add(token)
    return found


def extract_files_from_architect_plan(description: str) -> set[str]:
    """Extract files from the architect-appended plan section, if present.

    Prefers an explicit ``Files: <comma-separated>`` line so the
    extraction is deterministic. Falls back to the same path-extraction
    regex used for free-form text when the explicit line is absent.
    """
    if not description:
        return set()
    idx = description.find(_ARCHITECT_SECTION_HEADING)
    if idx == -1:
        return set()
    section = description[idx + len(_ARCHITECT_SECTION_HEADING):]

    explicit: set[str] = set()
    for match in _FILES_LINE_RE.finditer(section):
        for token in match.group(1).split(","):
            token = token.strip().strip("`").rstrip(".,;:)")
            if not token:
                continue
            if "/" not in token and "." not in token:
                continue
            explicit.add(token)
    if explicit:
        return explicit
    return extract_files_from_text(section)


def extract_files_from_history(card_key: str, config: Config) -> set[str]:
    """Stub for the historical-pattern signal source.

    Returns an empty set by default — callers (and tests) can monkeypatch
    this function to inject a richer source (e.g. parsing ``events.jsonl``
    for prior ``card_processed`` entries with file-list metadata, or
    ``git log --name-only`` of merged ``claude/<key>-*`` branches). The
    function is always called so the swap-in point exists; the
    deterministic empty-set fallback keeps behavior reproducible when no
    history source is configured.
    """
    return set()


def _paths_overlap(a: str, b: str) -> bool:
    """Return True when two path/glob tokens describe overlapping content."""
    if a == b:
        return True
    if fnmatch(a, b) or fnmatch(b, a):
        return True
    a_base = a.rsplit("/", 1)[-1]
    b_base = b.rsplit("/", 1)[-1]
    if a_base and b_base and (fnmatch(a_base, b) or fnmatch(b_base, a)):
        return True
    return False


def _files_overlap(set_a: set[str], set_b: set[str]) -> set[str]:
    """Return overlap descriptors for the cross-product of two file sets."""
    overlap: set[str] = set()
    for a in set_a:
        for b in set_b:
            if a == b:
                overlap.add(a)
                continue
            if _paths_overlap(a, b):
                left, right = sorted((a, b))
                overlap.add(f"{left}<->{right}")
    return overlap


def _explicit_link_pairs(
    card_keys: list[str], adapter, config: Config,
) -> set[frozenset]:
    """Build the set of pairs already covered by an explicit blocking link.

    Walks every card's links via the adapter; for each blocking dep
    surfaced by ``_iter_blocking_deps``, if both endpoints are in the
    candidate set, the unordered pair is added so ``detect_conflicts``
    can skip it. Adapter failures degrade gracefully (no link rows).
    """
    keyset = set(card_keys)
    pairs: set[frozenset] = set()
    for key in card_keys:
        try:
            links = adapter.get_card_links(key)
        except Exception:
            continue
        if not links:
            continue
        for linked_key, _status, _status_id, _link_type in _iter_blocking_deps(
            links, config, key,
        ):
            if linked_key in keyset:
                pairs.add(frozenset((key, linked_key)))
    return pairs


def _collect_signals(
    card_key: str, adapter, config: Config,
) -> tuple[set[str], list[str]]:
    """Gather the file-footprint signals for one card.

    Returns ``(file_set, signal_sources)`` where ``signal_sources`` is the
    sorted list of source labels that contributed at least one path
    (``description``, ``architect_plan``, ``history``).
    """
    files: set[str] = set()
    sources: list[str] = []

    try:
        description = adapter.get_card_description(card_key) or ""
    except Exception:
        description = ""

    desc_files = extract_files_from_text(description)
    plan_files = extract_files_from_architect_plan(description)
    # Description files extracted from the text overall include any tokens
    # the architect plan section also surfaces, so subtract the plan set
    # to keep ``description`` source attribution honest. When the plan
    # section is empty, this is a no-op.
    desc_only = desc_files - plan_files
    if desc_only:
        files.update(desc_only)
        sources.append("description")
    if plan_files:
        files.update(plan_files)
        sources.append("architect_plan")

    try:
        history_files = extract_files_from_history(card_key, config)
    except Exception:
        history_files = set()
    if history_files:
        files.update(history_files)
        sources.append("history")

    return files, sources


def _same_project(card_a: str, card_b: str, project_key: str) -> bool:
    """Return True when both card keys share the configured project prefix."""
    if not project_key:
        return True
    a_prefix = card_a.split("-")[0] if "-" in card_a else ""
    b_prefix = card_b.split("-")[0] if "-" in card_b else ""
    return a_prefix == project_key and b_prefix == project_key


def detect_conflicts(
    cards: list[str], adapter, config: Config,
) -> list[tuple[str, str, str]]:
    """Return the list of card pairs that must be serialized.

    Each entry is ``(card_a, card_b, reason)`` where ``reason`` is a
    human-readable summary of the overlap and signal sources.

    Behavior:

    * Returns ``[]`` immediately when ``config.conflict_prevention`` is
      False, with no events logged.
    * Drops duplicate keys (no self-pairs).
    * Skips pairs already covered by an explicit blocking dependency.
    * Skips cross-project pairs.
    * Emits ``log_event("conflict_detected", ...)`` for every overlap and
      ``log_event("conflict_check_passed", ...)`` for every clean pair so
      the dashboard can confirm the check ran.
    """
    if not config.conflict_prevention:
        return []

    # Deduplicate while preserving order so output is stable.
    unique_cards: list[str] = []
    seen: set[str] = set()
    for key in cards:
        if key and key not in seen:
            seen.add(key)
            unique_cards.append(key)
    if len(unique_cards) < 2:
        return []

    explicit_pairs = _explicit_link_pairs(unique_cards, adapter, config)

    signals: dict[str, tuple[set[str], list[str]]] = {
        key: _collect_signals(key, adapter, config) for key in unique_cards
    }

    conflicts: list[tuple[str, str, str]] = []
    for i, card_a in enumerate(unique_cards):
        for card_b in unique_cards[i + 1:]:
            if frozenset((card_a, card_b)) in explicit_pairs:
                continue
            if not _same_project(card_a, card_b, config.board_project_key):
                continue

            files_a, sources_a = signals[card_a]
            files_b, sources_b = signals[card_b]
            overlap = _files_overlap(files_a, files_b)

            if overlap:
                merged_sources = sorted(set(sources_a) | set(sources_b))
                overlap_str = ",".join(sorted(overlap))
                source_str = ",".join(merged_sources)
                reason = (
                    f"overlap on {overlap_str} ({source_str})"
                    if source_str
                    else f"overlap on {overlap_str}"
                )
                conflicts.append((card_a, card_b, reason))
                log_event(
                    "conflict_detected",
                    config,
                    card_a=card_a,
                    card_b=card_b,
                    overlap=overlap_str,
                    signal_source=source_str,
                    action="serialized",
                )
            else:
                log_event(
                    "conflict_check_passed",
                    config,
                    card_a=card_a,
                    card_b=card_b,
                )

    return conflicts
