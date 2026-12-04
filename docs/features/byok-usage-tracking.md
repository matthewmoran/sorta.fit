# BYOK Usage and Cost Tracking

Bring-Your-Own-Key (BYOK) lets an installation authenticate the Claude CLI with an Anthropic API key instead of a Claude Code subscription. When BYOK is active, Sorta.Fit captures token usage and an estimated USD cost for every Claude run, writes them to the [event log](event-logging.md) as `claude_usage` events, and rolls them up in the [local dashboard](local-dashboard.md). An optional soft monthly budget emits a one-shot `byok_budget_alert` event when spend crosses a configurable percentage of the limit, and sends the same alert to [Slack](slack-notifications.md) and [Microsoft Teams](teams-notifications.md) when a webhook is configured.

Usage tracking is on by default whenever BYOK is active and can be switched off with `BYOK_USAGE_TRACKING_ENABLED=false`. Subscription mode (no API key in `.env`) skips usage tracking entirely — per-token rates are meaningless when the user pays a flat-rate subscription.

> Hard-cap budget enforcement (blocking runs once a limit is hit) is **out of scope** for this feature. It is tracked separately under ENT-10. The budget covered here is observability-only.

## Overview

The pipeline has five collaborating pieces:

| Component | File | Responsibility |
|-----------|------|----------------|
| **Stream parser** | `sortafit/claude.py` | Reads the final `result` event from the Claude CLI's stream-json output, captures `usage`, `model`, and `total_cost_usd`, exposes them via `get_last_usage()` |
| **Pricing table** | `sortafit/pricing.py` | Per-million-token USD rates for Claude model families; `estimate_cost()` prefers the CLI's reported cost and falls back to the table |
| **Event emitter** | `sortafit/runner_lib.py` (`emit_claude_usage`) | Called after every successful Claude run from `run_claude_safe`, `BaseRunner._render_and_run_claude`, and `CodeRunner._render_and_run_claude_retry`; gated on `byok_usage_tracking_enabled` + `is_byok_active()` |
| **Budget evaluator** | `sortafit/byok_budget.py` | Sums the current month's `claude_usage` events at the end of each cycle (incrementally — only lines appended since the last cycle are parsed), emits a deduplicated `byok_budget_alert`, and dispatches it through `notifications.notify()` |
| **Dashboard rollup** | `sortafit/setup/server.py` (`_derive_byok_usage_state`, `_handle_byok_usage`) | Aggregates `claude_usage` events into the `/api/byok-usage` payload powering the dashboard's "Usage & Cost" tab |

The `.env` toggles are resolved once at startup by `load_config()`. When `BYOK_USAGE_TRACKING_ENABLED=false`, `byok_usage_tracking_enabled` is `False`; when no budget is set, `byok_budget_usd_monthly` is `0.0`. Every downstream check (event emission, budget evaluation, dashboard endpoint) reads those two fields and short-circuits accordingly.

### Key design points

- **Subscription mode is silent.** `is_byok_active()` returns `False` when `config.anthropic_api_key` (the `.env` value) is empty, and the emitter no-ops. A key exported only in the parent shell does **not** count: `run_claude` strips it from the Claude subprocess, so the CLI bills the subscription and recording per-token costs would produce phantom spend and budget alerts. An install without BYOK produces zero `claude_usage` events.
- **Centralised toggles.** Runners, the dashboard endpoint, and the budget evaluator all read `config.byok_usage_tracking_enabled` and `config.byok_budget_usd_monthly`, resolved once at startup.
- **Stable on-disk representation.** Cost values are rounded to 4 decimal places and stringified before being written to `events.jsonl` (per the [event logging](event-logging.md) string-only convention). Aggregation parses them back to floats.
- **No new pip dependencies.** Everything uses the standard library (`decimal.Decimal` for cost arithmetic to avoid float drift, `http.server` for the API endpoint).

## Configuration

All BYOK-related settings live in `.env`. Invalid numeric values fall back to their defaults (and out-of-range values are clamped), so a malformed `BYOK_*` value will not crash startup.

