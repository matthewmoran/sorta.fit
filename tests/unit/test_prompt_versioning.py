"""Unit tests for sortafit.prompt_versioning — prompt versioning and rollback."""
import json
from pathlib import Path
from unittest.mock import patch

import pytest

from sortafit.config import Config
from sortafit.prompt_versioning import (
    get_version_content,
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


class TestSnapshotPrompt:
    def test_creates_snapshot_when_content_changed(self, tmp_path):
        config = _make_config(tmp_path)
        template = _setup_prompt(tmp_path)

        result = snapshot_prompt(str(tmp_path), "refine", template, config)

        assert result is True
        versions_dir = tmp_path / ".sorta" / "prompt-versions" / "refine"
        assert versions_dir.exists()
        manifest = json.loads((versions_dir / "manifest.json").read_text(encoding="utf-8"))
        assert len(manifest) == 1
        md_files = list(versions_dir.glob("*.md"))
        assert len(md_files) == 1
        assert md_files[0].read_text(encoding="utf-8") == "# Refine prompt\n{{CARD_KEY}}"

    def test_noop_when_content_matches_latest(self, tmp_path):
        config = _make_config(tmp_path)
        template = _setup_prompt(tmp_path)

        snapshot_prompt(str(tmp_path), "refine", template, config)
        result = snapshot_prompt(str(tmp_path), "refine", template, config)

        assert result is False
        versions_dir = tmp_path / ".sorta" / "prompt-versions" / "refine"
        manifest = json.loads((versions_dir / "manifest.json").read_text(encoding="utf-8"))
        assert len(manifest) == 1

    def test_creates_new_snapshot_after_content_change(self, tmp_path):
        config = _make_config(tmp_path)
        template = _setup_prompt(tmp_path)

        snapshot_prompt(str(tmp_path), "refine", template, config)
        template.write_text("# Updated prompt\n{{CARD_KEY}}", encoding="utf-8")
        result = snapshot_prompt(str(tmp_path), "refine", template, config)

        assert result is True
        versions_dir = tmp_path / ".sorta" / "prompt-versions" / "refine"
        manifest = json.loads((versions_dir / "manifest.json").read_text(encoding="utf-8"))
        assert len(manifest) == 2

    def test_first_ever_snapshot(self, tmp_path):
        config = _make_config(tmp_path)
        template = _setup_prompt(tmp_path)

        result = snapshot_prompt(str(tmp_path), "refine", template, config)

        assert result is True
        versions_dir = tmp_path / ".sorta" / "prompt-versions" / "refine"
        manifest = json.loads((versions_dir / "manifest.json").read_text(encoding="utf-8"))
        assert len(manifest) == 1
        assert manifest[0]["hash"]
        assert manifest[0]["size"] > 0
        assert manifest[0]["source_path"] == str(template)

    def test_skipped_when_prompt_versioning_disabled(self, tmp_path):
        config = _make_config(tmp_path)
        config.prompt_versioning = False
        template = _setup_prompt(tmp_path)

        result = snapshot_prompt(str(tmp_path), "refine", template, config)
        assert result is False

    def test_graceful_when_template_missing(self, tmp_path):
        config = _make_config(tmp_path)
        missing_template = tmp_path / "prompts" / "nonexistent.md"

        result = snapshot_prompt(str(tmp_path), "refine", missing_template, config)
        assert result is False

    def test_manifest_metadata_correctness(self, tmp_path):
        config = _make_config(tmp_path)
        content = "Test prompt content"
        template = _setup_prompt(tmp_path, content=content)

        import hashlib
        expected_hash = hashlib.sha256(content.encode("utf-8")).hexdigest()

        snapshot_prompt(str(tmp_path), "refine", template, config)

        versions_dir = tmp_path / ".sorta" / "prompt-versions" / "refine"
        manifest = json.loads((versions_dir / "manifest.json").read_text(encoding="utf-8"))
        entry = manifest[0]

        assert entry["hash"] == expected_hash
        assert entry["size"] == len(content.encode("utf-8"))
        assert entry["source_path"] == str(template)
        assert entry["timestamp"]

    def test_logs_prompt_snapshot_event(self, tmp_path):
        config = _make_config(tmp_path)
        template = _setup_prompt(tmp_path)

        snapshot_prompt(str(tmp_path), "refine", template, config)

        events_file = tmp_path / ".sorta" / "events.jsonl"
        assert events_file.exists()
        lines = events_file.read_text(encoding="utf-8").strip().split("\n")
        event = json.loads(lines[-1])
        assert event["event"] == "prompt_snapshot"
        assert event["runner"] == "refine"
        assert "hash" in event.get("data", {})

    def test_corrupt_manifest_does_not_crash(self, tmp_path):
        config = _make_config(tmp_path)
        template = _setup_prompt(tmp_path)

        versions_dir = tmp_path / ".sorta" / "prompt-versions" / "refine"
        versions_dir.mkdir(parents=True)
        (versions_dir / "manifest.json").write_text("not valid json", encoding="utf-8")

        result = snapshot_prompt(str(tmp_path), "refine", template, config)
        assert result is True
        manifest = json.loads((versions_dir / "manifest.json").read_text(encoding="utf-8"))
        assert len(manifest) == 1

    def test_empty_manifest_does_not_crash(self, tmp_path):
        config = _make_config(tmp_path)
        template = _setup_prompt(tmp_path)

        versions_dir = tmp_path / ".sorta" / "prompt-versions" / "refine"
        versions_dir.mkdir(parents=True)
        (versions_dir / "manifest.json").write_text("", encoding="utf-8")

        result = snapshot_prompt(str(tmp_path), "refine", template, config)
        assert result is True

    def test_timestamp_format_is_filesystem_safe(self, tmp_path):
        config = _make_config(tmp_path)
        template = _setup_prompt(tmp_path)

        snapshot_prompt(str(tmp_path), "refine", template, config)

        versions_dir = tmp_path / ".sorta" / "prompt-versions" / "refine"
        manifest = json.loads((versions_dir / "manifest.json").read_text(encoding="utf-8"))
        ts = manifest[0]["timestamp"]
        import re
        assert re.match(r"^\d{8}-\d{6}(-\d+)?$", ts), f"Timestamp {ts} not in YYYYMMDD-HHMMSS format"


class TestListVersions:
    def test_returns_versions_sorted_newest_first(self, tmp_path):
        config = _make_config(tmp_path)

        versions_dir = tmp_path / ".sorta" / "prompt-versions" / "refine"
        versions_dir.mkdir(parents=True)
        manifest = [
            {"timestamp": "20260410-100000", "hash": "aaa", "size": 10, "source_path": "p.md"},
            {"timestamp": "20260410-120000", "hash": "bbb", "size": 20, "source_path": "p.md"},
            {"timestamp": "20260410-110000", "hash": "ccc", "size": 15, "source_path": "p.md"},
        ]
        (versions_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

        result = list_versions(str(tmp_path), "refine")
        timestamps = [v["timestamp"] for v in result]
        assert timestamps == ["20260410-120000", "20260410-110000", "20260410-100000"]

    def test_returns_empty_for_nonexistent_runner(self, tmp_path):
        result = list_versions(str(tmp_path), "nonexistent")
        assert result == []

    def test_returns_empty_when_pro_missing(self, tmp_path):
        result = list_versions(str(tmp_path), "refine")
        assert result == []

    def test_handles_corrupt_manifest(self, tmp_path):
        versions_dir = tmp_path / ".sorta" / "prompt-versions" / "refine"
        versions_dir.mkdir(parents=True)
        (versions_dir / "manifest.json").write_text("{{broken", encoding="utf-8")

        result = list_versions(str(tmp_path), "refine")
        assert result == []

    def test_returns_empty_when_no_versions_stored(self, tmp_path):
        result = list_versions(str(tmp_path), "refine")
        assert result == []


class TestRollbackPrompt:
    def test_restores_correct_version_content(self, tmp_path):
        config = _make_config(tmp_path)
        original_content = "# Original prompt"
        template = _setup_prompt(tmp_path, content=original_content)

        snapshot_prompt(str(tmp_path), "refine", template, config)
        versions = list_versions(str(tmp_path), "refine")
        original_ts = versions[0]["timestamp"]

        template.write_text("# Modified prompt", encoding="utf-8")
        snapshot_prompt(str(tmp_path), "refine", template, config)

        result = rollback_prompt(str(tmp_path), "refine", original_ts, config)

        restored = template.read_text(encoding="utf-8")
        assert restored == original_content
        assert result["timestamp"] == original_ts

    def test_creates_backup_before_overwriting(self, tmp_path):
        config = _make_config(tmp_path)
        template = _setup_prompt(tmp_path, content="# V1")

        snapshot_prompt(str(tmp_path), "refine", template, config)
        v1_ts = list_versions(str(tmp_path), "refine")[0]["timestamp"]

        template.write_text("# V2", encoding="utf-8")
        snapshot_prompt(str(tmp_path), "refine", template, config)

        template.write_text("# V3 (current)", encoding="utf-8")

        rollback_prompt(str(tmp_path), "refine", v1_ts, config)

        versions = list_versions(str(tmp_path), "refine")
        assert len(versions) == 3
        latest = versions[0]
        assert latest["timestamp"] != v1_ts

    def test_raises_for_nonexistent_runner(self, tmp_path):
        config = _make_config(tmp_path)

        with pytest.raises(ValueError, match="runner"):
            rollback_prompt(str(tmp_path), "nonexistent", "20260410-100000", config)

    def test_raises_for_nonexistent_version(self, tmp_path):
        config = _make_config(tmp_path)
        template = _setup_prompt(tmp_path)

        snapshot_prompt(str(tmp_path), "refine", template, config)

        with pytest.raises(ValueError, match="version"):
            rollback_prompt(str(tmp_path), "refine", "99999999-999999", config)

    def test_rollback_to_version_preserves_file(self, tmp_path):
        config = _make_config(tmp_path)
        content_v1 = "# Version 1"
        template = _setup_prompt(tmp_path, content=content_v1)

        snapshot_prompt(str(tmp_path), "refine", template, config)
        v1_ts = list_versions(str(tmp_path), "refine")[0]["timestamp"]

        template.write_text("# Version 2", encoding="utf-8")

        rollback_prompt(str(tmp_path), "refine", v1_ts, config)

        assert template.read_text(encoding="utf-8") == content_v1


class TestGetVersionContent:
    def test_returns_content_for_valid_version(self, tmp_path):
        config = _make_config(tmp_path)
        content = "# My prompt template"
        template = _setup_prompt(tmp_path, content=content)

        snapshot_prompt(str(tmp_path), "refine", template, config)
        versions = list_versions(str(tmp_path), "refine")
        ts = versions[0]["timestamp"]

        result = get_version_content(str(tmp_path), "refine", ts)
        assert result == content

    def test_raises_for_nonexistent_version(self, tmp_path):
        vdir = tmp_path / ".sorta" / "prompt-versions" / "refine"
        vdir.mkdir(parents=True)

        with pytest.raises(ValueError, match="version"):
            get_version_content(str(tmp_path), "refine", "99999999-999999")

    def test_raises_for_nonexistent_runner(self, tmp_path):

        with pytest.raises(ValueError, match="version"):
            get_version_content(str(tmp_path), "nonexistent", "20260410-100000")

class TestPathTraversalValidation:
    def test_snapshot_rejects_traversal_in_runner_name(self, tmp_path):
        config = _make_config(tmp_path)
        template = _setup_prompt(tmp_path)

        with pytest.raises(ValueError, match="Invalid runner name"):
            snapshot_prompt(str(tmp_path), "../../etc", template, config)

    def test_list_versions_rejects_traversal_in_runner_name(self, tmp_path):

        with pytest.raises(ValueError, match="Invalid runner name"):
            list_versions(str(tmp_path), "../secrets")

    def test_rollback_rejects_traversal_in_runner_name(self, tmp_path):
        config = _make_config(tmp_path)

        with pytest.raises(ValueError, match="Invalid runner name"):
            rollback_prompt(str(tmp_path), "../../etc", "20260410-100000", config)

    def test_rollback_rejects_traversal_in_version(self, tmp_path):
        config = _make_config(tmp_path)
        template = _setup_prompt(tmp_path)
        snapshot_prompt(str(tmp_path), "refine", template, config)

        with pytest.raises(ValueError, match="Invalid version timestamp"):
            rollback_prompt(str(tmp_path), "refine", "../../etc/passwd", config)

    def test_get_version_content_rejects_traversal_in_runner(self, tmp_path):

        with pytest.raises(ValueError, match="Invalid runner name"):
            get_version_content(str(tmp_path), "../../../etc", "20260410-100000")

    def test_get_version_content_rejects_traversal_in_version(self, tmp_path):

        with pytest.raises(ValueError, match="Invalid version timestamp"):
            get_version_content(str(tmp_path), "refine", "../../etc/passwd")

    def test_allows_valid_runner_names(self, tmp_path):
        config = _make_config(tmp_path)

        for name in ["refine", "code", "release_notes", "my-runner"]:
            template = _setup_prompt(tmp_path, runner_name=name)
            result = snapshot_prompt(str(tmp_path), name, template, config)
            assert result is True


class TestRollbackEventLogging:
    def test_rollback_logs_prompt_rollback_event(self, tmp_path):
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
        ev = rollback_events[0]
        assert ev["runner"] == "refine"
        assert ev["data"]["version"] == v1_ts


class TestRollbackUsesSourcePath:
    def test_rollback_uses_source_path_from_manifest(self, tmp_path):
        config = _make_config(tmp_path)
        template = _setup_prompt(tmp_path, content="# V1")

        snapshot_prompt(str(tmp_path), "refine", template, config)
        v1_ts = list_versions(str(tmp_path), "refine")[0]["timestamp"]

        template.write_text("# V2", encoding="utf-8")
        rollback_prompt(str(tmp_path), "refine", v1_ts, config)

        assert template.read_text(encoding="utf-8") == "# V1"

    def test_rollback_rejects_source_path_outside_sorta_root(self, tmp_path):
        """A tampered manifest with source_path outside sorta_root falls back to default."""
        config = _make_config(tmp_path)
        template = _setup_prompt(tmp_path, content="# V1")

        snapshot_prompt(str(tmp_path), "refine", template, config)
        v1_ts = list_versions(str(tmp_path), "refine")[0]["timestamp"]

        vdir = tmp_path / ".sorta" / "prompt-versions" / "refine"
        manifest = json.loads((vdir / "manifest.json").read_text(encoding="utf-8"))
        manifest[0]["source_path"] = str(tmp_path) + "-evil/malicious.md"
        (vdir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

        template.write_text("# V2", encoding="utf-8")
        rollback_prompt(str(tmp_path), "refine", v1_ts, config)

        assert template.read_text(encoding="utf-8") == "# V1"

    def test_rollback_rejects_source_path_prefix_bypass(self, tmp_path):
        """Ensures /home/user/app-evil doesn't pass check for /home/user/app."""
        config = _make_config(tmp_path)
        template = _setup_prompt(tmp_path, content="# Original")

        snapshot_prompt(str(tmp_path), "refine", template, config)
        v1_ts = list_versions(str(tmp_path), "refine")[0]["timestamp"]

        vdir = tmp_path / ".sorta" / "prompt-versions" / "refine"
        manifest = json.loads((vdir / "manifest.json").read_text(encoding="utf-8"))
        evil_path = str(tmp_path) + "-evil/prompts/refine.md"
        manifest[0]["source_path"] = evil_path
        (vdir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

        template.write_text("# Modified", encoding="utf-8")
        rollback_prompt(str(tmp_path), "refine", v1_ts, config)

        assert template.read_text(encoding="utf-8") == "# Original"

    def test_rollback_rejects_source_path_outside_prompts_dir(self, tmp_path):
        """A tampered manifest with source_path inside sorta_root but outside prompts/ falls back."""
        config = _make_config(tmp_path)
        template = _setup_prompt(tmp_path, content="# V1")

        snapshot_prompt(str(tmp_path), "refine", template, config)
        v1_ts = list_versions(str(tmp_path), "refine")[0]["timestamp"]

        vdir = tmp_path / ".sorta" / "prompt-versions" / "refine"
        manifest = json.loads((vdir / "manifest.json").read_text(encoding="utf-8"))
        tampered_path = str(tmp_path / "sortafit" / "config.py")
        manifest[0]["source_path"] = tampered_path
        (vdir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

        template.write_text("# V2", encoding="utf-8")
        rollback_prompt(str(tmp_path), "refine", v1_ts, config)

        assert template.read_text(encoding="utf-8") == "# V1"


class TestRollbackUsesResolvedPath:
    def test_rollback_writes_to_resolved_path(self, tmp_path):
        """Ensure rollback uses the resolved (canonical) path, not the raw candidate."""
        config = _make_config(tmp_path)
        template = _setup_prompt(tmp_path, content="# V1")

        snapshot_prompt(str(tmp_path), "refine", template, config)
        v1_ts = list_versions(str(tmp_path), "refine")[0]["timestamp"]

        template.write_text("# V2", encoding="utf-8")
        rollback_prompt(str(tmp_path), "refine", v1_ts, config)

        assert template.read_text(encoding="utf-8") == "# V1"


class TestRollbackPathFallbackWarning:
    def test_rollback_warns_when_source_path_outside_prompts(self, tmp_path):
        """Verify a log_warn is emitted when source_path falls back to default."""
        config = _make_config(tmp_path)
        template = _setup_prompt(tmp_path, content="# V1")

        snapshot_prompt(str(tmp_path), "refine", template, config)
        v1_ts = list_versions(str(tmp_path), "refine")[0]["timestamp"]

        vdir = tmp_path / ".sorta" / "prompt-versions" / "refine"
        manifest = json.loads((vdir / "manifest.json").read_text(encoding="utf-8"))
        tampered_path = str(tmp_path / "sortafit" / "config.py")
        manifest[0]["source_path"] = tampered_path
        (vdir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

        template.write_text("# V2", encoding="utf-8")
        with patch("sortafit.prompt_versioning.log_warn") as mock_warn:
            rollback_prompt(str(tmp_path), "refine", v1_ts, config)
            mock_warn.assert_any_call(
                f"Stored source_path {tampered_path!r} is outside prompts dir; using default"
            )


class TestTimestampUsesUtc:
    def test_snapshot_timestamp_is_utc(self, tmp_path):
        """Verify snapshot timestamps use UTC for consistency with events."""
        from datetime import datetime, timezone

        config = _make_config(tmp_path)
        template = _setup_prompt(tmp_path)

        before = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
        snapshot_prompt(str(tmp_path), "refine", template, config)
        after = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")

        versions = list_versions(str(tmp_path), "refine")
        ts = versions[0]["timestamp"]
        assert before <= ts <= after


class TestVersioningAlwaysAvailable:
    def test_snapshot_works_without_any_pro_directory(self, tmp_path):
        config = _make_config(tmp_path)
        template = _setup_prompt(tmp_path)
        assert not (tmp_path / "pro").exists()
        assert snapshot_prompt(str(tmp_path), "refine", template, config) is True
        assert (tmp_path / ".sorta" / "prompt-versions" / "refine" / "manifest.json").exists()

    def test_rollback_backs_up_current_prompt_even_when_toggle_off(self, tmp_path):
        config = _make_config(tmp_path)
        template = _setup_prompt(tmp_path, content="v1")
        snapshot_prompt(str(tmp_path), "refine", template, config)
        first_ts = list_versions(str(tmp_path), "refine")[0]["timestamp"]

        template.write_text("v2-unsaved", encoding="utf-8")
        config.prompt_versioning = False
        rollback_prompt(str(tmp_path), "refine", first_ts, config)

        assert template.read_text(encoding="utf-8") == "v1"
        contents = [
            get_version_content(str(tmp_path), "refine", v["timestamp"])
            for v in list_versions(str(tmp_path), "refine")
        ]
        assert "v2-unsaved" in contents


class TestRollbackWithTeamOverride:
    """A ``.sorta/team-prompts/<runner>.md`` override wins at runtime
    (``BaseRunner._resolve_prompt_path``), so rolling back the bundled
    ``prompts/<runner>.md`` would silently change nothing."""

    def _team_override(self, tmp_path, runner_name="refine", content="# Team"):
        cache = tmp_path / ".sorta" / "team-prompts"
        cache.mkdir(parents=True, exist_ok=True)
        path = cache / f"{runner_name}.md"
        path.write_text(content, encoding="utf-8")
        return path

    def test_refuses_while_team_override_active(self, tmp_path):
        config = _make_config(tmp_path)
        template = _setup_prompt(tmp_path, content="# Local V1")
        override = self._team_override(tmp_path, content="# Team V1")

        # Snapshot exactly as the runner does: from the resolved (team) path.
        snapshot_prompt(str(tmp_path), "refine", override, config)
        v1_ts = list_versions(str(tmp_path), "refine")[0]["timestamp"]
        override.write_text("# Team V2", encoding="utf-8")

        with pytest.raises(ValueError, match="team prompt override"):
            rollback_prompt(str(tmp_path), "refine", v1_ts, config)

        # Nothing was written: neither the bundled prompt nor the override.
        assert template.read_text(encoding="utf-8") == "# Local V1"
        assert override.read_text(encoding="utf-8") == "# Team V2"
        # No backup snapshot and no rollback event were produced.
        assert len(list_versions(str(tmp_path), "refine")) == 1
        events_file = tmp_path / ".sorta" / "events.jsonl"
        if events_file.exists():
            assert "prompt_rollback" not in events_file.read_text(encoding="utf-8")

    def test_refusal_names_override_path(self, tmp_path):
        config = _make_config(tmp_path)
        template = _setup_prompt(tmp_path, content="# Local V1")
        snapshot_prompt(str(tmp_path), "refine", template, config)
        v1_ts = list_versions(str(tmp_path), "refine")[0]["timestamp"]
        self._team_override(tmp_path)

        with pytest.raises(ValueError) as excinfo:
            rollback_prompt(str(tmp_path), "refine", v1_ts, config)
        msg = str(excinfo.value)
        assert "team-prompts" in msg
        assert "refine.md" in msg

    def test_override_for_other_runner_does_not_block(self, tmp_path):
        config = _make_config(tmp_path)
        template = _setup_prompt(tmp_path, content="# V1")
        snapshot_prompt(str(tmp_path), "refine", template, config)
        v1_ts = list_versions(str(tmp_path), "refine")[0]["timestamp"]
        template.write_text("# V2", encoding="utf-8")
        self._team_override(tmp_path, runner_name="code")

        rollback_prompt(str(tmp_path), "refine", v1_ts, config)

        assert template.read_text(encoding="utf-8") == "# V1"

    def test_team_sourced_snapshot_restores_to_bundled_prompt_once_override_removed(
        self, tmp_path,
    ):
        """A snapshot taken while an override was active restores into the
        path the runtime resolves *now* (prompts/<runner>.md), quietly."""
        config = _make_config(tmp_path)
        template = _setup_prompt(tmp_path, content="# Local")
        override = self._team_override(tmp_path, content="# Team V1")
        snapshot_prompt(str(tmp_path), "refine", override, config)
        team_ts = list_versions(str(tmp_path), "refine")[0]["timestamp"]
        override.unlink()

        with patch("sortafit.prompt_versioning.log_warn") as mock_warn:
            rollback_prompt(str(tmp_path), "refine", team_ts, config)
            mock_warn.assert_not_called()

        assert template.read_text(encoding="utf-8") == "# Team V1"
        assert not override.exists()
