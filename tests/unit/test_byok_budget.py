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


def _this_period():
    return datetime.now(timezone.utc).strftime("%Y-%m")


class TestBudgetAlertNotifies:
    """The alert must reach a human, not just the local events log."""

    def test_alert_sent_through_notify(self, tmp_path, mocker):
        notify = mocker.patch("sortafit.byok_budget.notify")
        config = _make_config(tmp_path, monthly=100.0, pct=80)
        _write_event(tmp_path / ".sorta" / "events.jsonl", _this_period(), 85.0)

        assert evaluate_budget(config) is True

        notify.assert_called_once()
        args, kwargs = notify.call_args
        assert args[0] is config
        assert args[1] == "byok_budget_alert"
        assert kwargs["period"] == _this_period()
        assert kwargs["spent_usd"] == "85.0000"
        assert kwargs["limit_usd"] == "100.0000"
        assert kwargs["pct_used"] == "85.0"
        assert kwargs["alert_threshold_pct"] == "80"
        assert kwargs["runner_name"] == "loop"

    def test_no_notify_below_threshold(self, tmp_path, mocker):
        notify = mocker.patch("sortafit.byok_budget.notify")
        config = _make_config(tmp_path, monthly=100.0, pct=80)
        _write_event(tmp_path / ".sorta" / "events.jsonl", _this_period(), 10.0)
        assert evaluate_budget(config) is False
        notify.assert_not_called()

    def test_notify_once_per_period(self, tmp_path, mocker):
        notify = mocker.patch("sortafit.byok_budget.notify")
        config = _make_config(tmp_path, monthly=100.0, pct=80)
        _write_event(tmp_path / ".sorta" / "events.jsonl", _this_period(), 85.0)
        assert evaluate_budget(config) is True
        assert evaluate_budget(config) is False
        assert notify.call_count == 1

    def test_notify_failure_does_not_break_evaluation(self, tmp_path, mocker):
        mocker.patch("sortafit.byok_budget.notify", side_effect=RuntimeError("boom"))
        config = _make_config(tmp_path, monthly=100.0, pct=80)
        _write_event(tmp_path / ".sorta" / "events.jsonl", _this_period(), 85.0)
        assert evaluate_budget(config) is True
        state = json.loads((tmp_path / ".sorta" / "byok-budget-state.json").read_text())
        assert state["last_alert_period"] == _this_period()

    def test_unwritable_state_does_not_re_alert_every_cycle(self, tmp_path, mocker):
        notify = mocker.patch("sortafit.byok_budget.notify")
        mocker.patch("sortafit.byok_budget._write_state")  # persist silently fails
        config = _make_config(tmp_path, monthly=100.0, pct=80)
        _write_event(tmp_path / ".sorta" / "events.jsonl", _this_period(), 85.0)
        assert evaluate_budget(config) is True
        assert evaluate_budget(config) is False
        assert notify.call_count == 1

    def test_slack_webhook_receives_alert(self, tmp_path):
        import responses as responses_lib

        url = "https://hooks.slack.com/services/T/B/X"
        config = _make_config(tmp_path, monthly=100.0, pct=80)
        config.slack_webhook_url = url
        _write_event(tmp_path / ".sorta" / "events.jsonl", _this_period(), 85.0)
        with responses_lib.RequestsMock() as rsps:
            rsps.add(responses_lib.POST, url, json={}, status=200)
            assert evaluate_budget(config) is True
            assert len(rsps.calls) == 1
            body = json.loads(rsps.calls[0].request.body)
        assert "BYOK budget" in body["text"]
        assert "$85.00" in body["text"]


class TestIncrementalSpendScan:
    """evaluate_budget must not re-read the whole events.jsonl every cycle."""

    def test_only_new_lines_are_parsed(self, tmp_path, mocker):
        mocker.patch("sortafit.byok_budget.notify")
        import sortafit.byok_budget as budget

        config = _make_config(tmp_path, monthly=100.0, pct=80)
        events_file = tmp_path / ".sorta" / "events.jsonl"
        for _ in range(5):
            _write_event(events_file, _this_period(), 10.0)

        spy = mocker.spy(budget, "_usage_cost")
        assert evaluate_budget(config) is False  # $50 < $80
        assert spy.call_count == 5

        _write_event(events_file, _this_period(), 10.0)
        assert evaluate_budget(config) is False  # $60
        assert spy.call_count == 6  # only the appended line was parsed

        _write_event(events_file, _this_period(), 25.0)
        assert evaluate_budget(config) is True  # $85 crosses 80%
        assert spy.call_count == 7

    def test_partial_trailing_line_is_not_lost(self, tmp_path, mocker):
        mocker.patch("sortafit.byok_budget.notify")
        config = _make_config(tmp_path, monthly=100.0, pct=80)
        events_file = tmp_path / ".sorta" / "events.jsonl"
        _write_event(events_file, _this_period(), 50.0)
        line = json.dumps({
            "timestamp": f"{_this_period()}-16T12:00:00Z",
            "event": "claude_usage",
            "data": {"cost_usd": "40.0000"},
        }) + "\n"
        # Simulate a writer caught mid-append: half a line on disk.
        with open(events_file, "a", encoding="utf-8") as fh:
            fh.write(line[:20])
        assert evaluate_budget(config) is False  # only $50 is complete
        with open(events_file, "a", encoding="utf-8") as fh:
            fh.write(line[20:])
        assert evaluate_budget(config) is True  # $90 once the line completes

    def test_truncated_or_replaced_file_is_rescanned(self, tmp_path, mocker):
        mocker.patch("sortafit.byok_budget.notify")
        config = _make_config(tmp_path, monthly=100.0, pct=80)
        events_file = tmp_path / ".sorta" / "events.jsonl"
        for _ in range(3):
            _write_event(events_file, _this_period(), 20.0)
        assert evaluate_budget(config) is False  # $60

        # File replaced by a shorter one (e.g. manual cleanup / rotation).
        events_file.write_text("", encoding="utf-8")
        _write_event(events_file, _this_period(), 10.0)
        assert evaluate_budget(config) is False  # $10, not $70

        _write_event(events_file, _this_period(), 75.0)
        assert evaluate_budget(config) is True  # $85

    def test_spend_tracked_per_period(self, tmp_path, mocker):
        mocker.patch("sortafit.byok_budget.notify")
        config = _make_config(tmp_path, monthly=100.0, pct=80)
        events_file = tmp_path / ".sorta" / "events.jsonl"
        _write_event(events_file, "2026-04", 90.0)
        _write_event(events_file, "2026-05", 30.0)
        may = datetime(2026, 5, 20, tzinfo=timezone.utc)
        june = datetime(2026, 6, 2, tzinfo=timezone.utc)
        assert evaluate_budget(config, now=may) is False  # $30 in May
        _write_event(events_file, "2026-06", 85.0)
        assert evaluate_budget(config, now=may) is False  # still $30 in May
        assert evaluate_budget(config, now=june) is True  # $85 in June
