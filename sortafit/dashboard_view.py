"""Shared dashboard view-model derivation.

Both the local setup-wizard dashboard (``sortafit.setup.server``) and the team
companion server (``sortafit.team_server.handlers``) consume the same event log
shape and need to render the same per-machine state. Keeping the derivation
here lets both sides share the implementation — moving or renaming a private
helper inside ``setup.server`` no longer silently breaks the team server.

The derivation is pure: given a list of event dicts (oldest-first) and a
``sorta_root`` ``Path``, returns the dashboard state dict. The only filesystem
read is ``<sorta_root>/.rate-limited`` — the team server can pass a non-existent
path here without consequence.
"""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any


def tail_jsonl(file_path: Path, max_lines: int = 200) -> list[dict]:
    """Read the last N lines of a JSONL file, skipping malformed entries."""
    if not file_path.exists():
        return []
    try:
        content = file_path.read_text(encoding="utf-8", errors="replace")
    except Exception:
        return []
    lines = content.splitlines()
    tail = lines[-max_lines:] if len(lines) > max_lines else lines
    result: list[dict] = []
    for line in tail:
        line = line.strip()
        if not line:
            continue
        try:
            result.append(json.loads(line))
        except (json.JSONDecodeError, ValueError):
            continue
    return result


def derive_dashboard_state(
    events: list[dict], sorta_root: Path | None
) -> dict[str, Any]:
    """Derive the dashboard view model from parsed event log entries.

    ``events`` is expected to be oldest-first (the ``events.jsonl`` shape).
    ``sorta_root`` is only used to read ``<sorta_root>/.rate-limited`` —
    callers that don't track rate-limit state (e.g. the team server) may
    pass ``None`` to skip the file lookup entirely. Missing files are
    tolerated when a path is supplied.
    """
    state: dict = {
        "active_runner": None,
        "cards_in_progress": [],
        "last_poll_time": None,
        "last_cycle": None,
        "rate_limited": False,
    }

    if not events:
        if sorta_root is not None:
            _apply_rate_limit(state, sorta_root)
        return state

    current_cycle_id = None
    for ev in reversed(events):
        if ev.get("event") == "cycle_started":
            current_cycle_id = ev.get("cycle_id")
            state["last_poll_time"] = ev.get("timestamp")
            break

    if current_cycle_id:
        started_runners: list[str] = []
        completed_runners: set[str] = set()
        for ev in events:
            if ev.get("cycle_id") != current_cycle_id:
                continue
            if ev.get("event") == "runner_started":
                started_runners.append(ev.get("runner", ""))
            elif ev.get("event") == "runner_completed":
                completed_runners.add(ev.get("runner", ""))

        for runner in reversed(started_runners):
            if runner and runner not in completed_runners:
                state["active_runner"] = runner
                break

    if current_cycle_id:
        for ev in events:
            if ev.get("cycle_id") != current_cycle_id:
                continue
            if ev.get("event") == "card_processed":
                data = ev.get("data", {})
                card_key = data.get("card_key", "")
                if card_key:
                    state["cards_in_progress"].append({
                        "card_key": card_key,
                        "runner": ev.get("runner", ""),
                        "outcome": data.get("outcome", ""),
                    })

    last_completed_cycle_id = None
    last_completed_outcome = "completed"
    for ev in reversed(events):
        if ev.get("event") == "cycle_completed":
            last_completed_cycle_id = ev.get("cycle_id")
            data = ev.get("data", {})
            last_completed_outcome = data.get("outcome", "completed")
            break

    if last_completed_cycle_id:
        runner_counts: dict[str, int] = {}
        for ev in events:
            if ev.get("cycle_id") != last_completed_cycle_id:
                continue
            if ev.get("event") == "runner_completed":
                name = ev.get("runner", "unknown")
                data = ev.get("data", {})
                try:
                    count = int(data.get("cards_processed", "0"))
                except (ValueError, TypeError):
                    count = 0
                runner_counts[name] = runner_counts.get(name, 0) + count
        state["last_cycle"] = {
            "outcome": last_completed_outcome,
            "cycle_id": last_completed_cycle_id,
            "runners": [
                {"name": name, "cards_processed": count}
                for name, count in runner_counts.items()
            ],
        }

    if sorta_root is not None:
        _apply_rate_limit(state, sorta_root)

    return state


def _apply_rate_limit(state: dict, sorta_root: Path) -> None:
    rate_file = sorta_root / ".rate-limited"
    if not rate_file.exists():
        return
    try:
        reset_epoch = int(rate_file.read_text().strip())
        state["rate_limited"] = int(time.time()) < reset_epoch
    except (ValueError, FileNotFoundError):
        pass
