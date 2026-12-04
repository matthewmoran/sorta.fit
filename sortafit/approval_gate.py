"""Sorta.Fit human-in-the-loop approval gate logic.

The gate sits between configurable runner checkpoints (currently
``code:pre-pr`` and ``merge:pre-merge``) and the action they protect.
On first encounter it generates a public correlation id plus a secret
approval code, posts the request (with the code) to whichever chat
backends are configured, prints the code to the runner log, persists a
``pending`` record under ``.sorta/approvals/``, posts a notice *without
the code* on the card, and returns ``"pending"`` so the runner skips the
card. On subsequent cycles it reads any approve/reject signal recorded
by the operator (via the ``sortafit approve|reject`` CLI or by replying
on the card with a line that quotes the secret code) and returns
``"approved"`` / ``"rejected"``.

Because the code never appears on the card, being able to comment on the
card is not enough to approve -- the approver must have seen the chat
message or the runner log. A request can be pinned to a commit
(``head_sha``): a decision recorded for one commit never applies to
another; a different commit starts a fresh request.

Dry-run is special-cased: nothing is posted or persisted, the
suppressed approval request is recorded via ``dry_run_log``, and the
gate returns ``"approved"`` so the pipeline preview can flow through
the rest of the runner.
"""
from __future__ import annotations

import hmac
import re
import secrets
import threading
import uuid
from dataclasses import dataclass
from typing import Optional

from sortafit.approval_store import (
    clear,
    mark_notified,
    read_decision,
    record_decision,
    write_request,
)
from sortafit.comment_thread import human_comment_after, split_comments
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
# The token after the colon must be the request's secret approval code.
_APPROVE_RE = re.compile(
    r"(?im)^\s*Sorta\.Fit-Approve:\s*(?P<corr>[A-Za-z0-9_\-]+)\s*$"
)
_REJECT_RE = re.compile(
    r"(?im)^\s*Sorta\.Fit-Reject:\s*(?P<corr>[A-Za-z0-9_\-]+)\s*(?P<reason>.*?)\s*$"
)


# (sorta_root, card, checkpoint, request id) of pending requests without an
# approval code that were already warned about in this process.
_LEGACY_WARNED: set[tuple[str, str, str, str]] = set()
_LEGACY_WARNED_LOCK = threading.Lock()


