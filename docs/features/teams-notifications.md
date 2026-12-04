# Microsoft Teams Notifications

Sorta.Fit can post Adaptive Card messages to a Microsoft Teams channel via an incoming webhook whenever a runner picks up a card, opens a PR, posts a review, bounces a card, completes a card, or fails on an exception. Teams notifications are opt-in: when `TEAMS_WEBHOOK_URL` is empty every notification call is a no-op.

## Overview

The Teams backend (`sortafit/notifications/teams.py`) is a sibling of the [Slack backend](slack-notifications.md) and runs through the same cross-cutting `notify(config, event_type, **fields)` dispatcher exposed by `sortafit/notifications/__init__.py`. Both backends fire on the same six events; either or both can be configured independently. Where Slack uses a flat `{"text": "..."}` payload, Teams uses a richly-formatted Adaptive Card v1.4 payload wrapped in the standard Teams `message` / `attachments` envelope so the channel renders a structured card rather than a plain line of text.

Key design points:

- **Failure-tolerant by design** — Network errors, non-2xx responses, timeouts, and unexpected exceptions are caught and logged via `log_warn`. A slow or broken webhook can never interrupt a runner cycle.
- **Bounded latency** — `requests.post` is called with a 5-second timeout. The worst case a failing webhook can add to a cycle is one timeout per notification.
- **Enabled by configuration alone** — `load_config()` reads `TEAMS_WEBHOOK_URL` once at startup. Runtime call sites only need to check whether the URL is empty.
- **Sensitive-data safe** — Payloads contain only card key, card title (truncated to 150 chars), runner name, an event label, an ISO-8601 timestamp, and an allow-list of optional facts (verdict, merge strategy, bounce count, escalation flag, error text truncated to 500 chars, board card URL when constructible). Card descriptions, comments, prompts, diffs, and `.env` values are never shipped.
- **Dispatcher-shared with Slack** — `notify(...)` calls both backends in sequence, each in its own try/except. Slack failures cannot break Teams delivery and vice versa. Configuring only one backend leaves the other a no-op.

## Usage

### Configuration

Add the webhook URL to your `.env`:

```bash
# Microsoft Teams incoming webhook URL. When set, Sorta.Fit posts Adaptive
# Card notifications on card pickup, PR opened, review posted, card
# bounced, card completed, and runner errors. Leave empty to disable.
TEAMS_WEBHOOK_URL=https://outlook.example.com/webhook/your-webhook-id-here
```

| Variable | Type | Default | Description |
|----------|------|---------|-------------|
| `TEAMS_WEBHOOK_URL` | string | `""` | Microsoft Teams incoming webhook URL. Whitespace is stripped during config load. Empty disables Teams notifications. |

When the URL is empty (unset or blank) every `notify_teams()` call returns immediately — no HTTP request, no warning.

Slack and Teams may be configured independently. Setting both `SLACK_WEBHOOK_URL` and `TEAMS_WEBHOOK_URL` posts every event to both channels.

### Generating a webhook URL

In Microsoft Teams, add an **Incoming Webhook** connector to the channel where you want notifications delivered. Teams returns a URL of the form `https://<tenant>.webhook.office.com/webhookb2/...` (or `https://outlook.office.com/webhook/...` on older tenants). Treat it as a credential — it grants posting access to the chosen channel — and store it only in `.env` (which is git-ignored).

### Dry-Run Mode

When `DRY_RUN=true`, Teams notifications are suppressed and the would-be payload is recorded to `.sorta/dry-run-report.jsonl` with `runner: "teams"` and `action: "notify_teams"`. This lets you verify card shape without posting to Teams. See [Dry-Run Mode](dry-run-mode.md) for the full report format.

A dry-run report entry for a Teams notification looks like:

```json
{
  "timestamp": "2026-04-11T14:30:45Z",
  "runner": "teams",
  "card_key": "PROJ-123",
  "action": "notify_teams",
  "details": {
    "event_type": "card_picked_up",
    "payload": "{\"type\": \"message\", \"attachments\": [...]}"
  }
}
```

## Notification Events

Teams Adaptive Cards are emitted for six runner lifecycle events plus the monthly BYOK budget alert. Each fires alongside the equivalent `log_event(...)` call so the event log remains the authoritative record. The dispatch sites are identical to the Slack backend's — both backends share the same `notify(...)` call.

