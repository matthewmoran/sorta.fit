# BYOK — Claude API Key Authentication

Sorta.Fit can authenticate the Claude Code CLI with a user-supplied Anthropic API key (Bring-Your-Own-Key) instead of relying on a Claude Code subscription. BYOK is opt-in: when no key is configured the system uses subscription auth — it never blocks operation on the absence of a key.

## Overview

When `ANTHROPIC_API_KEY` is set in `.env`, the polling loop:

1. Validates the key at startup with a single lightweight live call to the Anthropic API.
2. Forwards the key to every Claude CLI subprocess via the **child process environment** — never on the command line, never logged, never written to event data.
3. Surfaces the auth mode (`API key (BYOK)` vs `subscription`) on the startup banner and in `--validate` output.
4. Emits structured events (`auth_mode_selected`, `byok_enabled`) for observability.

When BYOK is **not** in effect (no key set in `.env`), the Claude CLI runs unchanged using subscription auth. As an additional safety, any `ANTHROPIC_API_KEY` exported in the parent shell is **stripped** from the Claude subprocess environment: BYOK is opt-in via `.env`, so a key that merely happens to be exported in your shell never silently switches the Claude CLI from subscription auth to pay-per-token API billing.

Key design principles:

- **Opt-in via `.env` only.** Only the value in `.env` enables BYOK. With no key there, the polling loop runs on subscription auth.
- **Live validation at startup.** A real `/v1/messages` call (`max_tokens=1`) checks authentication and reachability. Only a definite rejection (HTTP 401/403, or an empty key) aborts the loop with a non-zero exit; a check that can't decide (rate limit, Anthropic outage, network trouble) logs a warning and the loop carries on, so a transient API problem never takes the runner down.
- **Sensitive data never leaves the process.** The key value is never logged, never echoed in error messages, never written to event data, and never passed via argv.
- **Single source of validation.** The polling loop and the setup wizard share one validator (`sortafit/byok.py`).

## Configuration

### Environment Variables

| Variable | Required | Default | Description |
|----------|----------|---------|-------------|
| `ANTHROPIC_API_KEY` | No | `""` | Anthropic API key. When set in `.env`, the Claude CLI authenticates with this key. Whitespace-only values are treated as empty. |
| `ANTHROPIC_VALIDATION_MODEL` | No | `claude-haiku-4-5` | Model identifier used for the startup validation request. Read from `.env` into `Config.anthropic_validation_model` (whitespace-stripped); when blank, the process environment variable of the same name is used, then the built-in default. Override when the default model is retired and starts returning a model-not-found error. |

Add to `.env`:

```bash
# =============================================================================
# OPTIONAL — BYOK / Claude API Key
# =============================================================================
# When set, sorta.fit authenticates the Claude CLI using this Anthropic API key
# instead of your Claude Code subscription.
ANTHROPIC_API_KEY=your-anthropic-api-key-here

# Optional: model used for the startup key check (default: claude-haiku-4-5).
# Set it if that model is retired.
# ANTHROPIC_VALIDATION_MODEL=
```

`load_config()` strips whitespace from the parsed value, so a key padded with spaces or wrapped in stray characters does not cause spurious 401s during validation.

### Setup Wizard

The setup wizard (`python setup_wizard.py` / `bash setup.sh`) exposes the API key field on the Git Settings step:

- A masked **Claude API Key (BYOK)** input that maps to `ANTHROPIC_API_KEY`.
- A **Test API key** button that POSTs to `/api/test-anthropic-key` and reports the validation result inline.
- Optional monthly budget fields (`BYOK_BUDGET_USD_MONTHLY`, `BYOK_BUDGET_ALERT_PCT`) that are written only when a key is entered. See [BYOK Usage Tracking](byok-usage-tracking.md).

The generated `.env` writes `ANTHROPIC_API_KEY` through the existing `_quote_env_value()` helper, so values containing whitespace or special characters round-trip correctly.

## Auth Mode Resolution

`load_config()` reads `ANTHROPIC_API_KEY` from `.env` only (not from the parent shell) and stores the stripped value on `config.anthropic_api_key`. The rest of the system simply reads that field and treats an empty string as "use subscription auth."

## Startup Validation

After `load_config()` and before the polling loop begins, `run_loop()` calls `check_anthropic_key()` once against the Anthropic API:

