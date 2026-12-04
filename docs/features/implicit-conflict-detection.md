# Implicit Conflict Detection

## Overview

Implicit conflict detection widens what the parallel scheduler treats as
"these two cards touch the same files" — even when the board has no
explicit dependency link between them. It inspects each card's
description, the architect runner's appended plan, and an optional
historical signal source, and turns them into a **file footprint**
(`conflict.card_footprint()`).

When `CONFLICT_PREVENTION` is on, the parallel dispatcher
(`BaseRunner._run_batch_parallel` → `concurrency.dispatch_cards`) unions
that footprint into each card's predicted files, and the runtime
`ConflictTracker` (see [Parallel Card Processing](parallel-card-processing.md))
compares predictions **glob-aware**. Two cards whose footprints overlap
therefore never run at the same time; the second waits for the first to
finish and a `cards_serialized_for_conflict` event is logged.

| Layer | Module | When it runs | What it catches |
|---|---|---|---|
| Relevant Files prediction | `sortafit/runner_lib.py` (`predict_modified_files`) | Per card, as the worker fetches it | Files listed in the architect plan's `## Relevant Files` block / `Files:` line |
| Implicit footprint (this doc) | `sortafit/conflict.py` (`card_footprint`) | Same moment, only with `CONFLICT_PREVENTION=true` | Paths mentioned in the description / plan / history |
| Runtime conflict tracker | `sortafit/concurrency.py` | Continuously, as workers register and release | Any overlap between a candidate's prediction and an in-flight card's |
| Explicit dependency check | `sortafit/deps.py` | Per-card, inside `process_card` | Jira "blocks" / parent / `depends-on:` label links (blocked cards are skipped) |

