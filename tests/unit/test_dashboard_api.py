"""Unit tests for dashboard API endpoints and helpers (SF-21, SF-22)."""
import json
import re
import shutil
import subprocess
import time
from pathlib import Path

import pytest

from sortafit.setup.server import (
    _tail_jsonl,
    _derive_dashboard_state,
    _derive_byok_usage_state,
    _handle_dashboard,
    _handle_events,
    _compute_analytics,
    _handle_analytics,
    _handle_byok_usage,
    _compute_team_analytics,
    _handle_team_analytics,
)


# ── _tail_jsonl ────────────────────────────────────────────────────────


class TestTailJsonl:
    def test_empty_file(self, tmp_path):
        f = tmp_path / "events.jsonl"
        f.write_text("", encoding="utf-8")
        assert _tail_jsonl(f) == []

    def test_file_not_found(self, tmp_path):
        f = tmp_path / "does_not_exist.jsonl"
        assert _tail_jsonl(f) == []

    def test_valid_jsonl(self, tmp_path):
        f = tmp_path / "events.jsonl"
        lines = [
            json.dumps({"event": "cycle_started", "timestamp": "2026-04-10T10:00:00Z"}),
            json.dumps({"event": "runner_started", "timestamp": "2026-04-10T10:00:01Z"}),
        ]
        f.write_text("\n".join(lines) + "\n", encoding="utf-8")
        result = _tail_jsonl(f)
        assert len(result) == 2
        assert result[0]["event"] == "cycle_started"
        assert result[1]["event"] == "runner_started"

    def test_malformed_lines_skipped(self, tmp_path):
        f = tmp_path / "events.jsonl"
        content = (
            json.dumps({"event": "good_one"}) + "\n"
            "not valid json\n"
            + json.dumps({"event": "good_two"}) + "\n"
            "{broken\n"
        )
        f.write_text(content, encoding="utf-8")
        result = _tail_jsonl(f)
        assert len(result) == 2
        assert result[0]["event"] == "good_one"
        assert result[1]["event"] == "good_two"

    def test_tail_limit(self, tmp_path):
        f = tmp_path / "events.jsonl"
        lines = [json.dumps({"event": f"event_{i}"}) for i in range(10)]
        f.write_text("\n".join(lines) + "\n", encoding="utf-8")
        result = _tail_jsonl(f, max_lines=3)
        assert len(result) == 3
        assert result[0]["event"] == "event_7"
        assert result[2]["event"] == "event_9"


# ── _derive_dashboard_state ───────────────────────────────────────────


def _make_event(event_type, runner="loop", cycle_id="cycle-1", **data):
    """Build a minimal event dict for testing."""
    entry = {
        "timestamp": "2026-04-10T10:00:00Z",
        "event": event_type,
        "runner": runner,
    }
    if cycle_id:
        entry["cycle_id"] = cycle_id
    if data:
        entry["data"] = {k: str(v) for k, v in data.items()}
    return entry


class TestDeriveDashboardState:
    def test_active_runner_detected(self, tmp_path):
        events = [
            _make_event("cycle_started"),
            _make_event("runner_started", runner="refine"),
        ]
        state = _derive_dashboard_state(events, tmp_path)
        assert state["active_runner"] == "refine"

    def test_no_active_runner_when_completed(self, tmp_path):
        events = [
            _make_event("cycle_started"),
            _make_event("runner_started", runner="refine"),
            _make_event("runner_completed", runner="refine", cards_processed="2"),
        ]
        state = _derive_dashboard_state(events, tmp_path)
        assert state["active_runner"] is None

    def test_cards_in_progress(self, tmp_path):
        events = [
            _make_event("cycle_started"),
            _make_event("runner_started", runner="code"),
            _make_event("card_processed", runner="code", card_key="SF-1", outcome="success"),
            _make_event("card_processed", runner="code", card_key="SF-2", outcome="skipped"),
        ]
        state = _derive_dashboard_state(events, tmp_path)
        keys = [c["card_key"] for c in state["cards_in_progress"]]
        assert "SF-1" in keys
        assert "SF-2" in keys

    def test_last_poll_time(self, tmp_path):
        events = [
            _make_event("cycle_started", cycle_id="old-cycle"),
            _make_event("cycle_completed", cycle_id="old-cycle"),
            {
                "timestamp": "2026-04-10T14:30:00Z",
                "event": "cycle_started",
                "runner": "loop",
                "cycle_id": "new-cycle",
            },
        ]
        state = _derive_dashboard_state(events, tmp_path)
        assert state["last_poll_time"] == "2026-04-10T14:30:00Z"

    def test_last_cycle_outcome_completed(self, tmp_path):
        events = [
            _make_event("cycle_started", cycle_id="c-1"),
            _make_event("runner_started", runner="refine", cycle_id="c-1"),
            _make_event("runner_completed", runner="refine", cycle_id="c-1", cards_processed="2"),
            _make_event("runner_started", runner="code", cycle_id="c-1"),
            _make_event("runner_completed", runner="code", cycle_id="c-1", cards_processed="1"),
            _make_event("cycle_completed", cycle_id="c-1"),
        ]
        state = _derive_dashboard_state(events, tmp_path)
        last = state["last_cycle"]
        assert last["outcome"] == "completed"
        runners = {r["name"]: r["cards_processed"] for r in last["runners"]}
        assert runners["refine"] == 2
        assert runners["code"] == 1

    def test_last_cycle_outcome_failed(self, tmp_path):
        events = [
            _make_event("cycle_started", cycle_id="c-fail"),
            {
                "timestamp": "2026-04-10T10:01:00Z",
                "event": "cycle_completed",
                "runner": "loop",
                "cycle_id": "c-fail",
                "data": {"outcome": "auth_failed"},
            },
        ]
        state = _derive_dashboard_state(events, tmp_path)
        assert state["last_cycle"]["outcome"] == "auth_failed"

    def test_empty_events(self, tmp_path):
        state = _derive_dashboard_state([], tmp_path)
        assert state["active_runner"] is None
        assert state["cards_in_progress"] == []
        assert state["last_poll_time"] is None
        assert state["last_cycle"] is None
        assert state["rate_limited"] is False

    def test_rate_limited_detected(self, tmp_path):
        reset_epoch = int(time.time()) + 600
        rate_file = tmp_path / ".rate-limited"
        rate_file.write_text(str(reset_epoch), encoding="utf-8")
        state = _derive_dashboard_state([], tmp_path)
        assert state["rate_limited"] is True

    def test_rate_limited_expired(self, tmp_path):
        reset_epoch = int(time.time()) - 60
        rate_file = tmp_path / ".rate-limited"
        rate_file.write_text(str(reset_epoch), encoding="utf-8")
        state = _derive_dashboard_state([], tmp_path)
        assert state["rate_limited"] is False

    def test_sorta_root_none_skips_rate_limit_lookup(self):
        """Callers without rate-limit tracking (team server) may pass None."""
        events = [_make_event("cycle_started", cycle_id="c-1")]
        state = _derive_dashboard_state(events, None)
        assert state["rate_limited"] is False
        assert state["last_poll_time"] is not None

    def test_sorta_root_none_with_empty_events(self):
        state = _derive_dashboard_state([], None)
        assert state["rate_limited"] is False
        assert state["active_runner"] is None

    def test_current_cycle_vs_previous_cycle(self, tmp_path):
        """Active runner comes from current cycle, last_cycle from previous."""
        events = [
            _make_event("cycle_started", cycle_id="c-old"),
            _make_event("runner_started", runner="refine", cycle_id="c-old"),
            _make_event("runner_completed", runner="refine", cycle_id="c-old", cards_processed="3"),
            _make_event("cycle_completed", cycle_id="c-old"),
            _make_event("cycle_started", cycle_id="c-new"),
            _make_event("runner_started", runner="code", cycle_id="c-new"),
        ]
        state = _derive_dashboard_state(events, tmp_path)
        assert state["active_runner"] == "code"
        assert state["last_cycle"]["outcome"] == "completed"
        assert state["last_cycle"]["runners"][0]["name"] == "refine"
        assert state["last_cycle"]["runners"][0]["cards_processed"] == 3


# ── _handle_dashboard ─────────────────────────────────────────────────


