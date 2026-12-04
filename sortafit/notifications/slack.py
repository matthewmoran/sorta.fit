"""Slack incoming webhook backend for Sorta.Fit notifications.

Posts simple ``{"text": "..."}`` payloads to a configured incoming webhook
URL. Failure-tolerant by design: network errors, non-2xx responses, and
unexpected exceptions are caught and logged via ``log_warn`` so a slow or
broken webhook can never interrupt a runner cycle.

Supported event types (any of these may be passed as ``event_type``):

  - card_picked_up
  - pr_opened
  - review_posted
  - card_bounced
  - card_completed
  - runner_error
  - byok_budget_alert

Sensitive-data rule: payloads only contain card key, card title (truncated
and escaped), runner name, and links (PR URL, board card URL, verdict,
merge strategy, bounce count, escalation flag, error message — truncated),
plus the numeric BYOK budget figures (period, spend, limit, percentages)
for ``byok_budget_alert``.
Card descriptions, comments, prompts, diffs, and ``.env`` values are never
shipped through this module.
"""
from __future__ import annotations

import json
import math
import re
from typing import Any

import requests

from sortafit.config import Config
from sortafit.utils import log_warn

# Public-ish constants — also used by tests.
TIMEOUT_SECONDS = 5
TITLE_MAX = 150
ERROR_MAX = 500