def _warn_legacy_request_once(sorta_root, card_key: str, checkpoint: str, record) -> None:
    """Warn (once per card/checkpoint/request) that a pending request has no
    approval code and can only be decided from the CLI.

    Such requests were created before approval codes existed; their card
    notice told people to reply with the request id, and those replies are
    now ignored. Without this warning the card would wait silently.
    """
    key = (str(sorta_root), card_key, checkpoint, record.correlation_id or "")
    with _LEGACY_WARNED_LOCK:
        if key in _LEGACY_WARNED:
            return
        _LEGACY_WARNED.add(key)
    log_warn(
        f"{card_key}/{checkpoint}: the pending approval request "
        f"{record.correlation_id or '(no id)'} was created before approval "
        f"codes existed, so replies on the card (including ones quoting the "
        f"request id) are ignored. Decide it on the machine running "
        f"Sorta.Fit: `sortafit approve {card_key} {checkpoint}` or "
        f"`sortafit reject {card_key} {checkpoint} --reason <why>`."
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
    """Generate a short public id for a fresh approval request.

    The correlation id is *not* a secret: it appears on the card, in
    events, and in logs so a request can be traced end to end.
    """
    short = uuid.uuid4().hex[:8]
    return f"{card_key}-{checkpoint}-{short}"


def _generate_approval_code() -> str:
    """Generate the secret a card-comment approval must quote (64 bits)."""
    return secrets.token_hex(8)


def _codes_match(candidate: str, approval_code: str) -> bool:
    return bool(approval_code) and hmac.compare_digest(
        candidate.encode("utf-8"), approval_code.encode("utf-8"),
    )


def _scan_comments_for_decision(
    comments: str, approval_code: str,
) -> Optional[tuple[str, str]]:
    """Scan card comments for an approve/reject reply quoting the secret code.

    Returns ``(status, reason)`` for the textually-last match found in
    document order, so a later approve overrides an earlier reject (and
    vice versa). Returns ``None`` when no matching line is present or the
    record has no approval code (legacy records are CLI-only).
    """
    if not comments or not approval_code:
        return None
    hits: list[tuple[int, str, str]] = []
    for match in _APPROVE_RE.finditer(comments):
        if _codes_match(match.group("corr"), approval_code):
            hits.append((match.start(), APPROVED, ""))
    for match in _REJECT_RE.finditer(comments):
        if _codes_match(match.group("corr"), approval_code):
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


def rejection_notice(checkpoint: str, reason: str) -> str:
    """The one-time card comment posted when a request is rejected."""
    return (
        f"Sorta.Fit: {checkpoint} approval rejected — "
        f"{reason or '(no reason supplied)'}"
    )


def human_replied_after_rejection(comments: str, checkpoint: str) -> bool:
    """True when a human commented after the latest rejection notice.

    The runners use this as the "try again" signal for a rejected gate: a
    human reply (for example a ``---`` note explaining what to change)
    posted after ``Sorta.Fit: <checkpoint> approval rejected`` clears the
    rejection so the next cycle can produce a fresh request.
    """
    bodies = split_comments(comments)
    prefix = f"Sorta.Fit: {checkpoint} approval rejected"
    idx = -1
    for i, body in enumerate(bodies):
        if body.lstrip().startswith(prefix):
            idx = i
    return idx != -1 and human_comment_after(bodies, idx)


def check_gate(
    config: Config,
    adapter,
    *,
    runner_name: str,
    card_key: str,
    checkpoint: str,
    context_url: str = "",
    head_sha: str = "",
    context: Optional[dict] = None,
) -> str:
    """Evaluate the approval gate for one ``(runner, card, checkpoint)``.

    Returns one of ``"approved"``, ``"rejected"``, ``"pending"``, or
    ``"disabled"``. ``"disabled"`` means the operator has not configured
    a gate for this checkpoint (callers should treat it the same as
    ``"approved"``).

    ``head_sha`` pins the request to a commit. When a stored record was
    made for a different commit, its decision does not apply: the record
    is replaced by a fresh request for ``head_sha``. ``context`` is stored
    with a new request for the runner to use once it is approved.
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

    if record is not None and head_sha and record.head_sha != head_sha:
        log_info(
            f"{card_key}/{checkpoint}: the stored request covers commit "
            f"{record.head_sha[:12] or '(none)'} but the branch is now at "
            f"{head_sha[:12]}; requesting a fresh approval."
        )
        clear(sorta_root, card_key, checkpoint)
        record = None

    if record is None:
        return _request_new_gate(
            config, adapter,
            runner_name=runner_name, card_key=card_key,
            checkpoint=checkpoint, context_url=context_url,
            head_sha=head_sha, context=context,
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
            _safe_add_comment(
                adapter, card_key, rejection_notice(checkpoint, record.reason),
            )
            mark_notified(sorta_root, card_key, checkpoint)
        return REJECTED

    # status == PENDING — re-scan comments for a reply quoting the secret
    # approval code. Records without a code (written before codes existed)
    # can only be decided from the CLI; say so once in the runner log.
    decision = None
    if record.approval_code:
        comments = _safe_get_comments(adapter, card_key)
        decision = _scan_comments_for_decision(comments, record.approval_code)
    else:
        _warn_legacy_request_once(sorta_root, card_key, checkpoint, record)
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
    _safe_add_comment(adapter, card_key, rejection_notice(checkpoint, reason))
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
    head_sha: str = "",
    context: Optional[dict] = None,
) -> str:
    """First-encounter handling: persist pending, then post the request.

    The pending record is written *before* the webhook call so that a
    write failure prevents the notification from being sent (recoverable
    on the next cycle), and a post failure still leaves a record so we
    don't generate a fresh correlation id and re-notify.

    The secret approval code goes to the chat backends and the runner log
    only. The card gets a notice without it, so commenting on the card is
    not enough to approve.
    """
    correlation_id = _generate_correlation_id(card_key, checkpoint)
    approval_code = _generate_approval_code()
    title = _safe_get_title(adapter, card_key)

    write_request(
        config.sorta_root, card_key, checkpoint,
        runner_name=runner_name, correlation_id=correlation_id,
        approval_code=approval_code, head_sha=head_sha, context=context,
    )

    notified = post_approval_request(
        config,
        runner_name=runner_name,
        card_key=card_key,
        card_title=title,
        checkpoint=checkpoint,
        correlation_id=correlation_id,
        approval_code=approval_code,
        context_url=context_url,
    )

    cli_hint = (
        f"`sortafit approve {card_key} {checkpoint}` / "
        f"`sortafit reject {card_key} {checkpoint} --reason <why>`"
    )
    log_info(
        f"Approval required for {card_key}/{checkpoint} (request "
        f"{correlation_id}). Approval code: {approval_code} -- reply on the "
        f"card with `Sorta.Fit-Approve: {approval_code}` or run "
        f"sortafit approve {card_key} {checkpoint}."
    )

    # Surface a board notice so watchers know the card is waiting. It never
    # contains the approval code.
    if notified:
        instructions = (
            f"Sorta.Fit: approval required for `{checkpoint}` (request "
            f"`{correlation_id}`). The approval code was sent to "
            f"{', '.join(notified)} and printed in the Sorta.Fit runner log. "
            f"Approve or reject by replying on this card with "
            f"`Sorta.Fit-Approve: <approval code>` or "
            f"`Sorta.Fit-Reject: <approval code> <reason>`, or run "
            f"{cli_hint} on the machine running Sorta.Fit."
        )
    else:
        instructions = (
            f"Sorta.Fit: approval required for `{checkpoint}` (request "
            f"`{correlation_id}`). No chat channel received the request, so "
            f"decide from the CLI on the machine running Sorta.Fit: "
            f"{cli_hint}. (The approval code for a "
            f"`Sorta.Fit-Approve: <approval code>` reply is in the runner log.)"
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
    "human_replied_after_rejection",
    "rejection_notice",
]
