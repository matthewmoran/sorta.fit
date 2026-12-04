"""Integration tests for the events API — end-to-end event logging to query (SF-23)."""
import json

from sortafit.config import Config
from sortafit.events import log_event
from sortafit.setup.server import _handle_events


def _make_config(tmp_path):
    (tmp_path / ".sorta").mkdir(exist_ok=True)
    return Config(
        board_adapter="jira", board_domain="test.atlassian.net",
        board_project_key="TEST", target_repo=str(tmp_path),
        sorta_root=str(tmp_path), event_logging="on",
    )


class TestEventsApiIntegration:
    def test_write_events_then_query(self, tmp_path):
        config = _make_config(tmp_path)
        cycle_id = "int-test-events-1"

        log_event("cycle_started", config, runner_name="loop", cycle_id=cycle_id)
        log_event("runner_started", config, runner_name="refine", cycle_id=cycle_id)
        log_event(
            "card_processed", config, runner_name="refine",
            cycle_id=cycle_id, card_key="TEST-1", outcome="success",
        )
        log_event(
            "card_processed", config, runner_name="refine",
            cycle_id=cycle_id, card_key="TEST-2", outcome="skipped",
        )
        log_event(
            "card_processed", config, runner_name="refine",
            cycle_id=cycle_id, card_key="TEST-3", outcome="success",
        )
        log_event(
            "runner_completed", config, runner_name="refine",
            cycle_id=cycle_id, cards_processed="3",
        )
        log_event("cycle_completed", config, runner_name="loop", cycle_id=cycle_id)

        status, data = _handle_events({}, tmp_path)
        assert status == 200
        assert data["success"] is True
        assert data["total"] == 7
        assert len(data["events"]) == 7

    def test_filter_by_runner_integration(self, tmp_path):
        config = _make_config(tmp_path)

        log_event("runner_started", config, runner_name="refine", cycle_id="c-1")
        log_event("runner_started", config, runner_name="code", cycle_id="c-1")
        log_event("runner_completed", config, runner_name="refine", cycle_id="c-1")
        log_event("runner_completed", config, runner_name="code", cycle_id="c-1")

        status, data = _handle_events({"runner": "refine"}, tmp_path)
        assert status == 200
        assert data["total"] == 2
        assert all(ev["runner"] == "refine" for ev in data["events"])

    def test_cycle_id_grouping_preserved(self, tmp_path):
        config = _make_config(tmp_path)

        log_event("cycle_started", config, runner_name="loop", cycle_id="cycle-A")
        log_event("runner_started", config, runner_name="refine", cycle_id="cycle-A")
        log_event("cycle_completed", config, runner_name="loop", cycle_id="cycle-A")

        status, data = _handle_events({}, tmp_path)
        assert status == 200
        cycle_ids = {ev.get("cycle_id") for ev in data["events"]}
        assert "cycle-A" in cycle_ids

    def test_response_structure(self, tmp_path):
        config = _make_config(tmp_path)
        log_event("cycle_started", config, runner_name="loop", cycle_id="c-1")

        status, data = _handle_events({"offset": 0, "limit": 50}, tmp_path)
        assert status == 200
        assert "success" in data
        assert "events" in data
        assert "total" in data
        assert "offset" in data
        assert "limit" in data
        assert isinstance(data["events"], list)
        assert isinstance(data["total"], int)

    def test_filter_combined_integration(self, tmp_path):
        config = _make_config(tmp_path)

        log_event(
            "card_processed", config, runner_name="code",
            cycle_id="c-1", card_key="TEST-1", outcome="failed",
        )
        log_event(
            "card_processed", config, runner_name="refine",
            cycle_id="c-1", card_key="TEST-1", outcome="success",
        )
        log_event(
            "card_processed", config, runner_name="code",
            cycle_id="c-1", card_key="TEST-2", outcome="failed",
        )

        status, data = _handle_events(
            {"runner": "code", "outcome": "failed"}, tmp_path
        )
        assert status == 200
        assert data["total"] == 2
        assert all(ev["runner"] == "code" for ev in data["events"])
        assert all(ev["data"]["outcome"] == "failed" for ev in data["events"])
