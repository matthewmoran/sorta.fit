"""Unit tests for sortafit.byok_budget -- monthly budget alert dedupe."""
from __future__ import annotations

import json
from datetime import datetime, timezone

from sortafit.byok_budget import (
    compute_period_spend,
    evaluate_budget,
)
from sortafit.config import Config


def _make_config(
    tmp_path,
    *,
    monthly=100.0,
    pct=80,
    enabled=True,
):
    config = Config(
        board_adapter="jira",
        board_domain="test.atlassian.net",
        board_project_key="TEST",
        board_api_token="test-token",
        target_repo=str(tmp_path),
        sorta_root=str(tmp_path),
        event_logging="on",
        byok_usage_tracking_enabled=enabled,
        byok_budget_usd_monthly=monthly,
        byok_budget_alert_pct=pct,
    )
    (tmp_path / ".sorta").mkdir(exist_ok=True)
    return config


def _write_event(events_file, period, cost):
    entry = {
        "timestamp": f"{period}-15T12:00:00Z",
        "event": "claude_usage",
        "runner": "refine",
        "data": {"cost_usd": f"{cost:.4f}"},
    }
    with open(events_file, "a", encoding="utf-8") as f:
        f.write(json.dumps(entry) + "\n")


class TestComputePeriodSpend:
    def test_empty_when_no_file(self, tmp_path):
        assert compute_period_spend(tmp_path, "2026-05") == 0.0

    def test_sums_period(self, tmp_path):
        events_file = tmp_path / ".sorta" / "events.jsonl"
        events_file.parent.mkdir(parents=True, exist_ok=True)
        _write_event(events_file, "2026-05", 10.0)
        _write_event(events_file, "2026-05", 25.5)
        _write_event(events_file, "2026-04", 99.0)  # Different month, ignored
        assert compute_period_spend(tmp_path, "2026-05") == 35.5

    def test_skips_non_usage_events(self, tmp_path):
        events_file = tmp_path / ".sorta" / "events.jsonl"
        events_file.parent.mkdir(parents=True, exist_ok=True)
        with open(events_file, "w", encoding="utf-8") as f:
            f.write(json.dumps({
                "timestamp": "2026-05-15T12:00:00Z",
                "event": "claude_completed",
                "data": {"cost_usd": "100.0"},
            }) + "\n")
        assert compute_period_spend(tmp_path, "2026-05") == 0.0

    def test_handles_malformed_cost(self, tmp_path):
        events_file = tmp_path / ".sorta" / "events.jsonl"
        events_file.parent.mkdir(parents=True, exist_ok=True)
        with open(events_file, "w", encoding="utf-8") as f:
            f.write(json.dumps({
                "timestamp": "2026-05-15T12:00:00Z",
                "event": "claude_usage",
                "data": {"cost_usd": "oops"},
            }) + "\n")
        assert compute_period_spend(tmp_path, "2026-05") == 0.0


class TestEvaluateBudget:
    def test_no_op_when_limit_zero(self, tmp_path):
        config = _make_config(tmp_path, monthly=0.0)
        assert evaluate_budget(config) is False
        events_file = tmp_path / ".sorta" / "events.jsonl"
        assert not events_file.exists() or "byok_budget_alert" not in events_file.read_text()

    def test_no_op_when_below_threshold(self, tmp_path):
        config = _make_config(tmp_path, monthly=100.0, pct=80)
        # Pre-populate the period with $50 of spend (below 80% threshold).
        events_file = tmp_path / ".sorta" / "events.jsonl"
        period = datetime.now(timezone.utc).strftime("%Y-%m")
        _write_event(events_file, period, 50.0)

        assert evaluate_budget(config) is False
        # No alert event written.
        events = events_file.read_text(encoding="utf-8")
        assert "byok_budget_alert" not in events

    def test_emits_alert_when_threshold_crossed(self, tmp_path):
        config = _make_config(tmp_path, monthly=100.0, pct=80)
        events_file = tmp_path / ".sorta" / "events.jsonl"
        period = datetime.now(timezone.utc).strftime("%Y-%m")
        _write_event(events_file, period, 85.0)

        assert evaluate_budget(config) is True
        events = events_file.read_text(encoding="utf-8")
        assert "byok_budget_alert" in events

        # State file persisted to dedupe.
        state = json.loads(
            (tmp_path / ".sorta" / "byok-budget-state.json").read_text()
        )
        assert state["last_alert_period"] == period

    def test_dedupes_within_same_period(self, tmp_path):
        config = _make_config(tmp_path, monthly=100.0, pct=80)
        events_file = tmp_path / ".sorta" / "events.jsonl"
        period = datetime.now(timezone.utc).strftime("%Y-%m")
        _write_event(events_file, period, 85.0)

        assert evaluate_budget(config) is True
        # Re-evaluate -- should not emit again.
        assert evaluate_budget(config) is False
        events = events_file.read_text(encoding="utf-8").splitlines()
        alert_count = sum(1 for line in events
                          if "byok_budget_alert" in line)
        assert alert_count == 1

    def test_re_emits_in_new_period(self, tmp_path):
        # Pre-set state to a different period so the dedupe lets it through.
        config = _make_config(tmp_path, monthly=100.0, pct=80)
        state_file = tmp_path / ".sorta" / "byok-budget-state.json"
        state_file.parent.mkdir(parents=True, exist_ok=True)
        state_file.write_text(
            json.dumps({"last_alert_period": "1999-01"}), encoding="utf-8"
        )
        events_file = tmp_path / ".sorta" / "events.jsonl"
        period = datetime.now(timezone.utc).strftime("%Y-%m")
        _write_event(events_file, period, 90.0)

        assert evaluate_budget(config) is True

    def test_no_op_when_pct_non_positive(self, tmp_path):
        config = _make_config(tmp_path, monthly=100.0, pct=0)
        events_file = tmp_path / ".sorta" / "events.jsonl"
        period = datetime.now(timezone.utc).strftime("%Y-%m")
        _write_event(events_file, period, 85.0)
        assert evaluate_budget(config) is False