| Event | Emitted by | Source location | Fields included |
|-------|-----------|-----------------|-----------------|
| `card_picked_up` | All runners (via `BaseRunner.run()`) | `sortafit/runners/base.py` | `card_key`, `card_title`, `runner_name` |
| `pr_opened` | code, documenter | `sortafit/runners/code.py`, `sortafit/runners/documenter.py` | `card_key`, `card_title`, `runner_name`, `pr_url` |
| `review_posted` | review | `sortafit/runners/review.py` | `card_key`, `runner_name`, `pr_url`, `verdict` |
| `card_bounced` | bounce | `sortafit/runners/bounce.py` (rework + escalation) | `card_key`, `card_title`, `runner_name`, `pr_url`, `bounce_count`, `escalated` |
| `card_completed` | merge | `sortafit/runners/merge.py` (after `pr_merged`) | `card_key`, `card_title`, `runner_name`, `pr_url`, `merge_strategy` |
| `runner_error` | All runners (via `BaseRunner.run()`) and `loop.py` | `sortafit/runners/base.py`, `sortafit/loop.py` | `runner_name`, `card_key`, `error` (truncated) |
| `byok_budget_alert` | loop (end of cycle, at most once per month) | `sortafit/byok_budget.py` (`evaluate_budget`) | `runner_name` (`loop`), `period`, `spent_usd`, `limit_usd`, `pct_used`, `alert_threshold_pct` — see [BYOK Usage Tracking](byok-usage-tracking.md#byok_budget_alert) |

The base-runner per-card error path and the loop-level runner error path are distinct surfaces — both fire when an exception bubbles all the way up.

### Adaptive Card Payload Shape

Every Teams notification posts a single JSON body matching Microsoft's incoming-webhook envelope:

```json
{
  "type": "message",
  "attachments": [
    {
      "contentType": "application/vnd.microsoft.card.adaptive",
      "content": {
        "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
        "type": "AdaptiveCard",
        "version": "1.4",
        "body": [
          { "type": "TextBlock", "text": "PR opened (code)", "weight": "Bolder", "size": "Medium", "wrap": true },
          { "type": "TextBlock", "text": "Add login button", "wrap": true },
          {
            "type": "FactSet",
            "facts": [
              { "title": "Card",   "value": "PROJ-123" },
              { "title": "Title",  "value": "Add login button" },
              { "title": "Runner", "value": "code" },
              { "title": "Event",  "value": "PR opened" },
              { "title": "Time",   "value": "2026-04-11T14:30:45Z" }
            ]
          }
        ],
        "actions": [
          { "type": "Action.OpenUrl", "title": "Open", "url": "https://github.com/owner/repo/pull/42" }
        ]
      }
    }
  ]
}
```

Body composition:

- A bold `TextBlock` summary in the form `"<Event label> (<runner>)"` (or just the event label when no runner is provided).
- A second `TextBlock` with the truncated card title, when present.
- A `FactSet` with the card key, title, runner, event label, optional extras (verdict, merge strategy, bounce count, escalation flag, error, board link), and an ISO-8601 UTC timestamp.
- An `Action.OpenUrl` button labelled **Open** when a `pr_url` is provided. When no URL is provided the action list is omitted entirely so Teams renders a card without dead buttons.

The board URL fact (`{"title": "Board", "value": "..."}`) is added only when `pr_url` is empty *and* the adapter is Jira with `BOARD_DOMAIN` set — Linear and GitHub Issues require adapter-specific lookups, so the dispatcher omits the link rather than guess.

### Event-Specific Facts

Beyond the common card / title / runner / event / time facts, each event surfaces an allow-listed extras set. Anything outside this allow-list is silently dropped — this is the chokepoint that enforces the sensitive-data rule.

| Event | Extra facts |
|-------|-------------|
| `card_picked_up` | (none) |
| `pr_opened` | (URL action only) |
| `review_posted` | `Verdict` |
| `card_bounced` | `Bounces`, `Escalated` (when `escalated=True`) |
| `card_completed` | `Strategy` |
| `runner_error` | `Error` (truncated to 500 chars) |
| `byok_budget_alert` | `Period`, `Spent`, `Budget`, `Used`, `Threshold` (e.g. `2026-05`, `$85.12`, `$100.00`, `85.12%`, `80%`). Values are re-rendered from parsed numbers / a strict `YYYY-MM` period by `slack.budget_alert_parts()`; any field that does not parse is omitted. |

### Truncation and Limits

| Constant | Value | Meaning |
|----------|-------|---------|
| `TIMEOUT_SECONDS` | `5` | `requests.post` timeout in seconds |
| `TITLE_MAX` | `150` | Card titles longer than this are truncated with an ellipsis |
| `ERROR_MAX` | `500` | Error messages longer than this are truncated with an ellipsis |
| `ADAPTIVE_CARD_VERSION` | `"1.4"` | Adaptive Card schema version emitted in the payload |

Whitespace around `TEAMS_WEBHOOK_URL` is stripped during config load. Unicode characters in titles round-trip through `requests.post(json=...)` without manual escaping — Teams accepts UTF-8 directly.

## API

### `notify(config, event_type, **fields)`

Top-level dispatcher exposed by `sortafit/notifications/__init__.py`. Fans out to every enabled backend (currently Slack and Teams). Each backend is invoked inside its own try/except so a misbehaving backend cannot poison another or interrupt the runner.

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
| `config` | `Config` | Loaded configuration. The dispatcher reads `slack_webhook_url`, `teams_webhook_url`, `dry_run`, `board_adapter`, and `board_domain`. |
| `event_type` | `str` | Event identifier. One of `card_picked_up`, `pr_opened`, `review_posted`, `card_bounced`, `card_completed`, `runner_error`, `byok_budget_alert`. Unknown event types render via a generic fallback. |
| `**fields` | keyword args | Event-specific fields (see the event table above). Unrecognized fields are silently ignored — this is the chokepoint enforcing the sensitive-data rule. |

**Returns:** `None`. Never raises.

### `notify_teams(config, event_type, **fields)`

The Teams-specific backend, exposed by `sortafit/notifications/teams.py`. Called by `notify()` but also re-exported for direct testing.

```python
from sortafit.notifications import notify_teams

notify_teams(
    config, "pr_opened",
    card_key="PROJ-123",
    card_title="Add login button",
    runner_name="code",
    pr_url="https://github.com/owner/repo/pull/42",
)
```

**Behavior:**

1. Returns immediately when `config.teams_webhook_url` is empty (after `.strip()`).
2. Builds the Adaptive Card envelope via `_format_payload`. A formatting exception is caught and logged via `log_warn`; the call returns without posting.
3. When `config.dry_run` is `True`, writes the would-be payload to the dry-run report and returns.
4. Otherwise calls `requests.post(url, json=payload, timeout=5)`. Catches `requests.RequestException` and any `Exception`; logs a warning and returns. On a non-2xx response, logs a warning with the status code.
5. Never raises into the caller.

| Parameter | Type | Description |
|-----------|------|-------------|
| `config` | `Config` | Loaded configuration. |
| `event_type` | `str` | Event identifier. |
| `**fields` | keyword args | Per-event fields. |

**Returns:** `None`. Never raises.

### `build_teams_payload(event_type, *, card_key, card_title, runner_name, url, config, extra)`

Pure builder that returns the Adaptive Card envelope as a JSON-ready `dict`. Useful for tests and for previewing payload shape without invoking the HTTP layer.

```python
from sortafit.notifications.teams import build_teams_payload

payload = build_teams_payload(
    "review_posted",
    card_key="PROJ-123",
    card_title="Add login button",
    runner_name="review",
    url="https://github.com/owner/repo/pull/42",
    extra={"verdict": "Approved"},
)
```

| Parameter | Type | Description |
|-----------|------|-------------|
| `event_type` | `str` | Event identifier. Maps to a label via `EVENT_LABELS` (e.g. `pr_opened` → `"PR opened"`). Unknown event types fall through to the raw identifier. |
| `card_key` | `str` (kw-only) | Card key, e.g. `"PROJ-123"`. Empty string omits the `Card` fact. |
| `card_title` | `str` (kw-only) | Card title; truncated to `TITLE_MAX` chars. Empty string omits the title `TextBlock` and `Title` fact. |
| `runner_name` | `str` (kw-only) | Runner name surfaced in the summary and `Runner` fact. |
| `url` | `str` (kw-only) | Optional URL for an `Action.OpenUrl`. When empty, no action button is rendered. |
| `config` | `Config \| None` (kw-only) | Optional config; when supplied and the adapter is Jira, a board link fact is appended (only when `url` is empty). |
| `extra` | `dict \| None` (kw-only) | Allow-listed extras: `verdict`, `merge_strategy`, `bounce_count`, `escalated`, `error`, `budget` (the normalized dict from `budget_alert_parts()`). Other keys are silently dropped. |

**Returns:** `dict` ready for `requests.post(json=...)`.

### `Config.teams_webhook_url`

A field on the `Config` dataclass populated from the `TEAMS_WEBHOOK_URL` env var.

```python
config.teams_webhook_url  # str — webhook URL, or "" when unset
```

The `.strip()` applied during `load_config()` tolerates trailing whitespace in `.env`.

## Examples

### Hooking notifications into a custom runner

When implementing a new runner that should emit Teams notifications for events beyond the standard pickup/error pair, call `notify()` alongside the corresponding `log_event(...)` — the dispatcher will fan out to Teams and Slack automatically:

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

To confirm card shape against a real card without sending traffic to Teams, enable dry-run mode for a single cycle:

```bash
DRY_RUN=true python run.py
```

Then inspect `.sorta/dry-run-report.jsonl` for `action: "notify_teams"` entries — each contains the exact JSON body that would have been POSTed to Teams. (Slack dry-run entries appear in the same file under `action: "notify_slack"`.)

### Disabling notifications temporarily

Comment out or remove `TEAMS_WEBHOOK_URL` from `.env` and restart the runner. The Teams notification path becomes a no-op without any other configuration change.

### Running Teams alongside Slack

Configure both URLs to mirror notifications to both channels:

```bash
SLACK_WEBHOOK_URL=https://hooks.example.com/services/your/slack/webhook
TEAMS_WEBHOOK_URL=https://outlook.example.com/webhook/your-teams-webhook
```

`notify()` calls both backends in sequence per event. A failing Teams webhook will not affect Slack delivery (or vice versa) because each backend is wrapped in its own try/except inside the dispatcher.

## Related Features

- [Slack Notifications](slack-notifications.md) — sibling backend with the same dispatcher and event surface, but a flat `text` payload instead of an Adaptive Card.
- [Event Logging](event-logging.md) — the structured JSON sink that runs alongside Teams notifications. Every event Teams reports is also written to `.sorta/events.jsonl`.
- [Dry-Run Mode](dry-run-mode.md) — when enabled, Teams POSTs are suppressed and recorded to the dry-run report instead.