- **Endpoint:** `POST /v1/messages`
- **Body:** minimal — `max_tokens: 1`, `messages: [{"role": "user", "content": "ping"}]`
- **Model:** `config.anthropic_validation_model` (`ANTHROPIC_VALIDATION_MODEL` in `.env`), falling back to the process environment and then to `claude-haiku-4-5`
- **Headers:** `x-api-key`, `anthropic-version: 2023-06-01`, `content-type: application/json`
- **Timeout:** 10 seconds

The check is tri-state — it returns `valid`, `invalid`, or `unverified` — and only `invalid` stops the runner:

| Outcome | Status | Behavior |
|---------|--------|----------|
| 2xx | `valid` | `BYOK validation succeeded.` is logged. |
| Model-not-found rejection (`not_found_error` / `invalid_request_error` mentioning the model) | `valid` | Logged with a warning to set `ANTHROPIC_VALIDATION_MODEL` to a current model. The request reached model routing, which proves the key was accepted. |
| 401 / 403, or an empty key | `invalid` | `BYOK validation failed: Invalid API key (HTTP <code>)` is logged and the loop exits with status `1`. |
| 429 | `unverified` | `BYOK key could not be verified at startup (Anthropic API rate limited the check (HTTP 429)). Continuing; ...` is logged as a warning and the loop starts. |
| 5xx (including 529 overloaded) | `unverified` | Warning as above (`Anthropic API server error` / `overloaded`); the loop starts. |
| Other 4xx | `unverified` | Warning as above (`Anthropic API rejected the request (HTTP <code>)`); the loop starts. |
| Network timeout / connection error | `unverified` | Warning as above (`Could not reach Anthropic API: <reason>`); the loop starts. |

When the key could not be verified, a genuinely bad key still surfaces later: the Claude runs report an authentication error. The `byok_enabled` event is emitted for both `valid` and `unverified`.

In `--validate` mode (`python -m sortafit --validate`), the same check runs. `invalid` is reported via the standard `failed = True` aggregation (all failures are reported before exiting non-zero); `unverified` prints `BYOK key could not be verified right now: <reason>` as a warning and does not fail validation.

## Banner & --validate Output

The startup banner includes an `Auth:` line that reflects the resolved auth mode:

```
================================================
  Sorta.Fit
================================================
  Adapter:  jira
  Project:  PROJ
  Target:   /path/to/repo
  Runners:  refine,code,review
  Interval: 5m active / 15m idle
  Base branch: main
  Auth:     API key (BYOK)
  Team upload: disabled
  Concurrency: 1 (sequential)
================================================
```

`--validate` mode also reports the resolved auth mode and BYOK validation outcome:

```bash
python -m sortafit --validate
# Output includes:
#   Auth mode: API key (BYOK)
#   BYOK validation: ok
# (or a "BYOK key could not be verified right now: ..." warning when the
#  check is inconclusive, or "BYOK validation failed: ..." for a bad key)
```

## Structured Events

Two events are emitted at startup via [event logging](event-logging.md):

| Event | Fields | When Emitted |
|-------|--------|--------------|
| `auth_mode_selected` | `auth_mode` (`api_key` or `subscription`) | Always, after config is loaded and before validation. |
| `byok_enabled` | (no extra fields) | When BYOK is active and the startup check did not reject the key (`valid` or `unverified`). |

The key value is never written into event data.

## API

### `check_anthropic_key(key, *, timeout=10.0, model=None)`

Located in `sortafit/byok.py`. Performs a single lightweight `POST /v1/messages` call and returns a tri-state result. Used by the polling loop and `--validate`.

```python
from sortafit.byok import KEY_INVALID, KEY_UNVERIFIED, KEY_VALID, check_anthropic_key

status, message = check_anthropic_key("your-anthropic-api-key-here")
# ("valid", "ok")
# ("invalid", "Invalid API key (HTTP 401)")
# ("unverified", "Anthropic API rate limited the check (HTTP 429)")
# ("unverified", "Could not reach Anthropic API: connection error")
```

**Parameters:**

| Parameter | Type | Description |
|-----------|------|-------------|
| `key` | `str` | The API key to check. Empty or whitespace-only returns `("invalid", "API key is empty")` without making a network call. |
| `timeout` | `float` | Request timeout in seconds (keyword-only). Defaults to `10.0`. |
| `model` | `str \| None` | Validation model (keyword-only). The loop passes `config.anthropic_validation_model`; blank falls back to the `ANTHROPIC_VALIDATION_MODEL` process environment variable, then `claude-haiku-4-5`. |

