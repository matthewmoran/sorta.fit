# Parallel Card Processing

## Overview

The `code` and `documenter` runners can process multiple cards concurrently within a single polling cycle, each in its own isolated git worktree. When enabled, a worker pool dispatches up to `MAX_CONCURRENT_CARDS` cards simultaneously and a conflict tracker serializes any two cards predicted to touch overlapping files — so non-conflicting cards run in true parallel while conflict-prone pairs run safely back-to-back.

Parallel processing is off by default (`MAX_CONCURRENT_CARDS=1`), in which case the runner takes the same byte-for-byte sequential path as before. There is zero overhead when concurrency is disabled.

## Usage

### Configuration

Set the concurrency level in `.env`:

```bash
# Number of cards processed in parallel by worktree runners (code, documenter)
# 1 (the default) keeps the sequential path.
MAX_CONCURRENT_CARDS=4
```

| Variable | Type | Default | Description |
|---|---|---|---|
| `MAX_CONCURRENT_CARDS` | int | `1` | Worker pool size for `code` / `documenter` runners. `1` = sequential. Values `<= 0` are coerced to `1`. |

### How It Works

```
poll cycle
  -> code runner.run()
       -> fetch batch of issue_ids from board
       -> if max_concurrent_cards == 1 OR runner does NOT supports_parallel:
            sequential loop (unchanged behavior)
       -> else:
            ThreadPoolExecutor(max_workers=min(N, batch_size))
              for each issue_id (concurrent):
                fetch_card_data    -> resolves issue_key + predicts files
                                       (pre-fetches description/comments
                                        once and stashes them in a per-thread
                                        cache so process_card reuses them)
                wait_and_register  -> atomically: blocks until predicted files
                                       are clear of every in-flight card, then
                                       registers (issue_key, predicted_files);
                                       gives up if the batch hit a rate limit
                process_card       -> existing per-card logic, in its own worktree
                emit card_processed event       (so partial-batch state is
                                                 consistent with the event log
                                                 even if a sibling worker
                                                 raises ClaudeRateLimited)
                release card       -> wakes up any worker waiting on this set
       -> propagate ClaudeRateLimited (stops waiting/pending workers)
```

Predicted files come from parsing the architect plan's `## Relevant Files` block — its path bullets plus the `- Files: a, b, c` contract line — and the refined spec's "Relevant files" Technical Context bullets attached to the card. When prediction returns no recognizable block, the card is treated as "unknown" and serialized conservatively against everything in flight — better safe than racing.

With `CONFLICT_PREVENTION=true` (the default), each card's prediction is widened with its [implicit-conflict footprint](implicit-conflict-detection.md) — paths mentioned in the description, the architect plan's `Files:` line, and the history hook — and the tracker compares predictions glob-aware (`sortafit/runners/*.py` overlaps `sortafit/runners/code.py`). An unknown prediction stays unknown. With `CONFLICT_PREVENTION=false`, only the Relevant Files prediction and exact-path overlap apply.

### Behavior Details

