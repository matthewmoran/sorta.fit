"""Unit tests for sortafit.events — port of log_event tests from utils.bats"""
import json
from datetime import datetime
from pathlib import Path

import pytest

from sortafit.config import Config
from sortafit.events import log_event, log_failure


def _make_config(tmp_path, event_logging="on"):
    (tmp_path / ".sorta").mkdir(exist_ok=True)
    return Config(
        board_adapter="jira", board_domain="test.atlassian.net",
        board_project_key="TEST", target_repo=str(tmp_path),
        sorta_root=str(tmp_path), event_logging=event_logging,
    )


class TestLogEvent:
    def test_creates_sorta_dir(self, tmp_path):
        sorta_dir = tmp_path / ".sorta"
        if sorta_dir.exists():
            import shutil
            shutil.rmtree(sorta_dir)
        config = Config(
            board_adapter="jira", board_domain="test.atlassian.net",
            board_project_key="TEST", target_repo=str(tmp_path),
            sorta_root=str(tmp_path), event_logging="on",
        )
        log_event("test_event", config, runner_name="test")
        assert sorta_dir.is_dir()

    def test_writes_valid_json(self, tmp_path):
        config = _make_config(tmp_path)
        log_event("test_event", config, runner_name="test")
        line = (tmp_path / ".sorta" / "events.jsonl").read_text().strip()
        event = json.loads(line)
        assert "timestamp" in event

    def test_required_fields(self, tmp_path):
        config = _make_config(tmp_path)
        log_event("my_event", config, runner_name="test-runner")
        line = (tmp_path / ".sorta" / "events.jsonl").read_text().strip()
        event = json.loads(line)
        assert event["event"] == "my_event"
        assert event["runner"] == "test-runner"
        assert "timestamp" in event

    def test_iso8601_timestamp(self, tmp_path):
        config = _make_config(tmp_path)
        log_event("ts_event", config, runner_name="test")
        line = (tmp_path / ".sorta" / "events.jsonl").read_text().strip()
        event = json.loads(line)
        # Should parse as ISO format
        datetime.fromisoformat(event["timestamp"].replace("Z", "+00:00"))

    def test_appends_not_overwrites(self, tmp_path):
        config = _make_config(tmp_path)
        log_event("event_one", config, runner_name="test")
        log_event("event_two", config, runner_name="test")
        lines = (tmp_path / ".sorta" / "events.jsonl").read_text().strip().split("\n")
        assert len(lines) == 2

    def test_includes_data_fields(self, tmp_path):
        config = _make_config(tmp_path)
        log_event("card_processed", config, runner_name="test", card_key="SF-1", outcome="success")
        line = (tmp_path / ".sorta" / "events.jsonl").read_text().strip()
        event = json.loads(line)
        assert event["data"]["card_key"] == "SF-1"
        assert event["data"]["outcome"] == "success"

    def test_no_output(self, tmp_path, capsys):
        config = _make_config(tmp_path)
        log_event("silent_event", config, runner_name="test")
        captured = capsys.readouterr()
        assert captured.out == ""
        assert captured.err == ""

    def test_failure_does_not_raise(self, tmp_path):
        config = Config(
            board_adapter="jira", board_domain="test.atlassian.net",
            board_project_key="TEST", target_repo=str(tmp_path),
            sorta_root="/nonexistent/readonly/path", event_logging="on",
        )
        # Should not raise
        log_event("should_not_crash", config, runner_name="test")

    def test_noop_when_logging_off(self, tmp_path):
        config = _make_config(tmp_path, event_logging="off")
        log_event("should_not_write", config, runner_name="test")
        events_file = tmp_path / ".sorta" / "events.jsonl"
        assert not events_file.exists()

    def test_includes_cycle_id(self, tmp_path):
        config = _make_config(tmp_path)
        log_event("cycle_event", config, runner_name="test", cycle_id="12345-1680000000")
        line = (tmp_path / ".sorta" / "events.jsonl").read_text().strip()
        event = json.loads(line)
        assert event["cycle_id"] == "12345-1680000000"

    def test_cycle_id_defaults_to_current_cycle(self, tmp_path):
        """Runner/card events carry the active cycle so dashboards can group them."""
        config = _make_config(tmp_path)
        config.current_cycle_id = "4242-1780000000"
        log_event("card_processed", config, runner_name="refine", card_key="SF-1")
        event = json.loads((tmp_path / ".sorta" / "events.jsonl").read_text().strip())
        assert event["cycle_id"] == "4242-1780000000"

    def test_explicit_cycle_id_wins_over_current_cycle(self, tmp_path):
        config = _make_config(tmp_path)
        config.current_cycle_id = "current-1"
        log_event("cycle_completed", config, runner_name="loop", cycle_id="explicit-2")
        event = json.loads((tmp_path / ".sorta" / "events.jsonl").read_text().strip())
        assert event["cycle_id"] == "explicit-2"

    def test_no_cycle_id_outside_a_cycle(self, tmp_path):
        config = _make_config(tmp_path)
        assert config.current_cycle_id == ""
        log_event("auth_mode_selected", config, runner_name="loop")
        event = json.loads((tmp_path / ".sorta" / "events.jsonl").read_text().strip())
        assert "cycle_id" not in event

    def test_includes_failure_category_field(self, tmp_path):
        config = _make_config(tmp_path)
        log_event(
            "bounce_triggered", config,
            runner_name="bounce",
            card_key="TEST-1",
            failure_category="review_rejection_logic",
        )
        line = (tmp_path / ".sorta" / "events.jsonl").read_text().strip()
        event = json.loads(line)
        assert event["data"]["failure_category"] == "review_rejection_logic"

    def test_includes_dry_run_when_active(self, tmp_path):
        config = _make_config(tmp_path)
        config.dry_run = True
        log_event("test_event", config, runner_name="test", card_key="SF-1")
        line = (tmp_path / ".sorta" / "events.jsonl").read_text().strip()
        event = json.loads(line)
        assert event["data"]["dry_run"] == "true"

    def test_no_dry_run_field_when_inactive(self, tmp_path):
        config = _make_config(tmp_path)
        config.dry_run = False
        log_event("test_event", config, runner_name="test", card_key="SF-1")
        line = (tmp_path / ".sorta" / "events.jsonl").read_text().strip()
        event = json.loads(line)
        assert "dry_run" not in event.get("data", {})

    def test_dry_run_field_added_even_without_other_data(self, tmp_path):
        config = _make_config(tmp_path)
        config.dry_run = True
        log_event("bare_event", config, runner_name="test")
        line = (tmp_path / ".sorta" / "events.jsonl").read_text().strip()
        event = json.loads(line)
        assert event["data"]["dry_run"] == "true"

    def test_includes_machine_id(self, tmp_path):
        config = _make_config(tmp_path)
        config.machine_id = "a" * 32
        log_event("mid_event", config, runner_name="test")
        line = (tmp_path / ".sorta" / "events.jsonl").read_text().strip()
        event = json.loads(line)
        assert event["machine_id"] == "a" * 32


