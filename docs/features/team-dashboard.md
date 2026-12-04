# Team Dashboard (companion server)

The team dashboard is a self-hostable companion server that aggregates events
from one or more local sorta.fit runner instances and serves a multi-machine
view of automation state. Access is controlled by shared team access tokens
that you configure on the server.

## Overview

Each local runner already writes structured events to `.sorta/events.jsonl`.
When `SORTA_TEAM_SERVER_URL` and `SORTA_TEAM_SERVER_TOKEN` are configured, the
runner additionally forwards every event to the companion server via
`POST /api/v1/events`. The companion server persists events to a database
(SQLite by default, Postgres opt-in) and exposes a dashboard at `/dashboard`
that derives the same view-model the local dashboard uses, but per-machine.

The server lives in `sortafit/team_server/` and is built on the stdlib
`http.server` (`ThreadingHTTPServer`) — no Flask/FastAPI/Starlette runtime
dependency. The dashboard HTML is bundled inside the package at
`sortafit/team_server/team-dashboard.html` and loaded via
`importlib.resources`, so editable installs and `pip install`-into-site-packages
both find it without any extra wiring.

The view-model derivation is shared with the local dashboard: both call
`sortafit.dashboard_view.derive_dashboard_state(events, sorta_root)`.
Renaming or moving private helpers inside the setup wizard will not silently
break the team server.

### Key characteristics

- **Shared-token auth** — the server holds a map of `team_id -> token`
  (`TEAM_SERVER_TOKENS`). A request's bearer token is compared against every
  configured token; a match resolves to that team id.
- **Fails closed** — the server refuses to start when no token is configured,
  so it can never run unauthenticated by accident.
- **Team-scoped queries** — every write and dashboard query is filtered on
  the team id of the matched token. One server can host several teams, and
  none of them can read another team's events.
- **Two-driver storage** — SQLite default for zero-config local self-hosting;
  Postgres opt-in for cloud (Fly, Railway).
- **Failure-tolerant uploader** — the runner-side uploader is non-blocking and
  spools events to `.sorta/team-events-pending.jsonl` on network failure. Local
  JSONL writes continue regardless of upload state.

## Usage

### 1. Create team access tokens

Generate one random token per team:

```bash
python -c "import secrets; print(secrets.token_urlsafe(32))"
```

### 2. Start the companion server

Give the server its tokens through the environment:

```bash
# One or more teams: comma-separated team_id:token pairs
export TEAM_SERVER_TOKENS=core:your-team-token-here,mobile:your-other-team-token-here

# ...or a single team: one token, mapped to the team id "default"
export TEAM_SERVER_TOKEN=your-team-token-here
```

Then start it:

```bash
# default: SQLite at .sorta/team-server.db, port 8787
python -m sortafit.team_server

# convenience launchers
python team-dashboard.py
team-dashboard.bat              # Windows

# installed console script (after `pip install .`)
sortafit-team-server

# Docker (see deploy/team-server/README.md for passing the tokens)
docker compose -f deploy/team-server/docker-compose.yml up --build
```

The server reads its configuration from environment variables. CLI flags are
also accepted and override the corresponding env vars:

| Flag             | Env var                                      | Default      | Purpose |
|------------------|----------------------------------------------|--------------|---------|
| `--tokens`       | `TEAM_SERVER_TOKENS` / `TEAM_SERVER_TOKEN`   | _(none)_     | Team access tokens (see below). **Required** — the server exits with an error when none are configured. Prefer the env vars: command-line arguments are visible to other local users. |
| `--host`         | `TEAM_SERVER_HOST`                           | `127.0.0.1`  | Bind address. Containers / `fly.toml` set this to `0.0.0.0`. |
| `--port`         | `TEAM_SERVER_PORT`                           | `8787`       | Bind port. |
| `--database-url` | `DATABASE_URL`                               | empty        | `sqlite://...` (default file) or `postgres://...`. |
| `--data-dir`     | _(none)_                                     | cwd          | Pin the SQLite default path to `<dir>/.sorta/team-server.db`. Useful when launching `sortafit-team-server` from a shell that isn't sitting in the repo. |

