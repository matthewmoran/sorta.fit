# Local Dashboard

The local dashboard is a web UI served by the setup wizard's HTTP server on port 3456. It provides real-time monitoring of the Sorta.Fit automation loop: runner status, active cards, cycle outcomes, event history, analytics panels, and a dedicated log viewer for inspecting runner execution logs. The dashboard is built into Step 7 of the setup wizard and also accessible via the standalone `/dashboard` route.

## Overview

Sorta.Fit's setup wizard runs a Python HTTP server (`sortafit/setup/server.py`) on `http://127.0.0.1:3456`. The dashboard extends this server with API endpoints (`/api/dashboard`, `/api/events`, `/api/logs`, `/api/analytics`) that read from the [event log](event-logging.md) (`.sorta/events.jsonl`) and raw runner output (`runner.log`) to provide a real-time view of automation state and historical analytics. The UI renders as an enhanced Step 7 in the setup wizard SPA and as a standalone page at `/dashboard`.

Dashboard state — active runner, cards in progress, cycle outcomes — is computed server-side and delivered as a single JSON payload. The frontend polls every 5 seconds and renders the response without needing to interpret raw events. Analytics (cycle efficiency, runner health, bottleneck detection, rate limit impact, and card journey timelines) are computed by a separate pure function and fetched on a 30-second interval. This keeps the JavaScript simple and the derivation logic testable in Python.

The **runner log viewer** (`/dashboard/logs`) provides a filterable, paginated view of structured event data and raw console output. Events can be filtered by runner, card key, outcome status, and time range, with results grouped by automation cycle for easy tracing.

### Key characteristics

- **Same server, no new dependencies** -- reuses the existing stdlib `http.server` infrastructure (a threaded server, so a slow board discovery never blocks the dashboard poll or Stop Runner); no frameworks or external packages
- **Event-driven** -- reads from the append-only `.sorta/events.jsonl` log; no database or in-memory state
- **Server-side derivation** -- active runner, cards in progress, and cycle summaries are computed in Python and returned as structured JSON
- **Polling-based** -- 5-second `setInterval` matching the existing setup wizard pattern; no SSE or WebSocket
- **Session token auth** -- all API calls require `X-Session-Token`, injected into the page at serve time
- **Dark theme** -- uses the same CSS custom properties as the setup wizard

## Usage

### Accessing the dashboard

Start the setup wizard, then navigate to either location:

```bash
# Start the server
python setup_wizard.py

# Or via entry point (after pip install -e .)
sortafit-setup
```

- **Setup wizard Step 7** -- `http://127.0.0.1:3456/?step=7` (direct link to the dashboard step)
- **Standalone page** -- `http://127.0.0.1:3456/dashboard` (both `/dashboard` and `/dashboard/` are accepted)
- **Log viewer** -- `http://127.0.0.1:3456/dashboard/logs` (opens the dashboard with the Raw Logs tab selected)

All `/dashboard/*` sub-paths serve the same SPA HTML — the JavaScript detects the URL and activates the corresponding view. The `?step=7` URL parameter provides direct access to the dashboard without clicking through all wizard steps, making it practical for day-to-day monitoring.

### What the dashboard shows

The dashboard displays the following information, refreshed automatically every 5 seconds while the runner is active:

| Section | Description |
|---------|-------------|
| **Status bar** | Running/stopped indicator with green or red dot, process ID |
| **Rate-limited banner** | Yellow warning bar when the `.rate-limited` file is present |
| **Active runner** | Name of the currently executing runner with pulsing indicator, or "Idle" between cycles |
| **Last poll time** | Timestamp of the most recent `cycle_started` event, shown as relative time (e.g., "2m ago") |
| **Cards this cycle** | Count and card keys of cards being processed in the current cycle |
| **Last cycle outcome** | Completed or failed status with per-runner card counts |
| **Enabled runners** | Table of configured runners with their from/to lane routing |
| **Recent events** | Collapsible table of the last 20 events (newest first) with time, type, runner, and details |
| **Cycle efficiency** | Percentage of cycles that found work vs. ran idle, with stacked bar chart |
| **Runner health** | Success/fail/skip ratios per runner, average Claude execution time, trend indicators |
| **Bottleneck detection** | Runners ranked by average processing time with failure rates and bar chart |
| **Rate limit impact** | Wall-clock time lost to rate limiting, affected cycle count, and daily breakdown |
| **Card journey search** | Search for a card key to see its full timeline across runner stages with durations |
| **Prompt history** | Per-runner [prompt version](prompt-versioning.md) browser with view overlay |
| **Usage & Cost** (tab) | [BYOK cost rollups](byok-usage-tracking.md): total spend, cost per card, cost per runner, daily/weekly totals, monthly budget. Tab is hidden when `BYOK_USAGE_TRACKING_ENABLED` is off. |
| **Team Analytics** (tab) | Sprint-level KPIs from [team analytics](team-analytics.md): cards per sprint, average cycle time, bounce rate per runner, top failure types, cost per sprint, and a per-sprint trend series. Tab is hidden when `TEAM_ANALYTICS_ENABLED` is off. |