class TestHandleDashboard:
    def _write_events(self, sorta_root, events):
        d = sorta_root / ".sorta"
        d.mkdir(exist_ok=True)
        with open(d / "events.jsonl", "w", encoding="utf-8") as f:
            for ev in events:
                f.write(json.dumps(ev) + "\n")

    def test_returns_correct_structure(self, tmp_path):
        self._write_events(tmp_path, [
            _make_event("cycle_started", cycle_id="c-1"),
            _make_event("cycle_completed", cycle_id="c-1"),
        ])
        status, data = _handle_dashboard({}, tmp_path)
        assert status == 200
        assert "running" in data
        assert "rate_limited" in data
        assert "last_poll_time" in data
        assert "active_runner" in data
        assert "cards_in_progress" in data
        assert "last_cycle" in data
        assert "enabled_runners" in data
        assert "recent_events" in data

    def test_no_events_file(self, tmp_path):
        status, data = _handle_dashboard({}, tmp_path)
        assert status == 200
        assert data["last_poll_time"] is None
        assert data["active_runner"] is None
        assert data["cards_in_progress"] == []
        assert data["last_cycle"] is None
        assert data["recent_events"] == []

    def test_rate_limited_detection(self, tmp_path):
        reset_epoch = int(time.time()) + 600
        rate_file = tmp_path / ".rate-limited"
        rate_file.write_text(str(reset_epoch), encoding="utf-8")
        status, data = _handle_dashboard({}, tmp_path)
        assert status == 200
        assert data["rate_limited"] is True

    def test_enabled_runners_from_env(self, tmp_path):
        env_path = tmp_path / ".env"
        env_path.write_text(
            "RUNNERS_ENABLED=refine,code,review\n"
            "RUNNER_REFINE_FROM=10001\n"
            "RUNNER_REFINE_TO=10002\n"
            "RUNNER_CODE_FROM=10002\n"
            "RUNNER_CODE_TO=10003\n",
            encoding="utf-8",
        )
        adapters_dir = tmp_path / "adapters"
        adapters_dir.mkdir(exist_ok=True)
        config_sh = adapters_dir / "jira.config.sh"
        config_sh.write_text(
            'STATUS_10001="To Do"\n'
            'STATUS_10002="Refined"\n'
            'STATUS_10003="QA"\n',
            encoding="utf-8",
        )
        env_path2 = tmp_path / ".env"
        current = env_path2.read_text(encoding="utf-8")
        env_path2.write_text(current + "BOARD_ADAPTER=jira\n", encoding="utf-8")

        status, data = _handle_dashboard({}, tmp_path)
        assert status == 200
        names = [r["name"] for r in data["enabled_runners"]]
        assert "refine" in names
        assert "code" in names

    def test_recent_events_limited(self, tmp_path):
        events = [_make_event("cycle_started", cycle_id=f"c-{i}") for i in range(50)]
        self._write_events(tmp_path, events)
        status, data = _handle_dashboard({}, tmp_path)
        assert status == 200
        assert len(data["recent_events"]) <= 50

    @pytest.mark.parametrize("line", ["", "RUNNERS_ENABLED=\n"])
    def test_enabled_runners_default_matches_the_runner(self, tmp_path, line):
        """No (or a blank) RUNNERS_ENABLED shows what the runner will run."""
        from sortafit.config import Config

        (tmp_path / ".env").write_text("BOARD_ADAPTER=jira\n" + line, encoding="utf-8")
        _status, data = _handle_dashboard({}, tmp_path)
        assert [r["name"] for r in data["enabled_runners"]] == Config().runners_enabled

    def test_no_env_file_lists_no_runners(self, tmp_path):
        _status, data = _handle_dashboard({}, tmp_path)
        assert data["enabled_runners"] == []


# ── _handle_events ────────────────────────────────────────────────────


class TestHandleEvents:
    def _write_events(self, sorta_root, events):
        d = sorta_root / ".sorta"
        d.mkdir(exist_ok=True)
        with open(d / "events.jsonl", "w", encoding="utf-8") as f:
            for ev in events:
                f.write(json.dumps(ev) + "\n")

    def test_returns_events_array(self, tmp_path):
        events = [
            _make_event("cycle_started"),
            _make_event("runner_started", runner="refine"),
        ]
        self._write_events(tmp_path, events)
        status, data = _handle_events({}, tmp_path)
        assert status == 200
        assert data["success"] is True
        assert len(data["events"]) == 2
        assert data["total"] == 2

    def test_respects_limit(self, tmp_path):
        events = [_make_event("cycle_started", cycle_id=f"c-{i}") for i in range(20)]
        self._write_events(tmp_path, events)
        status, data = _handle_events({"limit": 5}, tmp_path)
        assert status == 200
        assert len(data["events"]) == 5

    def test_empty_file(self, tmp_path):
        status, data = _handle_events({}, tmp_path)
        assert status == 200
        assert data["events"] == []
        assert data["total"] == 0

    def test_limit_capped_at_max(self, tmp_path):
        # More events than the 500 cap so the cap (not the data) limits the page.
        events = [_make_event("cycle_started", cycle_id=f"c-{i}") for i in range(600)]
        self._write_events(tmp_path, events)
        status, data = _handle_events({"limit": 9999}, tmp_path)
        assert status == 200
        assert data["limit"] == 500
        assert len(data["events"]) == 500
        assert data["total"] == 600


# ── _compute_analytics ───────────────────────────────────────────────


def _make_ts_event(event_type, timestamp, runner="loop", cycle_id="cycle-1", **data):
    """Build an event dict with a specific timestamp for analytics testing."""
    entry = {
        "timestamp": timestamp,
        "event": event_type,
        "runner": runner,
    }
    if cycle_id:
        entry["cycle_id"] = cycle_id
    if data:
        entry["data"] = {k: str(v) for k, v in data.items()}
    return entry


class TestComputeAnalyticsCycleEfficiency:
    def test_active_vs_idle_cycles(self):
        events = [
            _make_ts_event("cycle_started", "2026-04-10T10:00:00Z", cycle_id="c-1"),
            _make_ts_event("runner_started", "2026-04-10T10:00:01Z", runner="refine", cycle_id="c-1"),
            _make_ts_event("runner_completed", "2026-04-10T10:00:10Z", runner="refine", cycle_id="c-1", cards_processed="2"),
            _make_ts_event("cycle_completed", "2026-04-10T10:00:11Z", cycle_id="c-1", outcome="completed"),
            _make_ts_event("cycle_started", "2026-04-10T10:01:00Z", cycle_id="c-2"),
            _make_ts_event("runner_started", "2026-04-10T10:01:01Z", runner="refine", cycle_id="c-2"),
            _make_ts_event("runner_completed", "2026-04-10T10:01:05Z", runner="refine", cycle_id="c-2", cards_processed="0"),
            _make_ts_event("cycle_completed", "2026-04-10T10:01:06Z", cycle_id="c-2", outcome="completed"),
            _make_ts_event("cycle_started", "2026-04-10T10:02:00Z", cycle_id="c-3"),
            _make_ts_event("runner_started", "2026-04-10T10:02:01Z", runner="code", cycle_id="c-3"),
            _make_ts_event("runner_completed", "2026-04-10T10:02:30Z", runner="code", cycle_id="c-3", cards_processed="1"),
            _make_ts_event("cycle_completed", "2026-04-10T10:02:31Z", cycle_id="c-3", outcome="completed"),
        ]
        result = _compute_analytics(events)
        eff = result["cycle_efficiency"]
        assert eff["total_cycles"] == 3
        assert eff["active_cycles"] == 2
        assert eff["idle_cycles"] == 1
        assert abs(eff["active_percentage"] - 66.67) < 1.0

    def test_rate_limited_cycles_counted(self):
        events = [
            _make_ts_event("cycle_started", "2026-04-10T10:00:00Z", cycle_id="c-1"),
            _make_ts_event("cycle_completed", "2026-04-10T10:00:05Z", cycle_id="c-1", outcome="rate_limited"),
            _make_ts_event("cycle_started", "2026-04-10T10:01:00Z", cycle_id="c-2"),
            _make_ts_event("runner_completed", "2026-04-10T10:01:10Z", runner="refine", cycle_id="c-2", cards_processed="1"),
            _make_ts_event("cycle_completed", "2026-04-10T10:01:11Z", cycle_id="c-2", outcome="completed"),
        ]
        result = _compute_analytics(events)
        eff = result["cycle_efficiency"]
        assert eff["total_cycles"] == 2
        assert eff["active_cycles"] == 1
        assert eff["idle_cycles"] == 0
        assert eff["rate_limited_cycles"] == 1

    def test_cycle_limit_parameter(self):
        events = []
        for i in range(20):
            cid = f"c-{i}"
            day = 10 + i // 12
            hour = i % 12 + 8
            events.append(_make_ts_event("cycle_started", f"2026-04-{day:02d}T{hour:02d}:00:00Z", cycle_id=cid))
            cp = "1" if i % 2 == 0 else "0"
            events.append(_make_ts_event("runner_completed", f"2026-04-{day:02d}T{hour:02d}:00:05Z", runner="refine", cycle_id=cid, cards_processed=cp))
            events.append(_make_ts_event("cycle_completed", f"2026-04-{day:02d}T{hour:02d}:00:06Z", cycle_id=cid, outcome="completed"))
        result = _compute_analytics(events, cycle_limit=5)
        eff = result["cycle_efficiency"]
        assert eff["total_cycles"] == 5

    def test_in_progress_cycle_excluded(self):
        events = [
            _make_ts_event("cycle_started", "2026-04-10T10:00:00Z", cycle_id="c-1"),
            _make_ts_event("runner_completed", "2026-04-10T10:00:10Z", runner="refine", cycle_id="c-1", cards_processed="1"),
            _make_ts_event("cycle_completed", "2026-04-10T10:00:11Z", cycle_id="c-1", outcome="completed"),
            _make_ts_event("cycle_started", "2026-04-10T10:01:00Z", cycle_id="c-2"),
            _make_ts_event("runner_started", "2026-04-10T10:01:01Z", runner="refine", cycle_id="c-2"),
        ]
        result = _compute_analytics(events)
        eff = result["cycle_efficiency"]
        assert eff["total_cycles"] == 1