Token configuration rules:

- `TEAM_SERVER_TOKENS` is a comma-separated list of `team_id:token` pairs.
  Whitespace and empty entries are ignored; the token is everything after the
  first `:`.
- `TEAM_SERVER_TOKEN` is a single token for the team id `default`. If both
  variables are set they are merged, unless `TEAM_SERVER_TOKENS` already
  defines `default`.
- `--tokens` uses the same format as `TEAM_SERVER_TOKENS` and, when given,
  replaces both env vars.
- Team ids may contain letters, digits, `.`, `_` and `-`, starting with a
  letter or digit.
- A malformed entry, an empty token, a repeated team id, or the same token
  used for two teams stops the server at startup with a `log_error`. Error
  messages identify entries by position or team id and never echo a token.
- At startup the server logs the configured team ids, never the tokens.

### 3. Point runners at it

In `.env` on each runner machine:

```bash
SORTA_TEAM_SERVER_URL=https://team.your-company.com
SORTA_TEAM_SERVER_TOKEN=your-team-token-here
```

Use the token of the team the machine belongs to. Once both are set, every
`log_event()` call is forwarded asynchronously. If the URL is set but the
token is empty, the uploader logs a warning naming `SORTA_TEAM_SERVER_TOKEN`
and stays disabled.

### 4. Open the dashboard

Open `http://localhost:8787/dashboard` and paste your team access token into
the sign-in field. The header shows the team id the token resolved to. By
default the token lives in `sessionStorage` and clears when the tab closes;
tick "Remember on this device" to promote it to `localStorage`. It is never
echoed back into the page server-side.

## API

| Method & path           | Auth                            | Purpose |
|-------------------------|---------------------------------|---------|
| `POST /api/v1/events`   | `Authorization: Bearer <token>` | Single event or batch ingest, stored under the token's team. |
| `POST /api/v1/dashboard`| `Authorization: Bearer <token>` | Returns the aggregated per-machine view-model for the token's team. |
| `GET /healthz`          | _(none)_                        | Liveness probe — returns `{"status":"ok"}`. |
| `GET /dashboard`        | _(none)_                        | Serves the dashboard HTML. The page itself prompts for the team access token and uses it on every API call. |

`POST /api/v1/events` returns `{"success": true, "written": N, "duplicates": M}`.
`written` counts newly stored rows; `duplicates` counts events skipped because
their `event_uuid` was already stored for the team (an uploader retry), so a
re-sent batch is never stored twice.

`POST /api/v1/dashboard` accepts an optional `{"limit": N}` body — the number
of most recent events loaded **per machine** (default 500, max 5000). Each
machine is queried separately, so a busy machine can never push a quiet
machine's events out of the window, and events are selected and ordered by
their own `timestamp` (not by arrival time), so a backlog the uploader replays
after an outage is not mistaken for the machine's latest activity. It returns:

```json
{
  "team_id": "core",
  "machines": [{"machine_id": "...", "active_runner": "code", "...": "..."}],
  "totals": {
    "machine_count": 2,
    "active_runners": ["code"],
    "cards_in_progress": 1,
    "rate_limited_machines": 0
  }
}
```

Response status codes:

| Status | Meaning |
|--------|---------|
| 200    | Token matched a configured team token. |
| 400    | Malformed JSON body or invalid `Content-Length`. |
| 401    | Header missing/malformed, or the token doesn't match any configured token. |
| 413    | Payload exceeds the 1 MB hard limit (`MAX_PAYLOAD_BYTES`). The server reads and discards the body (up to 8 MB, `MAX_DRAIN_BYTES`) before replying, so clients receive the 413 rather than a connection reset; larger bodies are not drained and the connection is closed. |
| 422    | Body is not a JSON object/array, or an event is missing one of `event` / `timestamp` / `machine_id`. |