**Returns:** `tuple[str, str]` — `(status, message)` where `status` is `KEY_VALID` (`"valid"`), `KEY_INVALID` (`"invalid"`: HTTP 401/403 or empty key), or `KEY_UNVERIFIED` (`"unverified"`: timeout, connection error, 429, 5xx/529, other 4xx). Messages are user-facing and never contain the key value or raw API response bodies.

### `validate_anthropic_key(key, *, timeout=10.0, model=None)`

Boolean wrapper kept for the setup wizard: returns `(True, "ok")` only for `valid`; both `invalid` and `unverified` map to `(False, message)`.

### `run_claude(prompt_file, result_file, work_dir="", agent="", api_key="")`

Located in `sortafit/claude.py`. Adds `api_key` as a trailing keyword argument. When non-empty, the key is injected into the child process environment as `ANTHROPIC_API_KEY`. When empty, any `ANTHROPIC_API_KEY` inherited from the parent shell is **stripped** from the child environment — BYOK is opt-in via `.env`, so a stray shell export never silently switches the CLI to API billing.

The key is never passed via argv and is never included in any log line, in `_last_stderr`, or in rate-limit text parsing.

### `run_claude_safe(..., config=None, api_key="")`

Located in `sortafit/runner_lib.py`. The single entry point all runners use. Resolves the key as `api_key or (config.anthropic_api_key if config else "")` and forwards it to `run_claude()`. Runners receive BYOK automatically because they already pass their `Config` to `run_claude_safe()` — no per-runner change is required.

### `Config.anthropic_api_key`

Added to the `Config` dataclass in `sortafit/config.py`:

```python
config.anthropic_api_key   # str — parsed, whitespace-stripped ANTHROPIC_API_KEY value from .env
```

The field is `""` when `.env` has no key (or only whitespace); downstream code treats that as subscription auth.

## Examples

### Enable BYOK

```bash
# .env
ANTHROPIC_API_KEY=your-anthropic-api-key-here
```

Startup output:

```
  Auth:     API key (BYOK)
INFO: BYOK validation succeeded.
```

### Key exported in the shell but not in `.env`

```bash
export ANTHROPIC_API_KEY=your-anthropic-api-key-here
python run.py
```

Startup output:

```
  Auth:     subscription
```

Because BYOK is opt-in via `.env`, the exported value is ignored and stripped from the Claude subprocess environment. The Claude CLI runs on subscription auth and no validation call is made. Usage tracking treats the run as subscription mode too (`is_byok_active()` checks only `config.anthropic_api_key`), so no `claude_usage` costs or budget alerts are recorded.

### Override the validation model

If the default validation model (`claude-haiku-4-5`) is retired and starts returning a model-not-found error, set a current model id in `.env`:

```bash
ANTHROPIC_VALIDATION_MODEL=claude-haiku-5-5
```

The validator detects "model not found" / "invalid model" responses as a fallback and treats them as `valid` with a warning, so a retired model never produces a misleading "invalid key" verdict — but setting the variable explicitly silences the warning.

### Test the key via the wizard

```
POST /api/test-anthropic-key
{
  "apiKey": "your-anthropic-api-key-here"
}

→ 200 { "success": true,  "message": "ok" }
→ 200 { "success": false, "message": "Invalid API key (HTTP 401)" }
→ 200 { "success": false, "message": "API key is empty" }
```

The endpoint delegates to the same `validate_anthropic_key()` the polling loop uses and never echoes the key back.

## Sensitive Data Invariant

The API key is treated as a credential and never appears in:

- Log lines (`log_info`, `log_warn`, `log_error`)
- Structured event data (`log_event`)
- The startup banner
- `--validate` output
- Error messages returned by the validator
- The Claude CLI argv
- The `_last_stderr` cache or rate-limit text parsing
- The dry-run report
- Wizard responses (the configured key is masked as `********` in the review step)

Test coverage explicitly asserts the key string is absent from captured logs.

## Related Features

- [BYOK Usage Tracking](byok-usage-tracking.md) — per-run token usage, cost estimates, and monthly budget alerts when BYOK is active.
- [Custom Claude Agents](custom-agents.md) — independently configures the `--agent` flag passed to the Claude CLI; orthogonal to BYOK.
- [Event Logging](event-logging.md) — the `auth_mode_selected` and `byok_enabled` events feed into the same structured log stream as the rest of the system.