| Variable | Default | Description |
|----------|---------|-------------|
| `ANTHROPIC_API_KEY` | _(unset)_ | When set, BYOK is active. Token usage and cost are captured. BYOK is opt-in via `.env`: when the `.env` value is empty, a key exported only in the parent shell is stripped from the Claude subprocess environment so it never silently switches the CLI to API billing. |
| `BYOK_USAGE_TRACKING_ENABLED` | `true` | When `true` and BYOK is active, each Claude run emits a `claude_usage` event. Set to `false` to opt out without dropping the API key. |
| `BYOK_BUDGET_USD_MONTHLY` | `0` | Soft monthly USD budget. `0` disables alerting. Must be ≥ 0. |
| `BYOK_BUDGET_ALERT_PCT` | `80` | Percent of the monthly budget at which to emit a `byok_budget_alert`. Clamped to `0..100`. Set to `0` to disable alerts even when a budget is set. |

Example `.env` snippet:

```bash
# BYOK — Claude API key
ANTHROPIC_API_KEY=your-anthropic-api-key-here

# Optional — usage and cost tracking
BYOK_USAGE_TRACKING_ENABLED=true
BYOK_BUDGET_USD_MONTHLY=200
BYOK_BUDGET_ALERT_PCT=80
```

The setup wizard exposes both budget fields in the BYOK section when an API key is configured.

## Event Schema

### `claude_usage`

Emitted by `emit_claude_usage()` after every successful Claude run (rc == 0) when BYOK is active and usage tracking is enabled. All `data` fields are strings (per the [event logging](event-logging.md) contract).

| Field | Description |
|-------|-------------|
| `runner_name` | Name of the runner that invoked Claude |
| `cycle_id` | Polling-cycle id from `config.current_cycle_id` (set by `loop.run_loop()`) |
| `card_key` | Card key the run was associated with. Omitted when the call has no card scope (e.g. early helper calls). |
| `model` | Model id reported by the CLI (e.g. `claude-sonnet-4-6`). `"unknown"` when the CLI's `result` event did not include a top-level `model` (current CLI builds may omit it; the cost then comes from `total_cost_usd`, or is recorded as `0` if that is missing too). |
| `input_tokens` | Input token count (integer, stringified) |
| `output_tokens` | Output token count |
| `cache_creation_tokens` | Tokens billed at the cache-write rate |
| `cache_read_tokens` | Tokens billed at the cache-read rate |
| `cost_usd` | Estimated USD cost, rounded to 4 decimal places (e.g. `"0.0124"`) |

When the Claude CLI's `result` event includes `total_cost_usd`, that value is used directly; otherwise the cost is computed from the pricing table.

### `byok_budget_alert`

Emitted at most once per calendar month by `evaluate_budget()` (called at the end of each polling cycle in `loop.py`). Deduplicated via `<sorta_root>/.sorta/byok-budget-state.json`, which records `{"last_alert_period": "YYYY-MM"}`.

| Field | Description |
|-------|-------------|
| `runner_name` | Always `"loop"` — the alert comes from the polling loop, not a runner |
| `period` | Calendar month bucket (`YYYY-MM`, UTC) |
| `spent_usd` | Total spend for the period (rounded to 4 decimals) |
| `limit_usd` | Configured monthly limit (`BYOK_BUDGET_USD_MONTHLY`) |
| `pct_used` | `spent_usd / limit_usd * 100`, rounded to 2 decimals |
| `alert_threshold_pct` | The threshold percentage that triggered the alert (`BYOK_BUDGET_ALERT_PCT`) |

The alert fires once per period — subsequent cycles in the same month do not re-emit. An in-process guard also prevents a repeat when the state file cannot be written.

The same fields are dispatched through `notifications.notify(config, "byok_budget_alert", ...)`, so the alert reaches Slack (`SLACK_WEBHOOK_URL`) and/or Teams (`TEAMS_WEBHOOK_URL`) when configured. Each backend re-renders the values from parsed numbers and a strict `YYYY-MM` period (see `budget_alert_parts()` in `sortafit/notifications/slack.py`), so nothing is echoed verbatim. Example Slack text:

