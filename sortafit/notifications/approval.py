"""Approval-gate webhook posters for HITL checkpoints.

Sibling to ``slack`` / ``teams`` lifecycle notifications. Renders an
approval request payload for both supported chat backends and posts to
whichever incoming webhook URLs the operator configured.

The payload carries the request's secret approval code -- chat (and the
runner log) is the only place it is published, so a card-comment approval
proves the approver saw the request here. Card text interpolated into the
Slack payload is escaped so a card title cannot ping ``<!channel>`` or
smuggle a disguised link.

Failure-tolerant by design: network errors, non-2xx responses, and
unexpected exceptions are caught and logged via ``log_warn`` so a slow
or broken webhook never raises into the runner. When neither
``SLACK_WEBHOOK_URL`` nor ``TEAMS_WEBHOOK_URL`` is set, a single
``log_warn`` is emitted and the gate logic falls back to closed (the
runner re-skips the card every cycle until a webhook is configured or a
decision is recorded via the CLI).
"""
from __future__ import annotations

import requests

from sortafit.config import Config
from sortafit.notifications.teams import build_teams_payload
from sortafit.utils import log_info, log_warn

TIMEOUT_SECONDS = 5
TITLE_MAX = 150


def _escape(text: str) -> str:
    """Slack-escape ``&``, ``<``, ``>`` (same rules as ``notifications.slack``).

    ``&`` goes first so the entities produced for ``<``/``>`` are not
    double-escaped.
    """
    if not text:
        return ""
    return (
        text.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )


def _truncate(text: str, n: int) -> str:
    if not text:
        return ""
    if len(text) <= n:
        return text
    if n <= 1:
        return text[:n]
    return text[: n - 1] + "…"


def _approve_command(card_key: str, checkpoint: str) -> str:
    """The CLI invocation that records an approval, shown in the message."""
    return f"sortafit approve {card_key} {checkpoint}"


def _reject_command(card_key: str, checkpoint: str) -> str:
    """The CLI invocation that records a rejection, shown in the message."""
    return f"sortafit reject {card_key} {checkpoint} --reason \"<why>\""


_CODE_PLACEHOLDER = "<approval code>"


def _comment_approve_line(approval_code: str) -> str:
    """The board-comment reply convention for approving a request."""
    return f"Sorta.Fit-Approve: {approval_code or _CODE_PLACEHOLDER}"


def _comment_reject_line(approval_code: str) -> str:
    """The board-comment reply convention for rejecting a request."""
    return f"Sorta.Fit-Reject: {approval_code or _CODE_PLACEHOLDER} <reason>"


def format_slack_payload(
    *,
    card_key: str,
    card_title: str,
    runner_name: str,
    checkpoint: str,
    correlation_id: str,
    approval_code: str = "",
    context_url: str = "",
) -> dict:
    """Build a Slack incoming-webhook payload for an approval request.

    Every interpolated value is Slack-escaped so card-controlled text (the
    title in particular) cannot trigger mentions or render as links.
    """
    title = _escape(_truncate(card_title or "", TITLE_MAX))
    key = _escape(card_key)
    runner = _escape(runner_name)
    header = f"[{runner}] approval required" if runner else "approval required"
    label = key
    if title:
        label = f"{key}: {title}" if key else title

    lines = [
        f":pause_button: *{header}*",
        f"*Card:* {label}",
        f"*Checkpoint:* `{_escape(checkpoint)}`",
        f"*Request:* `{_escape(correlation_id)}`",
    ]
    if context_url:
        lines.append(f"*Context:* {_escape(context_url)}")
    lines.append("")
    lines.append(
        "Reply on the card with one of these lines (the approval code is "
        "only shared here and in the runner log), or run the CLI:"
    )
    lines.append(f"• `{_escape(_comment_approve_line(approval_code))}`")
    lines.append(f"• `{_escape(_comment_reject_line(approval_code))}`")
    lines.append(f"• `{_escape(_approve_command(card_key, checkpoint))}`")
    lines.append(f"• `{_escape(_reject_command(card_key, checkpoint))}`")
    return {"text": "\n".join(lines)}


