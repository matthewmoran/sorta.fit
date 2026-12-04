"""Sorta.Fit implicit conflict detection — file-footprint signals for parallel dispatch.

Detects cards that are likely to touch overlapping files even when the board
has no explicit dependency link between them.

How the scheduler uses it (``CONFLICT_PREVENTION``, default on): the parallel
dispatcher (``BaseRunner._run_batch_parallel`` -> ``concurrency.dispatch_cards``)
predicts each card's files from its ``## Relevant Files`` block
(``runner_lib.predict_modified_files``). When ``config.conflict_prevention``
is true, ``BaseRunner._predict_files`` unions :func:`card_footprint` -- the
paths mentioned in the description, the architect plan's ``Files:`` line and
the history hook -- into that prediction, and the ``ConflictTracker`` compares
footprints glob-aware (:func:`files_overlap`). Overlapping cards therefore
never run concurrently; the serialization is recorded as a
``cards_serialized_for_conflict`` event. A card with *no* Relevant Files block
stays "unknown" and is serialized against everything -- the footprint can
only add serialization, never relax it. With the flag off, only the Relevant
Files prediction and exact-path overlap apply.

File-footprint signal sources:

* ``description`` — paths/globs mentioned in the card description text
  (backtick-fenced paths and bare paths with a separator or extension;
  prose noise such as ``e.g.``, versions, URLs and ``Brand.Name`` tokens is
  ignored).
* ``architect_plan`` — the ``## Architecture Plan (Sorta)`` section
  appended by ``sortafit/runners/architect.py``. Prefers the explicit
  ``Files: <comma-separated paths/globs>`` line (see :func:`parse_files_line`,
  shared with ``runner_lib.predict_modified_files``); otherwise falls back to
  the same path extraction as the description.
* ``history`` — a stub interface (``extract_files_from_history``) that
  callers can later swap out for a richer source. The default returns an
  empty set so the feature degrades gracefully.

:func:`detect_conflicts` is the batch-level, pairwise form of the same
analysis (it fetches descriptions through the adapter, skips pairs covered by
an explicit blocking link or from another project, and emits
``conflict_detected`` / ``conflict_check_passed`` events). The dispatcher does
not call it -- it works per card from data it has already fetched -- so it is
kept as an analysis/reporting helper. It short-circuits to ``[]`` when
``config.conflict_prevention`` is false.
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
_FILES_LINE_RE = re.compile(r"(?im)^\s*(?:[-*]\s*)?Files:\s*(.+)$")


# Version strings ("1.2.3", "v2.0") are not paths.
_VERSION_RE = re.compile(r"^v?\d+(?:\.\d+)+$", re.IGNORECASE)

# A bare (no "/") token's extension must look like a file extension:
# lowercase/digits. Rejects "Sorta.Fit", "Node.JS"-style brand names.
_BARE_EXT_RE = re.compile(r"^[a-z0-9]{1,5}$")


def _is_plausible_path(token: str, fenced: bool = False) -> bool:
    """Heuristic: does ``token`` look like a repo path/glob rather than prose?"""
    if not token:
        return False
    if "/" not in token and "." not in token:
        return False
    if token.startswith("//") or "://" in token:
        return False  # URL remnant
    if _VERSION_RE.match(token):
        return False
    if "/" in token:
        return True
    segments = token.split(".")
    # "e.g", "i.e", "a.b" -- abbreviations, not filenames.
    if all(len(seg) <= 1 for seg in segments):
        return False
    if fenced:
        return True
    return bool(_BARE_EXT_RE.match(segments[-1]))


def extract_files_from_text(text: str) -> set[str]:
    """Extract file paths and glob patterns from free-form text.

    Recognizes backtick-fenced paths, bare relative paths with a file
    extension, and glob patterns (``*``, ``**``). Tokens without either
    a path separator or a file extension are rejected to avoid matching
    English words, as is prose noise that merely contains a dot
    (``e.g.``, ``v1.2.3``, URLs, ``Sorta.Fit``).
    """
    if not text:
        return set()
    found: set[str] = set()
    for match in _FILE_PATTERN.finditer(text):
        token = match.group(1).strip("`")
        if not token:
            continue
        # Strip trailing punctuation that often follows a path in prose.
        token = token.rstrip(".,;:)")
        fenced = match.group(0).startswith("`")
        # Skip the tail of a URL ("https://x.com/..." -> "//x.com/...").
        if text[max(0, match.start() - 1):match.start()] == ":":
            continue
        if _is_plausible_path(token, fenced=fenced):
            found.add(token)
    return found


def parse_files_line(line: str) -> set[str] | None:
    """Parse an architect-plan ``Files: a, b, c`` line.

    Accepts the bullet (``- Files: ...``) and bare (``Files: ...``) forms.
    Returns the set of path/glob tokens (backticks and trailing punctuation
    stripped, backslashes normalized to ``/``), or ``None`` when ``line`` is
    not a ``Files:`` line at all. Shared by :func:`extract_files_from_architect_plan`
    and ``runner_lib.predict_modified_files`` so the two parsers never drift.
    """
    match = _FILES_LINE_RE.match(line or "")
    if not match:
        return None
    files: set[str] = set()
    for token in match.group(1).split(","):
        token = token.strip().strip("`").strip().rstrip(".,;:)").strip("`")
        token = token.replace("\\", "/")
        if _is_plausible_path(token, fenced=True):
            files.add(token)
    return files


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
    for line in section.splitlines():
        parsed = parse_files_line(line)
        if parsed:
            explicit.update(parsed)
    if explicit:
        return explicit
    return extract_files_from_text(section)


def extract_files_from_history(card_key: str, config: Config | None) -> set[str]:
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


def files_overlap(set_a: set[str], set_b: set[str]) -> set[str]:
    """Public, glob-aware overlap between two footprints.

    Returns overlap descriptors (the shared path, or ``"a<->b"`` for a
    glob/basename match); empty when the footprints are disjoint. Used by
    ``concurrency.ConflictTracker`` when ``CONFLICT_PREVENTION`` is on.
    """
    if not set_a or not set_b:
        return set()
    return _files_overlap(set_a, set_b)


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


def _signals_from_description(
    card_key: str, description: str, config: Config | None,
) -> tuple[set[str], list[str]]:
    """File footprint + contributing sources from an already-fetched description."""
    files: set[str] = set()
    sources: list[str] = []

    desc_files = extract_files_from_text(description or "")
    plan_files = extract_files_from_architect_plan(description or "")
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


def card_footprint(card_key: str, description: str, config: Config | None) -> set[str]:
    """Return the conflict-detection file footprint of one card.

    Pure function of the card's already-fetched ``description`` (no adapter
    calls): description path mentions, the architect plan's ``Files:`` line
    (or its path mentions) and the history hook. The parallel dispatcher
    unions this into the card's predicted files when
    ``CONFLICT_PREVENTION`` is on.
    """
    return _signals_from_description(card_key, description, config)[0]


def _collect_signals(
    card_key: str, adapter, config: Config,
) -> tuple[set[str], list[str]]:
    """Gather the file-footprint signals for one card.

    Returns ``(file_set, signal_sources)`` where ``signal_sources`` is the
    sorted list of source labels that contributed at least one path
    (``description``, ``architect_plan``, ``history``).
    """
    try:
        description = adapter.get_card_description(card_key) or ""
    except Exception:
        description = ""
    return _signals_from_description(card_key, description, config)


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
