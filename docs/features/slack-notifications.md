# Slack Notifications

Sorta.Fit can post short, structured messages to a Slack channel via an incoming webhook whenever a runner picks up a card, opens a PR, posts a review, bounces a card, completes a card, or fails on an exception. Notifications are opt-in: when `SLACK_WEBHOOK_URL` is empty every notification call is a no-op.

## Overview

The notifications package (`sortafit/notifications/`) is a thin cross-cutting dispatcher that runs alongside the [event log](event-logging.md) but lives on a separate sink: where `log_event` writes JSON to `.sorta/events.jsonl` for the dashboard, `notify()` POSTs human-readable text to Slack for chat-based situational awareness. Both are emitted for the same six events — Slack notifications never replace event log entries, they accompany them.

Key design points:

- **Failure-tolerant by design** — Network errors, non-2xx responses, timeouts, and unexpected exceptions are caught and logged via `log_warn`. A slow or broken webhook can never interrupt a runner cycle.
- **Bounded latency** — `requests.post` is called with a 5-second timeout. The worst case a failing webhook can add to a cycle is one timeout per notification.
- **Enabled by configuration alone** — `load_config()` reads `SLACK_WEBHOOK_URL` once at startup. Runtime call sites only need to check whether the URL is empty.
- **Sensitive-data safe** — Payloads contain only card key, card title (truncated to 150 chars and Slack-escaped), runner name, and links (PR URL, board URL, verdict, merge strategy, bounce count, escalation flag, error text truncated to 500 chars). Card descriptions, comments, prompts, diffs, and `.env` values are never shipped.
- **Future-proofed** — The `notifications/` subpackage exposes a generic `notify(config, event_type, **fields)` dispatcher that already fans out to both Slack and the [Microsoft Teams backend](teams-notifications.md). Adding more backends is a one-line change at every call site.

## Usage

### Configuration

Add the webhook URL to your `.env`:

```bash
# Slack incoming webhook URL. When set, Sorta.Fit posts notifications on
# card pickup, PR opened, review posted, card bounced, card completed, and
# runner errors. Leave empty to disable.
SLACK_WEBHOOK_URL=https://hooks.slack.com/services/your/webhook/here
```

| Variable | Type | Default | Description |
|----------|------|---------|-------------|
| `SLACK_WEBHOOK_URL` | string | `""` | Slack incoming webhook URL. Whitespace is stripped. Empty disables Slack notifications. |

When the URL is empty (unset or blank) every `notify_slack()` call returns immediately — no HTTP request, no warning.

### Generating a webhook URL