def format_teams_payload(
    *,
    config: Config,
    card_key: str,
    card_title: str,
    runner_name: str,
    checkpoint: str,
    correlation_id: str,
    approval_code: str = "",
    context_url: str = "",
) -> dict:
    """Build a Teams Adaptive Card payload for an approval request.

    Reuses ``notifications.teams.build_teams_payload`` so the operator
    sees the same visual style as lifecycle notifications. The
    checkpoint is surfaced through the appended Reply-Convention block
    rather than the lifecycle ``verdict`` field, which is reserved for
    review outcomes.
    """
    payload = build_teams_payload(
        "approval_requested",
        card_key=card_key,
        card_title=card_title,
        runner_name=runner_name,
        url=context_url,
        config=config,
    )
    # Append a Reply Convention block so operators can act without
    # leaving Teams. Adaptive Card v1.4 supports a TextBlock with markdown.
    try:
        body = payload["attachments"][0]["content"]["body"]
        body.append({
            "type": "TextBlock",
            "text": (
                f"**Checkpoint:** `{checkpoint}`\n\n"
                f"**Request:** `{correlation_id}`\n\n"
                f"Reply on the card with `{_comment_approve_line(approval_code)}` "
                f"or `{_comment_reject_line(approval_code)}` (the approval "
                f"code is only shared here and in the runner log), or run "
                f"`{_approve_command(card_key, checkpoint)}` / "
                f"`{_reject_command(card_key, checkpoint)}`."
            ),
            "wrap": True,
        })
    except (KeyError, IndexError, TypeError) as exc:
        # If the upstream payload shape ever changes, log so the silent
        # degradation is visible — the request still posts but without
        # the reply-convention instructions appended.
        log_warn(
            f"Teams approval payload reply-convention append failed: {exc}"
        )
    return payload


def _post(url: str, payload: dict, label: str) -> bool:
    """Best-effort HTTPS POST. Returns True iff the server returned 2xx."""
    try:
        response = requests.post(url, json=payload, timeout=TIMEOUT_SECONDS)
    except requests.RequestException as exc:
        log_warn(f"{label} approval webhook failed: {exc}")
        return False
    except Exception as exc:  # noqa: BLE001 — failure-tolerant boundary
        log_warn(f"{label} approval webhook failed: {exc}")
        return False
    status = getattr(response, "status_code", 0)
    if 200 <= status < 300:
        return True
    log_warn(f"{label} approval webhook returned status {status}.")
    return False


def post_approval_request(
    config: Config,
    *,
    runner_name: str,
    card_key: str,
    card_title: str,
    checkpoint: str,
    correlation_id: str,
    approval_code: str = "",
    context_url: str = "",
) -> list[str]:
    """Post an approval request to every configured chat webhook.

    Returns the list of channel labels (``"slack"`` and/or ``"teams"``)
    that accepted the request. When neither webhook is configured a
    warning is logged and the empty list is returned — callers treat
    that as "fail closed" and surface a board comment so a human can
    use the CLI fallback.
    """
    notified: list[str] = []
    slack_url = (config.slack_webhook_url or "").strip()
    teams_url = (config.teams_webhook_url or "").strip()

    if not slack_url and not teams_url:
        log_warn(
            "APPROVAL_GATES is configured but no chat webhook is set "
            "(SLACK_WEBHOOK_URL / TEAMS_WEBHOOK_URL). Gate fails closed; "
            "use the CLI to approve or reject."
        )
        return notified

    if slack_url:
        try:
            payload = format_slack_payload(
                card_key=card_key, card_title=card_title,
                runner_name=runner_name, checkpoint=checkpoint,
                correlation_id=correlation_id, approval_code=approval_code,
                context_url=context_url,
            )
        except Exception as exc:  # noqa: BLE001
            log_warn(f"Slack approval payload formatting failed: {exc}")
        else:
            if _post(slack_url, payload, "Slack"):
                notified.append("slack")

    if teams_url:
        try:
            payload = format_teams_payload(
                config=config,
                card_key=card_key, card_title=card_title,
                runner_name=runner_name, checkpoint=checkpoint,
                correlation_id=correlation_id, approval_code=approval_code,
                context_url=context_url,
            )
        except Exception as exc:  # noqa: BLE001
            log_warn(f"Teams approval payload formatting failed: {exc}")
        else:
            if _post(teams_url, payload, "Teams"):
                notified.append("teams")

    if notified:
        log_info(
            f"Approval request posted to {','.join(notified)} for "
            f"{card_key}/{checkpoint} (corr={correlation_id})."
        )
    return notified


__all__ = [
    "format_slack_payload",
    "format_teams_payload",
    "post_approval_request",
]