`detect_conflicts()` is the batch-level, pairwise form of the same
analysis (with explicit-link and cross-project exclusions and
`conflict_detected` / `conflict_check_passed` events). The dispatcher does
**not** call it — it works per card from data it has already fetched — so
`detect_conflicts()` is an analysis/reporting helper; see
[`detect_conflicts`](#sortafitconflictdetect_conflictscards-adapter-config---listtuplestr-str-str).

## Usage

### Configuration

Set the flag in `.env`:

```bash
# Implicit conflict detection — serialize cards that touch overlapping files
# even when no explicit dependency link is set. (default: true)
CONFLICT_PREVENTION=true
```

| Variable | Type | Default | Description |
|---|---|---|---|
| `CONFLICT_PREVENTION` | bool | `true` | Master toggle for the implicit conflict detector. |

The detector is on by default. Set `CONFLICT_PREVENTION=false` to turn
it off: `config.conflict_prevention` is then `False`, the dispatcher
uses only the Relevant Files prediction with exact-path overlap, and
`detect_conflicts()` short-circuits to an empty list with no events
logged.

The footprint can only **add** serialization. A card with no
`## Relevant Files` block is already "unknown" and serialized against
every in-flight card; stray path mentions in its description never relax
that to a known file set.

### Signal Sources

For each card, the detector collects file-footprint signals from up to
three sources, in order of preference:

1. **`description`** — paths and glob patterns mentioned anywhere in the
   card description text. Recognizes backtick-fenced paths
   (`` `sortafit/foo.py` ``), bare relative paths with file extensions
   (`tests/unit/test_foo.py`), and glob patterns (`sortafit/runners/*.py`,
   `**/__init__.py`). Tokens without either a path separator or a file
   extension are rejected, so English words like "system" or "config"
   never get matched as paths. Prose that merely contains a dot is
   rejected too — abbreviations (`e.g.`, `i.e.`), version numbers
   (`v1.2.3`), URLs, and capitalized `Brand.Name` tokens (`Sorta.Fit`)
   unless backtick-fenced — so they don't serialize unrelated cards.
2. **`architect_plan`** — the section appended by the architect runner
   under the literal heading `## Architecture Plan (Sorta)`. The parser
   first looks for an explicit `Files: <comma-separated paths or globs>`
   line (a deterministic contract requested in
   [`prompts/architect.md`](../../prompts/architect.md)), parsed by
   `parse_files_line()` — the same parser `predict_modified_files()` uses.
   If no `Files:` line is present, it falls back to the same
   path-extraction regex used for free-form text over the section body.
3. **`history`** — an optional, monkeypatchable hook
   (`extract_files_from_history(card_key, config) -> set[str]`). The
   default implementation returns an empty set so behavior is
   reproducible without a configured history source. Callers can swap
   in a richer source later — for example, parsing `events.jsonl` for
   prior `card_processed` entries with file metadata, or running
   `git log --name-only` over merged `claude/<key>-*` branches.

A signal source is reported in the `signal_source` event field only
when it contributed at least one path for at least one of the two
cards in the pair.

### Overlap Rules

Two file tokens are considered to overlap when:

- The strings are identical (`sortafit/foo.py` vs. `sortafit/foo.py`).
- A glob matches the other path under `fnmatch` in either direction
  (`sortafit/runners/*.py` matches `sortafit/runners/code.py`).
- Their basenames match either side under `fnmatch`
  (`*.py` matches `code.py`).

Overlap descriptors are returned as either the literal shared path
(`sortafit/foo.py`) or `left<->right` for glob/path matches
(`sortafit/runners/*.py<->sortafit/runners/code.py`). The list is sorted
for deterministic event output.

### Exclusion Rules

A candidate pair is skipped *without* emitting either a
`conflict_detected` or `conflict_check_passed` event when:

- The two card keys are identical (no self-pairs).
- The pair is already in the explicit blocking-link set surfaced by
  [`sortafit.deps._iter_blocking_deps`](dependency-detection.md#api).
- The pair spans two different boards / projects (the prefix on either
  card key does not match `config.board_project_key`).

For every *evaluated* pair, exactly one of `conflict_detected` (overlap
present) or `conflict_check_passed` (overlap empty) is emitted.

## How It Works

### In the parallel scheduler

```
dispatch worker (per card)
  -> description, comments = fetched once (reused by process_card)
  -> predicted = predict_modified_files(description, comments)
       (Relevant Files bullets + the "- Files: a, b" line; None = unknown)
  -> if CONFLICT_PREVENTION and predicted is not None:
       predicted |= card_footprint(card_key, description, config)
  -> ConflictTracker(glob_aware=CONFLICT_PREVENTION).wait_and_register(...)
       waits while the prediction overlaps any in-flight card's
       (exact path, glob or basename match), logging
       cards_serialized_for_conflict once if it had to wait
  -> process_card
```

### `detect_conflicts()` (pairwise analysis)

```
detect_conflicts(cards, adapter, config)
  -> if not config.conflict_prevention: return []
  -> deduplicate cards (drop self-pairs, preserve order)
  -> _explicit_link_pairs(cards, adapter, config)
       (one adapter.get_card_links call per card)
  -> for each card: _collect_signals(card, adapter, config)
       (one adapter.get_card_description call per card,
        plus one extract_files_from_history call per card)
  -> for each unordered pair (a, b):
       skip if pair already in explicit-link set
       skip if cross-project
       overlap = _files_overlap(files_a, files_b)
       if overlap:
         log_event("conflict_detected", ...)
         append (a, b, reason)
       else:
         log_event("conflict_check_passed", ...)
  -> return conflicts
```

`detect_conflicts()` is pure with respect to its arguments apart from
the event-log side effects. There is no module-level cache; every call
re-collects signals from the adapter.

### Performance

Pair iteration is `O(N²)` where `N` is the number of cards in the
batch. The overlap check inside each pair is `O(|A|·|B|)` over the two
file sets. A 50-card batch with 20 paths per card runs through the
detector in well under a second on a developer laptop — see
`tests/unit/test_conflict.py::TestDetectConflictsEdgeCases::test_perf_sanity`.

### Integration with the Parallel Scheduler

The scheduler consumes the footprint, not the pair list: each worker
computes `card_footprint()` from the description it already fetched (no
extra adapter calls), unions it into the card's prediction, and lets the
`ConflictTracker` serialize overlapping cards as they are dispatched.
Non-conflicting cards keep running in true parallel via the worker pool
described in [Parallel Card Processing](parallel-card-processing.md).
Explicitly linked cards don't need special handling there: the
dependency check inside `process_card` skips the blocked card.

When `config.max_concurrent_cards == 1` (sequential mode) or the
runner does not opt into parallel dispatch, there is nothing to
parallelize, so the implicit-conflict layer is a no-op.

## API

### `sortafit.conflict.card_footprint(card_key, description, config) -> set[str]`

The footprint the parallel dispatcher unions into a card's predicted
files when `CONFLICT_PREVENTION` is on: description path mentions, the
architect plan's `Files:` line (or its path mentions), and
`extract_files_from_history()`. Pure function of the already-fetched
description — no adapter calls.

### `sortafit.conflict.files_overlap(set_a, set_b) -> set[str]`

Glob-aware overlap between two footprints (identical paths, `fnmatch`
in either direction, basename matches). Returns overlap descriptors;
empty when disjoint. Used by `ConflictTracker(glob_aware=True)`.

### `sortafit.conflict.parse_files_line(line) -> set[str] | None`

Parses an architect-plan `Files: a, b, c` line (bullet or bare form):
strips backticks and trailing punctuation, normalizes `\` to `/`, drops
non-path tokens. Returns `None` when the line is not a `Files:` line.
Shared by `extract_files_from_architect_plan()` and
`runner_lib.predict_modified_files()`.

### `sortafit.conflict.detect_conflicts(cards, adapter, config) -> list[tuple[str, str, str]]`

Pairwise analysis helper (not called by the dispatcher). Returns the list
of card pairs whose footprints overlap.

Each entry is `(card_a, card_b, reason)` where:

- `card_a`, `card_b` are issue keys in the same project as
  `config.board_project_key`.
- `reason` is a human-readable summary like
  `"overlap on sortafit/runners/code.py (architect_plan,description)"`.

Behavior:

- Returns `[]` immediately when `config.conflict_prevention` is `False`,
  with no events logged.
- Drops duplicate keys before pair iteration (no self-pairs).
- Skips pairs already covered by an explicit blocking dependency.
- Skips cross-project pairs.
- Emits `log_event("conflict_detected", ...)` on every overlap and
  `log_event("conflict_check_passed", ...)` on every clean evaluated
  pair so the [local dashboard](local-dashboard.md) can confirm the
  check ran.

### `sortafit.conflict.extract_files_from_text(text) -> set[str]`

Best-effort path extractor for free-form text. Recognizes backtick-fenced
paths, bare relative paths with extensions, and globs. Returns an empty
set on empty input. Tokens without a path separator or extension are
rejected to suppress false positives on English words.

### `sortafit.conflict.extract_files_from_architect_plan(description) -> set[str]`

Returns the file set declared by the architect-appended section
beginning at the literal heading `## Architecture Plan (Sorta)`. Prefers
an explicit `Files: <comma-separated>` line; falls back to
`extract_files_from_text` over the section body. Returns an empty set
when the heading is absent.

### `sortafit.conflict.extract_files_from_history(card_key, config) -> set[str]`

Stub for the historical-pattern signal source. Always returns an empty
set in the shipped implementation. Tests and downstream callers can
monkeypatch this function (or replace its module attribute) to inject
a richer source — for example, scanning prior `card_processed` events
or merged branch diffs for the same area of the codebase.

### Adapter requirements

`detect_conflicts()` consumes two methods on the
[`BoardAdapter`](board-adapters.md) interface:

- `get_card_description(card_key) -> str`
- `get_card_links(card_key) -> str` (pipe-delimited link rows; see
  [Dependency Detection — Adapter Interface](dependency-detection.md#adapter-interface-get_card_linksissue_key))

Both calls are wrapped in `try/except` and degrade to "no signal" on
failure, mirroring the defensive pattern used by `is_card_blocked()`.
No adapter changes are needed for any of the bundled adapters.

## Events

Events are written via [`log_event`](event-logging.md) to
`.sorta/events.jsonl`.

### `conflict_detected`

Emitted once per evaluated pair whose file sets overlap.

```json
{
  "timestamp": "2026-05-06T14:00:01.000Z",
  "event": "conflict_detected",
  "runner": "unknown",
  "data": {
    "card_a": "TEST-1",
    "card_b": "TEST-2",
    "overlap": "sortafit/runners/code.py",
    "signal_source": "architect_plan,description",
    "action": "serialized"
  }
}
```

| Field | Description |
|---|---|
| `card_a`, `card_b` | The two card keys involved |
| `overlap` | Sorted, comma-separated list of overlap descriptors. Identical paths appear verbatim; glob/path matches appear as `left<->right` |
| `signal_source` | Sorted, comma-separated signal labels (`description`, `architect_plan`, `history`) that contributed at least one path |
| `action` | Always `"serialized"` for this event type |

### `conflict_check_passed`

Emitted once per evaluated pair whose file sets do not overlap. Useful
for confirming the check ran during a batch even when there was nothing
to serialize.

```json
{
  "timestamp": "2026-05-06T14:00:01.001Z",
  "event": "conflict_check_passed",
  "runner": "unknown",
  "data": {
    "card_a": "TEST-1",
    "card_b": "TEST-3"
  }
}
```

Pairs excluded by the self-pair, explicit-link, or cross-project guards
emit **no event** — only evaluated pairs are recorded.

## Examples

### Two cards mention the same file in their descriptions

```python
adapter.get_card_description("TEST-1")
# "Refactors `sortafit/foo.py` for clarity."
adapter.get_card_description("TEST-2")
# "Adds new helpers to `sortafit/foo.py`."

detect_conflicts(["TEST-1", "TEST-2"], adapter, config)
# [("TEST-1", "TEST-2", "overlap on sortafit/foo.py (description)")]
```

### Glob versus concrete path

```python
adapter.get_card_description("TEST-1")
# "Refactors all files matching sortafit/runners/*.py."
adapter.get_card_description("TEST-2")
# "Touches `sortafit/runners/code.py`."

detect_conflicts(["TEST-1", "TEST-2"], adapter, config)
# [("TEST-1", "TEST-2",
#   "overlap on sortafit/runners/*.py<->sortafit/runners/code.py (description)")]
```

### Architect plan signal combined with description signal

```python
desc_a = (
    "Card spec.\n\n"
    "## Architecture Plan (Sorta)\n"
    "Files: sortafit/foo.py\n"
)
desc_b = "Plain card mentioning `sortafit/foo.py`."
```

The emitted event has `signal_source=architect_plan,description`,
because the architect plan contributed the path on TEST-1 and the
description contributed it on TEST-2.

### Explicit link excludes the pair

If `adapter.get_card_links("TEST-2")` returns
`"blocks|inward|TEST-1|In Progress|10069"`, the pair `(TEST-1, TEST-2)`
is already covered by the [dependency
detector](dependency-detection.md) and is skipped here — even when both
descriptions touch the same file. No `conflict_detected` or
`conflict_check_passed` event is emitted for the excluded pair.

### Detector turned off

```bash
CONFLICT_PREVENTION=false
```

After startup, `config.conflict_prevention` is `False`: the dispatcher no
longer adds the footprint and the `ConflictTracker` compares predictions
by exact path only, and every call to `detect_conflicts()` short-circuits
to `[]` without writing any events. The `ConflictTracker` still
serializes cards whose Relevant Files overlap, and still serializes
"unknown" cards against everything.

## Related Features

- [Parallel Card Processing](parallel-card-processing.md) — the worker
  pool and runtime `ConflictTracker` that consume the footprint.
- [Dependency Detection & Branch Chaining](dependency-detection.md) —
  explicit Jira link / parent / label dependency handling. Pairs
  already covered by an explicit blocking link are excluded here.
- [Architect Runner](architect-runner.md) — produces the
  `## Architecture Plan (Sorta)` section parsed by the
  `architect_plan` signal source. The `Files:` line under
  `## Relevant Files` is the deterministic contract for downstream
  parsing.
- [Event Logging](event-logging.md) — schema for `conflict_detected`
  and `conflict_check_passed`.
