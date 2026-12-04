"""Sorta.Fit approval-gate decision store.

Persists human-in-the-loop approval gate state under
``<sorta_root>/.sorta/approvals/<CARD_KEY>__<CHECKPOINT>.json`` so that
the next polling cycle can detect whether a gated action has been
approved, rejected, or is still awaiting sign-off.

A single record is one JSON document with the shape::

    {
        "status": "pending" | "approved" | "rejected",
        "correlation_id": "<short uuid>",
        "card_key": "...",
        "checkpoint": "...",
        "runner_name": "...",
        "requested_at": "<iso8601>",
        "decided_at": "<iso8601>" | null,
        "decided_by": "<user>" | "",
        "reason": "<free text>" | "",
        "notified": true | false,
        "approval_code": "<secret>" | "",
        "head_sha": "<commit sha the request covers>" | "",
        "context": {...}
    }

``approval_code`` is the secret a card-comment approval must quote. It is
only ever sent to the chat backends and the runner log -- never posted on
the card. ``head_sha`` pins the request to the exact commit that was shown
for approval (``code:pre-pr``); ``context`` carries runner-specific data
needed to finish the gated action without redoing work (branch, PR base,
implementation summary).

The store is intentionally simple and failure-tolerant: every read /
write is wrapped so corrupted JSON, missing files, or read-only
filesystems never raise into the runner.
"""
from __future__ import annotations

import json
import os
import re
import tempfile
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from sortafit.utils import log_warn


_VALID_STATUSES = {"pending", "approved", "rejected"}

# Filename character whitelist — keeps card keys safe across Windows /
# POSIX filesystems. Anything outside is replaced with ``_`` so a
# pathological card key can never escape the approvals directory.
_FILENAME_SAFE_RE = re.compile(r"[^A-Za-z0-9._-]")


@dataclass
class ApprovalRecord:
    """One persisted approval-gate decision."""

    card_key: str = ""
    checkpoint: str = ""
    runner_name: str = ""
    status: str = "pending"
    correlation_id: str = ""
    requested_at: str = ""
    decided_at: Optional[str] = None
    decided_by: str = ""
    reason: str = ""
    notified: bool = False
    approval_code: str = ""
    head_sha: str = ""
    context: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> "ApprovalRecord":
        allowed = {f for f in cls.__dataclass_fields__}  # type: ignore[attr-defined]
        return cls(**{k: v for k, v in data.items() if k in allowed})


def _now_iso() -> str:
    """Return the current UTC time as an ISO-8601 ``Z``-suffixed string."""
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace(
        "+00:00", "Z"
    )


def _sanitize(part: str) -> str:
    """Escape filesystem-unsafe characters in a card key or checkpoint."""
    if not part:
        return "_"
    return _FILENAME_SAFE_RE.sub("_", part)


def approvals_dir(sorta_root: str | Path) -> Path:
    """Return the directory holding approval JSON files."""
    return Path(sorta_root) / ".sorta" / "approvals"


def record_path(
    sorta_root: str | Path, card_key: str, checkpoint: str,
) -> Path:
    """Build the canonical path for a single (card, checkpoint) record."""
    return approvals_dir(sorta_root) / (
        f"{_sanitize(card_key)}__{_sanitize(checkpoint)}.json"
    )


def read_decision(
    sorta_root: str | Path, card_key: str, checkpoint: str,
) -> Optional[ApprovalRecord]:
    """Read a stored record for ``(card_key, checkpoint)``.

    Returns ``None`` when the file does not exist, the JSON is malformed,
    or the recorded status is unknown. Corrupt records are logged via
    ``log_warn`` so an operator can clean them up — the store never
    raises into the runner.
    """
    path = record_path(sorta_root, card_key, checkpoint)
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        log_warn(
            f"Approval record at {path} is unreadable ({exc}); ignoring."
        )
        return None
    if not isinstance(data, dict):
        log_warn(f"Approval record at {path} is not an object; ignoring.")
        return None
    record = ApprovalRecord.from_dict(data)
    if not isinstance(record.context, dict):
        record.context = {}
    if record.status not in _VALID_STATUSES:
        log_warn(
            f"Approval record at {path} has unknown status "
            f"{record.status!r}; ignoring."
        )
        return None
    return record


