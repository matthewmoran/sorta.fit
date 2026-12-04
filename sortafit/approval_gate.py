"""Sorta.Fit human-in-the-loop approval gate logic.

The gate sits between configurable runner checkpoints (currently
``code:pre-pr`` and ``merge:pre-merge``) and the action they protect.
On first encounter it generates a correlation id, posts an approval
request to whichever chat backends are configured, persists a
``pending`` record under ``.sorta/approvals/``, and returns
``"pending"`` so the runner skips the card. On subsequent cycles it
reads any approve/reject signal recorded by the operator (via the
``sortafit approve|reject`` CLI or by replying on the card with the
documented convention) and returns ``"approved"`` / ``"rejected"``.

Dry-run is special-cased: nothing is posted or persisted, the
suppressed approval request is recorded via ``dry_run_log``, and the
gate returns ``"approved"`` so the pipeline preview can flow through
the rest of the runner.
"""
from __future__ import annotations

import re
import uuid
from dataclasses import dataclass
from typing import Optional

from sortafit.approval_store import (
    mark_notified,
    read_decision,
    record_decision,
    write_request,
)
from sortafit.config import Config
from sortafit.events import log_event
from sortafit.notifications.approval import post_approval_request
from sortafit.utils import log_info, log_warn


# Statuses returned to the calling runner.
APPROVED = "approved"
REJECTED = "rejected"
PENDING = "pending"
DISABLED = "disabled"


# Match the documented reply convention. Anchored to a line so a card
# description that quotes the line in prose doesn't accidentally trigger.
_APPROVE_RE = re.compile(
    r"(?im)^\s*Sorta\.Fit-Approve:\s*(?P<corr>[A-Za-z0-9_\-]+)\s*$"
)
_REJECT_RE = re.compile(
    r"(?im)^\s*Sorta\.Fit-Reject:\s*(?P<corr>[A-Za-z0-9_\-]+)\s*(?P<reason>.*?)\s*$"
)


@dataclass
class GateContext:
    """Context passed to ``check_gate`` so the message can carry a deep link."""

    context_url: str = ""


def _gate_active(config: Config, runner_name: str, checkpoint: str) -> bool:
    """Return True if ``runner_name``/``checkpoint`` is in ``config.approval_gates``."""
    gates = getattr(config, "approval_gates", None) or {}
    checkpoints = gates.get(runner_name) or []
    return checkpoint in checkpoints


def _generate_correlation_id(card_key: str, checkpoint: str) -> str:
    """Generate a short unique id for a fresh approval request."""
    short = uuid.uuid4().hex[:8]
    return f"{card_key}-{checkpoint}-{short}"


def _scan_comments_for_decision(
    comments: str, correlation_id: str,
) -> Optional[tuple[str, str]]:
    """Scan card comments for a matching approve/reject reply.

    Returns ``(status, reason)`` for the textually-last match found in
    document order, so a later approve overrides an earlier reject from
    the same correlation id (and vice versa). Returns ``None`` when no
    matching line is present.
    """
    if not comments or not correlation_id:
        return None
    hits: list[tuple[int, str, str]] = []
    for match in _APPROVE_RE.finditer(comments):
        if match.group("corr") == correlation_id:
            hits.append((match.start(), APPROVED, ""))
    for match in _REJECT_RE.finditer(comments):
        if match.group("corr") == correlation_id:
            reason = (match.group("reason") or "").strip()
            hits.append((match.start(), REJECTED, reason))
    if not hits:
        return None
    hits.sort(key=lambda h: h[0])
    _, status, reason = hits[-1]
    return (status, reason)


def _safe_get_comments(adapter, card_key: str) -> str:
    """Best-effort fetch of card comments; failures yield ``""``."""
    if adapter is None:
        return ""
    try:
        return adapter.get_card_comments(card_key) or ""
    except Exception as exc:  # noqa: BLE001
        log_warn(f"approval_gate: failed to read comments for {card_key}: {exc}")
        return ""


def _safe_get_title(adapter, card_key: str) -> str:
    if adapter is None:
        return ""
    try:
        return adapter.get_card_title(card_key) or ""
    except Exception as exc:  # noqa: BLE001
        log_warn(f"approval_gate: failed to read title for {card_key}: {exc}")
        return ""


def _safe_add_comment(adapter, card_key: str, body: str) -> None:
    if adapter is None:
        return
    try:
        adapter.add_comment(card_key, body)
    except Exception as exc:  # noqa: BLE001
        log_warn(f"approval_gate: failed to comment on {card_key}: {exc}")