Create an [incoming webhook](https://api.slack.com/messaging/webhooks) in the Slack workspace where you want notifications delivered. Slack returns a URL of the form `https://hooks.slack.com/services/.../.../...`. Treat it as a credential — it grants posting access to the chosen channel — and store it only in `.env` (which is git-ignored).

### Dry-Run Mode

When `DRY_RUN=true`, Slack notifications are suppressed and the would-be payload is recorded to `.sorta/dry-run-report.jsonl` with `runner: "slack"` and `action: "notify_slack"`. This lets you verify message shape without posting to Slack. See [Dry-Run Mode](dry-run-mode.md) for the full report format.

A dry-run report entry for a Slack notification looks like:

```json
{
  "timestamp": "2026-04-11T14:30:45Z",
  "runner": "slack",
  "card_key": "PROJ-123",
  "action": "notify_slack",
  "details": {
    "event_type": "card_picked_up",
    "payload": "{\"text\": \"[refine] Picked up PROJ-123: Add login button\"}"
  }
}
```

## Notification Events

Slack messages are emitted for six runner lifecycle events plus the monthly BYOK budget alert. Each fires alongside the equivalent `log_event(...)` call so the event log remains the authoritative record.

| Event | Emitted by | Source location | Fields included |
|-------|-----------|-----------------|-----------------|
| `card_picked_up` | All runners (via `BaseRunner.run()`) | `sortafit/runners/base.py` | `card_key`, `card_title`, `runner_name` |
| `pr_opened` | code | `sortafit/runners/code.py` (after `gh pr create`) | `card_key`, `card_title`, `runner_name`, `pr_url` |
| `review_posted` | review | `sortafit/runners/review.py` (after the verdict is posted) | `card_key`, `runner_name`, `pr_url`, `verdict` |
| `card_bounced` | bounce | `sortafit/runners/bounce.py` (rework + escalation) | `card_key`, `card_title`, `runner_name`, `pr_url`, `bounce_count`, `escalated` |
| `card_completed` | merge | `sortafit/runners/merge.py` (after `pr_merged`) | `card_key`, `card_title`, `runner_name`, `pr_url`, `merge_strategy` |
| `runner_error` | All runners (via `BaseRunner.run()`) and `loop.py` | `sortafit/runners/base.py`, `sortafit/loop.py` | `runner_name`, `card_key`, `error` (truncated) |
| `byok_budget_alert` | loop (end of cycle, at most once per month) | `sortafit/byok_budget.py` (`evaluate_budget`) | `runner_name` (`loop`), `period`, `spent_usd`, `limit_usd`, `pct_used`, `alert_threshold_pct` — see [BYOK Usage Tracking](byok-usage-tracking.md#byok_budget_alert) |

The base-runner per-card error path and the loop-level runner error path are distinct surfaces — both fire when an exception bubbles all the way up.

### Message Format

Notifications use Slack's simple `{"text": "..."}` payload (not Block Kit). The text is a single line shaped per event type, prefixed with the runner name in square brackets and Slack-escaped (`&`, `<`, `>`) per Slack's documented rules.

| Event | Example text |
|-------|--------------|
| `card_picked_up` | `[refine] Picked up PROJ-123: Add login button — https://acme.example.com/browse/PROJ-123` |
| `pr_opened` | `[code] PR opened for PROJ-123: Add login button — https://github.com/owner/repo/pull/42` |
| `review_posted` | `[review] Review posted on PROJ-123 (Approved) — https://github.com/owner/repo/pull/42` |
| `card_bounced` | `[bounce] Bounced PROJ-123: Add login button (bounce 1) — https://github.com/owner/repo/pull/42` |
| `card_bounced` (escalated) | `[bounce] Escalated PROJ-123: Add login button (bounce 3) — https://github.com/owner/repo/pull/42` |
| `card_completed` | `[merge] Completed PROJ-123: Add login button (squash) — https://github.com/owner/repo/pull/42` |
| `runner_error` | `[code] Runner error on PROJ-123: TimeoutError: claude exit 124` |
| `byok_budget_alert` | `[loop] BYOK budget alert for 2026-05: $85.12 of $100.00 monthly budget spent (85.12% used, alert threshold 80%)` |

The board card URL is appended to `card_picked_up` only when the adapter is Jira and `BOARD_DOMAIN` is configured — Linear and GitHub Issues require adapter-specific lookups, so the dispatcher omits the URL rather than guess.

### Title Truncation and Escaping

| Constant | Value | Meaning |
|----------|-------|---------|
| `TIMEOUT_SECONDS` | `5` | `requests.post` timeout in seconds |
| `TITLE_MAX` | `150` | Card titles longer than this are truncated with an ellipsis |
| `ERROR_MAX` | `500` | Error messages longer than this are truncated with an ellipsis |

Titles are escaped per Slack's `text` rules: `&` → `&amp;`, `<` → `&lt;`, `>` → `&gt;`. Whitespace around `SLACK_WEBHOOK_URL` is stripped during config load.

`byok_budget_alert` fields are never echoed verbatim: `budget_alert_parts()` re-renders each one from a parsed finite number (or a strict `YYYY-MM` period) and omits anything that does not parse, and the final line is Slack-escaped. The Teams backend reuses the same helper.

## API

### `notify(config, event_type, **fields)`

Top-level dispatcher exposed by `sortafit/notifications/__init__.py`. Fans out to every enabled backend (Slack and [Microsoft Teams](teams-notifications.md)). Each backend is invoked inside its own try/except so a misbehaving backend cannot poison another or interrupt the runner.

```python
from sortafit.notifications import notify

notify(
    config, "card_picked_up",
    card_key="PROJ-123",
    card_title="Add login button",
    runner_name="refine",
)
```

| Parameter | Type | Description |
|-----------|------|-------------|
| `config` | `Config` | Loaded configuration. The dispatcher reads `slack_webhook_url`, `dry_run`, `board_adapter`, and `board_domain`. |
| `event_type` | `str` | Event identifier. One of `card_picked_up`, `pr_opened`, `review_posted`, `card_bounced`, `card_completed`, `runner_error`, `byok_budget_alert`. Unknown event types render via a generic fallback. |
| `**fields` | keyword args | Event-specific fields (see the event table above). Unrecognized fields are silently ignored — this is the chokepoint enforcing the sensitive-data rule. |

**Returns:** `None`. Never raises.

### `notify_slack(config, event_type, **fields)`

The Slack-specific backend, exposed by `sortafit/notifications/slack.py`. Called by `notify()` but also re-exported for direct testing.

```python
from sortafit.notifications import notify_slack

notify_slack(
    config, "pr_opened",
    card_key="PROJ-123",
    card_title="Add login button",
    runner_name="code",
    pr_url="https://github.com/owner/repo/pull/42",
)
```

**Behavior:**

1. Returns immediately when `config.slack_webhook_url` is empty (after `.strip()`).
2. Builds the JSON payload via `_format_payload`. A formatting exception is caught and logged via `log_warn`; the call returns without posting.
3. When `config.dry_run` is `True`, writes the would-be payload to the dry-run report and returns.
4. Otherwise calls `requests.post(url, json=payload, timeout=5)`. Catches `requests.RequestException` and any `Exception`; logs a warning and returns. On a non-2xx response, logs a warning with the status code.
5. Never raises into the caller.

| Parameter | Type | Description |
|-----------|------|-------------|
| `config` | `Config` | Loaded configuration. |
| `event_type` | `str` | Event identifier. |
| `**fields` | keyword args | Per-event fields. |

**Returns:** `None`. Never raises.

### `Config.slack_webhook_url`

A new field on the `Config` dataclass populated from the `SLACK_WEBHOOK_URL` env var.

```python
config.slack_webhook_url  # str — webhook URL, or "" when unset
```

The `.strip()` applied during `load_config()` tolerates trailing whitespace in `.env`.

## Examples

### Hooking notifications into a custom runner

When implementing a new runner that should emit Slack notifications for events beyond the standard pickup/error pair, call `notify()` alongside the corresponding `log_event(...)`:

```python
from sortafit.events import log_event

# After a runner-specific milestone:
log_event(
    "custom_milestone", self.config,
    runner_name=self.name,
    card_key=issue_key,
)

try:
    from sortafit.notifications import notify
    notify(
        self.config, "custom_milestone",
        card_key=issue_key,
        card_title=title,
        runner_name=self.name,
        pr_url=pr_url,
    )
except Exception:
    pass
```

The `try/except` is defense-in-depth — `notify()` is already failure-tolerant — and the lazy import avoids potential circular imports at module load.

### Verifying notifications without posting

To confirm payload shape against a real card without sending traffic to Slack, enable dry-run mode for a single cycle:

```bash
DRY_RUN=true python run.py
```

Then inspect `.sorta/dry-run-report.jsonl` for `action: "notify_slack"` entries — each contains the exact JSON body that would have been POSTed.

### Disabling notifications temporarily

Comment out or remove `SLACK_WEBHOOK_URL` from `.env` and restart the runner. The notification path becomes a no-op without any other configuration change.

## Related Features

- [Microsoft Teams Notifications](teams-notifications.md) — sibling backend wired to the same `notify()` dispatcher. Configure either or both webhooks; each fires on the same six events.
- [Event Logging](event-logging.md) — the structured JSON sink that runs alongside Slack notifications. Every event Slack reports is also written to `.sorta/events.jsonl`.
- [Dry-Run Mode](dry-run-mode.md) — when enabled, Slack POSTs are suppressed and recorded to the dry-run report instead.
- [Approval Gates](approval-gates.md) — reuses `SLACK_WEBHOOK_URL` to post human-in-the-loop approval requests at configurable runner checkpoints.