class TestLogFailure:
    """.sorta/failures.log — human-readable failure records for review."""

    def test_writes_human_readable_block(self, tmp_path):
        config = _make_config(tmp_path)
        log_failure(config, "code", "COPA-4", "setup",
                    "npm ci exploded\neslint: not found")
        text = (tmp_path / ".sorta" / "failures.log").read_text(encoding="utf-8")
        assert "code COPA-4 (setup)" in text
        assert "npm ci exploded" in text
        assert "eslint: not found" in text

    def test_category_only_is_recorded(self, tmp_path):
        config = _make_config(tmp_path)
        log_failure(config, "code", "COPA-4", "permissions", "")
        text = (tmp_path / ".sorta" / "failures.log").read_text(encoding="utf-8")
        assert "(permissions)" in text

    def test_noop_when_nothing_to_record(self, tmp_path):
        config = _make_config(tmp_path)
        log_failure(config, "code", "COPA-4", "", "")
        assert not (tmp_path / ".sorta" / "failures.log").exists()

    def test_noop_when_event_logging_off(self, tmp_path):
        config = _make_config(tmp_path, event_logging="off")
        log_failure(config, "code", "COPA-4", "setup", "boom")
        assert not (tmp_path / ".sorta" / "failures.log").exists()

    def test_appends_multiple(self, tmp_path):
        config = _make_config(tmp_path)
        log_failure(config, "code", "A-1", "setup", "first")
        log_failure(config, "documenter", "A-2", "nonprogress", "second")
        text = (tmp_path / ".sorta" / "failures.log").read_text(encoding="utf-8")
        assert "A-1 (setup)" in text and "A-2 (nonprogress)" in text
        assert text.index("first") < text.index("second")