class TestComputeAnalyticsCardJourney:
    def test_multi_stage_card(self):
        events = [
            _make_ts_event("card_processed", "2026-04-10T10:00:00Z", runner="refine", cycle_id="c-1", card_key="SF-42", outcome="success"),
            _make_ts_event("card_processed", "2026-04-10T11:00:00Z", runner="architect", cycle_id="c-2", card_key="SF-42", outcome="success"),
            _make_ts_event("card_processed", "2026-04-10T12:00:00Z", runner="code", cycle_id="c-3", card_key="SF-42", outcome="success"),
            _make_ts_event("card_processed", "2026-04-10T13:00:00Z", runner="review", cycle_id="c-4", card_key="SF-42", outcome="failed"),
            _make_ts_event("card_processed", "2026-04-10T14:00:00Z", runner="review", cycle_id="c-5", card_key="SF-42", outcome="success"),
            _make_ts_event("card_processed", "2026-04-10T15:00:00Z", runner="merge", cycle_id="c-6", card_key="SF-42", outcome="success"),
        ]
        result = _compute_analytics(events, card_key="SF-42")
        journey = result["card_journey"]
        assert journey["card_key"] == "SF-42"
        assert journey["total_events"] == 6
        assert journey["total_wall_clock_seconds"] == 5 * 3600
        assert len(journey["events"]) == 6
        assert journey["events"][0]["runner"] == "refine"
        assert journey["events"][1]["runner"] == "architect"
        assert journey["events"][1]["seconds_since_previous"] == 3600

    def test_unknown_card_returns_empty(self):
        events = [
            _make_ts_event("card_processed", "2026-04-10T10:00:00Z", runner="refine", cycle_id="c-1", card_key="SF-1", outcome="success"),
        ]
        result = _compute_analytics(events, card_key="SF-999")
        journey = result["card_journey"]
        assert journey["card_key"] == "SF-999"
        assert journey["total_events"] == 0
        assert journey["events"] == []

    def test_no_card_key_returns_empty_journey(self):
        events = [
            _make_ts_event("card_processed", "2026-04-10T10:00:00Z", runner="refine", cycle_id="c-1", card_key="SF-1", outcome="success"),
        ]
        result = _compute_analytics(events, card_key="")
        journey = result["card_journey"]
        assert journey["total_events"] == 0

    def test_single_event_card(self):
        events = [
            _make_ts_event("card_processed", "2026-04-10T10:00:00Z", runner="refine", cycle_id="c-1", card_key="SF-1", outcome="success"),
        ]
        result = _compute_analytics(events, card_key="SF-1")
        journey = result["card_journey"]
        assert journey["total_events"] == 1
        assert journey["total_wall_clock_seconds"] == 0
        assert journey["events"][0]["seconds_since_previous"] is None


class TestComputeAnalyticsRunnerHealth:
    def test_success_fail_skip_ratios(self):
        events = [
            _make_ts_event("cycle_started", "2026-04-10T10:00:00Z", cycle_id="c-1"),
            _make_ts_event("card_processed", "2026-04-10T10:00:10Z", runner="refine", cycle_id="c-1", card_key="SF-1", outcome="success"),
            _make_ts_event("card_processed", "2026-04-10T10:00:20Z", runner="refine", cycle_id="c-1", card_key="SF-2", outcome="success"),
            _make_ts_event("card_processed", "2026-04-10T10:00:30Z", runner="refine", cycle_id="c-1", card_key="SF-3", outcome="failed"),
            _make_ts_event("card_processed", "2026-04-10T10:00:40Z", runner="code", cycle_id="c-1", card_key="SF-4", outcome="success"),
            _make_ts_event("card_processed", "2026-04-10T10:00:50Z", runner="code", cycle_id="c-1", card_key="SF-5", outcome="skipped"),
            _make_ts_event("cycle_completed", "2026-04-10T10:01:00Z", cycle_id="c-1", outcome="completed"),
        ]
        result = _compute_analytics(events)
        health = result["runner_health"]
        assert "refine" in health
        assert health["refine"]["success"] == 2
        assert health["refine"]["failed"] == 1
        assert health["refine"]["skipped"] == 0
        assert health["refine"]["total"] == 3
        assert abs(health["refine"]["success_rate"] - 66.67) < 1.0
        assert "code" in health
        assert health["code"]["success"] == 1
        assert health["code"]["skipped"] == 1
        assert health["code"]["total"] == 2

    def test_avg_claude_execution_time(self):
        events = [
            _make_ts_event("claude_completed", "2026-04-10T10:00:30Z", runner="refine", cycle_id="c-1", duration_s="10.5", exit_code="0"),
            _make_ts_event("claude_completed", "2026-04-10T10:01:30Z", runner="refine", cycle_id="c-1", duration_s="20.5", exit_code="0"),
            _make_ts_event("claude_completed", "2026-04-10T10:02:30Z", runner="code", cycle_id="c-1", duration_s="120.0", exit_code="0"),
        ]
        result = _compute_analytics(events)
        health = result["runner_health"]
        assert abs(health["refine"]["avg_claude_seconds"] - 15.5) < 0.1
        assert abs(health["code"]["avg_claude_seconds"] - 120.0) < 0.1

    def test_trend_calculation(self):
        events = []
        for i in range(20):
            cid = f"c-{i}"
            day = 10 + i // 12
            hour = i % 12 + 8
            events.append(_make_ts_event("cycle_started", f"2026-04-{day:02d}T{hour:02d}:00:00Z", cycle_id=cid))
            outcome = "success" if i < 10 else "failed"
            events.append(_make_ts_event("card_processed", f"2026-04-{day:02d}T{hour:02d}:00:10Z", runner="refine", cycle_id=cid, card_key=f"SF-{i}", outcome=outcome))
            events.append(_make_ts_event("cycle_completed", f"2026-04-{day:02d}T{hour:02d}:00:11Z", cycle_id=cid, outcome="completed"))
        result = _compute_analytics(events)
        health = result["runner_health"]
        assert health["refine"]["trend"] == "degrading"

    def test_trend_improving(self):
        events = []
        for i in range(20):
            cid = f"c-{i}"
            day = 10 + i // 12
            hour = i % 12 + 8
            events.append(_make_ts_event("cycle_started", f"2026-04-{day:02d}T{hour:02d}:00:00Z", cycle_id=cid))
            outcome = "failed" if i < 10 else "success"
            events.append(_make_ts_event("card_processed", f"2026-04-{day:02d}T{hour:02d}:00:10Z", runner="refine", cycle_id=cid, card_key=f"SF-{i}", outcome=outcome))
            events.append(_make_ts_event("cycle_completed", f"2026-04-{day:02d}T{hour:02d}:00:11Z", cycle_id=cid, outcome="completed"))
        result = _compute_analytics(events)
        health = result["runner_health"]
        assert health["refine"]["trend"] == "improving"

    def test_trend_scoped_to_limited_cycles(self):
        """Trend uses limited_cycles, not all completed_cycles.

        With 40 total cycles and cycle_limit=5, trend should report 'stable'
        (not enough data) rather than computing from cycles outside the window.
        """
        events = []
        for i in range(40):
            cid = f"c-{i}"
            day = 10 + i // 20
            hour = i % 20
            events.append(_make_ts_event("cycle_started", f"2026-04-{day:02d}T{hour:02d}:00:00Z", cycle_id=cid))
            outcome = "failed" if i >= 30 else "success"
            events.append(_make_ts_event("card_processed", f"2026-04-{day:02d}T{hour:02d}:00:10Z", runner="refine", cycle_id=cid, card_key=f"SF-{i}", outcome=outcome))
            events.append(_make_ts_event("cycle_completed", f"2026-04-{day:02d}T{hour:02d}:00:11Z", cycle_id=cid, outcome="completed"))
        result = _compute_analytics(events, cycle_limit=5)
        health = result["runner_health"]
        assert health["refine"]["trend"] == "stable"


