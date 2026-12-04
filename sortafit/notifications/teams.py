"""Microsoft Teams incoming webhook backend for Sorta.Fit notifications.

Posts ``message`` envelopes wrapping an AdaptiveCard (schema v1.4) payload
to a configured Teams incoming webhook URL. Failure-tolerant by design:
network errors, non-2xx responses, and unexpected exceptions are caught
and logged via ``log_warn`` so a slow or broken webhook can never
interrupt a runner cycle.

Supported event types (any of these may be passed as ``event_type``):

  - card_picked_up
  - pr_opened
  - review_posted
  - card_bounced
  - card_completed
  - runner_error
  - byok_budget_alert

Sensitive-data rule: payloads only contain card key, card title (truncated),
runner name, links (PR URL, board card URL), verdict, merge strategy,
bounce count, escalation flag, a truncated error message, and the numeric
BYOK budget figures (period, spend, limit, percentages). Card
descriptions, comments, prompts, diffs, and ``.env`` values are never
shipped through this module.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any

import requests

from sortafit.config import Config
from sortafit.notifications.slack import budget_alert_parts
from sortafit.utils import log_warn

TIMEOUT_SECONDS = 5
TITLE_MAX = 150
ERROR_MAX = 500

ADAPTIVE_CARD_SCHEMA = "http://adaptivecards.io/schemas/adaptive-card.json"
ADAPTIVE_CARD_VERSION = "1.4"
ADAPTIVE_CARD_CONTENT_TYPE = "application/vnd.microsoft.card.adaptive"

EVENT_LABELS: dict[str, str] = {
    "card_picked_up": "Card picked up",
    "pr_opened": "PR opened",
    "review_posted": "Review posted",
    "card_bounced": "Card bounced",
    "card_completed": "Card completed",
    "runner_error": "Runner error",
    "byok_budget_alert": "BYOK budget alert",
}

# Fact titles for ``byok_budget_alert`` keyed by ``budget_alert_parts`` keys.
_BUDGET_FACTS: tuple[tuple[str, str], ...] = (
    ("period", "Period"),
    ("spent", "Spent"),
    ("limit", "Budget"),
    ("pct_used", "Used"),
    ("threshold", "Threshold"),
)


def _truncate(text: str, n: int) -> str:
    """Truncate ``text`` to ``n`` characters, appending an ellipsis on overflow."""
    if not text:
        return ""
    if len(text) <= n:
        return text
    if n <= 1:
        return text[:n]
    return text[: n - 1] + "…"


def _card_url(config: Config, card_key: str) -> str:
    """Build a board URL for a card, when the adapter supports a stable URL.

    Mirrors the Slack backend: only Jira has a deterministic browser URL we
    can construct from config alone. Linear and GitHub Issues require
    adapter-specific lookups, so we return an empty string and rely on
    ``pr_url`` (if provided by the runner) for a deep link.
    """
    if not card_key:
        return ""
    if config.board_adapter == "jira" and config.board_domain:
        return f"https://{config.board_domain}/browse/{card_key}"
    return ""


def _now_iso() -> str:
    """Return the current UTC time in ISO-8601 format with a trailing ``Z``."""
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace(
        "+00:00", "Z"
    )


def _summary_for(event_type: str, fields: dict[str, Any]) -> str:
    """Build a short, single-line summary for the AdaptiveCard title.

    Used as the human-readable label on the first ``TextBlock``. Unknown
    event types fall through to a generic format.
    """
    label = EVENT_LABELS.get(event_type, event_type)
    runner_name = str(fields.get("runner_name") or "")
    if runner_name:
        return f"{label} ({runner_name})"
    return label


def build_teams_payload(
    event_type: str,
    *,
    card_key: str = "",
    card_title: str = "",
    runner_name: str = "",
    url: str = "",
    config: Config | None = None,
    extra: dict | None = None,
) -> dict:
    """Build a Teams Adaptive Card v1.4 payload as a JSON-ready dict.

    The payload is wrapped in the standard Teams ``message`` /
    ``attachments`` envelope and is safe to ``requests.post(json=...)``.
    The ``body`` contains a ``TextBlock`` summary, a ``FactSet`` with the
    card key / title / runner / event / timestamp, and an ``Action.OpenUrl``
    when a ``url`` is provided.

    ``extra`` may contain optional fields (``verdict``, ``bounce_count``,
    ``merge_strategy``, ``escalated``, ``error``, ``budget``) which are
    surfaced as additional facts. ``budget`` is the dict returned by
    ``budget_alert_parts`` (already normalized to numbers / ``YYYY-MM``). Sensitive fields supplied via ``extra`` that are
    not in the allow-list below are silently dropped — this is the
    chokepoint that enforces the sensitive-data rule.
    """
    extra = dict(extra or {})
    title = _truncate(card_title or "", TITLE_MAX)
    summary = _summary_for(event_type, {"runner_name": runner_name})

    facts: list[dict[str, str]] = []
    if card_key:
        facts.append({"title": "Card", "value": card_key})
    if title:
        facts.append({"title": "Title", "value": title})
    if runner_name:
        facts.append({"title": "Runner", "value": runner_name})
    facts.append(
        {"title": "Event", "value": EVENT_LABELS.get(event_type, event_type)}
    )

    # Allow-listed extras only — anything else (descriptions, diffs,
    # secrets) is dropped here.
    verdict = extra.get("verdict")
    if verdict:
        facts.append({"title": "Verdict", "value": str(verdict)})
    merge_strategy = extra.get("merge_strategy")
    if merge_strategy:
        facts.append({"title": "Strategy", "value": str(merge_strategy)})
    bounce_count = extra.get("bounce_count")
    if bounce_count is not None:
        facts.append({"title": "Bounces", "value": str(bounce_count)})
    if extra.get("escalated"):
        facts.append({"title": "Escalated", "value": "yes"})
    error = extra.get("error")
    if error:
        facts.append(
            {"title": "Error", "value": _truncate(str(error), ERROR_MAX)}
        )
    budget = extra.get("budget")
    if isinstance(budget, dict):
        for key, fact_title in _BUDGET_FACTS:
            if budget.get(key):
                facts.append({"title": fact_title, "value": str(budget[key])})
    if config is not None:
        card_link = _card_url(config, card_key)
        if card_link and not url:
            facts.append({"title": "Board", "value": card_link})
    facts.append({"title": "Time", "value": _now_iso()})

    body: list[dict[str, Any]] = [
        {
            "type": "TextBlock",
            "text": summary,
            "weight": "Bolder",
            "size": "Medium",
            "wrap": True,
        }
    ]
    if title:
        body.append({"type": "TextBlock", "text": title, "wrap": True})
    body.append({"type": "FactSet", "facts": facts})

    actions: list[dict[str, Any]] = []
    if url:
        actions.append(
            {"type": "Action.OpenUrl", "title": "Open", "url": url}
        )

    card: dict[str, Any] = {
        "$schema": ADAPTIVE_CARD_SCHEMA,
        "type": "AdaptiveCard",
        "version": ADAPTIVE_CARD_VERSION,
        "body": body,
    }
    if actions:
        card["actions"] = actions

    return {
        "type": "message",
        "attachments": [
            {
                "contentType": ADAPTIVE_CARD_CONTENT_TYPE,
                "content": card,
            }
        ],
    }


def _format_payload(
    config: Config, event_type: str, fields: dict[str, Any]
) -> dict:
    """Build the JSON body for the Teams webhook POST."""
    card_key = str(fields.get("card_key") or "")
    card_title = str(fields.get("card_title") or "")
    runner_name = str(fields.get("runner_name") or "")
    pr_url = str(fields.get("pr_url") or "")

    extra: dict[str, Any] = {}
    if "verdict" in fields and fields.get("verdict"):
        extra["verdict"] = fields.get("verdict")
    if "merge_strategy" in fields and fields.get("merge_strategy"):
        extra["merge_strategy"] = fields.get("merge_strategy")
    if "bounce_count" in fields and fields.get("bounce_count") is not None:
        extra["bounce_count"] = fields.get("bounce_count")
    if fields.get("escalated"):
        extra["escalated"] = True
    if "error" in fields and fields.get("error"):
        extra["error"] = fields.get("error")
    if event_type == "byok_budget_alert":
        extra["budget"] = budget_alert_parts(fields)

    return build_teams_payload(
        event_type,
        card_key=card_key,
        card_title=card_title,
        runner_name=runner_name,
        url=pr_url,
        config=config,
        extra=extra,
    )


def notify_teams(config: Config, event_type: str, **fields: Any) -> None:
    """Send a Teams notification for a single event.

    No-op when ``config.teams_webhook_url`` is empty (unconfigured). When ``config.dry_run`` is on, the payload is
    written through ``dry_run_log`` instead of POSTed. All errors are
    caught and logged via ``log_warn`` — never raised.
    """
    url = (config.teams_webhook_url or "").strip()
    if not url:
        return

    try:
        payload = _format_payload(config, event_type, fields)
    except Exception as exc:
        log_warn(f"Teams payload formatting failed for {event_type}: {exc}")
        return

    if config.dry_run:
        try:
            from sortafit.runner_lib import dry_run_log
            dry_run_log(
                config,
                "teams",
                str(fields.get("card_key") or ""),
                "notify_teams",
                event_type=event_type,
                payload=json.dumps(payload),
            )
        except Exception:
            pass
        return

    try:
        response = requests.post(url, json=payload, timeout=TIMEOUT_SECONDS)
    except requests.RequestException as exc:
        log_warn(f"Teams notification failed ({event_type}): {exc}")
        return
    except Exception as exc:
        log_warn(f"Teams notification failed ({event_type}): {exc}")
        return

    status = getattr(response, "status_code", 0)
    if status < 200 or status >= 300:
        log_warn(
            f"Teams notification returned status {status} for event {event_type}"
        )
