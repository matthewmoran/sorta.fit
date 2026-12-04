# Event Logging

## Overview

Sorta.Fit writes structured JSON events to an append-only log while it runs. Every significant action (cycle and runner lifecycle, card outcomes, transitions, Claude runs, PR operations, guardrail blocks) becomes one machine-readable event. The log is used for debugging and auditing, by the [local dashboard](local-dashboard.md), and by the optional [team server](team-dashboard.md).

Events go to `.sorta/events.jsonl` in the sorta.fit folder (`config.sorta_root`), in [JSON Lines](https://jsonlines.org/) format: one JSON object per line. `.sorta/` is gitignored, so event logs are never committed.

The logger is `log_event()` in `sortafit/events.py`.

## Usage

### Configuration

Event logging is on by default. To turn it off, set this in `.env`:

```bash
EVENT_LOGGING=off
```

Any value other than `on` turns it off. When it is off, `log_event()` returns immediately: nothing is written, no directories are created, and nothing is forwarded to the team server. `.sorta/failures.log` (see [Failure log](#failure-log)) is turned off by the same setting.

### Viewing events

The local dashboard (`python dashboard.py`, or `python -m sortafit --dashboard`, then open `http://localhost:3456/dashboard`) has an **Events** tab that lists events with filters for runner, card key, outcome and time. The Runner Dashboard panel in the setup wizard lists the 20 most recent events. Both read the log through `POST /api/events` and `POST /api/dashboard` in `sortafit/setup/server.py`.

From the command line, the log is plain JSONL. These Python one-liners work the same in bash, zsh, cmd and PowerShell. Run them from the sorta.fit folder.

```bash
# Last 20 events
python -c "import sys; sys.stdout.writelines(open('.sorta/events.jsonl', encoding='utf-8').readlines()[-20:])"

# Pretty-print the most recent event
python -c "import json; print(json.dumps(json.loads(open('.sorta/events.jsonl', encoding='utf-8').readlines()[-1]), indent=2))"

# All events of one type
python -c "import json, sys; [print(line, end='') for line in open('.sorta/events.jsonl', encoding='utf-8') if json.loads(line)['event'] == sys.argv[1]]" card_processed

# All events for one card
python -c "import json, sys; [print(line, end='') for line in open('.sorta/events.jsonl', encoding='utf-8') if json.loads(line).get('data', {}).get('card_key') == sys.argv[1]]" SF-42
```

`tail -20 .sorta/events.jsonl` (macOS/Linux) and `Get-Content .sorta\events.jsonl -Tail 20` (PowerShell) also work for a quick look.

### Correlation with cycle IDs

Each polling cycle gets an id of the form `<pid>-<unix_timestamp>`. `run_loop()` in `sortafit/loop.py` stores it on `config.current_cycle_id` while the cycle runs and clears it afterwards, and `log_event()` adds it to every event emitted in between: cycle, runner, card, Claude and PR events alike. To trace one cycle:

```bash
python -c "import json, sys; [print(line, end='') for line in open('.sorta/events.jsonl', encoding='utf-8') if json.loads(line).get('cycle_id') == sys.argv[1]]" 12345-1712678400
```

Events emitted outside a cycle (the startup events, `sortafit prompt-rollback`) have no `cycle_id`.

## API

### `log_event`

Appends one event to `.sorta/events.jsonl`.

```python
from sortafit.events import log_event

log_event("pr_opened", config, runner_name="code", card_key="SF-42", pr_url=pr_url)
```

**Parameters:**

| Parameter | Description |
|-----------|-------------|
| `event_type` | Required. The event name, for example `runner_started` or `card_processed`. |
| `config` | Required. The loaded `Config`. Supplies `sorta_root`, `event_logging`, `machine_id`, `dry_run` and `current_cycle_id`. |
| `runner_name` | Optional. Written as the top-level `runner` field. Defaults to `unknown`. |
| `cycle_id` | Optional. Defaults to `config.current_cycle_id`, so events emitted during a cycle carry its id without passing it. An explicit value wins. |
| `**data` | Optional keyword fields. They go into the event's `data` object, converted to strings. |

**Behavior:**

- Creates `<sorta_root>/.sorta/` if needed and appends one line, under a process-wide lock so parallel card workers never interleave lines.
- Returns immediately when `EVENT_LOGGING` is not `on`.
- Adds `"dry_run": "true"` to `data` when `DRY_RUN` is on.
- Forwards the same entry to the [team server](team-dashboard.md) uploader (`sortafit/team_event_uploader.py`) when one is configured.
- Never raises: a failed write is ignored and the runner carries on.
- Prints nothing to stdout or stderr.

### Event schema

```json
{
  "timestamp": "2026-04-09T14:32:01.123456Z",
  "event": "card_processed",
  "runner": "refine",
  "machine_id": "a1b2c3d4e5f6a7b8c9d0e1f2a3b4c5d6",
  "cycle_id": "12345-1712678400",
  "data": {
    "card_key": "SF-42",
    "outcome": "success"
  }
}
```

| Field | Type | Always present | Description |
|-------|------|----------------|-------------|
| `timestamp` | string | Yes | ISO 8601 UTC timestamp with a `Z` suffix |
| `event` | string | Yes | Event type |
| `runner` | string | Yes | Runner name, `loop` for cycle and startup events, `unknown` when the caller passed none |
| `machine_id` | string | Yes | Anonymous id for this machine: 32 hex characters from `sortafit/machine_id.py`, stored in `~/.sorta/machine-id`. Empty if the `Config` was built without `load_config()`, as in tests. |
| `cycle_id` | string | During a cycle | The polling cycle that emitted the event |
| `data` | object | When there are fields | Event-specific fields. All values are strings. |

## Event types

### Startup events

Emitted once by `run_loop()` each time the loop starts (not in `--validate` mode):

| Event | Data fields | Description |
|-------|-------------|-------------|
| `auth_mode_selected` | `auth_mode` | `api_key` when [BYOK](byok-api-key.md) is configured in `.env`, otherwise `subscription` |
| `byok_enabled` | -- | The configured `ANTHROPIC_API_KEY` will be used: it passed the startup check, or the check was inconclusive (network error, 429, 5xx) and the loop continued with a warning |

### Cycle events

Emitted by `run_loop()` in `sortafit/loop.py`, with `runner` set to `loop`:

| Event | Data fields | Description |
|-------|-------------|-------------|
| `cycle_started` | -- | A polling cycle starts, after the lock is taken and the GitHub App token is refreshed |
| `cycle_completed` | `outcome` (only when the cycle ended early) | The cycle finished. `outcome` is `rate_limited` when Claude hit a rate limit and the remaining runners were skipped, or `auth_failed` when GitHub App auth is configured but the token could not be refreshed. In the `auth_failed` case no runner ran and there is no `cycle_started` event. |

### Runner lifecycle events

Emitted by `BaseRunner.run()` in `sortafit/runners/base.py` for every runner:

| Event | Data fields | Description |
|-------|-------------|-------------|
| `runner_started` | -- | The runner starts checking its lane |
| `runner_completed` | `cards_processed` | The runner finished; number of cards that succeeded |

### Card events

| Event | Emitted by | Data fields | Description |
|-------|-----------|-------------|-------------|
| `card_processed` | `BaseRunner` | `card_key`, `outcome`, (`failure_category`, `failure_detail`) | One per card the runner looked at. `outcome` is `success`, `skipped` or `failed`. A failed card may carry a [`failure_category`](failure-classification.md) and the first 500 characters of `failure_detail`. |
| `card_transitioned` | `runner_transition()` in `sortafit/runner_lib.py` | `card_key`, `target_status`, `transition_configured` | The card was moved, or would have been. `transition_configured` is `false` when no `RUNNER_*_TO` lane or `TRANSITION_TO_<id>` mapping exists, in which case the card stays where it is. |
| `card_transition_failed` | `runner_transition()` | `card_key`, `target_status`, `error` | The board rejected the transition. The card is then reported as failed. |

### Claude events

Emitted around every Claude run in the polling loop: by `BaseRunner._render_and_run_claude()`, by the code runner's smart-retry path, and by `run_claude_safe()` in `sortafit/runner_lib.py` when it is given a `config`:

| Event | Data fields | Description |
|-------|-------------|-------------|
| `claude_started` | -- | A Claude Code run starts |
| `claude_completed` | `duration_s`, `exit_code` | The run finished. Exit code 0 is success, 1 failure (including a timeout), 2 rate limited, 3 a non-progress abort. |
| `claude_usage` | `card_key` (when known), `model`, `input_tokens`, `output_tokens`, `cache_creation_tokens`, `cache_read_tokens`, `cost_usd` | Token usage and estimated USD cost of a successful run. Only in [BYOK mode](byok-usage-tracking.md) with `BYOK_USAGE_TRACKING_ENABLED` on (the default). Subscription mode emits none. |
| `byok_budget_alert` | `period`, `spent_usd`, `limit_usd`, `pct_used`, `alert_threshold_pct` | Emitted at most once per calendar month when BYOK spend crosses [`BYOK_BUDGET_ALERT_PCT`](byok-usage-tracking.md#configuration). Deduplicated through `.sorta/byok-budget-state.json`. |

### Domain events

| Event | Emitted by | Data fields | Description |
|-------|-----------|-------------|-------------|
| `pr_opened` | code, documenter | `card_key`, `pr_url` | A pull request was created |
| `pr_updated` | code | `card_key`, `pr_url` | An existing PR got a rework push |
| `pr_merged` | merge | `card_key`, `pr_url`, `merge_strategy` | A pull request was merged |
| `bounce_triggered` | bounce | `card_key`, `bounce_count`, `failure_category` | The card went back for rework; `failure_category` says [why](failure-classification.md) |
| `bounce_escalated` | bounce | `card_key`, `bounce_count`, `max_bounces`, `failure_category` | The card hit its bounce limit and was escalated to a human |
| `smart_retry` | code | `card_key`, `category` | A bounced card is being reworked with the category-specific retry prompt |
| `diff_size_exceeded` | code, documenter | `card_key`, `files_changed`, `lines_changed`, `max_files`, `max_lines` | The branch exceeded the [diff size limits](diff-size-limits.md); nothing was pushed |
| `protected_paths_violated` | code, documenter | `card_key`, `violations`, `files` | The branch changed a file matching `GIT_PROTECTED_PATHS`; nothing was pushed |
| `dep_chain_retargeted` | merge | `child_pr`, `old_base`, `new_base` | After a merge, a dependent PR was retargeted to the base branch ([dependency detection](dependency-detection.md)) |
| `prompt_snapshot` | every runner (via `BaseRunner`) | `hash`, `version` | A new [prompt version](prompt-versioning.md) was saved because the template changed. The runner name is in `runner`. |
| `prompt_rollback` | `sortafit prompt-rollback` | `version` | A prompt was [rolled back](prompt-versioning.md) to an earlier version |

### Feature events

These features emit their own events. Their pages list the fields.

| Events | Module | Docs |
|--------|--------|------|
| `approval_requested`, `approval_pending`, `approval_approved`, `approval_rejected` | `sortafit/approval_gate.py` | [Approval Gates](approval-gates.md) |
| `dep_blocked`, `dep_resolved`, `dep_chain_branched` | `sortafit/deps.py` | [Dependency Detection](dependency-detection.md) |
| `conflict_detected`, `conflict_check_passed` | `sortafit/conflict.py` | [Implicit Conflict Detection](implicit-conflict-detection.md) |
| `cards_serialized_for_conflict` | `sortafit/concurrency.py` | [Parallel Card Processing](parallel-card-processing.md) |
| `queue_built`, `queue_card_scored` | `sortafit/queue.py` | [Parallel Queue](parallel-queue.md) |
| `team_config_sync_started`, `team_config_sync_completed`, `team_config_sync_failed` | `sortafit/cloud_config_sync.py` | [Team Config Sync](team-config-sync.md) |

## Failure log

When a card fails with a failure category or detail, `log_failure()` in `sortafit/events.py` also appends a human-readable block to `.sorta/failures.log`: a header line with the timestamp, runner, card key and category, followed by the indented detail (Claude's error output, the guardrail message, the setup error). It is meant for a quick `grep` without opening the board. It follows the same `EVENT_LOGGING` switch.

## Examples

### Typical event sequence

One cycle in which the refine runner refines one card:

```
cycle_started                 (runner: loop)
  runner_started              (runner: refine)
    claude_started
    claude_completed          (exit_code: 0)
    card_transitioned         (card_key: SF-42, transition_configured: true)
    card_processed            (card_key: SF-42, outcome: success)
  runner_completed            (cards_processed: 1)
cycle_completed               (runner: loop)
```

`card_transitioned` comes before `card_processed` because the runner moves the card inside `process_card()`, and `BaseRunner` records the outcome after `process_card()` returns.

### Events in a custom runner

A runner that extends `BaseRunner` gets `runner_started`, `card_processed`, `runner_completed`, the Claude events and `card_transitioned` without extra code. `process_card()` only has to return `"success"`, `"skipped"` or `"failed"`; to attach a failure category to the `card_processed` event, set `self._last_failure_category` (and optionally `self._last_failure_detail`) before returning `"failed"`. Emit domain events yourself:

```python
from sortafit.events import log_event

class MyRunner(BaseRunner):
    name = "myrunner"

    def process_card(self, issue_key: str) -> str:
        ...
        log_event("my_thing_done", self.config, runner_name=self.name,
                  card_key=issue_key, detail="...")
        return "success"
```

Keep event names snake_case and add new events to this page. See [Writing New Runners](../writing-runners.md) for the rest of the runner API.

### File location and tests

The log is always `<sorta_root>/.sorta/events.jsonl`. Tests build a `Config` with `sorta_root` set to a temporary directory, so their events never touch the real log. `tests/unit/test_events.py` and `tests/integration/test_event_logging.py` cover the logger.

### Commands that do not log

`sortafit release-notes` runs outside the polling loop and calls `run_claude()` directly, so it emits no events. `sortafit approve` and `sortafit reject` record the decision in `.sorta/approvals/`; the matching `approval_approved` or `approval_rejected` event is emitted by the runner when it next reads that decision.
