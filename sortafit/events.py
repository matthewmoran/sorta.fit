"""Sorta.Fit event logger — port of log_event() from core/utils.sh

Appends structured JSON events to ``.sorta/events.jsonl`` (and forwards them
to the optional team server) plus human-readable ``.sorta/failures.log``
records.
"""
import json
import threading
from datetime import datetime, timezone
from pathlib import Path

from sortafit import team_event_uploader
from sortafit.config import Config


# Module-level lock so concurrent workers (parallel-card dispatch) cannot
# interleave appends to events.jsonl. Append-write atomicity is best-effort
# on Windows even for short writes; this lock makes the guarantee uniform
# across platforms.
_LOG_LOCK = threading.Lock()


def log_event(
    event_type: str,
    config: Config,
    runner_name: str = "",
    cycle_id: str = "",
    **data: str,
) -> None:
    """Append a structured JSON event to .sorta/events.jsonl.

    ``cycle_id`` defaults to ``config.current_cycle_id`` (set by the polling
    loop for the duration of each cycle), so runner and card events are
    correlated with their cycle without threading the id through every
    call; an explicitly passed ``cycle_id`` always wins.

    Non-blocking, failure-tolerant (matches bash behavior). Safe for use
    from concurrent threads -- writes are serialized via ``_LOG_LOCK`` so
    JSONL stays valid. When the team server uploader is configured the
    same entry is forwarded asynchronously; that side-effect is also
    non-blocking and failure-tolerant.
    """
    try:
        if config.event_logging != "on":
            return

        if not cycle_id:
            current = getattr(config, "current_cycle_id", "")
            if isinstance(current, str):
                cycle_id = current

        entry: dict = {
            "timestamp": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            "event": event_type,
            "runner": runner_name or "unknown",
            "machine_id": config.machine_id,
        }
        if cycle_id:
            entry["cycle_id"] = cycle_id
        if data:
            entry["data"] = {k: str(v) for k, v in data.items()}

        if config.dry_run:
            if "data" not in entry:
                entry["data"] = {}
            entry["data"]["dry_run"] = "true"

        event_dir = Path(config.sorta_root) / ".sorta"
        try:
            event_dir.mkdir(parents=True, exist_ok=True)
            with _LOG_LOCK:
                with open(event_dir / "events.jsonl", "a", encoding="utf-8") as f:
                    f.write(json.dumps(entry) + "\n")
        except Exception:
            pass  # local write may fail (e.g. read-only fs) — keep going

        try:
            team_event_uploader.enqueue(entry)
        except Exception:
            pass
    except Exception:
        pass  # failure-tolerant, matching bash behavior


def log_failure(
    config: Config,
    runner_name: str,
    card_key: str,
    category: str = "",
    detail: str = "",
) -> None:
    """Append a human-readable failure record to ``.sorta/failures.log``.

    Complements the structured ``card_processed`` event with an at-a-glance,
    greppable log an operator can review to see *why* a card failed (the Claude
    stderr, the non-progress blocker, the setup error) without opening the
    board. Non-blocking and failure-tolerant, and serialized via the same lock
    as ``log_event`` so concurrent workers don't interleave blocks.

    No-op when event logging is disabled or when there is nothing to record.
    """
    try:
        if config.event_logging != "on":
            return
        if not (category or (detail and detail.strip())):
            return

        ts = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        header = f"[{ts}] {runner_name or 'unknown'} {card_key or '-'}"
        if category:
            header += f" ({category})"
        if config.dry_run:
            header += " [dry-run]"

        block = header + "\n"
        body = (detail or "").strip()
        if body:
            block += "\n".join(f"    {line}" for line in body.splitlines()) + "\n"

        path = Path(config.sorta_root) / ".sorta" / "failures.log"
        try:
            with _LOG_LOCK:
                path.parent.mkdir(parents=True, exist_ok=True)
                with open(path, "a", encoding="utf-8") as f:
                    f.write(block + "\n")
        except Exception:
            pass
    except Exception:
        pass  # failure-tolerant
