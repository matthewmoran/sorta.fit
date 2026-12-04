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


class TestReleaseNotesSafety:
    """Bug 17: BYOK key forwarded, safe temp files, bounded git call."""

    def test_byok_key_is_passed_to_claude(self, tmp_path):
        config = _make_config(tmp_path)
        config.anthropic_api_key = "test-key-do-not-use"
        with patch("sortafit.runners.release_notes.subprocess.run") as mock_run, \
             patch("sortafit.runners.release_notes.run_claude", return_value=0) as mock_claude:
            mock_run.return_value = MagicMock(returncode=0, stdout="abc1234|Add feature", stderr="")
            release_notes("v1.0", config=config)

        assert mock_claude.call_args.kwargs["api_key"] == "test-key-do-not-use"

    def test_git_log_has_a_timeout(self, tmp_path):
        config = _make_config(tmp_path)
        with patch("sortafit.runners.release_notes.subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")
            release_notes("v1.0", config=config)
        assert mock_run.call_args.kwargs.get("timeout")

    def test_git_timeout_is_handled(self, tmp_path):
        import subprocess as sp
        config = _make_config(tmp_path)
        with patch("sortafit.runners.release_notes.subprocess.run",
                   side_effect=sp.TimeoutExpired(cmd="git", timeout=1)):
            assert release_notes("v1.0", config=config) == ""

    def test_uses_mkstemp_not_mktemp(self, tmp_path):
        import tempfile as tf
        config = _make_config(tmp_path)
        with patch("sortafit.runners.release_notes.subprocess.run") as mock_run, \
             patch("sortafit.runners.release_notes.run_claude", return_value=0), \
             patch.object(tf, "mktemp", side_effect=AssertionError("mktemp is unsafe")):
            mock_run.return_value = MagicMock(returncode=0, stdout="abc1234|Add feature", stderr="")
            release_notes("v1.0", config=config)

    def test_prompt_and_result_files_are_cleaned_up(self, tmp_path):
        config = _make_config(tmp_path)
        seen = {}

        def _claude(prompt_file, result_file, work_dir, agent, api_key="", **kwargs):
            seen["prompt"] = prompt_file
            seen["result"] = result_file
            assert "Add feature" in prompt_file.read_text(encoding="utf-8")
            result_file.write_text("## Notes\n- Added feature", encoding="utf-8")
            return 0

        with patch("sortafit.runners.release_notes.subprocess.run") as mock_run, \
             patch("sortafit.runners.release_notes.run_claude", side_effect=_claude):
            mock_run.return_value = MagicMock(returncode=0, stdout="abc1234|Add feature", stderr="")
            notes = release_notes("v1.0", config=config)

        assert "Added feature" in notes
        assert not seen["prompt"].exists()
        assert not seen["result"].exists()


class TestReleaseNotesClaudeIsRestricted:
    """Item 8: ``sortafit release-notes`` runs Claude in the real target repo,
    so it gets the read-only tool restrictions and the Claude timeout."""

    def _run(self, tmp_path, **config_overrides):
        config = _make_config(tmp_path)
        for key, value in config_overrides.items():
            setattr(config, key, value)
        with patch("sortafit.runners.release_notes.subprocess.run") as mock_run,              patch("sortafit.runners.release_notes.run_claude", return_value=0) as mock_claude:
            mock_run.return_value = MagicMock(returncode=0, stdout="abc1234|Add feature", stderr="")
            release_notes("v1.0", config=config)
        return config, mock_claude.call_args.kwargs

    def test_read_only_tools_are_disallowed(self, tmp_path):
        from sortafit.runners.base import READ_ONLY_DISALLOWED_TOOLS
        _, kwargs = self._run(tmp_path)
        assert kwargs["disallowed_tools"] == list(READ_ONLY_DISALLOWED_TOOLS)
        assert "Write" in kwargs["disallowed_tools"]
        assert "Bash(git push:*)" in kwargs["disallowed_tools"]

    def test_claude_timeout_is_applied(self, tmp_path):
        from sortafit.runner_lib import claude_timeout_seconds
        config, kwargs = self._run(tmp_path)
        assert kwargs["timeout_seconds"] == claude_timeout_seconds(config)
        assert kwargs["timeout_seconds"]  # the 60-minute default, never unbounded

    def test_timeout_follows_config(self, tmp_path):
        _, kwargs = self._run(tmp_path, claude_timeout_minutes=5)
        assert kwargs["timeout_seconds"] == 300
