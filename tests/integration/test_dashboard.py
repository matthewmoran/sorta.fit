"""Integration tests for the dashboard API — end-to-end event logging to API (SF-21, SF-22)."""
import json
import subprocess

from sortafit.config import Config
from sortafit.events import log_event
from sortafit.setup.server import (
    _handle_analytics,
    _handle_dashboard,
    _handle_team_analytics,
)


def _make_config(tmp_path):
    (tmp_path / ".sorta").mkdir(exist_ok=True)
    return Config(
        board_adapter="jira", board_domain="test.atlassian.net",
        board_project_key="TEST", target_repo=str(tmp_path),
        sorta_root=str(tmp_path), event_logging="on",
    )


class TestDashboardIntegration:
    def test_write_events_then_read_via_api(self, tmp_path):
        """Full cycle: log_event() writes, _handle_dashboard() reads back."""
        config = _make_config(tmp_path)
        cycle_id = "int-test-1"

        log_event("cycle_started", config, runner_name="loop", cycle_id=cycle_id)
        log_event("runner_started", config, runner_name="refine", cycle_id=cycle_id)
        log_event(
            "card_processed", config, runner_name="refine",
            cycle_id=cycle_id, card_key="TEST-1", outcome="success",
        )
        log_event(
            "runner_completed", config, runner_name="refine",
            cycle_id=cycle_id, cards_processed="1",
        )
        log_event("cycle_completed", config, runner_name="loop", cycle_id=cycle_id)

        status, data = _handle_dashboard({}, tmp_path)
        assert status == 200
        assert data["last_poll_time"] is not None
        assert data["last_cycle"] is not None
        assert data["last_cycle"]["outcome"] == "completed"
        runners = {r["name"]: r["cards_processed"] for r in data["last_cycle"]["runners"]}
        assert runners.get("refine") == 1

    def test_mid_cycle_state(self, tmp_path):
        """Runner started but not completed — active_runner should be set."""
        config = _make_config(tmp_path)

        log_event("cycle_started", config, runner_name="loop", cycle_id="prev-1")
        log_event("runner_started", config, runner_name="refine", cycle_id="prev-1")
        log_event(
            "runner_completed", config, runner_name="refine",
            cycle_id="prev-1", cards_processed="2",
        )
        log_event("cycle_completed", config, runner_name="loop", cycle_id="prev-1")

        log_event("cycle_started", config, runner_name="loop", cycle_id="curr-1")
        log_event("runner_started", config, runner_name="code", cycle_id="curr-1")

        status, data = _handle_dashboard({}, tmp_path)
        assert status == 200
        assert data["active_runner"] == "code"
        assert data["last_cycle"] is not None
        assert data["last_cycle"]["outcome"] == "completed"

    def test_events_jsonl_missing(self, tmp_path):
        """No events file yet — dashboard should return graceful defaults."""
        status, data = _handle_dashboard({}, tmp_path)
        assert status == 200
        assert data["active_runner"] is None
        assert data["cards_in_progress"] == []
        assert data["last_poll_time"] is None
        assert data["last_cycle"] is None


class TestAnalyticsIntegration:
    def test_full_multi_cycle_analytics(self, tmp_path):
        """Write a full multi-cycle event sequence via log_event, verify analytics."""
        config = _make_config(tmp_path)

        # Cycle 1: active (refine processes a card)
        log_event("cycle_started", config, runner_name="loop", cycle_id="int-c-1")
        log_event("runner_started", config, runner_name="refine", cycle_id="int-c-1")
        log_event("claude_started", config, runner_name="refine", cycle_id="int-c-1")
        log_event("claude_completed", config, runner_name="refine", cycle_id="int-c-1",
                  duration_s="15.2", exit_code="0")
        log_event("card_processed", config, runner_name="refine", cycle_id="int-c-1",
                  card_key="TEST-1", outcome="success")
        log_event("runner_completed", config, runner_name="refine", cycle_id="int-c-1",
                  cards_processed="1")
        log_event("cycle_completed", config, runner_name="loop", cycle_id="int-c-1",
                  outcome="completed")

        # Cycle 2: idle (no cards processed)
        log_event("cycle_started", config, runner_name="loop", cycle_id="int-c-2")
        log_event("runner_started", config, runner_name="refine", cycle_id="int-c-2")
        log_event("runner_completed", config, runner_name="refine", cycle_id="int-c-2",
                  cards_processed="0")
        log_event("cycle_completed", config, runner_name="loop", cycle_id="int-c-2",
                  outcome="completed")

        # Cycle 3: rate limited
        log_event("cycle_started", config, runner_name="loop", cycle_id="int-c-3")
        log_event("cycle_completed", config, runner_name="loop", cycle_id="int-c-3",
                  outcome="rate_limited")

        status, data = _handle_analytics({}, tmp_path)
        assert status == 200
        assert data["success"] is True

        analytics = data["analytics"]

        # Cycle efficiency
        eff = analytics["cycle_efficiency"]
        assert eff["total_cycles"] == 3
        assert eff["active_cycles"] == 1
        assert eff["idle_cycles"] == 1
        assert eff["rate_limited_cycles"] == 1

        # Runner health
        health = analytics["runner_health"]
        assert "refine" in health
        assert health["refine"]["success"] == 1
        assert health["refine"]["total"] == 1
        assert health["refine"]["avg_claude_seconds"] > 0

        # Rate limit impact
        rl = analytics["rate_limit_impact"]
        assert rl["total_cycles_affected"] == 1
        assert abs(rl["percentage_of_cycles"] - 33.33) < 1.0

    def test_card_journey_via_log_event(self, tmp_path):
        """Card processed through multiple runners, journey timeline returned."""
        config = _make_config(tmp_path)

        log_event("card_processed", config, runner_name="refine", cycle_id="j-c-1",
                  card_key="TEST-5", outcome="success")
        log_event("card_processed", config, runner_name="architect", cycle_id="j-c-2",
                  card_key="TEST-5", outcome="success")
        log_event("card_processed", config, runner_name="code", cycle_id="j-c-3",
                  card_key="TEST-5", outcome="success")

        status, data = _handle_analytics({"card_key": "TEST-5"}, tmp_path)
        assert status == 200
        journey = data["analytics"]["card_journey"]
        assert journey["card_key"] == "TEST-5"
        assert journey["total_events"] == 3
        assert journey["events"][0]["runner"] == "refine"
        assert journey["events"][1]["runner"] == "architect"
        assert journey["events"][2]["runner"] == "code"

    def test_analytics_missing_events_file(self, tmp_path):
        """No events file — analytics should return graceful defaults."""
        status, data = _handle_analytics({}, tmp_path)
        assert status == 200
        assert data["analytics"]["cycle_efficiency"]["total_cycles"] == 0
        assert data["analytics"]["runner_health"] == {}
        assert data["analytics"]["bottleneck_detection"] == []