def _escape(text: str) -> str:
    """Slack-escape ``&``, ``<``, ``>`` per Slack's text payload rules.

    Slack documents these three replacements (and only these three) for
    plain ``text`` payloads. ``&`` must be escaped first to avoid double-
    escaping the entity references for ``<`` and ``>``.
    """
    if not text:
        return ""
    return (
        text.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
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


_PERIOD_RE = re.compile(r"[0-9]{4}-[0-9]{2}")


def _number(value: Any) -> float | None:
    """Parse a numeric notification field; None when missing or not finite."""
    try:
        number = float(str(value).strip())
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def budget_alert_parts(fields: dict[str, Any]) -> dict[str, str]:
    """Normalize ``byok_budget_alert`` fields into display strings.

    Every value is re-rendered from a parsed number (or a strict
    ``YYYY-MM`` period), so nothing caller-supplied reaches the webhook
    verbatim; fields that fail to parse are omitted. Shared with the
    Teams backend.
    """
    parts: dict[str, str] = {}
    period = str(fields.get("period") or "").strip()
    if _PERIOD_RE.fullmatch(period):
        parts["period"] = period
    spent = _number(fields.get("spent_usd"))
    if spent is not None:
        parts["spent"] = f"${spent:,.2f}"
    limit = _number(fields.get("limit_usd"))
    if limit is not None:
        parts["limit"] = f"${limit:,.2f}"
    pct_used = _number(fields.get("pct_used"))
    if pct_used is not None:
        parts["pct_used"] = f"{pct_used:g}%"
    threshold = _number(fields.get("alert_threshold_pct"))
    if threshold is not None:
        parts["threshold"] = f"{threshold:g}%"
    return parts


def _card_url(config: Config, card_key: str) -> str:
    """Build a board URL for a card, when the adapter supports a stable URL.

    Currently only Jira has a deterministic browser URL we can construct
    from config alone. Linear and GitHub Issues require adapter-specific
    lookups, so we return an empty string and let the runner pass a more
    specific link (e.g., ``pr_url``) if available.
    """
    if not card_key:
        return ""
    if config.board_adapter == "jira" and config.board_domain:
        return f"https://{config.board_domain}/browse/{card_key}"
    return ""


def _format_text(config: Config, event_type: str, fields: dict[str, Any]) -> str:
    """Render a single-line ``text`` payload string for a given event type.

    Unknown event types fall through to a generic format. Unknown extra
    fields in ``fields`` are silently ignored — this is the chokepoint
    that enforces the sensitive-data rule.
    """
    card_key = str(fields.get("card_key") or "")
    raw_title = str(fields.get("card_title") or "")
    title = _escape(_truncate(raw_title, TITLE_MAX))
    runner_name = str(fields.get("runner_name") or "")
    pr_url = str(fields.get("pr_url") or "")
    card_url = _card_url(config, card_key)

    header = f"[{runner_name}] " if runner_name else ""
    label = f"{card_key}" if card_key else ""
    if title:
        label = f"{label}: {title}" if label else title

    if event_type == "card_picked_up":
        body = f"{header}Picked up {label}"
        if card_url:
            body += f" — {card_url}"
        return body

    if event_type == "pr_opened":
        body = f"{header}PR opened for {label}"
        if pr_url:
            body += f" — {pr_url}"
        return body

    if event_type == "review_posted":
        verdict = str(fields.get("verdict") or "")
        body = f"{header}Review posted on {label}"
        if verdict:
            body += f" ({verdict})"
        if pr_url:
            body += f" — {pr_url}"
        return body

    if event_type == "card_bounced":
        bounce_count = fields.get("bounce_count")
        escalated = bool(fields.get("escalated", False))
        verb = "Escalated" if escalated else "Bounced"
        body = f"{header}{verb} {label}"
        if bounce_count is not None:
            body += f" (bounce {bounce_count})"
        if pr_url:
            body += f" — {pr_url}"
        return body

    if event_type == "card_completed":
        strategy = str(fields.get("merge_strategy") or "")
        body = f"{header}Completed {label}"
        if strategy:
            body += f" ({strategy})"
        if pr_url:
            body += f" — {pr_url}"
        return body

    if event_type == "runner_error":
        error = _truncate(str(fields.get("error") or ""), ERROR_MAX)
        body = f"{header}Runner error"
        if label:
            body += f" on {label}"
        if error:
            body += f": {_escape(error)}"
        return body

    if event_type == "byok_budget_alert":
        parts = budget_alert_parts(fields)
        body = f"{header}BYOK budget alert"
        if "period" in parts:
            body += f" for {parts['period']}"
        if "spent" in parts and "limit" in parts:
            body += f": {parts['spent']} of {parts['limit']} monthly budget spent"
        elif "spent" in parts:
            body += f": {parts['spent']} spent"
        details = []
        if "pct_used" in parts:
            details.append(f"{parts['pct_used']} used")
        if "threshold" in parts:
            details.append(f"alert threshold {parts['threshold']}")
        if details:
            body += f" ({', '.join(details)})"
        return _escape(body)

    # Fallback for any other event type — keep it minimal and safe.
    body = f"{header}{event_type}"
    if label:
        body += f" {label}"
    if pr_url:
        body += f" — {pr_url}"
    return body


def _format_payload(
    config: Config, event_type: str, fields: dict[str, Any]
) -> dict[str, str]:
    """Build the JSON body for the Slack webhook POST."""
    return {"text": _format_text(config, event_type, fields)}


def notify_slack(config: Config, event_type: str, **fields: Any) -> None:
    """Send a Slack notification for a single event.

    No-op when ``config.slack_webhook_url`` is empty (unconfigured). When ``config.dry_run`` is on, the payload is
    written through ``dry_run_log`` instead of POSTed. All errors are
    caught and logged via ``log_warn`` — never raised.
    """
    url = (config.slack_webhook_url or "").strip()
    if not url:
        return

    try:
        payload = _format_payload(config, event_type, fields)
    except Exception as exc:
        log_warn(f"Slack payload formatting failed for {event_type}: {exc}")
        return

    if config.dry_run:
        try:
            from sortafit.runner_lib import dry_run_log
            dry_run_log(
                config,
                "slack",
                str(fields.get("card_key") or ""),
                "notify_slack",
                event_type=event_type,
                payload=json.dumps(payload),
            )
        except Exception:
            pass
        return

    try:
        response = requests.post(url, json=payload, timeout=TIMEOUT_SECONDS)
    except requests.RequestException as exc:
        log_warn(f"Slack notification failed ({event_type}): {exc}")
        return
    except Exception as exc:
        log_warn(f"Slack notification failed ({event_type}): {exc}")
        return

    status = getattr(response, "status_code", 0)
    if status < 200 or status >= 300:
        log_warn(
            f"Slack notification returned status {status} for event {event_type}"
        )