### Uploader retry semantics

The runner-side uploader (`sortafit/team_event_uploader.py`) treats server
responses as follows:

| Server response                       | Action |
|---------------------------------------|--------|
| `2xx`                                 | Mark batch consumed; drain any spool. |
| `401` / `403`                         | `SORTA_TEAM_SERVER_TOKEN` was rejected — the worker stops, the spool is dropped, and `enqueue()` becomes a no-op for the rest of the process lifetime. A single warning is logged. Fix the token and restart the runner. |
| `408` / `429` / `5xx`                 | Retryable — re-spool to `.sorta/team-events-pending.jsonl`. |
| Other `4xx` (e.g. `422`)              | Non-retryable — drop the batch with a warning instead of looping the same payload. |
| `413`                                 | Split the batch in half and retry; only single-event payloads fall through to the drop path. |
| Network error / timeout / DNS failure | Re-spool for retry on the next worker tick. |

Delivery details:

- **Idempotent retries.** Every event is stamped with a random `event_uuid`
  when it is enqueued (spool lines from older versions get one before their
  first upload). The server keeps a unique index on `(team, event_uuid)` and
  ignores a uuid it already has, so re-sending an event whose outcome is
  unknown never double-counts it.
- **Split batches retry only what failed.** A batch over the ~900 KB soft cap
  (or one answered with `413`) is split in half and each half sent
  separately; only the unsent part is spooled. If the first half fails
  transiently, the second half is spooled untried rather than waiting out
  another timeout.
- **Events that can never fit are dropped.** A single event whose serialized
  size exceeds the server's 1 MB cap is dropped with a warning naming the
  event type, instead of being retried forever.
