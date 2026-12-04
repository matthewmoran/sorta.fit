# Team Analytics

Team Analytics surfaces sprint-level KPIs in the local dashboard so an operator can answer "how much work is the system completing per sprint, where is it getting stuck, and what is it costing?" without leaving the wizard. It is on by default; set `TEAM_ANALYTICS_ENABLED=false` to turn it off, in which case the dashboard hides the tab and the API endpoint refuses the request.

## Overview

The feature is implemented as a pure compute function plus a thin route handler that mirrors the existing `/api/analytics` pattern.

| Component | File | Responsibility |
|-----------|------|----------------|
| **Compute** | `sortafit/setup/server.py` (`_compute_team_analytics`) | Pure function. Walks the event log once, groups by sprint window, returns the documented payload. |
| **Handler** | `sortafit/setup/server.py` (`_handle_team_analytics`) | POST `/api/team-analytics`. Loads config per request; returns 403 when `team_analytics_enabled` is off, otherwise 200 with the analytics payload. |
| **Config** | `sortafit/config.py` | `team_analytics_enabled` (default `true`) and `sprint_length_days` (default `14`). |
| **UI** | `setup/dashboard.html` | Team Analytics tab — fetched on initial load, hidden entirely on a 403. |

## Metrics

`/api/team-analytics` returns the following keys, all with a fully populated zeroed shape when the dataset is empty so the dashboard can render an empty state without optional-key checks.

| Key | Description |
|-----|-------------|
| `cards_per_sprint` | Count of distinct cards whose `pr_merged` event lands in each sprint window. |
| `avg_cycle_time_seconds` | Mean delta between a card's first observed event and its `pr_merged` event, plus a per-sprint breakdown. |
| `bounce_rate_by_runner` | `bounce_triggered` count divided by `success + failed` outcomes per runner. Each bounce is attributed to the originating runner via the most recent matching `card_processed`. Skips are excluded from the denominator. |
| `top_failure_types` | Ranked counts of `failure_category` values from `bounce_triggered` and `bounce_escalated` events. Unknown values are surfaced verbatim with a title-case fallback so future categories are not silently dropped. |
| `cost_per_sprint` | `claude_completed.duration_s` summed per sprint window. When no event in the window carries a parseable `duration_s`, `meta.no_cost_data` is set so the UI can render a clear "no cost data" indicator. |
| `trend_series` | Per-sprint array of `{sprint_index, start, end, cards_processed, avg_cycle_time_seconds, bounce_count, cost_seconds}` ordered oldest → newest for charting. |
| `meta` | `sprint_length_days`, `anchor`, `sprints`, `insufficient_data`, `no_cost_data`, `truncated`. |

## Sprint windowing

The codebase has no existing sprint primitive — the Jira and Linear adapters do not expose sprint membership, and adding cross-adapter support is out of scope. Instead, sprints are **rolling fixed-length windows** of `sprint_length_days` days anchored at the most recent `pr_merged` timestamp:

- Sprint `0` covers `(anchor - window, anchor]`.
- Sprint `N` covers `(anchor - (N+1) * window, anchor - N * window]`.
- Buckets are returned oldest → newest in every public array.

All timestamp arithmetic happens in UTC (matching the `Z`-suffixed ISO-8601 timestamps written by `log_event`), which neutralises daylight-saving boundaries.

When no `pr_merged` event exists in the window, the response still includes a fully populated zeroed structure with `meta.insufficient_data = true` so the UI shows a clear empty state.

## Cost as wall-clock time

`claude_completed` events currently record `duration_s` only — token counts and dollar costs require a separate BYOK pipeline (see [`byok-usage-tracking.md`](byok-usage-tracking.md)). To avoid blocking the rest of the feature on token plumbing, "cost" is expressed as Claude wall-clock seconds for now. The API shape is forward-compatible — once token cost data is available everywhere, the `total_seconds` / `total_minutes` fields can be supplemented with `cost_usd` without breaking the existing dashboard render.

When the window contains no parseable `duration_s` values, every `cost_per_sprint` entry is zero and `meta.no_cost_data` is `true`. The dashboard renders a "No cost data — `claude_completed` events are missing `duration_s`" notice instead of a blank chart.

## Configuration

Two env vars drive the feature:

| Env var | Default | Description |
|---------|---------|-------------|
| `TEAM_ANALYTICS_ENABLED` | `true` | Master switch. Only the literal string `true` (case-insensitive) enables the view. |
| `SPRINT_LENGTH_DAYS` | `14` | Sprint window length in days. Values <1 are clamped to 1. Invalid values fall back to the default. |

Both are documented in `.env.example`.

## Turning the view off

When `TEAM_ANALYTICS_ENABLED` is anything other than `true`, `/api/team-analytics` returns 403 instead of computing the rollup. The dashboard probes `/api/team-analytics` on initial load and hides the Team Analytics tab entirely on a 403, so a disabled view leaves no dead entry point in the UI. If `.env` is missing or incomplete, the endpoint returns 200 with a zeroed payload (matching `/api/dashboard`) rather than an error.

## Truncation & event-log size

`/api/team-analytics` reads up to 5 000 events from `.sorta/events.jsonl` (vs 2 000 for `/api/analytics`) since sprints typically span a longer window than the dashboard's cycle view. When the event log is larger than the cap, `meta.truncated` is `true` and the dashboard surfaces a banner so operators know older sprints may be missing.

## Related features

- [Local dashboard](local-dashboard.md) — analytics tab, view structure.
- [Event logging](event-logging.md) — `pr_merged`, `bounce_triggered`, `bounce_escalated`, `card_processed`, `claude_completed` schemas.
- [Failure classification](failure-classification.md) — canonical `failure_category` values surfaced under `top_failure_types`.
- [BYOK usage and cost tracking](byok-usage-tracking.md) — future token-level cost data that will replace the wall-clock proxy.
