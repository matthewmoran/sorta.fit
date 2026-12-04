# Team Config Sync

Sorta.Fit can pull shared runner settings, lane routing, and prompt
customizations from a cloud companion server at the start of every polling
cycle. A team admin maintains the team-wide defaults centrally; each operator's
local `.env` continues to win as an override on their own machine. Team Config
Sync is off by default — set `TEAM_CONFIG_ENABLED=true` plus the companion URL
and token to turn it on.

## Overview

The sync module (`sortafit/cloud_config_sync.py`) is a thin HTTP client that
runs once per cycle, immediately after the polling lock is acquired and before
any runner executes. It fetches a JSON document from a companion server that
implements the [endpoint contract](#endpoint-contract) below, merges
allowlisted fields into the in-memory `Config` dataclass, and writes any
prompt overrides to a local cache directory that runners read from in
preference to the bundled `prompts/*.md` templates.

Key design points:

- **Allowlist-only merge** — The set of attributes the cloud may override is
  enumerated in `_ALLOWED_KEYS`. Board credentials, GitHub App secrets,
  team server / companion tokens, `target_repo`, the multi-repo registry, and
  the cloud companion settings themselves are **never** overridable from the
  cloud.
- **Local `.env` always wins** — Every key the operator gave a non-blank
  value in their own `.env` file is recorded in `Config.explicit_env_keys`.
  Cloud values for those keys are skipped and reported as `skipped_locally`
  in the sync result. Operators never lose a deliberate local override. A
  blank `KEY=` means "use the default", so it is *not* an override and the
  team value applies.
- **Single opt-in switch** — the sync module checks one boolean,
  `team_config_enabled` (from `TEAM_CONFIG_ENABLED`), plus the presence of the
  companion URL and token. Nothing else needs to be enabled.
- **Failure-tolerant by design** — Network errors, non-200 responses, HTML
  bodies, malformed JSON, timeouts, oversized payloads, and prompt-cache write
  failures are all caught. A failed sync logs a warning, emits a structured
  event, and returns `SyncResult(ok=False)`. The cycle continues with the
  previously-known config — the loop is never blocked by an unreachable
  companion.
- **Removed keys revert** — The first time the sync overrides a key it
  remembers the key's pre-sync (baseline) value. When a later successful sync
  no longer carries that key (deleted on the server, or now failing type
  coercion), the baseline value is restored and the key is reported in
  `SyncResult.reverted`. A *failed* sync never reverts anything.
- **Prompt cache reflects the server** — Each cycle the cache is rewritten
  from scratch: any `*.md` file in `.sorta/team-prompts/` that wasn't in the
  current payload is removed, so server-side prompt deletions propagate
  automatically. When the sync is inactive (disabled or not configured) the
  cached prompts are removed, so a stale cache never outlives the feature.
- **No new dependencies** — Uses `requests` (already a project dependency)
  and the stdlib only. No new HTTP, JSON, or schema libraries.

## Usage

### Configuration

Add four variables to your `.env`:

```bash
# Pull shared runner settings, lane routing, and prompt customizations from
# the team cloud companion at the start of each polling cycle. Local .env
# values always win — board credentials, GH App secrets, target_repo, and
# tokens are never overridable from the cloud.
TEAM_CONFIG_ENABLED=true
CLOUD_COMPANION_URL=https://companion.example.com
CLOUD_COMPANION_TOKEN=your-companion-token-here
TEAM_CONFIG_SYNC_TIMEOUT=10
```

| Variable | Type | Default | Description |
|----------|------|---------|-------------|
| `TEAM_CONFIG_ENABLED` | bool | `false` | Master switch. When `false`, the sync makes no HTTP request and emits no events; it only removes any leftover cached team prompts. Read once at startup — changing it requires a restart. |
| `CLOUD_COMPANION_URL` | string | `""` | Companion server hostname. Accepts `https://host`, `host`, or trailing slashes — the module normalizes the URL and appends `/api/v1/team-config`. When missing, the sync is a no-op. |
| `CLOUD_COMPANION_TOKEN` | string | `""` | Bearer token sent in `Authorization: Bearer <token>`. When missing, the sync is a no-op. |
| `TEAM_CONFIG_SYNC_TIMEOUT` | int | `10` | Seconds to wait for the HTTP response. Values `<= 0` are coerced to the default. |

When any of `TEAM_CONFIG_ENABLED`, `CLOUD_COMPANION_URL`, or
`CLOUD_COMPANION_TOKEN` is unset, `sync_team_config()` returns
`SyncResult(ok=True, reason=...)` immediately — no HTTP request is made.
Any `*.md` files left in `.sorta/team-prompts/` from an earlier sync-enabled
run are deleted so the bundled prompts take effect again.

All four variables are read from `.env` once, when the process starts
(`load_config()`); editing them in `.env` has no effect on a running loop
until it is restarted.

### How the cycle hook works

`sortafit/loop.py::run_cycle()` calls `sync_team_config(config)` once, after
the `.automation.lock` is acquired and before `refresh_gh_token`. The call is
also wrapped in a defensive `try/except` so that even an unexpected exception
inside the sync module never aborts the cycle:

```python
if not lock_acquire(lock_path):
    return 0, False

try:
    try:
        sync_team_config(config)
    except Exception as exc:
        log_warn(f"Team config sync raised an unexpected error: {exc}")
    # ... cycle proceeds ...
```

### Local override semantics

Sorta.Fit records the set of keys your local `.env` gives a non-blank value
on `Config.explicit_env_keys` (a `frozenset[str]`). When the cloud payload
contains a key whose `.env` form (uppercase attribute name, e.g.
`runner_refine_from` → `RUNNER_REFINE_FROM`) is in that set, the cloud value
is skipped. This makes the precedence rule explicit:

1. Local `.env` value (if the key has a non-blank value in the file)
2. Cloud companion value (allowlisted attributes only)
3. `Config` dataclass default

A blank line such as `RUNNER_CODE_AGENT=` or `DEPS_DONE_STATUSES=` means "use
the default" everywhere in `.env`, so it does not block the team value. This
matters for `.env` files written by the setup wizard, which writes every lane,
agent and dependency setting on each save (many of them blank). The wizard
also leaves the settings it has no field for — `MERGE_STRATEGY` and
`MAX_BOUNCES` — as commented `# KEY=default` lines until they are given a
value, so a wizard save never pins those defaults locally. Values the wizard
does write from its own fields (lanes, `MAX_CARDS_*`, poll intervals, and so
on) are local overrides; to let the team config set one of them, blank or
remove that line in `.env` (a later wizard save writes it again).

### Reverting removed keys

`Config` is built once at startup, and the sync mutates it in place. To keep
the in-memory config equal to "baseline + current team payload", the sync
remembers each key's value from just before it first overrode it. On every
successful sync, a previously overridden key that is absent from the new
payload — or present but rejected by type coercion — is set back to that
baseline value and listed in `SyncResult.reverted`. If the server later sends
the key again, it is applied again (and the same baseline is remembered).
A failed sync (network error, HTTP error, bad JSON, ...) leaves the
previously-synced values in place.

### Prompt overrides

The cloud payload may include a `"prompts"` block keyed by template filename:

```json
{
  "prompts": {
    "refine.md": "Refine the following card...\n",
    "code.md": "Implement the spec for {{CARD_KEY}}...\n"
  }
}
```

Each file is written to `<sorta_root>/.sorta/team-prompts/<name>`. Filenames
must match `^[A-Za-z0-9._-]+\.md$` — anything containing path separators or
parent-directory traversal is rejected. After writing, any `*.md` file in the
cache directory that wasn't in the current payload is deleted, so deletions
on the server propagate.

`BaseRunner._resolve_prompt_path(template_name)` checks the cache first and
falls back to the bundled `prompts/<template_name>` when the cached file is
absent. Installs with sync disabled (the cache is cleared when the sync is
inactive), and runners with no team override, see the bundled prompt
unchanged.

## API

### `sync_team_config(config) -> SyncResult`

Pulls team config from the cloud companion and merges it into `config` in
place. Never raises — every failure mode is converted to `SyncResult(ok=False)`
plus a warning and a structured event.

```python
from sortafit.cloud_config_sync import sync_team_config

result = sync_team_config(config)
if not result.ok:
    # Cycle continues with previously-known config
    ...
```

**Behavior matrix:**

| Input state | Result |
|-------------|--------|
| `team_config_enabled` is `False` | `SyncResult(ok=True, reason="disabled")`, no HTTP; cached team prompts removed |
| `cloud_companion_url` or `cloud_companion_token` empty | `SyncResult(ok=True, reason="not_configured")`, no HTTP; cached team prompts removed |
| Successful 200 response with valid JSON object | `SyncResult(ok=True, overridden=[...], skipped_locally=[...], rejected_keys=[...], prompts_written=N, reverted=[...])` |
| HTTP 4xx / 5xx | `SyncResult(ok=False, reason="HTTP <status>")` — config unchanged |
| Body starts with `<` (HTML / login page) | `SyncResult(ok=False, reason="received HTML instead of JSON")` |
| Payload larger than 256 KiB | `SyncResult(ok=False, reason="payload too large …")` |
| Malformed JSON | `SyncResult(ok=False, reason="malformed JSON: …")` |
| JSON top-level isn't an object | `SyncResult(ok=False, reason="expected JSON object, got …")` |
| Network error / timeout | `SyncResult(ok=False, reason="network error: …")` |

### `SyncResult`

Dataclass returned by `sync_team_config()`:

| Field | Type | Description |
|-------|------|-------------|
| `ok` | `bool` | `True` on a clean sync (including no-ops); `False` only on HTTP/parse/IO failure. |
| `overridden` | `list[str]` | Config attributes the cloud value successfully merged into `config`. |
| `skipped_locally` | `list[str]` | Attributes the cloud sent that the local `.env` had set explicitly. |
| `rejected_keys` | `list[str]` | Payload keys not on the allowlist or with type-coercion failures. Silently dropped — protected attributes never reach the merge step. |
| `prompts_written` | `int` | Number of files written to `.sorta/team-prompts/` on this call. |
| `reverted` | `list[str]` | Attributes a previous sync had overridden that this payload no longer (validly) sets; each was restored to its pre-sync value. |
| `reason` | `str` | Short human-readable explanation. Empty on success; populated for both `ok=True` no-ops (`"disabled"`, `"not_configured"`) and `ok=False` failures. |

## Endpoint Contract

The companion must expose a single read-only endpoint:

| Method & path | Auth | Purpose |
|---------------|------|---------|
| `GET /api/v1/team-config` | `Authorization: Bearer <CLOUD_COMPANION_TOKEN>` | Returns the current team config document as a JSON object. |

**Response body:**

```json
{
  "runner_refine_from": "10001",
  "runner_refine_to": "10002",
  "max_cards_code": 3,
  "runners_enabled": ["refine", "architect", "code", "review"],
  "merge_strategy": "squash",
  "prompts": {
    "refine.md": "<full prompt text>",
    "review.md": "<full prompt text>"
  }
}
```

- The top-level value must be a JSON object. Arrays, strings, and `null`
  are rejected.
- All keys at the top level except `prompts` are interpreted as `Config`
  attribute names (snake_case). Unknown keys are silently dropped and
  reported in `SyncResult.rejected_keys`.
- `prompts` is optional. When omitted or empty, the cache directory is
  cleared.
- Total response size must be `<= 256 KiB`. Larger payloads are rejected
  with `payload too large`.
- Content type is expected to be JSON. The first byte being `<` (any HTML
  body — typical of misrouted login pages or proxy errors) is rejected.

### Allowlisted attributes

Only the following `Config` attributes may be overridden by the cloud:

- **Polling / batch sizes:** `poll_interval`, `poll_interval_active`,
  `poll_interval_idle`, `max_skip_retries`, `max_cards_refine`,
  `max_cards_architect`, `max_cards_code`, `max_cards_review`,
  `max_cards_triage`, `max_cards_bounce`, `max_cards_merge`,
  `max_cards_documenter`
- **Lane routing:** `runner_*_from`, `runner_*_to`, `runner_*_filter_type`,
  `runner_*_agent` for every runner; `runner_review_to_rejected`;
  `runner_bounce_escalate`; `runner_bounce_to_architect`;
  `runner_release_notes_agent`; `max_bounces`; `max_conflict_bounces`
- **Strategy / agents:** `merge_strategy`, `claude_agent`
- **Runners enabled:** `runners_enabled`
- **Diff limits & protected paths:** `max_diff_files`, `max_diff_lines`,
  `review_max_diff_chars`, `git_protected_paths`
- **Docs:** `docs_dir`, `docs_organize_by`
- **Dependency detection:** `deps_check_enabled`, `deps_chain_enabled`,
  `deps_done_statuses`, `deps_comment_mode`, `deps_check_parents`
- **Feature toggles:** `dashboard_enabled`, `prompt_versioning`,
  `smart_retry`
- **Queue ordering knobs:** `queue_priority_labels`, `queue_label_weight`,
  `queue_priority_field_weight`, `queue_age_weight`,
  `queue_bounce_penalty`, `queue_verbose_logging`
- **Claude CLI timeout:** `claude_timeout_minutes` (`CLAUDE_TIMEOUT_MINUTES`;
  whole minutes, `0` disables the limit)

### Protected attributes (never synced)

Even if the cloud payload contains them, these attributes are dropped before
the merge step:

- Board credentials: `board_adapter`, `board_domain`, `board_project_key`,
  `board_api_token`, `board_email`
- Repository targets: `target_repo`, `target_repos`, `default_repo`
- GitHub App auth: `gh_app_id`, `gh_app_installation_id`,
  `gh_app_private_key_path`, `gh_app_token`
- Cloud companion settings: `team_config_enabled`, `cloud_companion_url`,
  `cloud_companion_token`, `team_config_sync_timeout`
- Team dashboard / BYOK secrets: `team_server_url`, `team_server_token`,
  `team_server_enabled`, `anthropic_api_key`
- Notifications: `slack_webhook_url`, `teams_webhook_url`
- Internal / runtime state: `sorta_root`, `machine_id`,
  `current_cycle_id`, `adapter_statuses`, `adapter_transitions`,
  `explicit_env_keys`

(The cloud can only set keys on the allowlist above, so every other `Config`
attribute is protected as well; this list just calls out the sensitive ones.)

### Type coercion

Values are coerced to the type declared on the `Config` dataclass field:

- **bool** — accepts native booleans or strings (`"true"/"false"`,
  `"1"/"0"`, `"yes"/"no"`, `"on"/"off"`, case-insensitive)
- **int** — accepts whole numbers or numeric strings (`7.0` is fine, `1.5`
  is rejected rather than truncated). Counts, intervals and limits get the
  same lower bound `.env` enforces: `0` for `poll_interval*`,
  `max_skip_retries`, `max_cards_*`, `max_bounces`, `max_conflict_bounces`,
  `max_diff_files`, `max_diff_lines` and `claude_timeout_minutes`; `1` for
  `review_max_diff_chars`. Bools are rejected to avoid `True == 1` confusion
- **float** — accepts numerics or numeric strings; bools are rejected
- **str** — accepts strings only
- **list** — accepts JSON arrays or comma-separated strings (whitespace
  trimmed; empties dropped)
- **dict** — accepts JSON objects only

Any value that fails coercion is dropped, recorded in
`SyncResult.rejected_keys`, and a warning is logged. The merge continues with
the remaining keys.

## Events

Three structured events are emitted via [event logging](event-logging.md), all
under `runner_name="loop"`:

| Event | When | Data fields |
|-------|------|-------------|
| `team_config_sync_started` | At the top of every active sync attempt (after the no-op checks). | _(none)_ |
| `team_config_sync_completed` | On successful merge. | `overridden_count`, `skipped_local_count`, `rejected_keys_count`, `prompts_count`, `reverted_count` |
| `team_config_sync_failed` | On any HTTP / parse / validation failure. | `reason` (truncated to 200 chars; never includes the bearer token) |

The bearer token never appears in any event, log line, or error message.

## Examples

### Minimal team-wide payload

A team admin wants to bump per-cycle batch sizes for every runner in the
fleet, force `squash` merges, and ship a tweaked refine prompt:

```json
{
  "max_cards_refine": 10,
  "max_cards_code": 3,
  "merge_strategy": "squash",
  "prompts": {
    "refine.md": "Refine card {{CARD_KEY}} with extra-strict acceptance criteria...\n"
  }
}
```

After the next cycle, every runner instance with `TEAM_CONFIG_ENABLED=true`
and the companion URL/token configured picks up the new values and writes
`refine.md` to `.sorta/team-prompts/`. Operators with `MAX_CARDS_CODE=1` set
explicitly in their own `.env` keep their local `1` — the team default of `3`
is reported in `SyncResult.skipped_locally`.

### Inspecting sync outcomes

Tail the event log to confirm the sync ran and see what changed:

```bash
tail -50 .sorta/events.jsonl | grep team_config_sync
```

A successful cycle looks like:

```json
{"event": "team_config_sync_started", "runner": "loop", "data": {}, ...}
{"event": "team_config_sync_completed", "runner": "loop",
 "data": {"overridden_count": "3", "skipped_local_count": "1",
          "rejected_keys_count": "0", "prompts_count": "1",
          "reverted_count": "0"}, ...}
```

A failed cycle:

```json
{"event": "team_config_sync_started", "runner": "loop", "data": {}, ...}
{"event": "team_config_sync_failed", "runner": "loop",
 "data": {"reason": "HTTP 503"}, ...}
```

### Disabling temporarily

Flip a single line in `.env` to skip the sync without removing the URL/token:

```bash
TEAM_CONFIG_ENABLED=false
```

`.env` is read once at startup, so **restart the loop** for this to take
effect — a running process keeps syncing until it is restarted. After the
restart, every `sync_team_config()` call returns immediately with
`SyncResult(ok=True, reason="disabled")` — no HTTP request, no events. The
fresh process starts from your `.env` values (team overrides are not
persisted anywhere), and the first cycle deletes the cached
`.sorta/team-prompts/*.md` files so the bundled prompts apply again.

To drop a single team setting without disabling the sync, remove it from the
team config on the server: the next successful sync restores the key's
pre-sync value (see [Reverting removed keys](#reverting-removed-keys)).

## Security & failure model

- The bearer token is read from `.env` (already git-ignored). It is never
  logged, never echoed in events, and never serialized into the prompt cache.
- The HTTP client mirrors the [Jira adapter](board-adapters.md)'s HTML
  rejection: a body starting with `<` is treated as a misrouted HTML response
  (login page, proxy error) and rejected before JSON parsing.
- A 256 KiB payload cap prevents a misbehaving companion from exhausting
  memory writing prompt files to disk.
- Prompt filenames are validated against `^[A-Za-z0-9._-]+\.md$` so a
  malicious or buggy companion cannot escape the cache directory via
  `..` or path separators.
- The loop wraps `sync_team_config()` in its own `try/except` as a
  belt-and-suspenders guard. Even an unexpected `RuntimeError` in the sync
  module would not abort the cycle.
- Sync is read-only — it never `POST`s, never modifies remote state, and
  never writes (or deletes) outside `<sorta_root>/.sorta/team-prompts/`.

## See also

- [Team Dashboard](team-dashboard.md) — the self-hosted team companion
  server (`sortafit/team_server/`). It currently serves event ingest and the
  dashboard only; it does not implement `/api/v1/team-config`, so config sync
  needs a companion that serves the endpoint contract above. Its auth tokens
  (`TEAM_SERVER_TOKENS` / `SORTA_TEAM_SERVER_TOKEN`) are separate from
  `CLOUD_COMPANION_TOKEN`.
- [Event Logging](event-logging.md) — structure of the `team_config_sync_*`
  events emitted on every sync attempt.
- [Prompt Versioning](prompt-versioning.md) — snapshots whichever prompt file
  `_resolve_prompt_path()` selects; `prompt-rollback` refuses while a team
  prompt override for that runner is cached, since the override would win.
