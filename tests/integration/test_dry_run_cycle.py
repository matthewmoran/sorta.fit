"""Integration test for a full dry-run cycle producing a well-formed report."""
import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from sortafit.config import Config


def _make_config(tmp_path, runners=None):
    config = Config(
        board_adapter="jira",
        board_domain="test.atlassian.net",
        board_project_key="TEST",
        board_api_token="test-token-do-not-use",
        target_repo=str(tmp_path),
        git_base_branch="main",
        event_logging="on",
        dry_run=True,
        runner_refine_from="10000",
        runner_refine_to="10070",
        adapter_transitions={"TRANSITION_TO_10070": "5"},
        runners_enabled=runners or ["refine"],
        sorta_root=str(tmp_path),
    )
    (tmp_path / ".sorta").mkdir(exist_ok=True)
    (tmp_path / "prompts").mkdir(exist_ok=True)
    (tmp_path / "prompts" / "refine.md").write_text("Refine {{CARD_KEY}}")
    (tmp_path / "adapters").mkdir(exist_ok=True)
    return config


class TestFullDryRunCycle:
    def test_dry_run_cycle_produces_well_formed_report(self, tmp_path):
        from sortafit.runners.refine import RefineRunner
        config = _make_config(tmp_path)
        adapter = MagicMock()
        adapter.get_cards_in_status.return_value = ["1001"]
        adapter.get_card_key.return_value = "TEST-1"
        adapter.get_card_title.return_value = "Feature A"
        adapter.get_card_description.return_value = "Desc"
        adapter.get_card_comments.return_value = ""

        runner = RefineRunner(config, adapter)

        with patch.object(runner, "_render_and_run_claude", return_value=(0, "Refined spec")):
            runner.run()

        report = tmp_path / ".sorta" / "dry-run-report.jsonl"
        assert report.exists()
        entries = [json.loads(l) for l in report.read_text().strip().splitlines() if l.strip()]
        assert len(entries) >= 2

        for entry in entries:
            assert "timestamp" in entry
            assert "runner" in entry
            assert "card_key" in entry
            assert "action" in entry
            assert "details" in entry
            assert entry["runner"] in ("refine", "runner_lib")
            assert entry["card_key"] == "TEST-1"

        actions = [e["action"] for e in entries]
        assert "update_description" in actions
        assert "add_comment" in actions

        adapter.update_description.assert_not_called()
        adapter.add_comment.assert_not_called()

    def test_events_include_dry_run_flag(self, tmp_path):
        from sortafit.runners.refine import RefineRunner
        config = _make_config(tmp_path)
        adapter = MagicMock()
        adapter.get_cards_in_status.return_value = ["1001"]
        adapter.get_card_key.return_value = "TEST-1"
        adapter.get_card_title.return_value = "Feature A"
        adapter.get_card_description.return_value = "Desc"
        adapter.get_card_comments.return_value = ""

        runner = RefineRunner(config, adapter)

        with patch.object(runner, "_render_and_run_claude", return_value=(0, "Refined spec")):
            runner.run()

        events = tmp_path / ".sorta" / "events.jsonl"
        assert events.exists()
        lines = events.read_text().strip().splitlines()
        for line in lines:
            event = json.loads(line)
            assert event.get("data", {}).get("dry_run") == "true"

    def test_empty_lane_produces_no_crash(self, tmp_path):
        from sortafit.runners.refine import RefineRunner
        config = _make_config(tmp_path)
        adapter = MagicMock()
        adapter.get_cards_in_status.return_value = []

        runner = RefineRunner(config, adapter)
        runner.run()

        report = tmp_path / ".sorta" / "dry-run-report.jsonl"
        if report.exists():
            content = report.read_text().strip()
            assert content == "" or all(
                json.loads(l) for l in content.splitlines() if l.strip()
            )