### Controls

The dashboard preserves the start/stop controls from the setup wizard:

- **Start Runner** -- launch the polling loop (shown when stopped). The runner's output goes to `runner.log`; it runs with `PYTHONIOENCODING=utf-8` so Claude output containing emoji or arrows can't crash logging on Windows.
- **Stop Runner** -- terminate the polling loop and wait for it to exit (shown when running)
- **Refresh** -- manually fetch the latest dashboard state
- **View Logs** -- open the log viewer modal

Runner status comes from the launched process handle, not its PID, so a runner that has exited is never reported as running (PIDs are reused on Windows, and an exited child still has one on POSIX).

### Authentication and security

The session token is injected into the HTML via a `<meta name="session-token">` tag, which the page's JavaScript reads. All `POST /api/*` calls require this token in the `X-Session-Token` header. This happens automatically — no user action is needed.

Because the pages carry the token, the server also defends the token and the `.env` it manages:

- **Loopback `Host` only** -- the server binds to `127.0.0.1`, and every request whose `Host` header is not `localhost`, `127.0.0.1` or `[::1]` (with no port or the server's own port) gets `403`. This blocks DNS rebinding, where an attacker's domain resolves to `127.0.0.1` so their page can read yours.
- **No framing, sniffing or caching** -- the wizard and dashboard pages are sent with `Content-Security-Policy` (`frame-ancestors 'none'`, same-origin `connect-src`; inline scripts and styles stay allowed), `X-Frame-Options: DENY`, `X-Content-Type-Options: nosniff`, `Referrer-Policy: no-referrer` and `Cache-Control: no-store`.
- **Secrets never leave the server** -- `/api/load-config` replaces every saved secret (`BOARD_API_TOKEN`, `ANTHROPIC_API_KEY`, Slack/Teams webhook URLs, `SORTA_TEAM_SERVER_TOKEN`, `CLOUD_COMPANION_TOKEN`, and any other `*TOKEN*`/`*SECRET*`/`*API_KEY*`/`*WEBHOOK*` key) with a placeholder (`secretMask` in the response; the masked keys are listed in `maskedKeys`). The wizard shows those fields as "Saved" and sends the placeholder back to mean "keep the saved value"; `save-config`, `test-connection`, `discover-board` and `test-anthropic-key` substitute the saved value. Leaving a saved field blank keeps it; the BYOK key has a **Remove saved key** button.
- **No `.env` injection** -- `save-config` rejects (`400`) any setting name that isn't `UPPERCASE_WITH_UNDERSCORES`, any adapter-config key that isn't `STATUS_<id>` / `TRANSITION_TO_<id>`, any value containing a line break or NUL, and non-numeric values for numeric settings (`POLL_INTERVAL_*`, `MAX_CARDS_*`, `MAX_CONCURRENT_CARDS`, `MAX_BOUNCES`, `BYOK_BUDGET_*`). Values are quoted so they read back exactly. Template settings the wizard doesn't send keep their current value instead of resetting to the default. The two it has no field for, `MERGE_STRATEGY` and `MAX_BOUNCES`, are written only once they have a value (in the payload or the current `.env`); otherwise the file gets a commented `# MERGE_STRATEGY=merge` / `# MAX_BOUNCES=3` line, so a wizard save never pins a default that [team config sync](team-config-sync.md) should be able to change. Repo labels follow the runner's rule (letters, digits, `.`, `_`, `-`; case is kept), so a hand-written label such as `Web` or `web.app` saves fine.
- **Bounded request bodies** -- the body is always read before replying (so `401`/`404` replies are never lost to a connection reset), bodies over 1 MB get `413`, and a body that isn't a JSON object gets `400`.
- **Dashboard-only mode** -- `python dashboard.py` / `python -m sortafit --dashboard` registers only the read-only endpoints the dashboard page calls (`/api/dashboard`, `/api/events`, `/api/logs`, `/api/analytics`, `/api/team-analytics`, `/api/byok-usage`, `/api/prompt-history`, `/api/prompt-version`). Config reads and writes, runner start/stop and the wizard's validation endpoints return `404`.

## API

### `POST /api/dashboard`

Returns the full dashboard state in a single response, combining runner process status, event-derived metrics, configuration data, and recent events.

**Request body:** `{}` (no parameters)

**Response:**

```json
{
  "running": true,
  "pid": 12345,
  "rate_limited": false,
  "last_poll_time": "2026-04-10T14:23:45.123Z",
  "active_runner": "code",
  "cards_in_progress": [
    {"card_key": "PROJ-123", "runner": "code", "outcome": "success"}
  ],
  "last_cycle": {
    "outcome": "completed",
    "cycle_id": "12345-1712678400",
    "runners": [
      {"name": "refine", "cards_processed": 2},
      {"name": "code", "cards_processed": 1}
    ]
  },
  "enabled_runners": [
    {"name": "refine", "from_status": "To Do", "to_status": "Refined"},
    {"name": "code", "from_status": "Refined", "to_status": "QA"}
  ],
  "recent_events": [...]
}
```

| Field | Type | Description |
|-------|------|-------------|
| `running` | boolean | Whether the runner process is alive |
| `pid` | number or null | Process ID of the runner, if running |
| `rate_limited` | boolean | Whether the `.rate-limited` file is present and not expired |
| `last_poll_time` | string or null | ISO 8601 timestamp of the most recent `cycle_started` event |
| `active_runner` | string or null | Name of the currently executing runner, or null if idle |
| `cards_in_progress` | array | Cards processed in the current cycle, each with `card_key`, `runner`, and `outcome` |
| `last_cycle` | object or null | Most recent completed cycle: `outcome`, `cycle_id`, and per-runner `runners` array |
| `enabled_runners` | array | Runners from `RUNNERS_ENABLED` with `name`, `from_status`, and `to_status` (resolved to display names). A missing or blank `RUNNERS_ENABLED` shows the runner's own default (`refine,code`); before `.env` exists the list is empty. `/api/analytics` returns the same list as `runner_order` |
| `recent_events` | array | Last 50 raw events from the event log |

**How state is derived:**

The endpoint reads the last 500 lines of `.sorta/events.jsonl` and derives the dashboard view model server-side:

1. The most recent `cycle_started` event determines the current cycle and `last_poll_time`
2. Within the current cycle, a `runner_started` without a matching `runner_completed` indicates the `active_runner`
3. `card_processed` events in the current cycle populate `cards_in_progress`
4. The most recent `cycle_completed` event identifies the `last_cycle`, with `runner_completed` events aggregated for per-runner counts
5. Rate-limit status is checked by reading the `.rate-limited` file timestamp
6. Enabled runners and lane routing come from the `.env` file and adapter config

### `POST /api/events`

Returns filtered, paginated events from the event log in reverse-chronological order. This endpoint powers the dashboard log viewer's Events tab.

**Request body:**

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `runner` | string | `""` | Filter by runner name (exact match, e.g., `"refine"`, `"code"`) |
| `card_key` | string | `""` | Filter by card key in event data (exact match, e.g., `"SF-42"`) |
| `outcome` | string | `""` | Filter by outcome in event data (`"success"`, `"skipped"`, or `"failed"`) |
| `since` | string | `""` | ISO 8601 timestamp — only return events at or after this time |
| `offset` | number | 0 | Pagination offset (clamped to 0–100,000) |
| `limit` | number | 100 | Maximum events to return per page (clamped to 1–500) |

**Response:**

```json
{
  "success": true,
  "events": [
    {
      "timestamp": "2026-04-10T14:23:45Z",
      "event": "card_processed",
      "runner": "refine",
      "cycle_id": "12345-1712678400",
      "data": {"card_key": "SF-42", "outcome": "success", "runner": "refine"}
    }
  ],
  "total": 247,
  "offset": 0,
  "limit": 100,
  "truncated": false
}
```

| Field | Type | Description |
|-------|------|-------------|
| `success` | boolean | Always true |
| `events` | array | Events matching filters, sorted newest-first |
| `total` | number | Total number of matching events (before offset/limit) |
| `offset` | number | Current pagination offset |
| `limit` | number | Page size used |
| `truncated` | boolean | True when the event file exceeded the scan cap (10,000 lines); total is approximate |

**Filtering behavior:**

- All filter parameters are optional — omit or pass empty string to skip that filter
- Filters are combined with AND logic (e.g., `runner=refine` + `outcome=failed` returns only failed refine events)
- The `since` parameter accepts ISO 8601 timestamps with or without milliseconds (e.g., `"2026-04-10T14:00:00Z"` or `"2026-04-10T14:00:00.123Z"`). Timestamps are parsed to `datetime` objects for comparison, avoiding lexicographic edge cases
- Missing or empty `events.jsonl` returns an empty events array with `total: 0`
- Malformed JSONL lines are silently skipped
- Events missing optional fields (`cycle_id`, `data`) are still returned

**Scan cap:**

To avoid unbounded memory usage on large event files, `_read_events` scans only the last 10,000 lines of `events.jsonl` using `collections.deque(maxlen=10000)`. When the file exceeds this limit, `truncated: true` is returned and `total` reflects only the scanned portion. The UI prefixes the count with `~` to indicate approximation.

### `POST /api/logs`

Returns the tail of `runner.log` with ANSI escape codes stripped. Supports configurable line count and text filtering.

**Request body:**

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `lines` | number | 200 | Number of lines to return from the end of the file (clamped to 1–5,000) |
| `filter` | string | `""` | Case-insensitive text filter — only lines containing this substring are included |

**Response:**

```json
{
  "success": true,
  "logs": "2026-04-10 14:23:45 [refine] Processing SF-42...\n...",
  "empty": false,
  "total_lines": 12547
}
```

| Field | Type | Description |
|-------|------|-------------|
| `success` | boolean | Always true |
| `logs` | string | Newline-joined log output with ANSI codes stripped |
| `empty` | boolean | True when the log file is missing or empty |
| `total_lines` | number | Total number of lines in the log file |

When `filter` is provided, only matching lines are collected and the last N matching lines are returned. Without a filter, `collections.deque(maxlen=N)` efficiently reads only the tail.

### `POST /api/analytics`

Returns computed analytics from the event log in a single response, covering five views: cycle efficiency, card journey, runner health, bottleneck detection, and rate limit impact. All computation is server-side in a pure function (`_compute_analytics`) with no file I/O — the endpoint handler reads events and passes them in.

**Request body:**

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `card_key` | string | `""` | Card key to trace (e.g., `"SF-42"`). When provided, the card journey view returns that card's timeline |
| `cycle_limit` | number | 100 | Maximum number of completed cycles to analyze (clamped to 1–1,000) |

**Response:**

```json
{
  "success": true,
  "analytics": {
    "cycle_efficiency": {
      "total_cycles": 50,
      "active_cycles": 32,
      "idle_cycles": 15,
      "rate_limited_cycles": 3,
      "active_percentage": 64.0,
      "idle_percentage": 30.0,
      "rate_limited_percentage": 6.0
    },
    "card_journey": {
      "card_key": "SF-42",
      "total_events": 5,
      "total_wall_clock_seconds": 2340.0,
      "events": [
        {
          "timestamp": "2026-04-10T14:00:00Z",
          "runner": "refine",
          "outcome": "success",
          "cycle_id": "abc-123",
          "seconds_since_previous": null
        },
        {
          "timestamp": "2026-04-10T14:12:00Z",
          "runner": "architect",
          "outcome": "success",
          "cycle_id": "abc-124",
          "seconds_since_previous": 720.0
        }
      ]
    },
    "runner_health": {
      "refine": {
        "success": 28,
        "failed": 2,
        "skipped": 3,
        "total": 33,
        "success_rate": 84.85,
        "avg_claude_seconds": 45.2,
        "trend": "stable"
      }
    },
    "bottleneck_detection": [
      {
        "runner": "code",
        "avg_duration_seconds": 182.5,
        "failure_rate": 8.33,
        "total_cards": 12
      },
      {
        "runner": "refine",
        "avg_duration_seconds": 32.1,
        "failure_rate": 6.06,
        "total_cards": 33
      }
    ],
    "rate_limit_impact": {
      "total_time_lost_seconds": 45.6,
      "total_cycles_affected": 3,
      "percentage_of_cycles": 6.0,
      "daily_breakdown": [
        {"date": "2026-04-10", "cycles": 2, "time_lost_seconds": 30.4},
        {"date": "2026-04-11", "cycles": 1, "time_lost_seconds": 15.2}
      ]
    }
  }
}
```

#### Analytics views in detail

**Cycle efficiency** answers "how often does the runner find work?" It groups events by `cycle_id`, identifies completed cycles (those with both `cycle_started` and `cycle_completed` events), and classifies each cycle as:

- **Active** — at least one `runner_completed` event reported `cards_processed > 0`
- **Idle** — all runners completed with zero cards processed
- **Rate-limited** — `cycle_completed` event has `outcome: "rate_limited"`

Only the last N completed cycles are analyzed (controlled by `cycle_limit`). In-progress cycles (started but not yet completed) are excluded.

**Card journey** traces a specific card's path through the automation pipeline. When `card_key` is provided, it filters all `card_processed` events matching that key, sorts them chronologically, and computes the time elapsed between each consecutive event. This shows how long the card waited between stages and the total wall-clock time from first touch to last.

- Searches across all events, not limited by the cycle window
- Returns `total_events: 0` with an empty events array when the card key has no matching events
- `seconds_since_previous` is `null` for the first event and for events where timestamps cannot be parsed

**Runner health** shows per-runner success/fail/skip ratios with trend indicators. For each runner:

- **Outcomes** are counted from `card_processed` events within the cycle-efficiency time window
- **Average Claude time** is computed from `claude_completed` events' `duration_s` field within the same window
- **Trend** compares the success rate in the last 10 cycles vs. the previous 10 cycles (requires at least 20 cycles). A change of more than 10 percentage points triggers `"improving"` or `"degrading"`; otherwise `"stable"`

**Bottleneck detection** ranks runners by average execution time. Duration is computed by pairing `runner_started` and `runner_completed` events by runner name (runners execute sequentially within a cycle, so name-only matching is correct). The list is sorted slowest-first. Each entry also includes the runner's failure rate from `card_processed` outcomes.

**Rate limit impact** quantifies Claude API rate-limiting effects. It filters `cycle_completed` events where `outcome` is `"rate_limited"`, computes the duration of each affected cycle (from `cycle_started` to `cycle_completed` timestamps), and groups results by calendar day. Returns total time lost, total affected cycles, and the percentage of all cycles that were rate-limited.

#### Data range consistency

Runner health and bottleneck detection are filtered to the same time window as cycle efficiency and rate limit impact. The window spans from the earliest to the latest timestamp across all events in the limited cycles. This ensures all analytics panels shown side-by-side in the UI cover the same data range.

When no completed cycles exist (e.g., an event stream without cycle boundaries), all panels fall back to using all available events.

#### Graceful degradation

All analytics views return zeroed defaults when data is missing or insufficient:

- Empty or missing event log returns zeroed metrics for all five views
- Missing timestamps are silently skipped (timestamp parsing uses try/except)
- Orphaned events (e.g., `runner_started` without a matching `runner_completed`) are ignored in duration calculations
- Card journey with an unknown `card_key` returns `total_events: 0` with an empty events array
- Trend shows `"stable"` when fewer than 20 cycles are available

### Other endpoints

The dashboard also uses these existing endpoints:

| Endpoint | Method | Description |
|----------|--------|-------------|
| `/api/runner-status` | POST | Runner process status (preserved for backward compatibility; wizard mode only) |
| `/api/start-runner` | POST | Start the polling loop (wizard mode only) |
| `/api/stop-runner` | POST | Stop the polling loop (wizard mode only) |
| `/api/prompt-history` | POST | List [prompt versions](prompt-versioning.md) for a runner |
| `/api/prompt-version` | POST | Get content of a specific [prompt version](prompt-versioning.md) |
| `/api/byok-usage` | POST | [BYOK cost rollups](byok-usage-tracking.md#post-apibyok-usage) for the Usage & Cost tab. Returns 403 when `BYOK_USAGE_TRACKING_ENABLED` is off. Before Sorta.Fit is configured it returns 200 with `"configured": false` and empty rollups, and the tab stays hidden. |
| `/api/team-analytics` | POST | [Team analytics](team-analytics.md) sprint-level KPIs for the Team Analytics tab. Returns 403 when `TEAM_ANALYTICS_ENABLED` is off. |

All endpoints require the `X-Session-Token` header and a loopback `Host` header (see [Authentication and security](#authentication-and-security)).

## Architecture

### Server-side routing

Routes are handled in `SetupHandler` in `sortafit/setup/server.py`:

```
GET /                  → _serve_index_html()      # Setup wizard (includes Step 7 dashboard)
GET /index.html        → _serve_index_html()      # Setup wizard (alias)
GET /dashboard         → _serve_dashboard_html()   # Standalone dashboard page
GET /dashboard/*       → _serve_dashboard_html()   # SPA sub-routes (e.g., /dashboard/logs)
POST /api/dashboard    → _handle_dashboard()       # Dashboard state API
POST /api/events       → _handle_events()          # Filtered event log API
POST /api/logs         → _handle_logs()            # Raw runner log tail API
POST /api/analytics    → _handle_analytics()       # Analytics computation API
POST /api/team-analytics → _handle_team_analytics() # Sprint KPI API (403 when disabled)
POST /api/*            → API_ROUTES dispatch        # Other API endpoints
GET /api/*             → 405 (POST only)
GET /other             → static file serving with traversal protection
any path with ".."     → 403 (plain or percent-encoded, / or \)
any non-loopback Host  → 403
```

In dashboard-only mode, `POST /api/*` dispatches through `DASHBOARD_API_ROUTES` (the read-only subset listed above) and `GET /` redirects to `/dashboard`. The server is created by `create_server()`, a `ThreadingHTTPServer` with daemon worker threads; the runner process handle is guarded by a lock.

All `/dashboard/*` sub-paths serve `dashboard.html`. The JavaScript detects the URL path to determine the initial view (e.g., `/dashboard/logs` opens the Raw Logs tab). This keeps the server simple and allows new dashboard views without server changes.

### Server-side functions

The dashboard backend consists of these functions in `sortafit/setup/server.py`:

- **`_safe_int(val, default, lo=0, hi=500)`** -- parses a value as an integer, clamping to `[lo, hi]`. Returns `default` on `TypeError` or `ValueError`. Used across all API handlers that accept numeric parameters to prevent invalid input from causing 500 errors.
- **`_tail_jsonl(file_path, max_lines=200)`** -- reads the last N lines of a JSONL file, parses each as JSON, and silently skips malformed lines. Used by the status dashboard endpoint.
- **`_parse_iso_timestamp(ts)`** -- parses an ISO 8601 timestamp string (with `Z` or `+00:00` suffix) into a `datetime` object. Returns `None` on failure. Used by `_read_events` for time-range filtering.
- **`_read_events(events_path, runner, card_key, outcome, since, offset, limit, max_scan=10000)`** -- reads and filters events from the JSONL log. Uses `collections.deque(maxlen=max_scan)` to bound memory, applies all filters, sorts newest-first, and returns a `(events_slice, total, truncated)` tuple.
- **`_derive_dashboard_state(events, sorta_root)`** -- pure function that derives the dashboard view model from a list of parsed events. Independently testable without file I/O.
- **`_compute_analytics(events, card_key="", cycle_limit=100)`** -- pure function that computes five analytics views from parsed events. Takes a list of event dicts plus optional parameters; returns a dict with `cycle_efficiency`, `card_journey`, `runner_health`, `bottleneck_detection`, and `rate_limit_impact` keys. No file I/O — independently testable.
- **`_handle_dashboard(body, sorta_root)`** -- orchestrates the status dashboard: reads events via `_tail_jsonl`, derives state, merges runner process status and configuration.
- **`_handle_events(body, sorta_root)`** -- the log viewer event API: extracts filter/pagination params from the request body, calls `_read_events`, returns the filtered result.
- **`_handle_logs(body, sorta_root)`** -- returns the tail of `runner.log` with configurable line count, optional text filtering, and ANSI stripping.
- **`_handle_analytics(body, sorta_root)`** -- the analytics API: reads the last 2,000 lines of `events.jsonl` via `_tail_jsonl`, extracts `card_key` and `cycle_limit` from the request body, calls `_compute_analytics`, and returns the result.
- **`_compute_team_analytics(events, sprint_length_days=14, truncated=False)`** -- pure function that buckets parsed events into rolling sprint windows anchored at the most recent `pr_merged` timestamp. Returns a dict with `cards_per_sprint`, `avg_cycle_time_seconds`, `bounce_rate_by_runner`, `top_failure_types`, `cost_per_sprint`, `trend_series`, and `meta`. No file I/O — independently testable. See [team analytics](team-analytics.md) for the full payload contract.
- **`_handle_team_analytics(body, sorta_root)`** -- the team-analytics API: lazy-imports `load_config`, returns 403 when `team_analytics_enabled` is False (`TEAM_ANALYTICS_ENABLED=false`), otherwise reads the last 5,000 lines of `events.jsonl` via `_tail_jsonl` and calls `_compute_team_analytics`. Falls back to a graceful empty payload if config loading fails so the dashboard tab can still render an empty state.

### Token injection

Both the setup wizard and standalone dashboard pages inject the session token at serve time:

1. Read the HTML file from disk
2. Replace the `{{SESSION_TOKEN}}` placeholder with the actual session token
3. Serve with `Content-Type: text/html; charset=utf-8`

### Polling behavior

The dashboard uses a 5-second polling interval implemented with `setInterval`:

1. When Step 7 renders and the runner is active, `startStatusPolling()` starts a timer
2. Every 5 seconds, the frontend calls `POST /api/dashboard` and updates the UI
3. **Analytics are fetched on a 30-second throttle** — the analytics endpoint reads up to 2,000 lines of event history and runs five analytical passes, so it polls less frequently than the dashboard status to reduce server load
4. Polling stops automatically when the runner process is no longer running
5. The user can trigger an immediate refresh with the Refresh button (`_wizCheckStatus()`)
6. Polling resumes when the runner is started again
7. Card journey searches trigger an immediate analytics fetch outside the normal interval

### Tail reading for large files

The event log can grow indefinitely. To avoid memory issues:

- **Status dashboard** (`_tail_jsonl`): reads only the last 500 lines. At roughly 200 bytes per event, this caps memory at ~100KB while covering 25–100 cycles of history.
- **Analytics** (`_tail_jsonl`): reads the last 2,000 lines to provide enough historical data for meaningful analytics (trend detection requires at least 20 cycles). Combined with the 30-second poll throttle, server load remains manageable.
- **Team analytics** (`_tail_jsonl`): reads the last 5,000 lines because sprint windows typically span a longer history than the cycle-level views. When the cap is reached, `meta.truncated` is `true` in the response so the dashboard surfaces a banner indicating older sprints may be missing.
- **Log viewer events** (`_read_events`): uses `collections.deque(maxlen=10000)` to scan only the last 10,000 lines. Filters are applied during iteration, and only matching events are accumulated. The `truncated` flag in the response indicates when older events were excluded.
- **Raw log tail** (`_handle_logs`): uses `collections.deque(maxlen=N)` for unfiltered reads, bounding memory to the requested line count. When a text filter is applied, all matching lines are collected and only the last N are returned.

### CSS design tokens

The dashboard uses the same design tokens as the setup wizard:

| Variable | Value | Purpose |
|----------|-------|---------|
| `--bg` | `#0d1117` | Page background |
| `--card` | `#161b22` | Card/panel background |
| `--border` | `#30363d` | Border color |
| `--text` | `#e6edf3` | Primary text |
| `--text-muted` | `#8b949e` | Secondary/muted text |
| `--accent` | `#58a6ff` | Interactive elements |
| `--success` | `#3fb950` | Success states |
| `--error` | `#f85149` | Error states |
| `--warning` | `#d29922` | Warning states |
| `--hover-bg` | `#1c2129` | Hover background for interactive rows |

Dashboard-specific CSS classes include `.dashboard-grid` (metric card layout), `.dashboard-card` (individual cards), `.dashboard-label` / `.dashboard-value` (metric typography), `.rate-limited-banner` (warning bar), `.dot-pulse` (active runner animation), `.runner-table` (enabled runners), `.cycle-summary` (last cycle breakdown), `.event-row` (log viewer event rows), `.cycle-header` / `.cycle-events` (cycle grouping), `.badge-runner` / `.badge-success` / `.badge-failed` / `.badge-skipped` (colored badges), and `.raw-log-pre` (monospace log output).

Analytics-specific CSS classes: `.analytics-section` (section wrapper), `.analytics-panel` (panel card, reuses `.dashboard-card` styling), `.analytics-bar` (horizontal bar chart container with flexbox layout), `.analytics-bar-fill` (inner fill element sized via inline `width` percentage), `.timeline-event` (vertical timeline node for card journey), `.timeline-line` (connector line between timeline nodes), `.timeline-duration` (duration badge on timeline), `.search-input` (card key search input).

## Runner Log Viewer

The log viewer is a dedicated dashboard view for inspecting runner execution history. It combines structured event data from the [event log](event-logging.md) with raw console output from `runner.log`, providing two complementary perspectives on what happened during automation.

Access the log viewer at `/dashboard/logs` or by clicking the **Raw Logs** tab on the dashboard.

### Events tab

The Events tab displays structured events from `.sorta/events.jsonl` in reverse-chronological order (newest first). Events are grouped by cycle and can be filtered along multiple dimensions. The dashboard opens on the Analytics tab; the events are fetched (from the first page, with the current filters) each time the Events tab is opened.

**Filter controls:**

| Filter | Control | Description |
|--------|---------|-------------|
| Runner | Dropdown | Filter by runner name: refine, architect, code, review, triage, bounce, merge, documenter, release_notes, loop |
| Card Key | Text input | Filter by card key (e.g., `SF-42`). Debounced at 400ms to avoid excess API calls |
| Outcome | Dropdown | Filter by processing outcome: success, skipped, or failed |
| Time Range | Dropdown | Limit to recent events: 1 hour, 6 hours, 24 hours (default), 7 days, or all time |

Filters are combined with AND logic — selecting runner `refine` and outcome `failed` shows only events where the refine runner failed.

**Cycle grouping:**

Events that share a `cycle_id` are visually grouped under a collapsible cycle header showing the cycle ID, timestamp, and event count. Click a cycle header to collapse or expand the group. Events without a `cycle_id` appear ungrouped below the cycle groups.

**Error highlighting:**

Events are visually flagged with a red left border and subtle background tint when any of these conditions are true:

- The event's `data.outcome` is `"failed"`
- The event type is `bounce_escalated`
- The event's `data.exit_code` is non-zero (Claude CLI failures)

**Claude CLI output summary:**

For `claude_completed` events, the viewer shows an inline summary with the exit code (green for 0, red for non-zero) and the duration extracted from the event's `data.duration_s` field. This provides a quick view of Claude invocation health without needing to inspect raw logs.

**Pagination:**

Results are paginated with a default page size of 50 events. The pagination bar shows the count of displayed events versus the total (e.g., "Showing 50 of 1,234 events"). When the scan cap is reached, the total is prefixed with `~` to indicate it is approximate. Click **Load more** to fetch the next page.

**Auto-refresh:**

Toggle auto-refresh with the checkbox in the filter bar. When enabled, the Events tab re-fetches at the selected interval (10 seconds, 30 seconds, or 60 seconds). Each refresh resets to the first page to show the latest events. The Raw Logs tab is refreshed instead if it is the active view.

### Raw Logs tab

The Raw Logs tab shows the tail of `runner.log` — the raw console output from runner execution — in a scrollable monospace `<pre>` block. ANSI escape codes are stripped server-side for clean display.

**Controls:**

| Control | Description |
|---------|-------------|
| Lines dropdown | Number of lines to show: 200 (default), 500, 1,000, or 2,000 |
| Filter input | Case-insensitive text search — only lines containing the search term are shown. Debounced at 400ms |

The info bar below the log output shows the total number of lines in the file.

**Note:** `runner.log` is a shared file that captures all runner output sequentially. It does not have per-execution or per-card delimiters, so output cannot be scoped to a specific card or runner invocation. The Events tab provides structured per-event data; the Raw Logs tab provides the unstructured console context.

## Examples

### Interpreting the dashboard during a typical cycle

When the runner is active and processing cards, the dashboard shows:

1. **Status**: Green pulsing dot, "Runner is active", PID displayed
2. **Active Runner**: "refine" with green pulse dot (the refine runner is currently executing)
3. **Last Poll**: "30s ago" — the cycle started 30 seconds ago
4. **Cards This Cycle**: "2 — SF-42, SF-43" — two cards have been processed so far
5. **Last Cycle**: "completed" in green, with breakdown: refine → 3, code → 1

When the runner is idle between cycles, "Active Runner" shows "Idle" and the last poll time reflects when the most recent cycle started.

### Rate-limited state

When Claude Code returns a rate-limit error (exit code 2), the runner creates a `.rate-limited` file. The dashboard displays a yellow warning banner: "Rate limited — Claude paused, will resume automatically." This clears when the rate-limit window expires.

### No event data

On a fresh installation before the first automation run, the dashboard shows graceful defaults: no active runner, no cards, no last cycle, and an empty recent events section. The start/stop controls and enabled runners table are still functional.

### Diagnosing a failed card in the log viewer

When a card fails processing, use the log viewer to trace what happened:

1. Open `/dashboard/logs` (or click the Events tab on the dashboard)
2. Set the **Outcome** filter to `failed`
3. Optionally set the **Card Key** filter to the specific card (e.g., `SF-42`)
4. The events list shows `card_processed` events with outcome `failed`, highlighted with a red border
5. Expand the event row to see the full `data` object with error details
6. Look for the corresponding `claude_completed` event in the same cycle — the inline summary shows the exit code and duration
7. Switch to the **Raw Logs** tab and use the text filter to search for the card key to find related console output

### Using the analytics panels

The analytics section appears below "Recent Events" in the dashboard. All five panels update automatically every 30 seconds while the runner is active.

**Cycle efficiency** shows a stacked bar chart and counts. If the bar is mostly green (active), the runner is finding work consistently. A high idle percentage suggests the poll interval could be increased, or the board has few cards queued. Rate-limited cycles appear in yellow — see the rate limit impact panel for details.

**Runner health** shows a table with one row per runner. Key things to look for:

- A low success rate (e.g., `< 80%`) may indicate a runner prompt needs tuning or the board has problematic cards
- High average Claude time on the `code` runner is normal (implementation takes longer than refinement); compare within the same runner type over time
- Trend arrows: ↑ (green, improving), ↓ (red, degrading), → (muted, stable). Trends require at least 20 cycles of data

**Bottleneck detection** ranks runners from slowest to fastest with horizontal bars. The `code` runner typically dominates because implementation takes the longest. The failure rate next to each bar highlights which runners are most error-prone.

**Rate limit impact** is most useful after sustained automation runs. If time lost is growing, consider reducing the number of enabled runners or staggering card processing.

**Card journey search** lets you trace a specific card's path through the pipeline:

1. Type a card key (e.g., `SF-42`) into the search input
2. Click **Search** (or press Enter)
3. The timeline shows each stage the card passed through, with the runner name, outcome, and time elapsed since the previous stage
4. A bounced card will show multiple entries for the same runner (e.g., two `review` events with a `code` rework in between)
5. The search persists across poll refreshes until you clear the input

### Monitoring a running cycle with auto-refresh

To watch automation progress in real time:

1. Open the Events tab and enable **Auto-refresh** at 10-second intervals
2. Set the **Time Range** to `1h` to focus on recent activity
3. As runners execute, new events appear grouped under the current cycle
4. `runner_started` and `runner_completed` events bracket each runner's execution
5. `card_processed` events show individual card outcomes within each runner
6. When the cycle completes, a `cycle_completed` event appears with the total duration

## Roadmap

The dashboard is being built incrementally:

1. **Server scaffold** (DEV-1) -- `/dashboard` route and standalone placeholder page ✓
2. **Run status view** (DEV-2) -- Live loop status, active runner, last poll time, cycle outcomes ✓
3. **Analytics panels** (DEV-3) -- Cycle efficiency, runner health, bottleneck detection, rate limit impact, card journey search ✓
4. **Runner log viewer** (DEV-4) -- Filterable event viewer with cycle grouping, raw log tail, pagination, and auto-refresh ✓
