"""Sorta.Fit BYOK budget alert evaluator.

Reads ``claude_usage`` events from ``.sorta/events.jsonl``, totals the
current calendar month's spend, and emits a single ``byok_budget_alert``
event when monthly spend crosses ``BYOK_BUDGET_ALERT_PCT`` percent of
``BYOK_BUDGET_USD_MONTHLY``. The alert is also sent through
``notifications.notify()`` so it reaches Slack / Teams when configured.
De-duplicated per-month via a small JSON state file
(``.sorta/byok-budget-state.json``) plus an in-process guard.

``events.jsonl`` is append-only and never rotated, so the evaluator keeps a
per-file byte offset and per-period totals in memory and only parses lines
appended since the previous cycle (one full read per process start).

Hard-cap enforcement is intentionally out of scope -- it lives in ENT-10.
"""
from __future__ import annotations

import json
import os
import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from sortafit.config import Config
from sortafit.events import log_event
from sortafit.notifications import notify
from sortafit.pricing import format_cost
from sortafit.utils import log_warn

_STATE_FILENAME = "byok-budget-state.json"
_EVENTS_FILENAME = "events.jsonl"


def _current_period(now: datetime | None = None) -> str:
    """Return the calendar period ``YYYY-MM`` used for monthly bucketing."""
    dt = now or datetime.now(timezone.utc)
    return dt.strftime("%Y-%m")


def _state_path(sorta_root: Path | str) -> Path:
    return Path(sorta_root) / ".sorta" / _STATE_FILENAME


def _events_path(sorta_root: Path | str) -> Path:
    return Path(sorta_root) / ".sorta" / _EVENTS_FILENAME


def _read_state(sorta_root: Path | str) -> dict:
    """Read the alert state file, returning an empty dict on any error."""
    path = _state_path(sorta_root)
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _write_state(sorta_root: Path | str, state: dict) -> None:
    """Persist the alert state. Failures are logged but never raise."""
    path = _state_path(sorta_root)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(state), encoding="utf-8")
    except OSError as exc:
        log_warn(f"Failed to persist BYOK budget state: {exc}")


def _usage_cost(entry: object) -> tuple[str, float] | None:
    """Return ``(timestamp, cost)`` for a ``claude_usage`` entry, else None.

    Malformed or unparseable cost values count as ``0.0``.
    """
    if not isinstance(entry, dict) or entry.get("event") != "claude_usage":
        return None
    ts = entry.get("timestamp", "")
    if not isinstance(ts, str):
        return None
    data = entry.get("data", {})
    cost_raw = data.get("cost_usd") if isinstance(data, dict) else None
    try:
        cost = float(cost_raw)
    except (TypeError, ValueError):
        cost = 0.0
    return ts, cost


def compute_period_spend(sorta_root: Path | str, period: str) -> float:
    """Sum ``claude_usage`` events for the given ``YYYY-MM`` period.

    Pure read of the whole file — does not write, emit events, or touch the
    incremental cache used by :func:`evaluate_budget`. Malformed or
    unparseable cost values count as ``0.0`` rather than raising.
    """
    path = _events_path(sorta_root)
    if not path.exists():
        return 0.0
    total = 0.0
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    entry = json.loads(line)
                except ValueError:
                    continue
                parsed = _usage_cost(entry)
                if parsed is None or not parsed[0].startswith(period):
                    continue
                total += parsed[1]
    except OSError:
        return 0.0
    return round(total, 6)


@dataclass
class _ScanState:
    """Incremental scan position and per-period totals for one events file."""

    offset: int = 0
    identity: tuple[int, int] = (0, 0)
    totals: dict[str, float] = field(default_factory=dict)


_SCAN_LOCK = threading.Lock()
_SCAN_STATES: dict[str, _ScanState] = {}
# In-process alert guard so a state file that cannot be written does not
# re-send the notification every cycle. Keyed by (sorta_root, period).
_ALERTED: set[tuple[str, str]] = set()


def _incremental_period_spend(sorta_root: Path | str, period: str) -> float:
    """Return the period's spend, parsing only lines appended since last call.

    Only complete (newline-terminated) lines are consumed so a writer caught
    mid-append is picked up on the next cycle. If the file shrank or was
    replaced, the cache is discarded and the file is rescanned from the top.
    """
    path = _events_path(sorta_root)
    key = str(path.resolve())
    with _SCAN_LOCK:
        try:
            st = os.stat(path)
        except OSError:
            _SCAN_STATES.pop(key, None)
            return 0.0
        identity = (st.st_dev, st.st_ino)
        state = _SCAN_STATES.get(key)
        if state is None or st.st_size < state.offset or state.identity != identity:
            state = _ScanState(identity=identity)
            _SCAN_STATES[key] = state
        if st.st_size > state.offset:
            try:
                with open(path, "rb") as fh:
                    fh.seek(state.offset)
                    chunk = fh.read(st.st_size - state.offset)
            except OSError:
                return round(state.totals.get(period, 0.0), 6)
            end = chunk.rfind(b"\n")
            if end >= 0:
                for raw in chunk[: end + 1].splitlines():
                    raw = raw.strip()
                    if not raw:
                        continue
                    try:
                        entry = json.loads(raw.decode("utf-8", errors="replace"))
                    except ValueError:
                        continue
                    parsed = _usage_cost(entry)
                    if parsed is None:
                        continue
                    ts, cost = parsed
                    bucket = ts[:7]
                    state.totals[bucket] = state.totals.get(bucket, 0.0) + cost
                state.offset += end + 1
        return round(state.totals.get(period, 0.0), 6)


def evaluate_budget(config: Config, now: datetime | None = None) -> bool:
    """Emit and notify a ``byok_budget_alert`` when the threshold is crossed.

    The alert is written to the event log and dispatched through
    :func:`sortafit.notifications.notify` (Slack / Teams when configured).

    No-ops when:
      * ``byok_budget_usd_monthly`` is 0 (alerts disabled / gated off);
      * ``byok_budget_alert_pct`` is non-positive;
      * the current period's spend has not yet crossed the threshold;
      * an alert has already been emitted for the current period.

    Returns True when an alert was emitted, False otherwise.
    """
    if not getattr(config, "byok_budget_usd_monthly", 0.0):
        return False
    pct = int(getattr(config, "byok_budget_alert_pct", 80) or 0)
    if pct <= 0:
        return False
    limit = float(config.byok_budget_usd_monthly)
    if limit <= 0:
        return False

    period = _current_period(now)
    alert_key = (str(Path(config.sorta_root).resolve()), period)
    if alert_key in _ALERTED:
        return False
    state = _read_state(config.sorta_root)
    if state.get("last_alert_period") == period:
        return False

    spent = _incremental_period_spend(config.sorta_root, period)
    threshold = limit * (pct / 100.0)
    if spent < threshold:
        return False

    pct_used = round((spent / limit) * 100.0, 2) if limit > 0 else 0.0
    fields = {
        "period": period,
        "spent_usd": format_cost(spent),
        "limit_usd": format_cost(limit),
        "pct_used": str(pct_used),
        "alert_threshold_pct": str(pct),
    }
    log_event("byok_budget_alert", config, runner_name="loop", **fields)

    # Record the alert before notifying so a slow or failing webhook can
    # never cause a second alert for the same period.
    _ALERTED.add(alert_key)
    state["last_alert_period"] = period
    _write_state(config.sorta_root, state)

    try:
        notify(config, "byok_budget_alert", runner_name="loop", **fields)
    except Exception as exc:
        log_warn(f"BYOK budget alert notification failed: {exc}")
    return True
