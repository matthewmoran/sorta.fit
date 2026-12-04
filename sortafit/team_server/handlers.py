"""Pure handler functions for the team companion server.

Each handler returns ``(status, body_dict)``. They are unit-testable on their
own — see ``tests/unit/test_team_server_*.py``.

Authenticated handlers take the ``team_id`` resolved from the caller's team
access token (see ``sortafit.team_server.auth``). Every read and write is
scoped to that team id; nothing in the request body can change it.
"""
from __future__ import annotations

import json
from typing import Any

from sortafit.dashboard_view import derive_dashboard_state
from sortafit.team_server.db import (
    EventStore,
    insert_events,
    list_machines,
    query_events,
)


REQUIRED_EVENT_FIELDS = ("event", "timestamp", "machine_id")
DEFAULT_DASHBOARD_LIMIT = 1000
DEFAULT_PER_MACHINE_EVENT_LIMIT = 500


def _err(status: int, message: str) -> tuple[int, dict]:
    return status, {"error": message}


def handle_healthz() -> tuple[int, dict]:
    """``GET /healthz`` — unauthenticated liveness check."""
    return 200, {"status": "ok"}


def handle_ingest(
    body: Any,
    store: EventStore,
    team_id: str | None,
) -> tuple[int, dict]:
    """``POST /api/v1/events`` — store one event or a batch for ``team_id``."""
    if not team_id:
        return _err(401, "Unauthorized")

    if isinstance(body, dict):
        events = [body]
    elif isinstance(body, list):
        events = body
    else:
        return _err(422, "Body must be a JSON object or array of objects")

    cleaned: list[dict] = []
    for entry in events:
        if not isinstance(entry, dict):
            return _err(422, "Each event must be a JSON object")
        for field in REQUIRED_EVENT_FIELDS:
            if not entry.get(field):
                return _err(422, f"Event missing required field: {field}")
        cleaned.append(entry)

    written = insert_events(store, team_id, cleaned)
    return 200, {"success": True, "written": written}


def handle_dashboard(
    body: dict,
    store: EventStore,
    team_id: str | None,
) -> tuple[int, dict]:
    """``POST /api/v1/dashboard`` — aggregated view-model across machines.

    Fetches recent events for the authenticated team in one query and groups
    them per machine in Python. The previous implementation issued one
    ``query_events`` per machine on top of ``list_machines``; with N machines
    that produced N+1 queries per dashboard poll (every 5s per connected
    client). The single-query approach scales linearly with row count rather
    than machine count.
    """
    if not team_id:
        return _err(401, "Unauthorized")

    try:
        limit = int(body.get("limit", DEFAULT_DASHBOARD_LIMIT))
    except (TypeError, ValueError):
        limit = DEFAULT_DASHBOARD_LIMIT
    limit = max(1, min(limit, 10000))

    all_events = query_events(store, team_id, limit=limit)
    by_machine: dict[str, list[dict]] = {}
    for ev in all_events:
        mid = ev.get("machine_id") or ""
        if not mid:
            continue
        by_machine.setdefault(mid, []).append(ev)

    machine_ids = list_machines(store, team_id)
    for mid in machine_ids:
        by_machine.setdefault(mid, [])

    machine_views: list[dict] = []
    rate_limited_machines = 0
    active_runners: set[str] = set()
    cards_in_progress_total = 0

    for machine_id in sorted(by_machine.keys()):
        machine_events = by_machine[machine_id][-DEFAULT_PER_MACHINE_EVENT_LIMIT:]
        view = derive_dashboard_state(machine_events, None)
        view["machine_id"] = machine_id
        view["events_seen"] = len(machine_events)
        machine_views.append(view)

        if view.get("active_runner"):
            active_runners.add(view["active_runner"])
        cards_in_progress_total += len(view.get("cards_in_progress") or [])
        if view.get("rate_limited"):
            rate_limited_machines += 1

    payload = {
        "team_id": team_id,
        "machines": machine_views,
        "totals": {
            "machine_count": len(machine_views),
            "active_runners": sorted(active_runners),
            "cards_in_progress": cards_in_progress_total,
            "rate_limited_machines": rate_limited_machines,
        },
    }
    return 200, payload


def parse_body_json(raw: bytes) -> tuple[bool, Any]:
    """Decode a JSON request body. Returns ``(ok, value_or_error)``."""
    if not raw:
        return True, {}
    try:
        return True, json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        return False, str(exc)