class TestComputeAnalyticsBottleneckDetection:
    def test_ranking_by_avg_duration(self):
        events = [
            _make_ts_event("runner_started", "2026-04-10T10:00:00Z", runner="refine", cycle_id="c-1"),
            _make_ts_event("runner_completed", "2026-04-10T10:00:10Z", runner="refine", cycle_id="c-1", cards_processed="1"),
            _make_ts_event("runner_started", "2026-04-10T10:00:10Z", runner="code", cycle_id="c-1"),
            _make_ts_event("runner_completed", "2026-04-10T10:05:10Z", runner="code", cycle_id="c-1", cards_processed="1"),
            _make_ts_event("runner_started", "2026-04-10T10:05:10Z", runner="review", cycle_id="c-1"),
            _make_ts_event("runner_completed", "2026-04-10T10:06:10Z", runner="review", cycle_id="c-1", cards_processed="1"),
        ]
        result = _compute_analytics(events)
        bottleneck = result["bottleneck_detection"]
        assert len(bottleneck) == 3
        assert bottleneck[0]["runner"] == "code"
        assert bottleneck[0]["avg_duration_seconds"] == 300.0
        assert bottleneck[1]["runner"] == "review"
        assert bottleneck[1]["avg_duration_seconds"] == 60.0
        assert bottleneck[2]["runner"] == "refine"
        assert bottleneck[2]["avg_duration_seconds"] == 10.0

    def test_failure_rate_included(self):
        events = [
            _make_ts_event("runner_started", "2026-04-10T10:00:00Z", runner="refine", cycle_id="c-1"),
            _make_ts_event("runner_completed", "2026-04-10T10:00:10Z", runner="refine", cycle_id="c-1", cards_processed="1"),
            _make_ts_event("card_processed", "2026-04-10T10:00:05Z", runner="refine", cycle_id="c-1", card_key="SF-1", outcome="success"),
            _make_ts_event("card_processed", "2026-04-10T10:00:06Z", runner="refine", cycle_id="c-1", card_key="SF-2", outcome="failed"),
        ]
        result = _compute_analytics(events)
        bottleneck = result["bottleneck_detection"]
        assert len(bottleneck) == 1
        assert bottleneck[0]["runner"] == "refine"
        assert bottleneck[0]["failure_rate"] == 50.0
        assert bottleneck[0]["total_cards"] == 2


class TestComputeAnalyticsRateLimitImpact:
    def test_rate_limited_cycles(self):
        events = [
            _make_ts_event("cycle_started", "2026-04-10T10:00:00Z", cycle_id="c-1"),
            _make_ts_event("cycle_completed", "2026-04-10T10:00:30Z", cycle_id="c-1", outcome="rate_limited"),
            _make_ts_event("cycle_started", "2026-04-10T10:01:00Z", cycle_id="c-2"),
            _make_ts_event("cycle_completed", "2026-04-10T10:01:45Z", cycle_id="c-2", outcome="rate_limited"),
            _make_ts_event("cycle_started", "2026-04-10T10:02:00Z", cycle_id="c-3"),
            _make_ts_event("runner_completed", "2026-04-10T10:02:30Z", runner="refine", cycle_id="c-3", cards_processed="1"),
            _make_ts_event("cycle_completed", "2026-04-10T10:02:31Z", cycle_id="c-3", outcome="completed"),
        ]
        result = _compute_analytics(events)
        rl = result["rate_limit_impact"]
        assert rl["total_cycles_affected"] == 2
        assert rl["total_time_lost_seconds"] == 75.0
        assert abs(rl["percentage_of_cycles"] - 66.67) < 1.0

    def test_no_rate_limiting(self):
        events = [
            _make_ts_event("cycle_started", "2026-04-10T10:00:00Z", cycle_id="c-1"),
            _make_ts_event("cycle_completed", "2026-04-10T10:00:30Z", cycle_id="c-1", outcome="completed"),
        ]
        result = _compute_analytics(events)
        rl = result["rate_limit_impact"]
        assert rl["total_cycles_affected"] == 0
        assert rl["total_time_lost_seconds"] == 0.0
        assert rl["percentage_of_cycles"] == 0.0

    def test_daily_breakdown(self):
        events = [
            _make_ts_event("cycle_started", "2026-04-10T10:00:00Z", cycle_id="c-1"),
            _make_ts_event("cycle_completed", "2026-04-10T10:00:30Z", cycle_id="c-1", outcome="rate_limited"),
            _make_ts_event("cycle_started", "2026-04-11T10:00:00Z", cycle_id="c-2"),
            _make_ts_event("cycle_completed", "2026-04-11T10:01:00Z", cycle_id="c-2", outcome="rate_limited"),
        ]
        result = _compute_analytics(events)
        rl = result["rate_limit_impact"]
        assert len(rl["daily_breakdown"]) == 2


class TestComputeAnalyticsGraceful:
    def test_empty_events(self):
        result = _compute_analytics([])
        assert result["cycle_efficiency"]["total_cycles"] == 0
        assert result["cycle_efficiency"]["active_percentage"] == 0.0
        assert result["card_journey"]["total_events"] == 0
        assert result["runner_health"] == {}
        assert result["bottleneck_detection"] == []
        assert result["rate_limit_impact"]["total_cycles_affected"] == 0

    def test_orphaned_runner_start_no_complete(self):
        events = [
            _make_ts_event("runner_started", "2026-04-10T10:00:00Z", runner="refine", cycle_id="c-1"),
        ]
        result = _compute_analytics(events)
        assert result["bottleneck_detection"] == []

    def test_malformed_timestamps(self):
        events = [
            {"timestamp": "not-a-date", "event": "cycle_started", "runner": "loop", "cycle_id": "c-1"},
            {"timestamp": "not-a-date", "event": "cycle_completed", "runner": "loop", "cycle_id": "c-1", "data": {"outcome": "completed"}},
        ]
        result = _compute_analytics(events)
        assert result["cycle_efficiency"]["total_cycles"] == 1

    def test_missing_data_fields(self):
        events = [
            {"timestamp": "2026-04-10T10:00:00Z", "event": "card_processed", "runner": "refine"},
        ]
        result = _compute_analytics(events, card_key="SF-1")
        assert result["card_journey"]["total_events"] == 0


