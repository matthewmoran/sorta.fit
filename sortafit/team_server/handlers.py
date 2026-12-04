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
# Events loaded per machine for the dashboard view (``limit`` in the request
# body overrides it, clamped to ``MAX_PER_MACHINE_EVENT_LIMIT``).
DEFAULT_PER_MACHINE_EVENT_LIMIT = 500
MAX_PER_MACHINE_EVENT_LIMIT = 5000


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
    # ``duplicates`` counts events skipped because their ``event_uuid`` was
    # already stored (an uploader retry), so clients can tell them apart
    # from a short write.
    return 200, {
        "success": True,
        "written": written,
        "duplicates": len(cleaned) - written,
    }


def handle_dashboard(
    body: dict,
    store: EventStore,
    team_id: str | None,
) -> tuple[int, dict]:
    """``POST /api/v1/dashboard`` — aggregated view-model across machines.

    Loads the most recent ``limit`` events *per machine* (by the event's own
    timestamp) with one indexed query per machine. A single team-wide query
    split per machine afterwards let a busy machine push a quiet machine's
    events out of the window, and ordering by arrival time made a backlog
    replayed after an outage look like the latest activity.
    """
    if not team_id:
        return _err(401, "Unauthorized")

    try:
        limit = int(body.get("limit", DEFAULT_PER_MACHINE_EVENT_LIMIT))
    except (TypeError, ValueError):
        limit = DEFAULT_PER_MACHINE_EVENT_LIMIT
    limit = max(1, min(limit, MAX_PER_MACHINE_EVENT_LIMIT))

    machine_views: list[dict] = []
    rate_limited_machines = 0
    active_runners: set[str] = set()
    cards_in_progress_total = 0

    for machine_id in list_machines(store, team_id):
        machine_events = query_events(
            store, team_id, limit=limit, machine_id=machine_id,
        )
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