def write_request(
    sorta_root: str | Path,
    card_key: str,
    checkpoint: str,
    *,
    runner_name: str,
    correlation_id: str,
    approval_code: str = "",
    head_sha: str = "",
    context: Optional[dict] = None,
) -> ApprovalRecord:
    """Persist a fresh ``pending`` record for a new approval request.

    Overwrites any existing file for the same ``(card_key, checkpoint)``
    pair so a rerun re-issues the request from a clean slate. Failures
    to write are logged but never raised — the gate logic falls back to
    re-posting on the next cycle if the file isn't there.
    """
    record = ApprovalRecord(
        card_key=card_key,
        checkpoint=checkpoint,
        runner_name=runner_name,
        status="pending",
        correlation_id=correlation_id,
        requested_at=_now_iso(),
        decided_at=None,
        decided_by="",
        reason="",
        approval_code=approval_code,
        head_sha=head_sha,
        context=dict(context or {}),
    )
    _safe_write(sorta_root, record)
    return record


def record_decision(
    sorta_root: str | Path,
    card_key: str,
    checkpoint: str,
    *,
    status: str,
    decided_by: str = "",
    reason: str = "",
    runner_name: str = "",
    correlation_id: str = "",
) -> ApprovalRecord:
    """Persist an ``approved`` / ``rejected`` decision.

    Reads the existing record (if any) so the original ``requested_at``
    and ``correlation_id`` are preserved. Falls back to a fresh record
    when no prior request exists (e.g. when an operator runs
    ``sortafit approve`` before the runner had a chance to log the
    request — uncommon but harmless).
    """
    if status not in _VALID_STATUSES:
        raise ValueError(
            f"Invalid approval status {status!r}; must be one of "
            f"{sorted(_VALID_STATUSES)}."
        )
    existing = read_decision(sorta_root, card_key, checkpoint)
    if existing is None:
        existing = ApprovalRecord(
            card_key=card_key,
            checkpoint=checkpoint,
            runner_name=runner_name,
            correlation_id=correlation_id,
            requested_at=_now_iso(),
        )
    existing.status = status
    existing.decided_at = _now_iso()
    if decided_by:
        existing.decided_by = decided_by
    if reason:
        existing.reason = reason
    if correlation_id and not existing.correlation_id:
        existing.correlation_id = correlation_id
    if runner_name and not existing.runner_name:
        existing.runner_name = runner_name
    _safe_write(sorta_root, existing)
    return existing


def clear(
    sorta_root: str | Path, card_key: str, checkpoint: str,
) -> None:
    """Remove the persisted record for ``(card_key, checkpoint)`` if any."""
    path = record_path(sorta_root, card_key, checkpoint)
    try:
        path.unlink(missing_ok=True)
    except OSError as exc:
        log_warn(f"Failed to clear approval record {path}: {exc}")


def mark_notified(
    sorta_root: str | Path, card_key: str, checkpoint: str,
) -> None:
    """Set ``notified=True`` on a stored record so callers don't re-notify.

    Used by the approval gate to ensure a rejection comment is posted to
    the card exactly once even when subsequent polling cycles re-read
    the same persisted ``rejected`` decision.
    """
    record = read_decision(sorta_root, card_key, checkpoint)
    if record is None or record.notified:
        return
    record.notified = True
    _safe_write(sorta_root, record)


def _safe_write(sorta_root: str | Path, record: ApprovalRecord) -> None:
    """Best-effort, atomic persist of an ``ApprovalRecord`` to disk.

    The JSON is written to a temp file in the same directory and swapped in
    with ``os.replace`` so a crash (or a concurrent reader such as the CLI)
    never observes a half-written record. On failure the previous record is
    left untouched and the temp file is removed.
    """
    path = record_path(sorta_root, record.card_key, record.checkpoint)
    tmp_name = ""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(record.to_dict(), indent=2, sort_keys=True)
        fd, tmp_name = tempfile.mkstemp(
            dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp",
        )
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(payload)
        os.replace(tmp_name, path)
        tmp_name = ""
    except OSError as exc:
        log_warn(f"Failed to write approval record {path}: {exc}")
    finally:
        if tmp_name:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