def check_gate(
    config: Config,
    adapter,
    *,
    runner_name: str,
    card_key: str,
    checkpoint: str,
    context_url: str = "",
) -> str:
    """Evaluate the approval gate for one ``(runner, card, checkpoint)``.

    Returns one of ``"approved"``, ``"rejected"``, ``"pending"``, or
    ``"disabled"``. ``"disabled"`` means the operator has not configured
    a gate for this checkpoint (callers should treat it the same as
    ``"approved"``).
    """
    if not _gate_active(config, runner_name, checkpoint):
        return DISABLED

    if config.dry_run:
        correlation_id = _generate_correlation_id(card_key, checkpoint)
        try:
            from sortafit.runner_lib import dry_run_log
            dry_run_log(
                config, runner_name, card_key, "approval_request",
                checkpoint=checkpoint, correlation_id=correlation_id,
            )
        except Exception as exc:  # noqa: BLE001 — failure-tolerant boundary
            log_warn(f"approval_gate dry-run logging failed: {exc}")
        log_event(
            "approval_requested", config,
            runner_name=runner_name,
            card_key=card_key,
            checkpoint=checkpoint,
            correlation_id=correlation_id,
            dry_run="true",
        )
        return APPROVED

    sorta_root = config.sorta_root
    record = read_decision(sorta_root, card_key, checkpoint)

    if record is None:
        return _request_new_gate(
            config, adapter,
            runner_name=runner_name, card_key=card_key,
            checkpoint=checkpoint, context_url=context_url,
        )

    if record.status == APPROVED:
        log_event(
            "approval_approved", config,
            runner_name=runner_name,
            card_key=card_key,
            checkpoint=checkpoint,
            correlation_id=record.correlation_id,
        )
        return APPROVED

    if record.status == REJECTED:
        # Only fire the rejection event + card comment the FIRST time a
        # rejected record is observed. The runner returns "failed" and
        # leaves the card in the source lane, so without this guard each
        # subsequent polling cycle would re-comment and re-emit the
        # event indefinitely.
        if not record.notified:
            log_event(
                "approval_rejected", config,
                runner_name=runner_name,
                card_key=card_key,
                checkpoint=checkpoint,
                correlation_id=record.correlation_id,
                reason=record.reason or "",
            )
            reason_text = record.reason or "(no reason supplied)"
            _safe_add_comment(
                adapter, card_key,
                f"Sorta.Fit: {checkpoint} approval rejected — {reason_text}",
            )
            mark_notified(sorta_root, card_key, checkpoint)
        return REJECTED

    # status == PENDING — re-scan comments for a new decision.
    comments = _safe_get_comments(adapter, card_key)
    decision = _scan_comments_for_decision(comments, record.correlation_id)
    if decision is None:
        log_event(
            "approval_pending", config,
            runner_name=runner_name,
            card_key=card_key,
            checkpoint=checkpoint,
            correlation_id=record.correlation_id,
        )
        return PENDING

    status, reason = decision
    record_decision(
        sorta_root, card_key, checkpoint,
        status=status, decided_by="card-comment", reason=reason,
        runner_name=runner_name,
        correlation_id=record.correlation_id,
    )
    if status == APPROVED:
        log_event(
            "approval_approved", config,
            runner_name=runner_name,
            card_key=card_key,
            checkpoint=checkpoint,
            correlation_id=record.correlation_id,
        )
        return APPROVED

    log_event(
        "approval_rejected", config,
        runner_name=runner_name,
        card_key=card_key,
        checkpoint=checkpoint,
        correlation_id=record.correlation_id,
        reason=reason,
    )
    reason_text = reason or "(no reason supplied)"
    _safe_add_comment(
        adapter, card_key,
        f"Sorta.Fit: {checkpoint} approval rejected — {reason_text}",
    )
    # Persist the notified flag so the next cycle's read of the same
    # rejected record skips the comment + event emission.
    mark_notified(sorta_root, card_key, checkpoint)
    return REJECTED


def _request_new_gate(
    config: Config,
    adapter,
    *,
    runner_name: str,
    card_key: str,
    checkpoint: str,
    context_url: str = "",
) -> str:
    """First-encounter handling: persist pending, then post the request.

    The pending record is written *before* the webhook call so that a
    write failure prevents the notification from being sent (recoverable
    on the next cycle), and a post failure still leaves a record so we
    don't generate a fresh correlation id and re-notify.
    """
    correlation_id = _generate_correlation_id(card_key, checkpoint)
    title = _safe_get_title(adapter, card_key)

    write_request(
        config.sorta_root, card_key, checkpoint,
        runner_name=runner_name, correlation_id=correlation_id,
    )

    notified = post_approval_request(
        config,
        runner_name=runner_name,
        card_key=card_key,
        card_title=title,
        checkpoint=checkpoint,
        correlation_id=correlation_id,
        context_url=context_url,
    )

    # Surface a board comment so a human can act even if Slack/Teams
    # is misconfigured. The CLI fallback works regardless.
    instructions = (
        f"Sorta.Fit: approval required for `{checkpoint}` (corr: "
        f"`{correlation_id}`). Reply with "
        f"`Sorta.Fit-Approve: {correlation_id}` or "
        f"`Sorta.Fit-Reject: {correlation_id} <reason>`, or run "
        f"`sortafit approve {card_key} {checkpoint}` / "
        f"`sortafit reject {card_key} {checkpoint} --reason <why>`."
    )
    _safe_add_comment(adapter, card_key, instructions)

    log_event(
        "approval_requested", config,
        runner_name=runner_name,
        card_key=card_key,
        checkpoint=checkpoint,
        correlation_id=correlation_id,
        channels=",".join(notified) if notified else "none",
    )
    if not notified:
        log_info(
            f"Approval gate failed closed for {card_key}/{checkpoint}: "
            f"no chat backend accepted the request. Use the CLI to decide."
        )
    return PENDING


__all__ = [
    "APPROVED", "REJECTED", "PENDING", "DISABLED",
    "check_gate",
]
