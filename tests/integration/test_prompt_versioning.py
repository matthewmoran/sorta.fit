"""Integration tests for prompt versioning — full snapshot/rollback cycle."""
import json
from pathlib import Path

import pytest

from sortafit.config import Config
from sortafit.prompt_versioning import (
    list_versions,
    rollback_prompt,
    snapshot_prompt,
)


def _make_config(tmp_path, event_logging="on"):
    (tmp_path / ".sorta").mkdir(exist_ok=True)
    return Config(
        board_adapter="jira", board_domain="test.atlassian.net",
        board_project_key="TEST", target_repo=str(tmp_path),
        sorta_root=str(tmp_path), event_logging=event_logging,
    )


def _setup_prompt(tmp_path, runner_name="refine", content="# Refine prompt\n{{CARD_KEY}}"):
    prompts_dir = tmp_path / "prompts"
    prompts_dir.mkdir(exist_ok=True)
    template = prompts_dir / f"{runner_name}.md"
    template.write_text(content, encoding="utf-8")
    return template


class TestFullVersioningCycle:
    def test_snapshot_modify_rollback_cycle(self, tmp_path):
        """Full cycle: snapshot, modify, snapshot again, edit, rollback to first."""
        config = _make_config(tmp_path)
        original = "# Version 1 prompt"
        template = _setup_prompt(tmp_path, content=original)

        created = snapshot_prompt(str(tmp_path), "refine", template, config)
        assert created is True
        versions = list_versions(str(tmp_path), "refine")
        assert len(versions) == 1
        v1_ts = versions[0]["timestamp"]

        template.write_text("# Version 2 prompt", encoding="utf-8")
        created = snapshot_prompt(str(tmp_path), "refine", template, config)
        assert created is True
        versions = list_versions(str(tmp_path), "refine")
        assert len(versions) == 2

        # Edit the prompt again without snapshotting — rollback should back it up
        template.write_text("# Version 3 unsaved edit", encoding="utf-8")

        result = rollback_prompt(str(tmp_path), "refine", v1_ts, config)

        assert template.read_text(encoding="utf-8") == original
        assert result["timestamp"] == v1_ts

        # V3 backup was created during rollback, so 3 total versions
        versions = list_versions(str(tmp_path), "refine")
        assert len(versions) == 3

    def test_event_logged_on_snapshot(self, tmp_path):
        """Verify prompt_snapshot event is written to events.jsonl."""
        config = _make_config(tmp_path)
        template = _setup_prompt(tmp_path)

        snapshot_prompt(str(tmp_path), "refine", template, config)

        events_file = tmp_path / ".sorta" / "events.jsonl"
        assert events_file.exists()
        lines = events_file.read_text(encoding="utf-8").strip().split("\n")
        events = [json.loads(line) for line in lines]

        snapshot_events = [e for e in events if e["event"] == "prompt_snapshot"]
        assert len(snapshot_events) == 1
        ev = snapshot_events[0]
        assert ev["runner"] == "refine"
        assert "hash" in ev["data"]
        assert "timestamp" in ev

    def test_no_snapshot_when_prompt_versioning_disabled(self, tmp_path):
        """PROMPT_VERSIONING=false skips automatic snapshots without error."""
        config = _make_config(tmp_path)
        config.prompt_versioning = False
        template = _setup_prompt(tmp_path)

        result = snapshot_prompt(str(tmp_path), "refine", template, config)
        assert result is False

        versions = list_versions(str(tmp_path), "refine")
        assert versions == []

    def test_multiple_runners_independent(self, tmp_path):
        """Versions for different runners are stored independently."""
        config = _make_config(tmp_path)
        refine_template = _setup_prompt(tmp_path, "refine", "# Refine")
        code_template = _setup_prompt(tmp_path, "code", "# Code")

        snapshot_prompt(str(tmp_path), "refine", refine_template, config)
        snapshot_prompt(str(tmp_path), "code", code_template, config)

        refine_versions = list_versions(str(tmp_path), "refine")
        code_versions = list_versions(str(tmp_path), "code")
        assert len(refine_versions) == 1
        assert len(code_versions) == 1

    def test_rollback_logs_event(self, tmp_path):
        """Verify prompt_rollback event is written to events.jsonl during rollback."""
        config = _make_config(tmp_path)
        template = _setup_prompt(tmp_path, content="# V1")

        snapshot_prompt(str(tmp_path), "refine", template, config)
        v1_ts = list_versions(str(tmp_path), "refine")[0]["timestamp"]

        template.write_text("# V2", encoding="utf-8")
        rollback_prompt(str(tmp_path), "refine", v1_ts, config)

        events_file = tmp_path / ".sorta" / "events.jsonl"
        lines = events_file.read_text(encoding="utf-8").strip().split("\n")
        events = [json.loads(line) for line in lines]
        rollback_events = [e for e in events if e["event"] == "prompt_rollback"]
        assert len(rollback_events) == 1
        assert rollback_events[0]["runner"] == "refine"
        assert rollback_events[0]["data"]["version"] == v1_ts


class TestRollbackWithTeamPromptOverride:
    """End-to-end: the runner snapshots whatever prompt it resolves (the
    team override when one is cached); rollback must not pretend to
    succeed by writing prompts/<runner>.md, which the runner ignores."""

    def _runner(self, config):
        from unittest.mock import MagicMock

        from sortafit.runners.base import BaseRunner

        class _RefineRunner(BaseRunner):
            name = "refine"

            def process_card(self, issue_key):  # pragma: no cover - unused
                return "success"

        return _RefineRunner(config, MagicMock())

    def test_rollback_refused_while_override_active_then_allowed(self, tmp_path):
        config = _make_config(tmp_path)
        bundled = _setup_prompt(tmp_path, content="# Bundled")
        cache = tmp_path / ".sorta" / "team-prompts"
        cache.mkdir(parents=True)
        override = cache / "refine.md"
        override.write_text("# Team V1", encoding="utf-8")

        runner = self._runner(config)
        assert runner._resolve_prompt_path("refine.md") == override
        runner._snapshot_prompts()
        team_v1 = list_versions(str(tmp_path), "refine")[0]["timestamp"]

        override.write_text("# Team V2", encoding="utf-8")
        runner._snapshot_prompts()

        with pytest.raises(ValueError, match="team prompt override"):
            rollback_prompt(str(tmp_path), "refine", team_v1, config)
        assert bundled.read_text(encoding="utf-8") == "# Bundled"
        assert override.read_text(encoding="utf-8") == "# Team V2"

        # Once the override is gone, the runtime resolves prompts/refine.md
        # and rollback restores there -- where the runner will read it.
        override.unlink()
        rollback_prompt(str(tmp_path), "refine", team_v1, config)
        resolved = runner._resolve_prompt_path("refine.md")
        assert resolved == tmp_path / "prompts" / "refine.md"
        assert resolved.read_text(encoding="utf-8") == "# Team V1"
