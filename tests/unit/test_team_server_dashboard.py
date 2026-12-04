"""Unit tests for the team-server dashboard view-model derivation."""
import pytest

from sortafit.team_server.db import open_store
from sortafit.team_server.handlers import handle_dashboard, handle_ingest


@pytest.fixture
def store(tmp_path):
    s = open_store("", sorta_root=tmp_path)
    yield s
    s.close()


TEAM_ID = "core"


def _ev(machine_id, event, **extras):
    base = {
        "event": event,
        "runner": extras.pop("runner", "loop"),
        "machine_id": machine_id,
        "timestamp": extras.pop("timestamp", "2026-01-01T00:00:00Z"),
    }
    if "cycle_id" in extras:
        base["cycle_id"] = extras.pop("cycle_id")
    if extras:
        base["data"] = extras
    return base


def _seed_machine(store, machine_id, cycle_id="cycle-1"):
    """Seed events for a single machine: one full completed cycle."""
    handle_ingest(_ev(machine_id, "cycle_started", cycle_id=cycle_id, runner="loop"),
                  store, TEAM_ID)
    handle_ingest(_ev(machine_id, "runner_started", cycle_id=cycle_id, runner="refine"),
                  store, TEAM_ID)
    handle_ingest(_ev(machine_id, "card_processed", cycle_id=cycle_id, runner="refine",
                      card_key="X-1", outcome="success"),
                  store, TEAM_ID)
    handle_ingest(_ev(machine_id, "runner_completed", cycle_id=cycle_id, runner="refine",
                      cards_processed="1"),
                  store, TEAM_ID)
    handle_ingest(_ev(machine_id, "cycle_completed", cycle_id=cycle_id, runner="loop"),
                  store, TEAM_ID)


class TestMultiMachineAggregation:
    def test_each_machine_has_own_view(self, store):
        _seed_machine(store, "mach-A", cycle_id="cyc-A")
        _seed_machine(store, "mach-B", cycle_id="cyc-B")

        status, payload = handle_dashboard({}, store, TEAM_ID)
        assert status == 200
        assert payload["totals"]["machine_count"] == 2
        machine_ids = sorted(m["machine_id"] for m in payload["machines"])
        assert machine_ids == ["mach-A", "mach-B"]
        for view in payload["machines"]:
            assert view["last_cycle"] is not None
            assert view["last_cycle"]["outcome"] == "completed"

    def test_active_runner_picked_up_per_machine(self, store):
        # Machine A is mid-cycle; B is idle
        handle_ingest(_ev("mach-A", "cycle_started", cycle_id="cur-A"),
                      store, TEAM_ID)
        handle_ingest(_ev("mach-A", "runner_started", cycle_id="cur-A", runner="code"),
                      store, TEAM_ID)
        _seed_machine(store, "mach-B", cycle_id="cyc-B")

        status, payload = handle_dashboard({}, store, TEAM_ID)
        assert status == 200
        machines = {m["machine_id"]: m for m in payload["machines"]}
        assert machines["mach-A"]["active_runner"] == "code"
        assert machines["mach-B"]["active_runner"] is None
        assert "code" in payload["totals"]["active_runners"]

    def test_empty_store_returns_empty_payload(self, store):
        status, payload = handle_dashboard({}, store, TEAM_ID)
        assert status == 200
        assert payload["machines"] == []
        assert payload["totals"]["machine_count"] == 0
        assert payload["totals"]["active_runners"] == []

    def test_payload_carries_team_id_and_no_tier(self, store):
        status, payload = handle_dashboard({}, store, TEAM_ID)
        assert status == 200
        assert payload["team_id"] == TEAM_ID
        assert "tier" not in payload
        assert "customer_id" not in payload

    def test_missing_team_id_returns_401(self, store):
        status, payload = handle_dashboard({}, store, "")
        assert status == 401
        status, payload = handle_dashboard({}, store, None)
        assert status == 401

    def test_cards_in_progress_aggregated(self, store):
        handle_ingest(_ev("mach-A", "cycle_started", cycle_id="c"),
                      store, TEAM_ID)
        handle_ingest(_ev("mach-A", "runner_started", cycle_id="c", runner="code"),
                      store, TEAM_ID)
        handle_ingest(_ev("mach-A", "card_processed", cycle_id="c", runner="code",
                          card_key="X-1", outcome="started"),
                      store, TEAM_ID)
        handle_ingest(_ev("mach-B", "cycle_started", cycle_id="c2"),
                      store, TEAM_ID)
        handle_ingest(_ev("mach-B", "runner_started", cycle_id="c2", runner="code"),
                      store, TEAM_ID)
        handle_ingest(_ev("mach-B", "card_processed", cycle_id="c2", runner="code",
                          card_key="X-2", outcome="started"),
                      store, TEAM_ID)

        status, payload = handle_dashboard({}, store, TEAM_ID)
        assert status == 200
        assert payload["totals"]["cards_in_progress"] == 2

    def test_dashboard_uses_single_query_for_all_machines(self, store, monkeypatch):
        """Regression: handle_dashboard pulls all events in one call rather
        than issuing one ``query_events`` per machine. The old N+1 pattern
        ran 11 queries for 10 machines on every 5s poll; the single-query
        path runs one regardless of machine count.
        """
        for i in range(5):
            _seed_machine(store, f"mach-{i}", cycle_id=f"c-{i}")

        from sortafit.team_server import handlers as h

        call_count = {"n": 0}
        original = h.query_events

        def counting_query(*args, **kwargs):
            call_count["n"] += 1
            return original(*args, **kwargs)

        monkeypatch.setattr(h, "query_events", counting_query)
        status, payload = handle_dashboard({}, store, TEAM_ID)
        assert status == 200
        assert payload["totals"]["machine_count"] == 5
        assert call_count["n"] == 1, (
            "handle_dashboard should issue exactly one query_events "
            f"regardless of machine count; saw {call_count['n']}."
        )
