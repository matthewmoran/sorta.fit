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


def _cycle_keys(events: list[dict]) -> list[Any]:
    """Return the cycle each event belongs to, index-aligned with ``events``.

    An event's own ``cycle_id`` wins. Events without one (every
    ``runner_*`` / ``card_processed`` event written before ``log_event``
    defaulted ``cycle_id`` to ``config.current_cycle_id``) are assigned by
    position: they belong to the cycle whose ``cycle_started`` marker most
    recently opened and whose ``cycle_completed`` hasn't closed it yet.
    Events outside any open cycle get ``None``. Cycle markers that lack a
    ``cycle_id`` themselves get a synthetic positional key so even the
    oldest logs group correctly.
    """
    keys: list[Any] = []
    open_key: Any = None
    for idx, ev in enumerate(events):
        name = ev.get("event")
        own = ev.get("cycle_id") or None
        if name == "cycle_started":
            open_key = own if own is not None else ("__position__", idx)
            keys.append(open_key)
        elif name == "cycle_completed":
            keys.append(own if own is not None else open_key)
            # A completed marker ends whatever cycle was open -- including a
            # crashed one that never logged its own completion.
            open_key = None
        else:
            keys.append(own if own is not None else open_key)
    return keys


def derive_dashboard_state(
    events: list[dict], sorta_root: Path | None
) -> dict[str, Any]:
    """Derive the dashboard view model from parsed event log entries.

    ``events`` is expected to be oldest-first (the ``events.jsonl`` shape).
    ``sorta_root`` is only used to read ``<sorta_root>/.rate-limited`` —
    callers that don't track rate-limit state (e.g. the team server) may
    pass ``None`` to skip the file lookup entirely. Missing files are
    tolerated when a path is supplied.

    Runner and card events are grouped into cycles by ``cycle_id`` when they
    carry one, otherwise by their position between the ``cycle_started`` /
    ``cycle_completed`` markers (see ``_cycle_keys``).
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

    keys = _cycle_keys(events)

    current_key: Any = None
    for idx in range(len(events) - 1, -1, -1):
        ev = events[idx]
        if ev.get("event") == "cycle_started":
            current_key = keys[idx]
            state["last_poll_time"] = ev.get("timestamp")
            break

    if current_key is not None:
        started_runners: list[str] = []
        completed_runners: set[str] = set()
        for ev, key in zip(events, keys):
            if key != current_key:
                continue
            name = ev.get("event")
            if name == "runner_started":
                started_runners.append(ev.get("runner", ""))
            elif name == "runner_completed":
                completed_runners.add(ev.get("runner", ""))
            elif name == "card_processed":
                data = ev.get("data") or {}
                card_key = data.get("card_key", "")
                if card_key:
                    state["cards_in_progress"].append({
                        "card_key": card_key,
                        "runner": ev.get("runner", ""),
                        "outcome": data.get("outcome", ""),
                    })

        for runner in reversed(started_runners):
            if runner and runner not in completed_runners:
                state["active_runner"] = runner
                break

    last_completed_idx = None
    for idx in range(len(events) - 1, -1, -1):
        if events[idx].get("event") == "cycle_completed":
            last_completed_idx = idx
            break

    if last_completed_idx is not None and keys[last_completed_idx] is not None:
        completed_ev = events[last_completed_idx]
        completed_key = keys[last_completed_idx]
        data = completed_ev.get("data") or {}
        last_completed_outcome = data.get("outcome", "completed")
        runner_counts: dict[str, int] = {}
        for ev, key in zip(events, keys):
            if key != completed_key:
                continue
            if ev.get("event") == "runner_completed":
                name = ev.get("runner", "unknown")
                ev_data = ev.get("data") or {}
                try:
                    count = int(ev_data.get("cards_processed", "0"))
                except (ValueError, TypeError):
                    count = 0
                runner_counts[name] = runner_counts.get(name, 0) + count
        state["last_cycle"] = {
            "outcome": last_completed_outcome,
            "cycle_id": completed_ev.get("cycle_id"),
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
