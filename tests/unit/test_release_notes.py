"""Unit tests for sortafit.runners.release_notes -- repo_path routing."""
from unittest.mock import MagicMock, patch

from sortafit.config import Config
from sortafit.runners.release_notes import release_notes


def _make_config(tmp_path):
    return Config(
        board_adapter="jira",
        board_domain="test.atlassian.net",
        board_project_key="TEST",
        board_api_token="test-token-do-not-use",
        target_repo=str(tmp_path / "default"),
        sorta_root=str(tmp_path),
    )


class TestReleaseNotesRepoPath:
    def test_uses_target_repo_when_no_repo_path(self, tmp_path):
        config = _make_config(tmp_path)
        with patch("sortafit.runners.release_notes.subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")
            release_notes("v1.0", config=config)

        cmd = mock_run.call_args[0][0]
        assert str(tmp_path / "default") in cmd
        assert "-C" in cmd

    def test_explicit_repo_path_overrides_target_repo(self, tmp_path):
        config = _make_config(tmp_path)
        explicit = str(tmp_path / "alternate")
        with patch("sortafit.runners.release_notes.subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")
            release_notes("v1.0", config=config, repo_path=explicit)

        cmd = mock_run.call_args[0][0]
        assert explicit in cmd
        assert str(tmp_path / "default") not in cmd


class TestReleaseNotesClaudeWorkDir:
    """SF-56: release notes must run Claude with the target repo as cwd."""

    def test_claude_runs_in_target_repo(self, tmp_path):
        config = _make_config(tmp_path)
        with patch("sortafit.runners.release_notes.subprocess.run") as mock_run, \
             patch("sortafit.runners.release_notes.run_claude", return_value=0) as mock_claude:
            mock_run.return_value = MagicMock(
                returncode=0, stdout="abc1234|Add feature", stderr="",
            )
            release_notes("v1.0", config=config)

        assert mock_claude.call_args[0][2] == str(tmp_path / "default")

    def test_claude_runs_in_explicit_repo_path(self, tmp_path):
        config = _make_config(tmp_path)
        explicit = str(tmp_path / "alternate")
        with patch("sortafit.runners.release_notes.subprocess.run") as mock_run, \
             patch("sortafit.runners.release_notes.run_claude", return_value=0) as mock_claude:
            mock_run.return_value = MagicMock(
                returncode=0, stdout="abc1234|Add feature", stderr="",
            )
            release_notes("v1.0", config=config, repo_path=explicit)

        assert mock_claude.call_args[0][2] == explicit