- **Worktree isolation.** Each worker calls `runner_lib.setup_worktree()`, which keys the worktree directory by `issue_key` (e.g. `.worktrees/SF-41`). Concurrent `git worktree add` calls are internally serialized by git's `index.lock`; no application-level lock needed.
- **Sequential identity.** When `MAX_CONCURRENT_CARDS == 1` (or the runner doesn't `supports_parallel`), `BaseRunner.run()` calls `_run_batch_sequential()` — the exact same code path as before. No `ThreadPoolExecutor`, no log prefixing, byte-for-byte identical output.
- **Log attribution.** Worker output is prefixed with the card's `issue_key` (`[SF-41] Implementing: ...`) via a thread-local context. The sequential path leaves the prefix unset.
- **Per-thread Claude state.** `run_claude()` keeps the last run's usage, stderr, rate-limit reset and non-progress blocker in a `threading.local`, so `get_last_usage()` / `get_last_stderr()` / `get_rate_limit_reset()` / `get_last_blocker()` always describe the calling worker's own run. Each card runs entirely on one worker thread.
- **Event logging.** `events.py` uses a module-level `threading.Lock` so `log_event` writes don't interleave under concurrent appends. `card_processed`, `claude_started`, `claude_completed`, `runner_started`, `runner_completed` events all carry the correct `card_key` even when emitted from worker threads. The parallel path emits `card_processed` from the worker right after `process_card` returns, so a card that completes successfully before a sibling worker hits a rate limit still has its event on disk.
- **No double-fetch.** The dispatcher pre-fetches each card's description and comments once to feed the file-overlap predictor, then stashes them in a thread-local cache. The runner's `process_card` reads them via `_get_card_description` / `_get_card_comments` instead of re-issuing adapter calls. With `MAX_CONCURRENT_CARDS=4` and four cards, that's four (not eight) description fetches per batch.
- **Conflict serialization.** When a candidate card overlaps any in-flight card's predicted files, the worker blocks on a condition variable and a single `cards_serialized_for_conflict` event is logged listing the conflicting `card_key`(s) and the overlapping file list.
- **Rate limiting.** A `ClaudeRateLimited` raised by any worker sets a shared stop flag *before* that worker releases its tracker slot. Workers still fetching, or blocked in `wait_and_register` behind another card, then return without running Claude (no outcome, no event — the card stays in its lane for the next cycle); pending futures are cancelled; workers already inside `process_card` complete their current card; and the exception propagates to the loop's existing rate-limit handler.
- **Per-card exceptions.** Anything other than `ClaudeRateLimited` is converted to `_DispatchOutcome("failed", failure_category)` per worker; remaining workers keep running, matching today's `BaseRunner` behavior.
- **Pool capping.** Pool size is `min(max_concurrent_cards, batch_size)` — a 1-card batch with `MAX_CONCURRENT_CARDS=8` spins up just one worker.
- **Rate-limit file races.** `set_rate_limited()` is now idempotent: if a future epoch is already recorded, only later epochs overwrite it. Multiple workers hitting the limit at the same instant won't ping-pong the file.

## Events

A new event type is emitted whenever the conflict detector serializes a card:

```json
{
  "event": "cards_serialized_for_conflict",
  "data": {
    "card_key": "SF-42",
    "conflicting_card_keys": "SF-41",
    "overlapping_files": "sortafit/runners/base.py",
    "reason": "file_overlap"
  }
}
```

`reason` is `"file_overlap"` when both sides have parsed predictions, `"unknown_files"` when the candidate's prediction was `None`.

## API

### `Config.max_concurrent_cards`

Resolved value (after validation and coercion). Read it after `load_config()` to know the effective concurrency level.

### `sortafit.concurrency.ConflictTracker`

In-flight work registry with file-overlap detection.

The safe, atomic operation that concurrent callers should use is
`wait_and_register()` — it blocks until the candidate is clear of every
in-flight entry, then registers it under the same lock so two workers
with overlapping predictions can never both pass the gate.

`ConflictTracker(glob_aware=True)` (what `dispatch_cards` builds when
`CONFLICT_PREVENTION` is on) also treats glob/basename matches as
overlaps via `conflict.files_overlap()`; the default compares exact
paths.

```python
import threading
from sortafit.concurrency import ConflictTracker

tracker = ConflictTracker()
stop = threading.Event()

# Atomic: blocks until clear, then registers. Returns the list of
# conflicts observed on the first check (empty when the card cleared
# immediately). Use that to emit the serialization event. Returns None
# -- without registering -- if ``abort`` is set while waiting.
conflicts = tracker.wait_and_register("SF-41", {"sortafit/config.py"}, abort=stop)
if conflicts is not None:
    try:
        ...  # do the work for SF-41
    finally:
        tracker.release("SF-41")
```

The lower-level primitives `register()`, `release()`, `can_start()`, and
`find_conflicts()` are exposed for inspection and testing. Do **not**
use `register()` + `can_start()` from concurrent callers — there is a
TOCTOU window between the check and the register, which is precisely
what `wait_and_register()` exists to close.

```python
# Inspection (single-threaded use only):
tracker.can_start({"sortafit/runners/base.py"})  # True — disjoint
tracker.can_start({"sortafit/config.py"})        # False — overlap
tracker.can_start(None)                           # False — unknown is conservative
```

### `sortafit.concurrency.dispatch_cards(...)`

Worker-pool driver used by `BaseRunner._run_batch_parallel()`. Most users won't call this directly; opt your runner in by setting `supports_parallel = True` on the class and `BaseRunner.run()` will pick the right path based on `Config.max_concurrent_cards`.

### `sortafit.runner_lib.predict_modified_files(description, comments)`

Best-effort parser for the architect plan's `## Relevant Files` heading and the refined spec's "Relevant files" Technical Context bullets (whether rendered as a markdown heading like `## Relevant Files` or as a parent bullet `- Relevant files:` with sub-bullets nested underneath). The architect's `- Files: a, b, c` contract line is split into its paths with `conflict.parse_files_line()` (it used to yield a bogus path `"Files"` that made every pair of architected cards "overlap"). Returns a `set[str]` of POSIX-normalized paths or `None` when no recognizable block was found.

### `BaseRunner._predict_files(issue_key, description, comments)`

What the dispatcher calls per card: `predict_modified_files()`, plus the `conflict.card_footprint()` union when `CONFLICT_PREVENTION` is on (never for an unknown/`None` prediction). Runners may override it but must keep the contract (`set[str]` or `None`).

## Examples

### Two non-conflicting cards run concurrently

```bash
MAX_CONCURRENT_CARDS=4
RUNNERS_ENABLED=code
```

With two cards in the Agent lane whose architect plans list disjoint file sets, both worktrees are created, both prompts run in parallel, both PRs are opened, and both cards transition. Total elapsed time approximates `max(card1_time, card2_time)` rather than `card1_time + card2_time`.

### Two cards touching the same file serialize

If two cards both predict modifications to `sortafit/runners/base.py`, the second worker waits on the first to release before its `setup_worktree` call. The serialization is logged as `cards_serialized_for_conflict` with `overlapping_files=sortafit/runners/base.py`.

### Architect plan missing → conservative serialization

A card that has not been through the architect runner has no `## Relevant Files` block. `predict_modified_files()` returns `None`. The dispatcher logs `cards_serialized_for_conflict` with `reason=unknown_files` and waits for any in-flight workers to drain before processing the card.

## Related Configuration

| Variable | Default | See |
|---|---|---|
| `RUNNERS_ENABLED` | `refine,code` | Only `code` and `documenter` opt into parallel dispatch. |
| `MAX_CARDS_CODE` / `MAX_CARDS_DOCUMENTER` | `2` / `5` | Batch size; concurrency is capped at this when smaller than `MAX_CONCURRENT_CARDS`. |

## Related Features

- [Parallel Queue](parallel-queue.md) — card scheduler that orders the per-batch list so the highest-priority cards are dispatched first.
- [Implicit Conflict Detection](implicit-conflict-detection.md) — the file footprint (`sortafit/conflict.py`) that `CONFLICT_PREVENTION` adds to each card's prediction, so cards mentioning the same files serialize in the `ConflictTracker` described above.
- [Diff Size Limits](diff-size-limits.md) — another runner output guardrail.
- [Event Logging](event-logging.md) — `cards_serialized_for_conflict` schema.