```
[loop] BYOK budget alert for 2026-05: $85.12 of $100.00 monthly budget spent (85.12% used, alert threshold 80%)
```

Notification failures are logged and never block the cycle; the period is recorded as alerted before the webhook call so a slow or failing webhook cannot cause a second alert.

## Pricing Table

`sortafit/pricing.py` ships an in-source per-million-token rate table (USD) taken from Anthropic's public model pricing table as of 2026-11 (`UPDATED = "2026-12-03"`):

| Prefix | Input | Output | Cache read |
|--------|------:|-------:|-----------:|
| `claude-fable-5-2` | 8 | 40 | 0.20 |
| `claude-fable-5-1`, `claude-fable-5` | 10 | 50 | 1.00 |
| `claude-mythos-5-2` | 8 | 40 | 0.80 |
| `claude-mythos-5-1`, `claude-mythos-5` | 10 | 50 | 1.00 |
| `claude-opus-5-5` | 4 | 20 | 0.20 |
| `claude-opus-5`, `claude-opus-4-8`, `claude-opus-4-7`, `claude-opus-4-6`, `claude-opus-4-5` | 5 | 25 | 0.50 |
| `claude-opus-4` (Opus 4.0 / 4.1) | 15 | 75 | 1.50 |
| `claude-sonnet-5-5` | 2 | 10 | 0.10 |
| `claude-sonnet-5` | 2 | 10 | 0.20 |
| `claude-sonnet-4-6`, `claude-sonnet-4-5`, `claude-sonnet-4` | 3 | 15 | 0.30 |
| `claude-haiku-5-5` | 0.10 | 0.50 | 0.01 |
| `claude-haiku-4-5`, `claude-haiku-4` | 1 | 5 | 0.10 |
| Claude 3.x (`claude-3-7-sonnet`, `claude-3-5-sonnet`, `claude-3-5-haiku`, `claude-3-opus`, `claude-3-haiku`) | unchanged | | |

Each entry records four rates: `input`, `output`, `cache_creation`, and `cache_read`. Cache writes are priced at **1.25× input** (5-minute TTL) and cache reads at **0.1× input** unless a model publishes its own cache-read rate (the explicit values above). The Claude 3.x rows keep their published cache rates verbatim.

Haiku 5.5 bills 0.10 / 0.50 for prompts up to 100K tokens and 0.50 / 2.50 beyond; the table uses the base tier because it only produces estimates — the CLI's `total_cost_usd` wins whenever it is present.

Lookup lowercases the model id and matches the **longest pricing-table prefix**, so version-specific rows override family rows (`claude-opus-4-6` → 5/25, not the 15/75 `claude-opus-4` row) and dated ids like `claude-sonnet-4-5-20250929` resolve without per-date entries. Unknown models — including a missing, `None`, or `"unknown"` model id — log a single `log_warn` per process and `estimate_cost()` returns `0.0`; the cycle continues.

The table is intentionally code-resident: model prices change rarely and ship with releases. The `UPDATED` constant at the top of `pricing.py` records when the rates were last refreshed; bump it when Anthropic revises their public pricing.

## API

### `sortafit.claude.get_last_usage()`

Returns the parsed token usage from the most recent `run_claude()` call.

```python
from sortafit.claude import get_last_usage

usage = get_last_usage()
# {
#   "model": "claude-3-5-sonnet-20241022",
#   "input_tokens": 1234,
#   "output_tokens": 567,
#   "cache_creation_tokens": 0,
#   "cache_read_tokens": 4096,
#   "total_cost_usd": 0.0123,  # may be None when CLI does not surface it
# }
```

Returns `None` when the last run produced no parseable `result` event (for example, the CLI errored before emitting one). Module-level state is reset at the top of every `run_claude()` call so a failed run cannot leak stale data into the next caller.