class TestComputeAnalyticsDataRangeConsistency:
    """Verify runner_health and bottleneck_detection use the same time window as cycle_efficiency."""

    def test_runner_health_limited_to_cycle_window(self):
        events = [
            _make_ts_event("card_processed", "2026-04-09T10:00:00Z", runner="refine", cycle_id="old-c", card_key="SF-OLD", outcome="failed"),
            _make_ts_event("cycle_started", "2026-04-10T10:00:00Z", cycle_id="c-1"),
            _make_ts_event("card_processed", "2026-04-10T10:00:10Z", runner="refine", cycle_id="c-1", card_key="SF-1", outcome="success"),
            _make_ts_event("cycle_completed", "2026-04-10T10:00:30Z", cycle_id="c-1", outcome="completed"),
        ]
        result = _compute_analytics(events, cycle_limit=1)
        health = result["runner_health"]
        assert health["refine"]["success"] == 1
        assert health["refine"]["failed"] == 0
        assert health["refine"]["total"] == 1

    def test_bottleneck_limited_to_cycle_window(self):
        events = [
            _make_ts_event("runner_started", "2026-04-09T10:00:00Z", runner="code", cycle_id="old-c"),
            _make_ts_event("runner_completed", "2026-04-09T10:30:00Z", runner="code", cycle_id="old-c", cards_processed="1"),
            _make_ts_event("card_processed", "2026-04-09T10:15:00Z", runner="code", cycle_id="old-c", card_key="SF-OLD", outcome="success"),
            _make_ts_event("cycle_started", "2026-04-10T10:00:00Z", cycle_id="c-1"),
            _make_ts_event("runner_started", "2026-04-10T10:00:01Z", runner="refine", cycle_id="c-1"),
            _make_ts_event("runner_completed", "2026-04-10T10:00:10Z", runner="refine", cycle_id="c-1", cards_processed="1"),
            _make_ts_event("card_processed", "2026-04-10T10:00:05Z", runner="refine", cycle_id="c-1", card_key="SF-1", outcome="success"),
            _make_ts_event("cycle_completed", "2026-04-10T10:00:30Z", cycle_id="c-1", outcome="completed"),
        ]
        result = _compute_analytics(events, cycle_limit=1)
        bottleneck = result["bottleneck_detection"]
        assert len(bottleneck) == 1
        assert bottleneck[0]["runner"] == "refine"

    def test_claude_durations_limited_to_cycle_window(self):
        events = [
            _make_ts_event("claude_completed", "2026-04-09T10:00:30Z", runner="refine", cycle_id="old-c", duration_s="999.0", exit_code="0"),
            _make_ts_event("cycle_started", "2026-04-10T10:00:00Z", cycle_id="c-1"),
            _make_ts_event("claude_completed", "2026-04-10T10:00:30Z", runner="refine", cycle_id="c-1", duration_s="10.0", exit_code="0"),
            _make_ts_event("card_processed", "2026-04-10T10:00:31Z", runner="refine", cycle_id="c-1", card_key="SF-1", outcome="success"),
            _make_ts_event("cycle_completed", "2026-04-10T10:00:40Z", cycle_id="c-1", outcome="completed"),
        ]
        result = _compute_analytics(events, cycle_limit=1)
        health = result["runner_health"]
        assert abs(health["refine"]["avg_claude_seconds"] - 10.0) < 0.1

    def test_no_cycles_falls_back_to_all_events(self):
        events = [
            _make_ts_event("card_processed", "2026-04-10T10:00:00Z", runner="refine", card_key="SF-1", outcome="success"),
            _make_ts_event("card_processed", "2026-04-10T10:00:10Z", runner="refine", card_key="SF-2", outcome="failed"),
        ]
        result = _compute_analytics(events)
        health = result["runner_health"]
        assert health["refine"]["total"] == 2


class TestHandleAnalytics:
    def _write_events(self, sorta_root, events):
        d = sorta_root / ".sorta"
        d.mkdir(exist_ok=True)
        with open(d / "events.jsonl", "w", encoding="utf-8") as f:
            for ev in events:
                f.write(json.dumps(ev) + "\n")

    def test_response_structure(self, tmp_path):
        events = [
            _make_ts_event("cycle_started", "2026-04-10T10:00:00Z", cycle_id="c-1"),
            _make_ts_event("cycle_completed", "2026-04-10T10:00:30Z", cycle_id="c-1", outcome="completed"),
        ]
        self._write_events(tmp_path, events)
        status, data = _handle_analytics({}, tmp_path)
        assert status == 200
        assert data["success"] is True
        assert "analytics" in data
        analytics = data["analytics"]
        assert "cycle_efficiency" in analytics
        assert "card_journey" in analytics
        assert "runner_health" in analytics
        assert "bottleneck_detection" in analytics
        assert "rate_limit_impact" in analytics

    def test_card_key_filtering(self, tmp_path):
        events = [
            _make_ts_event("card_processed", "2026-04-10T10:00:00Z", runner="refine", cycle_id="c-1", card_key="SF-42", outcome="success"),
            _make_ts_event("card_processed", "2026-04-10T11:00:00Z", runner="code", cycle_id="c-2", card_key="SF-42", outcome="success"),
        ]
        self._write_events(tmp_path, events)
        status, data = _handle_analytics({"card_key": "SF-42"}, tmp_path)
        assert status == 200
        journey = data["analytics"]["card_journey"]
        assert journey["card_key"] == "SF-42"
        assert journey["total_events"] == 2

    def test_cycle_limit_clamping(self, tmp_path, monkeypatch):
        import sortafit.setup.server as server_mod

        events = []
        for i in range(3):
            events.append(_make_ts_event(
                "cycle_started", f"2026-04-10T1{i}:00:00Z", cycle_id=f"c-{i}",
            ))
            events.append(_make_ts_event(
                "cycle_completed", f"2026-04-10T1{i}:00:30Z", cycle_id=f"c-{i}",
                outcome="completed",
            ))
        self._write_events(tmp_path, events)

        # Below the floor: clamped to 1, so only the newest cycle is counted.
        status, data = _handle_analytics({"cycle_limit": -5}, tmp_path)
        assert status == 200
        assert data["analytics"]["cycle_efficiency"]["total_cycles"] == 1

        # Above the ceiling: the computation receives the 1000 maximum.
        seen = []
        real_compute = server_mod._compute_analytics

        def spy(events, card_key="", cycle_limit=100):
            seen.append(cycle_limit)
            return real_compute(events, card_key=card_key, cycle_limit=cycle_limit)

        monkeypatch.setattr(server_mod, "_compute_analytics", spy)
        status, data = _handle_analytics({"cycle_limit": 5000}, tmp_path)
        assert status == 200
        assert seen == [1000]
        assert data["analytics"]["cycle_efficiency"]["total_cycles"] == 3

    def test_missing_events_file(self, tmp_path):
        status, data = _handle_analytics({}, tmp_path)
        assert status == 200
        assert data["success"] is True
        analytics = data["analytics"]
        assert analytics["cycle_efficiency"]["total_cycles"] == 0
        assert analytics["runner_health"] == {}

    def test_default_parameters(self, tmp_path):
        self._write_events(tmp_path, [])
        status, data = _handle_analytics({}, tmp_path)
        assert status == 200
        assert data["analytics"]["card_journey"]["card_key"] == ""

    @pytest.mark.parametrize("line", ["", "RUNNERS_ENABLED=\n"])
    def test_runner_order_default_matches_the_runner(self, tmp_path, line):
        from sortafit.config import Config

        (tmp_path / ".env").write_text("BOARD_ADAPTER=jira\n" + line, encoding="utf-8")
        _status, data = _handle_analytics({}, tmp_path)
        assert data["analytics"]["runner_order"] == Config().runners_enabled

    def test_runner_order_from_env(self, tmp_path):
        (tmp_path / ".env").write_text("RUNNERS_ENABLED=merge, review\n", encoding="utf-8")
        _status, data = _handle_analytics({}, tmp_path)
        assert data["analytics"]["runner_order"] == ["merge", "review"]

    def test_runner_order_empty_without_env_file(self, tmp_path):
        _status, data = _handle_analytics({}, tmp_path)
        assert data["analytics"]["runner_order"] == []


# ── _derive_byok_usage_state (SF-45) ───────────────────────────────────


def _usage_event(timestamp, runner, card_key="", cost="0.0000"):
    """Build a ``claude_usage`` event for the byok rollup tests."""
    data = {
        "model": "claude-3-5-sonnet-20241022",
        "input_tokens": "100",
        "output_tokens": "50",
        "cache_creation_tokens": "0",
        "cache_read_tokens": "0",
        "cost_usd": cost,
    }
    if card_key:
        data["card_key"] = card_key
    return {
        "timestamp": timestamp,
        "event": "claude_usage",
        "runner": runner,
        "data": data,
    }


