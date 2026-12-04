# Event Logging

## Overview

Sorta.Fit writes structured JSON events to an append-only log file during runner execution. Every significant automation action -- runner lifecycle, card processing, PR operations, transitions, Claude invocations -- is recorded as a machine-readable event. This provides telemetry for debugging, auditing, and the [local dashboard](local-dashboard.md) which reads from the event log to display real-time run status.

Events are written to `$SORTA_ROOT/.sorta/events.jsonl` in [JSON Lines](https://jsonlines.org/) format (one JSON object per line). The `.sorta/` directory is local and git-ignored -- event logs are never committed to the repository.

## Usage

### Configuration

Event logging is enabled by default. To disable it, set `EVENT_LOGGING=off` in `.env`:

```bash
# Event logging: writes structured JSON events to .sorta/events.jsonl
# Set to "off" to disable event logging entirely (default: on)
EVENT_LOGGING=off
```

When disabled, the `log_event` function returns immediately without creating any files or directories.

### Viewing Events

The [local dashboard](local-dashboard.md) provides a web UI for viewing events. The dashboard status page (Step 7) shows the last 20 events in a collapsible table. The dedicated [runner log viewer](local-dashboard.md#runner-log-viewer) at `/dashboard/logs` provides a full-featured event browser with filtering by runner, card key, outcome, and time range — events are grouped by cycle and paginated for large logs. The `POST /api/events` endpoint returns filtered, paginated events as JSON. For quick command-line access, events are plain JSONL -- read them with any tool that handles newline-delimited JSON:

```bash
# View recent events
tail -20 .sorta/events.jsonl

# Pretty-print the last event
tail -1 .sorta/events.jsonl | node -e "process.stdin.on('data',d=>console.log(JSON.stringify(JSON.parse(d),null,2)))"

# Filter by event type
node -e "
  require('fs').readFileSync('.sorta/events.jsonl','utf8')
    .trim().split('\n')
    .map(JSON.parse)
    .filter(e => e.event === 'card_processed')
    .forEach(e => console.log(JSON.stringify(e)))
"
```

### Correlation with Cycle IDs

Every polling cycle generates a unique cycle id (format: `<pid>-<unix_timestamp>`, stored on `config.current_cycle_id` while the cycle runs) that is included in all events emitted during that cycle -- cycle, runner, card, PR and Claude events alike. Use this to trace the complete history of a single automation run:

```bash
# Find all events from a specific cycle
node -e "
  require('fs').readFileSync('.sorta/events.jsonl','utf8')
    .trim().split('\n')
    .map(JSON.parse)
    .filter(e => e.cycle_id === '12345-1712678400')
    .forEach(e => console.log(JSON.stringify(e)))
"
```

## API

### `log_event`

Appends a single JSON event to the JSONL log file (`sortafit/events.py`).

```python
from sortafit.events import log_event

log_event("card_processed", config, runner_name="refine", card_key="SF-42", outcome="success")
```

**Parameters:**

| Parameter | Description |
|-----------|-------------|
| `event_type` | Required. The event name (e.g., `runner_started`, `card_processed`) |
| `config` | Required. The loaded `Config` (supplies `sorta_root`, `event_logging`, `machine_id`, `dry_run`, `current_cycle_id`) |
| `runner_name` | Optional. Included as the `runner` field (default: `unknown`) |
| `cycle_id` | Optional. Included as `cycle_id`. When omitted it defaults to `config.current_cycle_id`, which the polling loop sets for the duration of each cycle and clears afterwards -- so every runner, card and Claude event emitted during a cycle carries that cycle's id without passing it explicitly. An explicit value always wins |
| `**data` | Optional. Keyword fields included (as strings) in the event's `data` object |

**Behavior:**

- Creates `<sorta_root>/.sorta/` if it does not exist
- Serializes with `json.dumps` and appends one line under a process-wide lock, so concurrent parallel-card workers never interleave lines
- Returns immediately when `EVENT_LOGGING` is not `on`
- Adds `"dry_run": "true"` to `data` when `DRY_RUN` is active
- Forwards the same entry to the [team server](team-dashboard.md) uploader when one is configured
- Non-blocking and failure-tolerant -- a write failure never aborts a runner
- Produces no stdout or stderr output

### Event Schema

Every event contains these fields:

```json
{
  "timestamp": "2026-04-09T14:32:01.123Z",
  "event": "card_processed",
  "runner": "refine",
  "machine_id": "a1b2c3d4e5f6a7b8c9d0e1f2a3b4c5d6",
  "cycle_id": "12345-1712678400",
  "data": {
    "card_key": "SF-42",
    "outcome": "success",
    "runner": "refine"
  }
}
```

| Field | Type | Always present | Description |
|-------|------|----------------|-------------|
| `timestamp` | string | Yes | ISO 8601 UTC timestamp |
| `event` | string | Yes | Event type identifier |
| `runner` | string | Yes | Runner name or `"loop"` for cycle events |
| `machine_id` | string | Yes | Anonymous machine identifier for the installation (32-char hex from `sortafit/machine_id.py`, stored in `~/.sorta/machine-id`; may be empty if config was constructed without `load_config()`) |
| `cycle_id` | string | When in a cycle | Correlates events within a single polling cycle (`<pid>-<unix_timestamp>`); present on every event emitted while a cycle is running |
| `data` | object | When key-value pairs provided | Event-specific fields |

## Event Types

### Cycle Events

Emitted by `core/loop.sh`:

| Event | Data fields | Description |
|-------|-------------|-------------|
| `cycle_started` | -- | Emitted at the start of each polling cycle |
| `cycle_completed` | `duration_s` | Emitted when all runners finish; includes elapsed time in seconds |

### Startup Events

Emitted once by the main loop on each startup (outside `--validate` mode):

| Event | Data fields | Description |
|-------|-------------|-------------|
| `auth_mode_selected` | `auth_mode` | Which Claude auth mode this run uses: `api_key` when [BYOK](byok-api-key.md) is configured in `.env`, otherwise `subscription` |
| `byok_enabled` | -- | Emitted when the configured `ANTHROPIC_API_KEY` is used: after it passes the startup check, or when the check was inconclusive (network error, 429, 5xx/529) and the runner continued with a warning |

### Runner Lifecycle Events

Emitted by each runner at the start and end of execution:

| Event | Data fields | Description |
|-------|-------------|-------------|
| `runner_started` | -- | Runner begins processing |
| `runner_completed` | `cards_processed` | Runner finishes; count of successfully processed cards |

### Card Events

| Event | Data fields | Description |
|-------|-------------|-------------|
| `card_processed` | `card_key`, `outcome`, `runner`, (`failure_category`) | Per-card result. Outcome is `success`, `skipped`, or `failed`. When outcome is `failed`, may include a [`failure_category`](failure-classification.md) if classification succeeded. |
| `card_transitioned` | `card_key`, `target_status`, `transition_configured` | Emitted by `runner_transition` when moving a card between lanes |

### Claude Events

Emitted by `run_claude_safe` in `core/runner-lib.sh`:

| Event | Data fields | Description |
|-------|-------------|-------------|
| `claude_started` | -- | Claude Code invocation begins |
| `claude_completed` | `duration_s`, `exit_code` | Invocation finishes with duration and exit code |
| `claude_usage` | `card_key` (optional), `model`, `input_tokens`, `output_tokens`, `cache_creation_tokens`, `cache_read_tokens`, `cost_usd` | Per-run token usage and estimated USD cost. Only emitted in [BYOK mode](byok-usage-tracking.md) with `BYOK_USAGE_TRACKING_ENABLED` on (the default); subscription mode produces no `claude_usage` events. |
| `byok_budget_alert` | `period`, `spent_usd`, `limit_usd`, `pct_used`, `alert_threshold_pct` | Emitted at most once per calendar month when monthly BYOK spend crosses [`BYOK_BUDGET_ALERT_PCT`](byok-usage-tracking.md#configuration). Deduplicated via `.sorta/byok-budget-state.json`. |

### Domain Events

Emitted by specialized runners for significant workflow actions:

| Event | Emitted by | Data fields | Description |
|-------|-----------|-------------|-------------|
| `pr_opened` | code, documenter | `card_key`, `pr_url` | New pull request created |
| `pr_updated` | code | `card_key`, `pr_url` | Existing PR updated (rework push) |
| `pr_merged` | merge | `card_key`, `pr_url`, `merge_strategy` | Pull request merged |
| `bounce_triggered` | bounce | `card_key`, `bounce_count`, `failure_category` | Card bounced back for rework; `failure_category` indicates [why it failed](failure-classification.md) |
| `bounce_escalated` | bounce | `card_key`, `bounce_count`, `max_bounces`, `failure_category` | Card hit max bounce limit; includes final [failure category](failure-classification.md) |
| `diff_size_exceeded` | code, documenter | `card_key`, `files_changed`, `lines_changed`, `max_files`, `max_lines` | PR rejected for exceeding [diff size limits](diff-size-limits.md) |
| `prompt_snapshot` | all runners (via base) | `runner_name`, `hash`, `version` | New [prompt version](prompt-versioning.md) saved (content hash changed since last snapshot) |
| `prompt_rollback` | CLI | `runner_name`, `version` | Prompt [rolled back](prompt-versioning.md) to a previous version |

## Examples

### Typical Event Sequence

A normal cycle processing one card through the refine runner produces this sequence:

```
cycle_started
  runner_started          (runner: refine)
    card_processed        (outcome: success, card_key: SF-42)
    card_transitioned     (card_key: SF-42, transition_configured: true)
  runner_completed        (cards_processed: 1)
cycle_completed           (duration_s: 12)
```

### Adding Events to a Custom Runner

When writing a new runner, follow the standard event pattern:

```bash
RUNNER_NAME="myrunner"
export RUNNER_NAME
CARDS_PROCESSED=0

log_event runner_started

# ... card processing loop ...
  log_event card_processed card_key="$ISSUE_KEY" outcome="success" runner="$RUNNER_NAME"
  CARDS_PROCESSED=$((CARDS_PROCESSED + 1))
# ... end loop ...

log_event runner_completed cards_processed="$CARDS_PROCESSED"
```

Set `RUNNER_NAME` immediately after the `source` block, before any processing. Emit `card_processed` with the appropriate `outcome` value (`success`, `skipped`, or `failed`) for each card. Only increment `CARDS_PROCESSED` on success -- skipped cards are tracked individually via their `card_processed` events but do not count toward the runner's total.

### File Location

The event log is always at `$SORTA_ROOT/.sorta/events.jsonl`. In test environments, `SORTA_ROOT` points to a temporary directory, so event files are naturally isolated.

**Note:** The `release-notes.sh` runner is excluded from event logging because it runs manually outside the polling loop and has no `CYCLE_ID` for correlation. A future card may add standalone event support.