### `sortafit.pricing.estimate_cost(model, usage)`

Estimates the USD cost of a single Claude run.

```python
from sortafit.pricing import estimate_cost

cost = estimate_cost("claude-3-5-sonnet-20241022", usage)
```

Resolution order:

1. If `usage["total_cost_usd"]` is not `None`, that value is returned (the CLI is the source of truth when it provides one).
2. Otherwise, take the model from the `model` argument (falling back to `usage["model"]`), look up rates by longest matching prefix and compute `(input * input_rate + output * output_rate + cache_creation * cache_creation_rate + cache_read * cache_read_rate) / 1_000_000` using `decimal.Decimal` to avoid float drift.
3. Unknown, missing, `None`, or `"unknown"` models return `0.0` and emit a one-time `log_warn`. Missing or malformed token counts count as `0`, and a non-dict `usage` returns `0.0` — the function never raises.

Returns a `float` rounded to 6 decimal places.

### `sortafit.pricing.is_byok_active(config=None)`

Returns `True` when BYOK should be considered active for the current run.

```python
from sortafit.pricing import is_byok_active

if is_byok_active(config):
    ...
```

True only when `config.anthropic_api_key` (loaded from `.env`) is non-empty; `None` or a config without a key returns `False`. A shell-exported `ANTHROPIC_API_KEY` is deliberately ignored because `run_claude` strips it from the Claude subprocess (the CLI then bills the subscription). This is the gate the `claude_usage` emitter checks.

### `sortafit.pricing.format_cost(cost)`

Formats a USD cost as a stable 4-decimal string suitable for `log_event()`.

```python
from sortafit.pricing import format_cost

format_cost(0.123456)  # "0.1235"
format_cost(None)      # "0.0000"
```

### `sortafit.runner_lib.emit_claude_usage(config, runner_name, card_key="")`

Emits a `claude_usage` event after a successful Claude run. Called from three sites:

- `run_claude_safe()` (the most common path)
- `BaseRunner._render_and_run_claude()` (used by every runner subclass)
- `CodeRunner._render_and_run_claude_retry()` (the smart-retry path)

No-ops when any of the following is true:

- `config` is `None`
- `config.byok_usage_tracking_enabled` is `False` (`BYOK_USAGE_TRACKING_ENABLED=false` in .env)
- `is_byok_active(config)` is `False` (subscription mode)
- `get_last_usage()` returns `None` (the run did not produce a parseable `result` event)

When `card_key` is empty it is omitted from the event entirely so unscoped calls do not pollute the `cost_per_card` rollup.

### `sortafit.byok_budget.evaluate_budget(config, now=None)`

Evaluates the current month's spend against the configured budget and, when the threshold is crossed, emits a single `byok_budget_alert` event and sends it through `notifications.notify()` (Slack / Teams).

```python
from sortafit.byok_budget import evaluate_budget

evaluate_budget(config)  # called at the end of each cycle in loop.py
```

Returns `True` when an alert was emitted, `False` otherwise. No-ops when:

- `byok_budget_usd_monthly` is `0` (alerts disabled)
- `byok_budget_alert_pct` is non-positive
- Current spend has not crossed `limit * pct / 100`
- An alert has already been emitted for the current period

Spend is tracked incrementally: the evaluator keeps a per-file byte offset and per-month totals in memory, parses only complete lines appended since the previous cycle, and rescans from the top if `events.jsonl` shrinks or is replaced. A process therefore reads the whole file once at startup and only the new tail afterwards.

The deduplication state is persisted in `<sorta_root>/.sorta/byok-budget-state.json`. Hard-cap behaviour (blocking new runs) is **not** part of this evaluator — see ENT-10.

### `sortafit.byok_budget.compute_period_spend(sorta_root, period)`

