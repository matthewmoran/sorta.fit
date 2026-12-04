"""Unit tests for the team-server dashboard view-model derivation."""
import pytest

from sortafit.team_server.db import open_store
from sortafit.team_server.handlers import (
    DEFAULT_PER_MACHINE_EVENT_LIMIT,
    handle_dashboard,
    handle_ingest,
)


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

    def test_quiet_machine_not_starved_by_busy_machine(self, store):
        """Regression: the dashboard loaded the newest N events for the whole
        team and split them per machine afterwards, so one chatty machine
        pushed a quiet machine's events out of the window entirely."""
        handle_ingest(
            [_ev("quiet", "cycle_started", cycle_id="q-1",
                 timestamp="2026-01-01T00:00:00Z"),
             _ev("quiet", "runner_started", cycle_id="q-1", runner="code",
                 timestamp="2026-01-01T00:00:01Z")],
            store, TEAM_ID,
        )
        busy = [
            _ev("busy", "cycle_started", cycle_id=f"b-{i}",
                timestamp=f"2026-01-02T00:{i // 60:02d}:{i % 60:02d}Z")
            for i in range(1200)
        ]
        handle_ingest(busy, store, TEAM_ID)

        status, payload = handle_dashboard({}, store, TEAM_ID)
        assert status == 200
        machines = {m["machine_id"]: m for m in payload["machines"]}
        assert machines["quiet"]["events_seen"] == 2
        assert machines["quiet"]["active_runner"] == "code"
        # The busy machine is capped by the per-machine limit.
        assert machines["busy"]["events_seen"] == DEFAULT_PER_MACHINE_EVENT_LIMIT

    def test_each_machine_queried_with_per_machine_limit(self, store, monkeypatch):
        for i in range(3):
            _seed_machine(store, f"mach-{i}", cycle_id=f"c-{i}")

        from sortafit.team_server import handlers as h

        calls: list[dict] = []
        original = h.query_events

        def spy(*args, **kwargs):
            calls.append(kwargs)
            return original(*args, **kwargs)

        monkeypatch.setattr(h, "query_events", spy)
        status, payload = handle_dashboard({"limit": 50}, store, TEAM_ID)
        assert status == 200
        assert sorted(c.get("machine_id") for c in calls) == [
            "mach-0", "mach-1", "mach-2"]
        assert all(c.get("limit") == 50 for c in calls)

    def test_backlog_replayed_after_outage_is_not_latest(self, store):
        """Events are placed by their own timestamp: a backlog uploaded after
        an outage must not be read as the machine's current state."""
        # Current state (uploaded live): machine is mid-cycle in `code`.
        handle_ingest(
            [_ev("mach-A", "cycle_started", cycle_id="c-2",
                 timestamp="2026-01-02T10:00:00Z"),
             _ev("mach-A", "runner_started", cycle_id="c-2", runner="code",
                 timestamp="2026-01-02T10:00:01Z")],
            store, TEAM_ID,
        )
        # Older, completed cycle arrives later from the uploader's spool.
        handle_ingest(
            [_ev("mach-A", "cycle_started", cycle_id="c-1",
                 timestamp="2026-01-01T09:00:00Z"),
             _ev("mach-A", "runner_started", cycle_id="c-1", runner="refine",
                 timestamp="2026-01-01T09:00:01Z"),
             _ev("mach-A", "runner_completed", cycle_id="c-1", runner="refine",
                 timestamp="2026-01-01T09:00:02Z"),
             _ev("mach-A", "cycle_completed", cycle_id="c-1",
                 timestamp="2026-01-01T09:00:03Z")],
            store, TEAM_ID,
        )
        status, payload = handle_dashboard({}, store, TEAM_ID)
        assert status == 200
        view = payload["machines"][0]
        assert view["active_runner"] == "code"


class TestIngestDedupe:
    def test_retried_batch_is_not_double_counted(self, store):
        batch = [
            _ev("mach-A", "cycle_started", cycle_id="c", event_uuid="u-1"),
            _ev("mach-A", "runner_started", cycle_id="c", event_uuid="u-2"),
        ]
        # ``_ev`` tucks unknown kwargs into ``data``; hoist the uuid back up.
        for ev in batch:
            ev["event_uuid"] = ev["data"].pop("event_uuid")
        status, body = handle_ingest(batch, store, TEAM_ID)
        assert (status, body["written"]) == (200, 2)
        status, body = handle_ingest(batch, store, TEAM_ID)
        assert status == 200
        assert body["written"] == 0
        assert body["duplicates"] == 2
