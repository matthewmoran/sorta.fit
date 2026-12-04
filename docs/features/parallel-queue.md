# Parallel Queue (Card Priority)

## Overview

The parallel queue is a card scheduler that reorders the per-batch card list from the board adapter so that high-priority work is dispatched first. It complements the [parallel card processor](parallel-card-processing.md) (which controls *concurrency*) by controlling *order* — the queue picks which cards each runner sees first inside a single paginated batch returned from `adapter.get_cards_in_status(...)`.

The queue lives in `sortafit/queue.py` and is enabled purely by `PARALLEL_QUEUE_ENABLED=true`. When it is off (the default), runners process cards in the adapter's native order. There is zero overhead and zero behavior change when the queue is disabled.

Key properties:

- **Adapter-respecting** — the queue does not bypass the adapter or fetch its own card list. It accepts the IDs already returned by `adapter.get_cards_in_status(...)` and returns a reordered copy of that list.
- **Per-batch scope** — reordering happens inside one paginated batch (size `MAX_CARDS_<runner>`), not across the entire lane.
- **Failure-tolerant** — any exception inside the queue (missing fields, malformed timestamps, failed adapter call) falls back to the original ordering. The runner never crashes because of the queue.
- **Deterministic** — equal scores resolve via a stable secondary sort, so test assertions and run-to-run output don't flake.

## How It Works

```
BaseRunner.run()
  -> adapter.get_cards_in_status(...)        # fetch batch
  -> issue_ids = self._maybe_reorder(issue_ids)
       |
       +-- batch size < 2                     -> return as-is
       +-- parallel_queue_enabled == False    -> return as-is
       +-- otherwise:
              queue = CardQueue(config, adapter)   # sortafit.queue
              ordered = queue.build(issue_ids)
              # any exception -> log_warn, return original list
  -> process cards in returned order
```

For each card the queue fetches four scoring signals (priority labels, board priority field, age, bounce count) via the adapter, computes a composite score, and sorts the batch by descending score. The list it returns is the same shape (a list of issue IDs) as the input, so `BaseRunner` iterates without further changes.

## Scoring

The composite score is:

```
score = (label_match  * QUEUE_LABEL_WEIGHT)
      + (priority_rank * QUEUE_PRIORITY_FIELD_WEIGHT)
      + (age_days     * QUEUE_AGE_WEIGHT)
      - (bounce_count * QUEUE_BOUNCE_PENALTY)
```