class TestTeamAnalyticsIntegration:
    """SF-50: end-to-end team analytics — log_event() → /api/team-analytics."""

    def _bootstrap_env(self, tmp_path, enabled="true"):
        """Write a minimal .env + adapter config + git target so load_config succeeds."""
        (tmp_path / "adapters").mkdir(exist_ok=True)
        (tmp_path / "adapters" / "jira.config.sh").write_text("", encoding="utf-8")
        target_repo = tmp_path / "target"
        target_repo.mkdir(exist_ok=True)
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
        self._bootstrap_env(tmp_path, enabled="false")
        status, data = _handle_team_analytics({}, tmp_path)
        assert status == 403
        assert data["success"] is False
        assert "TEAM_ANALYTICS_ENABLED" in data["error"]

    def test_returns_200_with_real_dataset(self, tmp_path):
        """Two sprints' worth of events, end-to-end with default config."""
        self._bootstrap_env(tmp_path, enabled="true")

        _make_config(tmp_path)

        # Manually craft events with controlled timestamps by writing
        # directly to the events file — log_event() always uses now().
        import datetime
        events_path = tmp_path / ".sorta" / "events.jsonl"
        events_path.parent.mkdir(exist_ok=True)
        lines = []

        def evt(event_type, ts, runner="loop", **data):
            entry = {
                "timestamp": ts,
                "event": event_type,
                "runner": runner,
                "machine_id": "abc",
            }
            if data:
                entry["data"] = {k: str(v) for k, v in data.items()}
            return json.dumps(entry)

        # Sprint A — older (around 2026-04-01)
        lines.append(evt("card_processed", "2026-04-01T08:00:00Z",
                         runner="refine", card_key="SF-1", outcome="success"))
        lines.append(evt("claude_completed", "2026-04-01T09:00:00Z",
                         runner="code", duration_s="60.0", exit_code="0"))
        lines.append(evt("card_processed", "2026-04-01T10:00:00Z",
                         runner="code", card_key="SF-1", outcome="success"))
        lines.append(evt("pr_merged", "2026-04-02T12:00:00Z",
                         runner="merge", card_key="SF-1", pr_url="x"))

        # Sprint B — recent (around 2026-04-15)
        lines.append(evt("card_processed", "2026-04-14T08:00:00Z",
                         runner="refine", card_key="SF-2", outcome="success"))
        lines.append(evt("claude_completed", "2026-04-14T09:00:00Z",
                         runner="code", duration_s="120.0", exit_code="0"))
        lines.append(evt("card_processed", "2026-04-14T10:00:00Z",
                         runner="code", card_key="SF-2", outcome="failed"))
        lines.append(evt("bounce_triggered", "2026-04-14T11:00:00Z",
                         runner="bounce", card_key="SF-2",
                         failure_category="test_failure", bounce_count="1"))
        lines.append(evt("pr_merged", "2026-04-15T12:00:00Z",
                         runner="merge", card_key="SF-2", pr_url="y"))

        events_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

        status, data = _handle_team_analytics({}, tmp_path)
        assert status == 200
        assert data["success"] is True

        analytics = data["analytics"]
        assert analytics["meta"]["sprint_length_days"] == 14
        assert analytics["meta"]["insufficient_data"] is False
        assert analytics["meta"]["no_cost_data"] is False

        # Two cards merged across the dataset.
        total_cards = sum(s["count"] for s in analytics["cards_per_sprint"])
        assert total_cards == 2

        # Bounce attribution to code runner.
        per_runner = analytics["bounce_rate_by_runner"]["per_runner"]
        assert "code" in per_runner
        assert per_runner["code"]["bounces"] == 1

        # Top failures includes test_failure.
        cats = [f["category"] for f in analytics["top_failure_types"]]
        assert "test_failure" in cats

        # Total cost = 60 + 120 = 180s.
        total_cost = sum(s["total_seconds"] for s in analytics["cost_per_sprint"])
        assert total_cost == 180.0

        # Trend series ordered oldest → newest.
        ts = analytics["trend_series"]
        assert len(ts) >= 1
        assert ts[0]["sprint_index"] >= ts[-1]["sprint_index"]