class _ByokConfig:
    def __init__(
        self,
        *,
        byok_usage_tracking_enabled=True,
        byok_budget_usd_monthly=0.0,
        byok_budget_alert_pct=80,
    ):
        self.byok_usage_tracking_enabled = byok_usage_tracking_enabled
        self.byok_budget_usd_monthly = byok_budget_usd_monthly
        self.byok_budget_alert_pct = byok_budget_alert_pct


class TestDeriveByokUsageState:
    def test_empty_events(self):
        state = _derive_byok_usage_state([], _ByokConfig())
        assert state["total_spend_usd"] == 0.0
        assert state["cost_per_card"] == []
        assert state["cost_per_runner"] == {}
        # 30-day window initialized
        assert len(state["daily_totals"]) == 30
        assert all(d["cost_usd"] == 0.0 for d in state["daily_totals"])
        assert state["weekly_totals"] == []
        assert state["budget"]["alert_state"] == "disabled"

    def test_sums_total_and_per_runner(self):
        from datetime import datetime, timezone
        now = datetime.now(timezone.utc)
        ts = now.strftime("%Y-%m-%dT%H:%M:%SZ")
        events = [
            _usage_event(ts, "refine", "SF-1", cost="0.5000"),
            _usage_event(ts, "refine", "SF-1", cost="0.2500"),
            _usage_event(ts, "code", "SF-2", cost="1.0000"),
        ]
        state = _derive_byok_usage_state(events, _ByokConfig())
        assert round(state["total_spend_usd"], 4) == 1.75
        assert state["cost_per_runner"]["refine"] == 0.75
        assert state["cost_per_runner"]["code"] == 1.0
        # cost_per_card sorted descending
        assert state["cost_per_card"][0]["card_key"] == "code" or \
               state["cost_per_card"][0]["card_key"] == "SF-2"
        cards = {c["card_key"]: c["cost_usd"] for c in state["cost_per_card"]}
        assert cards["SF-1"] == 0.75
        assert cards["SF-2"] == 1.0

    def test_card_key_optional(self):
        from datetime import datetime, timezone
        now = datetime.now(timezone.utc)
        ts = now.strftime("%Y-%m-%dT%H:%M:%SZ")
        events = [_usage_event(ts, "refine", card_key="", cost="0.5000")]
        state = _derive_byok_usage_state(events, _ByokConfig())
        # Runner total still attributed even without a card_key.
        assert state["cost_per_runner"]["refine"] == 0.5
        assert state["cost_per_card"] == []

    def test_daily_totals_bucketed(self):
        from datetime import datetime, timezone, timedelta
        now = datetime.now(timezone.utc)
        events = [
            _usage_event(
                (now - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "refine", "SF-1", cost="0.1000",
            ),
            _usage_event(
                (now - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "code", "SF-2", cost="0.2000",
            ),
        ]
        state = _derive_byok_usage_state(events, _ByokConfig())
        yesterday = (now - timedelta(days=1)).strftime("%Y-%m-%d")
        rows = {d["date"]: d["cost_usd"] for d in state["daily_totals"]}
        assert round(rows.get(yesterday, 0.0), 4) == 0.3

    def test_weekly_bucketed(self):
        from datetime import datetime, timezone
        now = datetime.now(timezone.utc)
        ts = now.strftime("%Y-%m-%dT%H:%M:%SZ")
        events = [
            _usage_event(ts, "refine", "SF-1", cost="0.1000"),
            _usage_event(ts, "code", "SF-2", cost="0.2000"),
        ]
        state = _derive_byok_usage_state(events, _ByokConfig())
        assert len(state["weekly_totals"]) >= 1
        assert round(sum(w["cost_usd"] for w in state["weekly_totals"]), 4) == 0.3

    def test_budget_pct_used(self):
        from datetime import datetime, timezone
        now = datetime.now(timezone.utc)
        ts = now.strftime("%Y-%m-%dT%H:%M:%SZ")
        events = [_usage_event(ts, "refine", "SF-1", cost="80.0000")]
        cfg = _ByokConfig(byok_budget_usd_monthly=100.0, byok_budget_alert_pct=80)
        state = _derive_byok_usage_state(events, cfg)
        assert state["budget"]["limit_usd"] == 100.0
        assert state["budget"]["spent_usd"] == 80.0
        assert state["budget"]["pct_used"] == 80.0
        assert state["budget"]["alert_state"] == "approaching"

    def test_budget_over(self):
        from datetime import datetime, timezone
        now = datetime.now(timezone.utc)
        ts = now.strftime("%Y-%m-%dT%H:%M:%SZ")
        events = [_usage_event(ts, "refine", "SF-1", cost="120.0000")]
        cfg = _ByokConfig(byok_budget_usd_monthly=100.0, byok_budget_alert_pct=80)
        state = _derive_byok_usage_state(events, cfg)
        assert state["budget"]["alert_state"] == "over_budget"

    def test_budget_disabled_when_limit_zero(self):
        cfg = _ByokConfig(byok_budget_usd_monthly=0.0)
        state = _derive_byok_usage_state([], cfg)
        assert state["budget"]["alert_state"] == "disabled"

    def test_skips_non_usage_events(self):
        from datetime import datetime, timezone
        now = datetime.now(timezone.utc)
        ts = now.strftime("%Y-%m-%dT%H:%M:%SZ")
        events = [
            {"timestamp": ts, "event": "claude_completed", "runner": "refine",
             "data": {"duration_s": "5"}},
            _usage_event(ts, "refine", "SF-1", cost="0.5000"),
        ]
        state = _derive_byok_usage_state(events, _ByokConfig())
        assert state["total_spend_usd"] == 0.5

    def test_handles_malformed_cost(self):
        from datetime import datetime, timezone
        now = datetime.now(timezone.utc)
        ts = now.strftime("%Y-%m-%dT%H:%M:%SZ")
        events = [_usage_event(ts, "refine", "SF-1", cost="not-a-number")]
        state = _derive_byok_usage_state(events, _ByokConfig())
        assert state["total_spend_usd"] == 0.0


class TestHandleByokUsage:
    """SF-45: /api/byok-usage endpoint, controlled only by the .env toggle."""

    def _write_minimal_env(self, tmp_path, tracking="true"):
        # Set up a minimal sorta_root that load_config() can parse.
        (tmp_path / "adapters").mkdir(exist_ok=True)
        (tmp_path / "adapters" / "jira.config.sh").write_text("", encoding="utf-8")
        target_repo = tmp_path / "target"
        target_repo.mkdir(exist_ok=True)
        import subprocess
        subprocess.run(
            ["git", "init", "-q", "-b", "main"], cwd=str(target_repo),
            check=True, capture_output=True,
        )
        env_lines = [
            "BOARD_ADAPTER=jira",
            "BOARD_DOMAIN=test.atlassian.net",
            "BOARD_API_TOKEN=test",
            "BOARD_PROJECT_KEY=TEST",
            f"TARGET_REPO={target_repo.as_posix()}",
            f"BYOK_USAGE_TRACKING_ENABLED={tracking}",
        ]
        (tmp_path / ".env").write_text("\n".join(env_lines) + "\n", encoding="utf-8")

    def test_returns_403_when_disabled_in_env(self, tmp_path):
        self._write_minimal_env(tmp_path, tracking="false")
        status, data = _handle_byok_usage({}, tmp_path)
        assert status == 403
        assert data["success"] is False
        assert "BYOK_USAGE_TRACKING_ENABLED" in data["error"]
        assert "licen" not in data["error"].lower()

    def test_returns_200_by_default(self, tmp_path):
        # No license or tier configuration of any kind — tracking defaults on.
        self._write_minimal_env(tmp_path, tracking="true")

        # Empty events file is fine -- empty rollups should still succeed.
        (tmp_path / ".sorta").mkdir(exist_ok=True)
        (tmp_path / ".sorta" / "events.jsonl").write_text("", encoding="utf-8")

        status, data = _handle_byok_usage({}, tmp_path)
        assert status == 200
        assert data["success"] is True
        assert data["configured"] is True
        assert "total_spend_usd" in data
        assert "cost_per_card" in data
        assert "cost_per_runner" in data
        assert "daily_totals" in data
        assert "weekly_totals" in data
        assert "budget" in data

    def test_fresh_install_without_config_is_a_clean_200(self, tmp_path):
        """A new user's dashboard must not log a failed request (was a 500)."""
        status, data = _handle_byok_usage({}, tmp_path)
        assert status == 200
        assert data["success"] is True
        assert data["configured"] is False
        assert data["total_spend_usd"] == 0.0
        assert data["cost_per_card"] == []
        assert data["cost_per_runner"] == {}
        assert data["budget"]["alert_state"] == "disabled"

    def test_dashboard_page_hides_tab_when_not_configured(self):
        html = (
            Path(__file__).resolve().parents[2] / "setup" / "dashboard.html"
        ).read_text(encoding="utf-8")
        assert "configured === false" in html


# ── Dashboard page script (run under node with a stub DOM) ─────────────


_NODE = shutil.which("node")
_DASHBOARD_PAGE = Path(__file__).resolve().parents[2] / "setup" / "dashboard.html"

# Just enough DOM for the page script to load and switch tabs. ``fetch``
# records the URL and never resolves, so nothing renders.
_DOM_STUB = r"""
var fetched = [];
function makeEl(id, attrs) {
  return {
    id: id, attrs: attrs || {}, style: {}, dataset: {}, listeners: {},
    innerHTML: '', textContent: '', value: '', checked: false,
    content: 'test-session-token-do-not-use',
    classList: {
      toggle: function() {}, add: function() {}, remove: function() {},
      contains: function() { return false; }
    },
    addEventListener: function(type, fn) {
      (this.listeners[type] = this.listeners[type] || []).push(fn);
    },
    getAttribute: function(name) {
      return this.attrs[name] === undefined ? null : this.attrs[name];
    },
    setAttribute: function(name, value) { this.attrs[name] = value; },
    appendChild: function() {}, replaceChildren: function() {},
    querySelector: function() { return null; },
    querySelectorAll: function() { return []; }
  };
}
var elements = {};
var tabs = ['analytics', 'team-analytics', 'events', 'rawlogs', 'byok'].map(function(t) {
  var el = makeEl('tab-' + t, { 'data-tab': t });
  elements[el.id] = el;
  return el;
});
var document = {
  getElementById: function(id) { return elements[id] || (elements[id] = makeEl(id)); },
  querySelector: function() { return makeEl('meta'); },
  querySelectorAll: function(sel) { return sel === '.tab-btn' ? tabs : []; },
  createElement: function(tag) { return makeEl(tag); },
  addEventListener: function() {}
};
var window = { location: { pathname: '/dashboard' } };
function fetch(url) { fetched.push(url); return new Promise(function() {}); }
"""


def _click_dashboard_tab(tmp_path, tab: str) -> dict:
    """Load the dashboard script, click ``tab``; return the URLs fetched."""
    html = _DASHBOARD_PAGE.read_text(encoding="utf-8")
    page_script = "\n".join(re.findall(r"<script>(.*?)</script>", html, re.S))
    harness = (
        _DOM_STUB
        + page_script
        + "\nvar onLoad = fetched.slice();\n"
        + "var tab = tabs.filter(function(t) { return t.attrs['data-tab'] === "
        + json.dumps(tab) + "; })[0];\n"
        + "(tab.listeners.click || []).forEach(function(fn) { fn.call(tab); });\n"
        + "console.log(JSON.stringify({onLoad: onLoad, onClick: fetched.slice(onLoad.length)}));\n"
    )
    path = tmp_path / "dashboard_under_test.js"
    path.write_text(harness, encoding="utf-8")
    result = subprocess.run(
        [_NODE, str(path)], capture_output=True, text=True, encoding="utf-8", timeout=30,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


@pytest.mark.skipif(_NODE is None, reason="node is not installed")
class TestDashboardTabs:
    """Each tab loads its own data when it is opened."""

    def test_events_tab_fetches_events(self, tmp_path):
        """The page opens on Analytics; clicking Events must load events,
        not leave "Loading events..." up forever."""
        fetched = _click_dashboard_tab(tmp_path, "events")
        assert "/api/events" not in fetched["onLoad"]
        assert "/api/events" in fetched["onClick"]

    @pytest.mark.parametrize("tab,endpoint", [
        ("analytics", "/api/analytics"),
        ("team-analytics", "/api/team-analytics"),
        ("rawlogs", "/api/logs"),
        ("byok", "/api/byok-usage"),
    ])
    def test_other_tabs_fetch_their_data(self, tmp_path, tab, endpoint):
        fetched = _click_dashboard_tab(tmp_path, tab)
        assert endpoint in fetched["onClick"]


# ── _compute_team_analytics (SF-50) ────────────────────────────────────


def _team_evt(event_type, timestamp, runner="loop", **data):
    """Helper for team-analytics tests — minimal timestamped event."""
    entry = {
        "timestamp": timestamp,
        "event": event_type,
        "runner": runner,
    }
    if data:
        entry["data"] = {k: str(v) for k, v in data.items()}
    return entry


class TestComputeTeamAnalytics:
    def test_empty_events(self):
        result = _compute_team_analytics([], sprint_length_days=14)
        assert result["cards_per_sprint"] == []
        assert result["avg_cycle_time_seconds"]["overall"] == 0.0
        assert result["avg_cycle_time_seconds"]["per_sprint"] == []
        assert result["bounce_rate_by_runner"]["per_runner"] == {}
        assert result["bounce_rate_by_runner"]["totals"]["bounces"] == 0
        assert result["top_failure_types"] == []
        assert result["cost_per_sprint"] == []
        assert result["trend_series"] == []
        assert result["meta"]["insufficient_data"] is True
        assert result["meta"]["no_cost_data"] is True
        assert result["meta"]["sprint_length_days"] == 14

    def test_single_sprint_dataset(self):
        events = [
            _team_evt("card_processed", "2026-04-10T08:00:00Z", runner="refine",
                      card_key="SF-1", outcome="success"),
            _team_evt("claude_completed", "2026-04-10T09:00:00Z", runner="code",
                      duration_s="120.0", exit_code="0"),
            _team_evt("card_processed", "2026-04-10T10:00:00Z", runner="code",
                      card_key="SF-1", outcome="success"),
            _team_evt("pr_merged", "2026-04-10T12:00:00Z", runner="merge",
                      card_key="SF-1", pr_url="x"),
        ]
        result = _compute_team_analytics(events, sprint_length_days=14)
        # Single card merged → at least one sprint with 1 card.
        cards = result["cards_per_sprint"]
        assert sum(s["count"] for s in cards) == 1
        # Cycle = 12:00 - 08:00 = 4 hours.
        assert result["avg_cycle_time_seconds"]["overall"] == 4 * 3600
        # Cost = 120s of Claude time.
        total_cost = sum(s["total_seconds"] for s in result["cost_per_sprint"])
        assert total_cost == 120.0
        assert result["meta"]["no_cost_data"] is False
        assert result["meta"]["insufficient_data"] is False

    def test_multi_sprint_dataset(self):
        # Two sprints (14-day windows). SF-1 finished a month ago, SF-2 today.
        events = [
            _team_evt("card_processed", "2026-03-01T08:00:00Z", runner="refine",
                      card_key="SF-1", outcome="success"),
            _team_evt("pr_merged", "2026-03-02T12:00:00Z", runner="merge",
                      card_key="SF-1", pr_url="x"),
            _team_evt("card_processed", "2026-04-10T08:00:00Z", runner="refine",
                      card_key="SF-2", outcome="success"),
            _team_evt("pr_merged", "2026-04-12T12:00:00Z", runner="merge",
                      card_key="SF-2", pr_url="y"),
        ]
        result = _compute_team_analytics(events, sprint_length_days=14)
        # Anchor is 2026-04-12. Sprint 0 covers ~Mar 29 – Apr 12. SF-1 lands
        # in an older sprint; SF-2 in the most recent.
        cards = result["cards_per_sprint"]
        # cards_per_sprint should be ordered oldest → newest.
        assert cards[-1]["count"] == 1
        # Overall avg cycle = mean of the two cycle times.
        # SF-1: 28h; SF-2: 52h. Mean = 40h * 3600 = 144000.
        assert abs(result["avg_cycle_time_seconds"]["overall"] - 144000) < 1.0
        # Trend series ordered oldest → newest.
        ts = result["trend_series"]
        assert ts[0]["sprint_index"] > ts[-1]["sprint_index"]

    def test_no_pr_merged_returns_empty_zeroed(self):
        events = [
            _team_evt("card_processed", "2026-04-10T08:00:00Z", runner="refine",
                      card_key="SF-1", outcome="success"),
            _team_evt("bounce_triggered", "2026-04-10T09:00:00Z", runner="bounce",
                      card_key="SF-1", failure_category="syntax_error"),
        ]
        result = _compute_team_analytics(events, sprint_length_days=14)
        assert result["cards_per_sprint"] == []
        assert result["meta"]["insufficient_data"] is True
        # Top failure types still surfaced even without merges.
        labels = [f["category"] for f in result["top_failure_types"]]
        assert "syntax_error" in labels

    def test_bounce_without_matching_card_processed(self):
        events = [
            _team_evt("pr_merged", "2026-04-12T12:00:00Z", runner="merge",
                      card_key="SF-1", pr_url="x"),
            _team_evt("bounce_triggered", "2026-04-10T09:00:00Z", runner="bounce",
                      card_key="SF-99", failure_category="unknown"),
        ]
        result = _compute_team_analytics(events, sprint_length_days=14)
        # The orphan bounce still counts toward totals.
        assert result["bounce_rate_by_runner"]["totals"]["bounces"] == 1
        # No originating runner → no per-runner attribution.
        assert all(b["bounces"] == 0 for b in result["bounce_rate_by_runner"]["per_runner"].values()) or \
               not result["bounce_rate_by_runner"]["per_runner"]

    def test_missing_cost_data_flag(self):
        # claude_completed events with no duration_s → no_cost_data True.
        events = [
            _team_evt("pr_merged", "2026-04-12T12:00:00Z", runner="merge",
                      card_key="SF-1", pr_url="x"),
            _team_evt("claude_completed", "2026-04-12T11:00:00Z", runner="code",
                      exit_code="0"),
        ]
        result = _compute_team_analytics(events, sprint_length_days=14)
        assert result["meta"]["no_cost_data"] is True
        # All sprints zero cost.
        assert all(s["total_seconds"] == 0.0 for s in result["cost_per_sprint"])

    def test_unknown_failure_category_surfaced_verbatim(self):
        events = [
            _team_evt("pr_merged", "2026-04-12T12:00:00Z", runner="merge",
                      card_key="SF-1", pr_url="x"),
            _team_evt("bounce_triggered", "2026-04-12T11:00:00Z", runner="bounce",
                      card_key="SF-1", failure_category="brand_new_category"),
        ]
        result = _compute_team_analytics(events, sprint_length_days=14)
        cats = [f["category"] for f in result["top_failure_types"]]
        labels = [f["label"] for f in result["top_failure_types"]]
        assert "brand_new_category" in cats
        # Title-cased fallback.
        assert any("Brand New Category" in l for l in labels)

    def test_sprint_anchor_is_most_recent_pr_merged(self):
        events = [
            _team_evt("pr_merged", "2026-03-01T12:00:00Z", runner="merge",
                      card_key="SF-1", pr_url="x"),
            _team_evt("pr_merged", "2026-04-15T12:00:00Z", runner="merge",
                      card_key="SF-2", pr_url="y"),
        ]
        result = _compute_team_analytics(events, sprint_length_days=7)
        anchor = result["meta"]["anchor"]
        assert anchor.startswith("2026-04-15")

    def test_bounce_rate_per_runner_attribution(self):
        # Code runner failed → bounce. Bounce rate should attribute to code.
        events = [
            _team_evt("card_processed", "2026-04-10T08:00:00Z", runner="code",
                      card_key="SF-1", outcome="failed"),
            _team_evt("bounce_triggered", "2026-04-10T09:00:00Z", runner="bounce",
                      card_key="SF-1", failure_category="test_failure"),
            _team_evt("pr_merged", "2026-04-12T12:00:00Z", runner="merge",
                      card_key="SF-2", pr_url="x"),
        ]
        result = _compute_team_analytics(events, sprint_length_days=14)
        per_runner = result["bounce_rate_by_runner"]["per_runner"]
        assert "code" in per_runner
        assert per_runner["code"]["bounces"] == 1
        assert per_runner["code"]["card_attempts"] == 1
        assert per_runner["code"]["rate"] == 100.0

    def test_skipped_outcomes_excluded_from_attempts(self):
        events = [
            _team_evt("card_processed", "2026-04-10T08:00:00Z", runner="refine",
                      card_key="SF-1", outcome="success"),
            _team_evt("card_processed", "2026-04-10T08:01:00Z", runner="refine",
                      card_key="SF-2", outcome="skipped"),
            _team_evt("card_processed", "2026-04-10T08:02:00Z", runner="refine",
                      card_key="SF-3", outcome="failed"),
            _team_evt("pr_merged", "2026-04-12T12:00:00Z", runner="merge",
                      card_key="SF-1", pr_url="x"),
        ]
        result = _compute_team_analytics(events, sprint_length_days=14)
        per_runner = result["bounce_rate_by_runner"]["per_runner"]
        # success + failed = 2; skipped excluded.
        assert per_runner["refine"]["card_attempts"] == 2

    def test_sprint_length_days_clamped_to_minimum(self):
        # sprint_length_days=0 → coerced to 1 internally so we don't divide-by-zero.
        events = [
            _team_evt("pr_merged", "2026-04-12T12:00:00Z", runner="merge",
                      card_key="SF-1", pr_url="x"),
        ]
        result = _compute_team_analytics(events, sprint_length_days=0)
        # Function still returns a valid structure.
        assert "meta" in result

    def test_truncated_flag_passed_through(self):
        result = _compute_team_analytics([], sprint_length_days=14, truncated=True)
        assert result["meta"]["truncated"] is True


class TestHandleTeamAnalytics:
    """Route handler for /api/team-analytics, controlled only by the .env toggle."""

    def _write_minimal_env(self, tmp_path, enabled="true"):
        (tmp_path / "adapters").mkdir(exist_ok=True)
        (tmp_path / "adapters" / "jira.config.sh").write_text("", encoding="utf-8")
        target_repo = tmp_path / "target"
        target_repo.mkdir(exist_ok=True)
        import subprocess
        subprocess.run(
            ["git", "init", "-q", "-b", "main"], cwd=str(target_repo),
            check=True, capture_output=True,
        )
        env_lines = [
            "BOARD_ADAPTER=jira",
            "BOARD_DOMAIN=test.atlassian.net",
            "BOARD_API_TOKEN=test",
            "BOARD_PROJECT_KEY=TEST",
            f"TARGET_REPO={target_repo.as_posix()}",
            f"TEAM_ANALYTICS_ENABLED={enabled}",
        ]
        (tmp_path / ".env").write_text("\n".join(env_lines) + "\n", encoding="utf-8")

    def test_returns_403_when_disabled_in_env(self, tmp_path):
        self._write_minimal_env(tmp_path, enabled="false")
        status, data = _handle_team_analytics({}, tmp_path)
        assert status == 403
        assert data["success"] is False
        assert "TEAM_ANALYTICS_ENABLED" in data["error"]
        assert "licen" not in data["error"].lower()

    def test_returns_200_by_default(self, tmp_path):
        # No license or tier configuration of any kind — analytics defaults on.
        self._write_minimal_env(tmp_path, enabled="true")
        (tmp_path / ".sorta").mkdir(exist_ok=True)
        (tmp_path / ".sorta" / "events.jsonl").write_text("", encoding="utf-8")
        status, data = _handle_team_analytics({}, tmp_path)
        assert status == 200
        assert data["success"] is True
        analytics = data["analytics"]
        assert "cards_per_sprint" in analytics
        assert "avg_cycle_time_seconds" in analytics
        assert "bounce_rate_by_runner" in analytics
        assert "top_failure_types" in analytics
        assert "cost_per_sprint" in analytics
        assert "trend_series" in analytics
        assert "meta" in analytics

    def test_missing_env_returns_graceful_empty(self, tmp_path):
        # No .env at all → handler returns 200 with a zeroed payload so the
        # dashboard tab can still render an empty state in tests.
        status, data = _handle_team_analytics({}, tmp_path)
        assert status == 200
        assert data["success"] is True
        assert data["analytics"]["meta"]["insufficient_data"] is True