- **Nothing is lost at exit.** The worker is a daemon thread, so `start()`
  registers `stop()` with `atexit`. On exit, `stop()` waits up to 2 s for an
  in-flight request, then appends every event still queued in memory (and
  the in-flight batch, if the request hasn't finished) to the spool; the next
  run uploads it.

The on-disk spool is capped at 10 MB and trimmed to its most recent half when
exceeded, so a long outage cannot grow the pending file without bound. Drain
takes ownership of the spool with `os.replace` to a `.draining` sibling so a
producer thread that hits `queue.Full` mid-flush can't have its events
silently discarded. A `.draining` file left behind by a process that died
mid-drain is re-sent on the next drain (the server dedupes it) instead of
being overwritten.

## Data model

| Column        | Type    | Notes |
|---------------|---------|-------|
| `id`          | int     | Auto-increment primary key. |
| `customer_id` | text    | The team id of the token that uploaded the event. (The column keeps its original name so existing databases need no migration.) |
| `machine_id`  | text    | Per-machine anonymous UUID (see `sortafit/machine_id.py`). |
| `runner`      | text    | Runner name (`refine`, `code`, etc.). |
| `event`       | text    | Event type (e.g., `cycle_started`). |
| `cycle_id`    | text    | Optional, mirrors local JSONL. |
| `timestamp`   | text    | Original event timestamp. Dashboard queries select and order by this (ties broken by `id`). |
| `data`        | text    | JSON-encoded data payload. |
| `received_at` | text    | When the row was inserted. |
| `event_uuid`  | text    | Client-assigned dedupe key (≤ 64 chars; anything else is stored as `NULL`, i.e. not deduplicated). |

Indexes: `(customer_id, received_at DESC)`, `(customer_id, machine_id)`,
`(customer_id, machine_id, timestamp, id)` for the per-machine dashboard
query, and a unique `(customer_id, event_uuid)` (NULLs never conflict).
Existing databases are migrated in place at startup: the `event_uuid` column
is added if missing (SQLite: after a `PRAGMA table_info` check; Postgres:
`ADD COLUMN IF NOT EXISTS`) and the new indexes are created with
`IF NOT EXISTS`. Rows stored before the migration simply have no uuid.

Concurrency: the HTTP server handles each request on its own thread and every
request shares one database connection, so the store serializes all use of it
with a lock (both drivers). Each ingest batch is one transaction — it is
stored completely or not at all.

## Local vs. team dashboard

| Aspect              | Local dashboard                          | Team dashboard (companion) |
|---------------------|------------------------------------------|----------------------------|
| Process             | Setup wizard / `dashboard.bat`           | `python -m sortafit.team_server` |
| Bind address        | `127.0.0.1`                              | `127.0.0.1` by default; deploy configs (Dockerfile, docker-compose, fly.toml) set `TEAM_SERVER_HOST=0.0.0.0` so the server is reachable inside containers. |
| Storage             | `.sorta/events.jsonl` on the runner host | SQLite or Postgres on server |
| Auth                | `X-Session-Token` (random per process)   | `Authorization: Bearer <team access token>` |
| Scope               | Single machine                           | All machines of one team |

## Security model

- Tokens never appear in server logs or error messages; startup logs list
  team ids only.
- Every configured token is compared on every request with
  `secrets.compare_digest`, over fixed-length SHA-256 digests and without an
  early exit on the first match, so response timing doesn't reveal which
  token (or how much of one) matched.
- The server fails closed: no configured tokens means it refuses to start,
  and `build_server()` rejects an empty token map.
- Team scoping is mandatory on every query. The team id comes from the
  matched token, never from the request body, so a valid token for one team
  cannot read or write another team's events.
- Use long random tokens (the `secrets.token_urlsafe(32)` one-liner above)
  and a distinct token per team. To revoke or rotate a token, change it in
  the server's environment and restart.
- The dashboard HTML is static — tokens are not injected server-side.
- Dashboard responses ship a strict Content-Security-Policy (`default-src
  'self'`, `frame-ancestors 'none'`) plus `X-Content-Type-Options: nosniff`
  and `Referrer-Policy: no-referrer`, so an injected script on the dashboard
  origin cannot exfiltrate the bearer token to an attacker-controlled host.
- The dashboard stores the bearer token in `sessionStorage` by default, which
  clears when the tab closes. Ticking "Remember on this device" promotes it
  to `localStorage` until you sign out. Either way the token lives on the same
  origin as the API, so any future XSS on this page (or HTML/JS injected
  through a misconfigured reverse proxy) would let an attacker read it.
  **Only use "Remember on this device" on a trusted machine**, and keep the
  team server behind TLS so an active MITM can't inject script into the
  dashboard origin or read tokens off the wire.

## Per-person identity fields (not yet surfaced)

Three optional `.env` fields are parsed by `load_config()`
(`sortafit/config.py`) in preparation for a per-person rollup of team
activity:

| `.env` key               | `Config` attribute       | Type   | Default | Purpose |
|--------------------------|--------------------------|--------|---------|---------|
| `TEAM_DASHBOARD_ENABLED` | `team_dashboard_enabled` | `bool` | `True`  | Intended master toggle for the per-person view. Blank or unset uses the default (`True`); any other value except `true` (case-insensitive) reads as `False`. |
| `USER_DISPLAY_NAME`      | `user_display_name`      | `str`  | `""`    | Human-readable label for this instance. Whitespace-stripped on load. |
| `USER_EMAIL`             | `user_email`             | `str`  | `""`    | Optional contact label, also whitespace-stripped. |

These values are currently only loaded into `Config`: the uploader does not
attach them to forwarded events and the companion server does not render a
per-person view yet. The team dashboard groups activity by `machine_id`.

## See also

- [Local Dashboard](local-dashboard.md)
- [Team Config Sync](team-config-sync.md)
- [Event Logging](event-logging.md)
- `deploy/team-server/README.md` — deployment recipes (Docker, Fly, Railway).