| Signal | How it's computed | Default weight |
|---|---|---|
| `label_match` | `1` if any label on the card matches an entry in `QUEUE_PRIORITY_LABELS` (exact, case-insensitive — see [Label Matching](#label-matching)); otherwise `0`. | `1000` |
| `priority_rank` | The card's board priority field mapped to an integer: `highest`/`urgent`/`p0` → `4`, `high`/`p1` → `3`, `medium`/`normal`/`p2` → `2`, `low`/`p3` → `1`, `lowest`/`p4`/`trivial` → `0`, unknown values → `0`. Comparison is case-insensitive. | `100` |
| `age_days` | `(now − created_at).total_seconds() / 86400`. Days, with fractional precision. Empty or unparseable timestamps contribute `0`. Negative deltas (clock skew) are clamped to `0`. | `1` |
| `bounce_count` | `len(re.findall("Bounced by Sorta", comments))` — identical to the regex used by [the bounce runner](merge-runner.md), so the queue's count of bounces matches the runner's. | `50` (penalty) |

Defaults are tuned so a single priority-label match (1000) beats any priority-field rank (max ~400), which beats any plausible age contribution (~30–60), which is reduced by bounce penalty (~50 per bounce). Tune the weights via `.env` — see [Configuration](#configuration) below.

### Label Matching

Labels are matched **exactly** (case-insensitive, surrounding whitespace ignored) — `urgent` does not match `not-urgent` or `urgent-fix`. Labels that carry a priority level (`priority:<level>`, `Priority: <level>`, `priority/<level>`, `<level>-priority`, `<level> priority`) are compared by level:

| Configured entry | Card label | Match? |
|---|---|---|
| `priority:high` | `priority:high`, `Priority: High`, `high-priority` | yes (same level) |
| `priority:high` | `priority:low` | no |
| `urgent` / `p0` | `priority:urgent` / `priority:p0` | yes (bare level entry) |
| `priority` (bare) | `priority` | yes |
| `priority` (bare) | `priority:high`, `priority:highest`, `priority:urgent`, `priority:critical`, `priority:blocker`, `priority:p0`, `priority:p1`, `high-priority` | yes (high levels only) |
| `priority` (bare) | `priority:low`, `low-priority`, `priority:medium`, `priority:normal`, `priority:p3`, ... | **no** |
| `priority:low` | `priority:low` | yes (explicitly configured) |

So the default list's bare `priority` entry can never boost a low- or medium-priority card.

### Tie Breaking

Cards with identical scores resolve to `(created_at_iso, issue_id)` so ordering is deterministic across runs. Python's `sorted()` is stable, so equal keys preserve input order.

### Where Signals Come From

The queue uses three new methods on `BoardAdapter` (declared in `sortafit/adapters/base.py`) plus the existing `get_card_comments`:

| Method | Jira | Linear | GitHub Issues |
|---|---|---|---|
| `get_card_priority(issue_key) -> str` | `fields.priority.name` | `priorityLabel` | First `priority:<value>` label, prefix stripped (case-insensitive) |
| `get_card_labels(issue_key) -> list[str]` | `fields.labels` | `labels.nodes[].name` | `labels[].name` |
| `get_card_created_at(issue_key) -> str` | `fields.created` | `createdAt` | `created_at` |
| `get_card_comments(issue_key) -> str` | (existing) | (existing) | (existing) |

`get_card_priority` and `get_card_created_at` are concrete defaults on `BoardAdapter` that return `""`, so adapters that haven't implemented them (or boards without a priority/created field) gracefully degrade to a zero-weight signal instead of raising. `get_card_labels` is also implemented by all three built-in adapters for [multi-repo routing](multi-repo-routing.md).

## Configuration

The queue is off by default and must be explicitly enabled in `.env`:

```bash
# Enable the priority queue. Reorders each per-runner batch by score.
PARALLEL_QUEUE_ENABLED=true

# Comma-separated list of labels that mark a card as high-priority.
# Match is exact and case-insensitive; priority:<level> labels are
# compared by level (a bare "priority" only matches high levels).
QUEUE_PRIORITY_LABELS=priority,urgent,p0,priority:high

# Per-signal weights. Defaults are tuned so a single priority-label
# match always outranks any priority field, which always outranks
# card age, while bounce penalty subtracts from the total.
QUEUE_LABEL_WEIGHT=1000
QUEUE_PRIORITY_FIELD_WEIGHT=100
QUEUE_AGE_WEIGHT=1
QUEUE_BOUNCE_PENALTY=50

# Emit a per-card queue_card_scored event with the full scoring
# breakdown. Useful when tuning weights but noisy; off by default.
# Requires EVENT_LOGGING=on for events to land on disk.
QUEUE_VERBOSE_LOGGING=false
```

### Variables

| Variable | Type | Default | Description |
|---|---|---|---|
| `PARALLEL_QUEUE_ENABLED` | bool | `false` | Master switch. |
| `QUEUE_PRIORITY_LABELS` | comma list | `priority,urgent,p0,priority:high` | Labels matched exactly (case-insensitive) against card labels, with level-aware handling of `priority:<level>` labels. Any match scores `label_match=1`. |
| `QUEUE_LABEL_WEIGHT` | float | `1000.0` | Multiplier applied to `label_match`. |
| `QUEUE_PRIORITY_FIELD_WEIGHT` | float | `100.0` | Multiplier applied to `priority_rank`. |
| `QUEUE_AGE_WEIGHT` | float | `1.0` | Multiplier applied to `age_days`. |
| `QUEUE_BOUNCE_PENALTY` | float | `50.0` | Subtracted per recorded bounce. |
| `QUEUE_VERBOSE_LOGGING` | bool | `false` | When `true`, emits a `queue_card_scored` event per card with the full per-axis breakdown. |

### Enabling

Set `PARALLEL_QUEUE_ENABLED=true` in `.env`. When it is `false` (the default), `BaseRunner._maybe_reorder()` skips the queue and the runner uses the adapter's native ordering.

### Per-Batch Scope

The queue reorders one paginated batch at a time, where the batch size is `MAX_CARDS_<runner>` (e.g. `MAX_CARDS_CODE`, `MAX_CARDS_DOCUMENTER`). When a lane has more cards than the batch size, the highest-priority card on page 2 still has to wait until page 1 is processed. If you need a single global ordering across the lane, raise the relevant `MAX_CARDS_*` setting so the whole lane fits in one batch.

## Events

Two structured events are emitted via [event logging](event-logging.md):

### `queue_built`

Logged once per call to `CardQueue.build()`, regardless of `QUEUE_VERBOSE_LOGGING`:

```json
{
  "event": "queue_built",
  "data": {
    "runner_name": "queue",
    "size": "4",
    "top_card_key": "PROJ-12"
  }
}
```

| Field | Description |
|---|---|
| `size` | Number of cards reordered. `"0"` when called with an empty list. |
| `top_card_key` | Issue key of the highest-scoring card. Empty when `size == 0`. For single-card batches, the issue ID is reported as-is (no adapter round-trip). |

### `queue_card_scored` (verbose only)

Emitted only when `QUEUE_VERBOSE_LOGGING=true` (and `EVENT_LOGGING=on`). One per card:

```json
{
  "event": "queue_card_scored",
  "data": {
    "runner_name": "queue",
    "card_key": "PROJ-12",
    "issue_id": "10241",
    "score": "1102.5000",
    "priority": "High",
    "bounce_count": "0",
    "label_match": "True",
    "age_days": "2.5000",
    "priority_rank": "3"
  }
}
```

Use this to debug why a card landed where it did or to tune weights for your team's workflow.

## API

### `sortafit.queue.CardQueue`

```python
from sortafit.queue import CardQueue

queue = CardQueue(config, adapter)
ordered_ids = queue.build(["10241", "10242", "10243"])
```

Lives in `sortafit/queue.py`. Most callers don't instantiate it directly — `BaseRunner._maybe_reorder()` does that lazily inside the runner loop.

#### `__init__(config, adapter)`

| Parameter | Type | Description |
|---|---|---|
| `config` | `Config` | Loaded configuration. Reads `queue_priority_labels`, `queue_label_weight`, `queue_priority_field_weight`, `queue_age_weight`, `queue_bounce_penalty`, `queue_verbose_logging`. |
| `adapter` | `BoardAdapter` | Board adapter used to look up scoring signals. |

#### `build(issue_ids: list[str]) -> list[str]`

Reorder a list of issue IDs by descending score. Returns a new list — the input is not mutated.

- Empty input → empty list.
- Single-card input → returned as-is (no adapter round-trip).
- Sort is stable; ties resolve by `(created_at, issue_id)`.
- Per-card adapter failures are logged via `log_warn` and contribute neutral signals; they do not abort the reorder.
- Always emits a `queue_built` event.

#### `score(signals: dict, now: datetime | None = None) -> float`

Compute the composite score for a single card's signals dict. Stores per-axis components (`_label_hit`, `_priority_rank`, `_age_days`, `_bounce_count`, `_score`) back on the dict for the verbose-logging path. Exposed primarily for testing and weight-tuning experiments.

### `BaseRunner._maybe_reorder(issue_ids: list) -> list`

Internal hook on `sortafit.runners.base.BaseRunner` that wires the queue between `adapter.get_cards_in_status(...)` and the per-card loop. Returns `issue_ids` unchanged when:

- the input has fewer than 2 elements, or
- `config.parallel_queue_enabled` is `False`, or
- `CardQueue.build()` raises any exception (or returns an empty list).

A `log_warn` is emitted on build failure. There is no other error surface — the queue can never crash a runner.

### Adapter Methods

`BoardAdapter` (in `sortafit/adapters/base.py`) declares three signal-providing methods used by the queue:

| Method | Default | Notes |
|---|---|---|
| `get_card_labels(issue_key) -> list[str]` | abstract | Required on every adapter (also used by [multi-repo routing](multi-repo-routing.md)). |
| `get_card_priority(issue_key) -> str` | `""` | Optional concrete default. Boards without a priority field can omit it. |
| `get_card_created_at(issue_key) -> str` | `""` | Optional concrete default. Returned as an ISO-8601 string; empty values contribute zero age weight. |

All three are implemented by the built-in Jira, Linear, and GitHub Issues adapters.

### `Config` Fields

Fields added to the `Config` dataclass:

```python
config.parallel_queue_enabled       # bool, default False
config.queue_priority_labels        # list[str], default ["priority", "urgent", "p0", "priority:high"]
config.queue_label_weight           # float, default 1000.0
config.queue_priority_field_weight  # float, default 100.0
config.queue_age_weight             # float, default 1.0
config.queue_bounce_penalty         # float, default 50.0
config.queue_verbose_logging        # bool, default False
```

`parallel_queue_enabled` is the master switch; the other queue fields are operator-tunable weights that only take effect when it is on.

## Examples

### Priority Label Beats Everything Else

```bash
PARALLEL_QUEUE_ENABLED=true
QUEUE_PRIORITY_LABELS=priority,urgent,p0,priority:high
```

Lane returns three cards from the adapter:

| Card | Labels | Priority field | Age | Bounces |
|---|---|---|---|---|
| `PROJ-1` | `[]` | `Highest` | 30 days | 0 |
| `PROJ-2` | `[priority:high]` | `Low` | 1 day | 0 |
| `PROJ-3` | `[]` | `Medium` | 5 days | 0 |

After `CardQueue.build()`: `[PROJ-2, PROJ-1, PROJ-3]`. `PROJ-2`'s label match (`+1000`) outranks `PROJ-1`'s `Highest` priority (`+400`), and `PROJ-3` lands last on the `Medium` priority field (`+200`).

### Bounced Cards Drop in Priority

```bash
QUEUE_BOUNCE_PENALTY=50
```

| Card | Priority field | Bounces |
|---|---|---|
| `PROJ-4` | `High` | 0 |
| `PROJ-5` | `High` | 6 |

`PROJ-4` scores `+300`; `PROJ-5` scores `+300 − 300 = 0`. Order: `[PROJ-4, PROJ-5]`. Cards that have been bounced repeatedly drift to the back of the queue, freeing the worker pool for fresh work.

### Tuning Weights with Verbose Logging

Turn on per-card events to see the breakdown:

```bash
PARALLEL_QUEUE_ENABLED=true
QUEUE_VERBOSE_LOGGING=true
EVENT_LOGGING=on
```

Then watch:

```bash
tail -f .sorta/events.jsonl | grep queue_card_scored
```

Use the emitted `score`, `priority`, `bounce_count`, `label_match`, `age_days`, and `priority_rank` fields to back out which axis is dominating and adjust `QUEUE_*_WEIGHT` until the order matches your team's intent.

### Queue Disabled (Default)

```bash
PARALLEL_QUEUE_ENABLED=false   # or unset
```

`config.parallel_queue_enabled` is `False`. `BaseRunner._maybe_reorder()` returns the adapter list as-is. No exception, no behavior change versus running without the queue.

## Related Configuration

| Variable | Default | See |
|---|---|---|
| `MAX_CARDS_<runner>` | per-runner | Batch size; the queue reorders one batch at a time. |
| `EVENT_LOGGING` | `on` | Must be `on` for `queue_built` and `queue_card_scored` events to land on disk. |
| `MAX_CONCURRENT_CARDS` | `1` | The queue's companion: orders the cards that the parallel processor then dispatches. |

## Related Features

- [Parallel Card Processing](parallel-card-processing.md) — concurrency layer; the queue feeds it priority order.
- [Event Logging](event-logging.md) — `queue_built` / `queue_card_scored` schemas.
- [Board Adapters](board-adapters.md) — the `get_card_priority`, `get_card_labels`, and `get_card_created_at` methods.
- [Multi-Repo Routing](multi-repo-routing.md) — also consumes `get_card_labels`.
