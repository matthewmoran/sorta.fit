"""Unit tests for team scoping — events written under team A's token are not
visible to team B and vice-versa.
"""
import pytest

from sortafit.team_server.db import open_store, query_events
from sortafit.team_server.handlers import handle_dashboard, handle_ingest


@pytest.fixture
def store(tmp_path):
    s = open_store("", sorta_root=tmp_path)
    yield s
    s.close()


def _ev(machine_id: str, event_name: str = "cycle_started") -> dict:
    return {
        "event": event_name,
        "runner": "loop",
        "machine_id": machine_id,
        "timestamp": "2026-01-01T00:00:00Z",
    }


class TestTeamScoping:
    def test_db_query_isolates_by_team(self, store):
        handle_ingest(_ev("mach-A1"), store, "core")
        handle_ingest(_ev("mach-B1"), store, "mobile")

        rows_a = query_events(store, "core")
        rows_b = query_events(store, "mobile")
        assert len(rows_a) == 1
        assert len(rows_b) == 1
        assert rows_a[0]["machine_id"] == "mach-A1"
        assert rows_b[0]["machine_id"] == "mach-B1"

    def test_dashboard_isolates_by_team(self, store):
        handle_ingest(_ev("mach-A1"), store, "core")
        handle_ingest(_ev("mach-A2"), store, "core")
        handle_ingest(_ev("mach-B1"), store, "mobile")

        status_a, payload_a = handle_dashboard({}, store, "core")
        status_b, payload_b = handle_dashboard({}, store, "mobile")

        assert status_a == 200 and status_b == 200
        machines_a = sorted(m["machine_id"] for m in payload_a["machines"])
        machines_b = sorted(m["machine_id"] for m in payload_b["machines"])
        assert machines_a == ["mach-A1", "mach-A2"]
        assert machines_b == ["mach-B1"]
        assert payload_a["team_id"] == "core"
        assert payload_b["team_id"] == "mobile"

    def test_attempt_to_pass_other_team_in_body_is_ignored(self, store):
        """The dashboard handler scopes by the authenticated team id, never the body."""
        handle_ingest(_ev("mach-A1"), store, "core")
        handle_ingest(_ev("mach-B1"), store, "mobile")

        status, payload = handle_dashboard(
            {"team_id": "core", "customer_id": "core"}, store, "mobile"
        )
        assert status == 200
        assert payload["team_id"] == "mobile"
        assert all(m["machine_id"] != "mach-A1" for m in payload["machines"])

    def test_event_body_cannot_choose_team(self, store):
        """A ``team_id`` field inside an ingested event doesn't redirect it."""
        ev = _ev("mach-B1")
        ev["team_id"] = "core"
        ev["customer_id"] = "core"
        handle_ingest(ev, store, "mobile")

        assert query_events(store, "core") == []
        assert len(query_events(store, "mobile")) == 1