Pure full-file read of `claude_usage` events for a `YYYY-MM` period (independent of the evaluator's incremental cache).

```python
from sortafit.byok_budget import compute_period_spend

spent = compute_period_spend(config.sorta_root, "2026-05")
```

Returns the total USD cost as a `float`. Malformed cost strings count as `0.0` rather than raising.

### `POST /api/byok-usage`

Returns BYOK cost rollups for the dashboard. Registered in `API_ROUTES` in `sortafit/setup/server.py`.

**Request body:** `{}` (no parameters)

**Response when usage tracking is enabled:**

```json
{
  "success": true,
  "total_spend_usd": 12.3456,
  "cost_per_card": [
    {"card_key": "SF-42", "cost_usd": 4.1234},
    {"card_key": "SF-43", "cost_usd": 2.8901}
  ],
  "cost_per_runner": {
    "code": 8.1234,
    "review": 3.5678,
    "refine": 0.6544
  },
  "daily_totals": [
    {"date": "2026-04-07", "cost_usd": 0.0},
    {"date": "2026-04-08", "cost_usd": 1.2345},
    "..."
  ],
  "weekly_totals": [
    {"week": "2026-W14", "cost_usd": 4.5678},
    {"week": "2026-W15", "cost_usd": 7.7778}
  ],
  "budget": {
    "limit_usd": 200.0,
    "period": "monthly",
    "spent_usd": 87.4321,
    "pct_used": 43.72,
    "alert_threshold_pct": 80,
    "alert_state": "ok"
  }
}
```

| Field | Description |
|-------|-------------|
| `total_spend_usd` | Sum of every `claude_usage` event's `cost_usd` in the scanned window |
| `cost_per_card` | List of `{card_key, cost_usd}` sorted descending by cost. Events without `card_key` are excluded but still counted in the runner total. |
| `cost_per_runner` | Map from runner name to total cost |
| `daily_totals` | Last 30 days bucketed by `YYYY-MM-DD` (UTC). Days with no spend appear with `cost_usd: 0`. |
| `weekly_totals` | Last 12 ISO weeks bucketed by `YYYY-Www` |
| `budget.limit_usd` | Configured monthly limit (`BYOK_BUDGET_USD_MONTHLY`) |
| `budget.spent_usd` | Spend for the current calendar month (UTC) |
| `budget.pct_used` | `spent_usd / limit_usd * 100`, rounded to 2 decimals; `0.0` when `limit_usd` is `0` |
| `budget.alert_threshold_pct` | Configured alert percentage (`BYOK_BUDGET_ALERT_PCT`) |
| `budget.alert_state` | One of: `disabled` (no limit configured), `ok`, `approaching` (≥ threshold), `over_budget` (≥ 100 %) |

**Response when usage tracking is disabled:**

```json
{"success": false, "error": "BYOK usage tracking is disabled (BYOK_USAGE_TRACKING_ENABLED=false)"}
```

Status: `403`. The dashboard's `Usage & Cost` tab probes this endpoint at load time and stays hidden when the response is 403, so installs that opted out never see the tab.

The handler reads up to the last 5,000 lines of `events.jsonl` via `_tail_jsonl` to bound memory.

### Pure derive function

`_derive_byok_usage_state(events, config)` is the pure function behind the endpoint — no I/O, fully testable from a list of event dicts and a `Config`. It returns the same shape as the API response (minus `success`).

## Dashboard

The dashboard's **Usage & Cost** tab in `setup/dashboard.html` (alongside `Analytics`, `Events`, and `Raw Logs`) renders the `/api/byok-usage` payload. The tab is hidden by default and only appears when the endpoint returns 200; a 403 response (usage tracking disabled) keeps it hidden.

Refresh cadence matches the other dashboard tabs (the tab content is fetched on activation; the global polling does not re-fetch BYOK data on every tick).

## Enabling and Disabling

Two `.env` settings control BYOK observability:

| Setting | Config attribute | Off value | Effect when off |
|---------|------------------|-----------|-----------------|
| `BYOK_USAGE_TRACKING_ENABLED` | `byok_usage_tracking_enabled` | `false` | No `claude_usage` events; `/api/byok-usage` returns 403 and the dashboard tab stays hidden |
| `BYOK_BUDGET_USD_MONTHLY` | `byok_budget_usd_monthly` | `0` | No `byok_budget_alert` events |

The dashboard endpoint, the runner emitter, and the budget evaluator all read these fields from the loaded `Config`, so no further checks are needed downstream.

The BYOK key itself (`ANTHROPIC_API_KEY`) is opt-in via `.env`. When the `.env` value is empty, the Claude CLI subprocess strips any `ANTHROPIC_API_KEY` inherited from the parent shell so a stray shell export never silently switches the CLI to API billing.

## Examples

### Typical event sequence in BYOK mode

A successful card run on an install with BYOK active produces this slice of `events.jsonl`:

```jsonl
{"event":"claude_started","runner":"code","cycle_id":"12345-1712678400"}
{"event":"claude_completed","runner":"code","cycle_id":"12345-1712678400","data":{"duration_s":"42","exit_code":"0"}}
{"event":"claude_usage","runner":"code","cycle_id":"12345-1712678400","data":{"card_key":"SF-42","model":"claude-3-5-sonnet-20241022","input_tokens":"4520","output_tokens":"1830","cache_creation_tokens":"0","cache_read_tokens":"12288","cost_usd":"0.0512"}}
{"event":"card_processed","runner":"code","data":{"card_key":"SF-42","outcome":"success","runner":"code"}}
```

Note that `claude_usage` is emitted **after** `claude_completed` and only when the run succeeded (rc == 0).

### Subscription mode

An install with no `ANTHROPIC_API_KEY` in `.env` produces no `claude_usage` events at all — even if the key is exported in the shell. `is_byok_active()` returns `False`, the emitter no-ops, and `compute_period_spend()` returns `0.0`. The dashboard's `Usage & Cost` tab still loads (the endpoint returns 200 because usage tracking is enabled by default) but every panel reads zero.

### Usage tracking turned off

With `BYOK_USAGE_TRACKING_ENABLED=false`, the install never emits `claude_usage` events even when BYOK is active, and the `Usage & Cost` tab stays hidden because `/api/byok-usage` returns 403.

### Computing cost manually

```python
from sortafit.pricing import estimate_cost

# When the CLI returned total_cost_usd, that wins:
cost = estimate_cost("claude-3-5-sonnet-20241022", {
    "input_tokens": 1000,
    "output_tokens": 500,
    "cache_creation_tokens": 0,
    "cache_read_tokens": 0,
    "total_cost_usd": 0.0125,
})
# cost == 0.0125

# When total_cost_usd is None, the table is used:
cost = estimate_cost("claude-3-5-sonnet-20241022", {
    "input_tokens": 1000,
    "output_tokens": 500,
    "cache_creation_tokens": 0,
    "cache_read_tokens": 0,
    "total_cost_usd": None,
})
# cost == (1000 * 3.00 + 500 * 15.00) / 1_000_000 == 0.0105
```

### Alert deduplication

`evaluate_budget()` is called at the end of every cycle. Once an alert fires for a given month, the period is recorded in `.sorta/byok-budget-state.json`:

```json
{"last_alert_period": "2026-05"}
```

Subsequent cycles in May 2026 read this file, see the period match, and skip emission. When the calendar rolls over to June, the next cycle that crosses the threshold writes `{"last_alert_period": "2026-06"}` and emits a fresh alert.

## Out of Scope

These belong to ENT-10 (BYOK advanced) and are deliberately not part of usage tracking:

- Hard-cap budget enforcement (blocking new runs once a limit is hit)
- Multiple API keys (per-team or per-runner)
- Automatic key rotation
- Multi-currency support
- Per-team admin dashboards for key management

## Related Documentation

- [Event Logging](event-logging.md) — transport for `claude_usage` and `byok_budget_alert`
- [BYOK — Claude API Key Authentication](byok-api-key.md) — how the API key is configured, validated, and passed to the Claude CLI
- [Local Dashboard](local-dashboard.md) — the SPA that renders the `Usage & Cost` tab
