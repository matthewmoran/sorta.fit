"""Sorta.Fit BYOK budget alert evaluator.

Reads ``claude_usage`` events from ``.sorta/events.jsonl``, totals the
current calendar month's spend, and emits a single ``byok_budget_alert``
event when monthly spend crosses ``BYOK_BUDGET_ALERT_PCT`` percent of
``BYOK_BUDGET_USD_MONTHLY``. De-duplicated per-month via a small JSON
state file (``.sorta/byok-budget-state.json``).

Hard-cap enforcement is intentionally out of scope -- it lives in ENT-10.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

from sortafit.config import Config
from sortafit.events import log_event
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


def compute_period_spend(sorta_root: Path | str, period: str) -> float:
    """Sum ``claude_usage`` events for the given ``YYYY-MM`` period.

    Pure read — does not write or emit events. Malformed or unparseable
    cost values count as ``0.0`` rather than raising.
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
                if entry.get("event") != "claude_usage":
                    continue
                ts = entry.get("timestamp", "")
                if not isinstance(ts, str) or not ts.startswith(period):
                    continue
                data = entry.get("data", {})
                cost_raw = data.get("cost_usd") if isinstance(data, dict) else None
                try:
                    total += float(cost_raw)
                except (TypeError, ValueError):
                    continue
    except OSError:
        return 0.0
    return round(total, 6)


def evaluate_budget(config: Config, now: datetime | None = None) -> bool:
    """Emit a ``byok_budget_alert`` event when the threshold is crossed.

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
    state = _read_state(config.sorta_root)
    if state.get("last_alert_period") == period:
        return False

    spent = compute_period_spend(config.sorta_root, period)
    threshold = limit * (pct / 100.0)
    if spent < threshold:
        return False

    pct_used = round((spent / limit) * 100.0, 2) if limit > 0 else 0.0
    log_event(
        "byok_budget_alert",
        config,
        runner_name="loop",
        period=period,
        spent_usd=format_cost(spent),
        limit_usd=format_cost(limit),
        pct_used=str(pct_used),
        alert_threshold_pct=str(pct),
    )

    state["last_alert_period"] = period
    _write_state(config.sorta_root, state)
    return True
