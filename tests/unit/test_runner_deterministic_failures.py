"""Runner-level tests for the deterministic-failure fixes (failure modes 2-4).

Covers, for the code and documenter runners:
  * the write-permission precheck failing a card loudly (mode 2),
  * a SetupCommandError from worktree setup failing a card loudly (mode 1),
  * a non-progress abort (rc 3) surfacing Claude's own blocker (mode 4),
  * the deterministic-block skip-guard parking a repeat failure until a human
    replies with a ``---`` note.
"""
from pathlib import Path
from unittest.mock import MagicMock, patch

from sortafit.config import Config
from sortafit.runner_lib import DETERMINISTIC_BLOCK_MARKER, SetupCommandError
from sortafit.runners.code import CodeRunner
from sortafit.runners.documenter import DocumenterRunner


def _cfg(tmp_path, **over):
    kw = dict(
        board_adapter="jira",
        board_domain="test.atlassian.net",
        board_project_key="TEST",
        board_api_token="test-token-do-not-use",
        target_repo=str(tmp_path),
        git_base_branch="main",
        event_logging="on",
        deps_check_enabled=True,
        runner_code_from="10069",
        runner_code_to="10036",
        runner_documenter_from="10037",
        runner_documenter_to="10037",
        sorta_root=str(tmp_path),
        permission_precheck=False,
    )
    kw.update(over)
    config = Config(**kw)
    (tmp_path / ".sorta").mkdir(exist_ok=True)
    (tmp_path / "prompts").mkdir(exist_ok=True)
    (tmp_path / "prompts" / "code.md").write_text("Implement {{CARD_KEY}}")
    (tmp_path / "prompts" / "documenter.md").write_text("Document {{CARD_KEY}}")
    return config


def _adapter(comments=""):
    adapter = MagicMock()
    adapter.get_card_title.return_value = "Feature"
    adapter.get_card_description.return_value = "Description"
    adapter.get_card_comments.return_value = comments
    return adapter


def _thread(*comments):
    """Render (author, body) pairs exactly like the Jira/Linear/GitHub
    adapters' ``get_card_comments``: every comment is framed by a bare
    ``---`` line plus ``Author:``/``Date:`` headers. Tests that hand-write
    comment text without these separators can't catch a guard that treats
    the separators themselves as human ``---`` replies.
    """
    parts: list[str] = []
    for author, body in comments:
        parts += ["---", f"Author: {author}", "Date: 2026-05-04T10:00:00Z", body]
    return "\n".join(parts)


_BLOCKED = f"Sorta.Fit: dependency setup failed.\n\nnpm ci exploded\n\n({DETERMINISTIC_BLOCK_MARKER})"


def _no_user_settings(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "sortafit.runner_lib._user_settings_path",
        lambda: tmp_path / "no-user-settings.json",
    )


class TestCodeRunnerDeterministicFailures:
    @patch("sortafit.runners.code.find_gh", return_value="gh")
    def test_missing_write_permission_fails_loudly(
        self, mock_gh, tmp_path, monkeypatch,
    ):
        _no_user_settings(tmp_path, monkeypatch)
        config = _cfg(tmp_path, permission_precheck=True)
        adapter = _adapter()
        runner = CodeRunner(config, adapter)

        with patch("sortafit.runners.code.setup_worktree") as mock_wt, \
             patch("sortafit.runners.code.resolve_chain_base", return_value=None), \
             patch.object(runner, "_check_dependencies", return_value=False):
            result = runner.process_card("TEST-1")

        assert result == "failed"
        mock_wt.assert_not_called()
        posted = adapter.add_comment.call_args[0][1]
        assert "Write/Edit" in posted
        assert DETERMINISTIC_BLOCK_MARKER in posted
        assert runner._last_failure_category == "permissions"

    @patch("sortafit.runners.code.find_gh", return_value="gh")
    def test_precheck_passes_when_settings_grant_writes(
        self, mock_gh, tmp_path, monkeypatch,
    ):
        _no_user_settings(tmp_path, monkeypatch)
        claude_dir = tmp_path / ".claude"
        claude_dir.mkdir()
        (claude_dir / "settings.local.json").write_text(
            '{"permissions": {"allow": ["Write(*)", "Edit(*)"]}}', encoding="utf-8",
        )
        config = _cfg(tmp_path, permission_precheck=True)
        adapter = _adapter()
        runner = CodeRunner(config, adapter)

        with patch("sortafit.runners.code.setup_worktree",
                   return_value=str(tmp_path / "wt")) as mock_wt, \
             patch("sortafit.runners.code.resolve_chain_base", return_value=None), \
             patch.object(runner, "_check_dependencies", return_value=False), \
             patch.object(runner, "_render_and_run_claude", return_value=(0, "impl")), \
             patch.object(runner, "_handle_pr", return_value="https://x/pr/1"), \
             patch.object(runner, "_transition"), \
             patch.object(runner, "_remove_worktree"), \
             patch.object(runner, "_resolve_if_conflicting"), \
             patch("sortafit.runners.code.enforce_protected_paths", return_value=False), \
             patch("sortafit.runners.code.enforce_diff_limits", return_value=False), \
             patch("sortafit.runners.code.subprocess.run",
                   return_value=MagicMock(returncode=0, stdout="abc123\n", stderr="")):
            result = runner.process_card("TEST-1")

        assert result == "success"
        mock_wt.assert_called_once()

    @patch("sortafit.runners.code.find_gh", return_value="gh")
    def test_skips_when_deterministically_blocked(self, mock_gh, tmp_path):
        config = _cfg(tmp_path)
        adapter = _adapter(comments=_thread(("Matt", _BLOCKED)))
        runner = CodeRunner(config, adapter)

        with patch("sortafit.runners.code.setup_worktree") as mock_wt, \
             patch("sortafit.runners.code.resolve_chain_base", return_value=None):
            result = runner.process_card("TEST-1")

        assert result == "skipped"
        mock_wt.assert_not_called()

    @patch("sortafit.runners.code.find_gh", return_value="gh")
    def test_later_bot_comment_keeps_card_blocked(self, mock_gh, tmp_path):
        """The ``---`` separator in front of a later (bot) comment is not a
        human reply -- the card must stay parked."""
        config = _cfg(tmp_path)
        comments = _thread(
            ("Matt", _BLOCKED),
            ("Matt", "Sorta.Fit: branched off claude/TEST-0-x — dependency chain active"),
            ("Dana", "Any update on this?"),
        )
        adapter = _adapter(comments=comments)
        runner = CodeRunner(config, adapter)

        with patch("sortafit.runners.code.setup_worktree") as mock_wt, \
             patch("sortafit.runners.code.resolve_chain_base", return_value=None):
            result = runner.process_card("TEST-1")

        assert result == "skipped"
        mock_wt.assert_not_called()

    @patch("sortafit.runners.code.find_gh", return_value="gh")
    def test_reruns_when_human_replied_after_block(self, mock_gh, tmp_path):
        config = _cfg(tmp_path)
        comments = _thread(
            ("Matt", _BLOCKED),
            ("Dana", "--- use frontend/app as the npm root"),
        )
        adapter = _adapter(comments=comments)
        runner = CodeRunner(config, adapter)

        with patch("sortafit.runners.code.setup_worktree",
                   return_value=str(tmp_path / "wt")), \
             patch("sortafit.runners.code.resolve_chain_base", return_value=None), \
             patch.object(runner, "_check_dependencies", return_value=False), \
             patch.object(runner, "_render_and_run_claude", return_value=(0, "impl")), \
             patch.object(runner, "_handle_pr", return_value="https://x/pr/1"), \
             patch.object(runner, "_transition"), \
             patch.object(runner, "_remove_worktree"), \
             patch.object(runner, "_resolve_if_conflicting"), \
             patch("sortafit.runners.code.enforce_protected_paths", return_value=False), \
             patch("sortafit.runners.code.enforce_diff_limits", return_value=False), \
             patch("sortafit.runners.code.subprocess.run",
                   return_value=MagicMock(returncode=0, stdout="abc123\n", stderr="")):
            result = runner.process_card("TEST-1")

        assert result == "success"

    @patch("sortafit.runners.code.find_gh", return_value="gh")
    def test_setup_command_error_fails_loudly(self, mock_gh, tmp_path):
        config = _cfg(tmp_path)
        adapter = _adapter()
        runner = CodeRunner(config, adapter)

        with patch("sortafit.runners.code.setup_worktree",
                   side_effect=SetupCommandError("npm ci exploded")), \
             patch("sortafit.runners.code.resolve_chain_base", return_value=None), \
             patch.object(runner, "_check_dependencies", return_value=False), \
             patch("sortafit.runners.code.subprocess.run",
                   return_value=MagicMock(returncode=0, stdout="", stderr="")):
            result = runner.process_card("TEST-1")

        assert result == "failed"
        posted = adapter.add_comment.call_args[0][1]
        assert "npm ci exploded" in posted
        assert DETERMINISTIC_BLOCK_MARKER in posted
        assert runner._last_failure_category == "setup"

    @patch("sortafit.runners.code.find_gh", return_value="gh")
    def test_nonprogress_surfaces_blocker(self, mock_gh, tmp_path):
        config = _cfg(tmp_path)
        adapter = _adapter()
        runner = CodeRunner(config, adapter)

        with patch("sortafit.runners.code.setup_worktree",
                   return_value=str(tmp_path / "wt")), \
             patch("sortafit.runners.code.resolve_chain_base", return_value=None), \
             patch.object(runner, "_check_dependencies", return_value=False), \
             patch.object(runner, "_render_and_run_claude", return_value=(3, "")), \
             patch("sortafit.runners.code.get_last_blocker",
                   return_value="Blocked. Nothing written. Awaiting a human decision."), \
             patch.object(runner, "_remove_worktree") as mock_rm, \
             patch("sortafit.runners.code.subprocess.run",
                   return_value=MagicMock(returncode=0, stdout="", stderr="")):
            result = runner.process_card("TEST-1")

        assert result == "failed"
        posted = adapter.add_comment.call_args[0][1]
        assert "Blocked. Nothing written." in posted
        assert DETERMINISTIC_BLOCK_MARKER in posted
        assert runner._last_failure_category == "nonprogress"
        mock_rm.assert_called_once()


class TestDocumenterRunnerDeterministicFailures:
    @patch("sortafit.runners.documenter.find_gh", return_value="gh")
    def test_missing_write_permission_fails_loudly(
        self, mock_gh, tmp_path, monkeypatch,
    ):
        _no_user_settings(tmp_path, monkeypatch)
        config = _cfg(tmp_path, permission_precheck=True)
        adapter = _adapter()
        runner = DocumenterRunner(config, adapter)

        with patch("sortafit.runners.documenter.setup_worktree") as mock_wt, \
             patch("sortafit.runners.documenter.resolve_chain_base", return_value=None):
            result = runner.process_card("TEST-1")

        assert result == "failed"
        mock_wt.assert_not_called()
        posted = adapter.add_comment.call_args[0][1]
        assert "Write/Edit" in posted
        assert DETERMINISTIC_BLOCK_MARKER in posted

    @patch("sortafit.runners.documenter.find_gh", return_value="gh")
    def test_setup_command_error_fails_loudly(self, mock_gh, tmp_path):
        config = _cfg(tmp_path)
        adapter = _adapter()
        runner = DocumenterRunner(config, adapter)

        with patch("sortafit.runners.documenter.setup_worktree",
                   side_effect=SetupCommandError("uv sync failed")), \
             patch("sortafit.runners.documenter.resolve_chain_base", return_value=None), \
             patch.object(runner, "_check_dependencies", return_value=False), \
             patch("sortafit.runners.documenter.subprocess.run",
                   return_value=MagicMock(returncode=0, stdout="", stderr="")):
            result = runner.process_card("TEST-1")

        assert result == "failed"
        posted = adapter.add_comment.call_args[0][1]
        assert "uv sync failed" in posted
        assert DETERMINISTIC_BLOCK_MARKER in posted
        assert runner._last_failure_category == "setup"

    @patch("sortafit.runners.documenter.find_gh", return_value="gh")
    def test_skips_when_deterministically_blocked(self, mock_gh, tmp_path):
        config = _cfg(tmp_path)
        adapter = _adapter(comments=_thread(("Matt", _BLOCKED)))
        runner = DocumenterRunner(config, adapter)

        with patch("sortafit.runners.documenter.setup_worktree") as mock_wt, \
             patch("sortafit.runners.documenter.resolve_chain_base", return_value=None):
            result = runner.process_card("TEST-1")

        assert result == "skipped"
        mock_wt.assert_not_called()

    @patch("sortafit.runners.documenter.find_gh", return_value="gh")
    def test_later_bot_comment_keeps_card_blocked(self, mock_gh, tmp_path):
        config = _cfg(tmp_path)
        comments = _thread(
            ("Matt", _BLOCKED),
            ("Matt", "Card refined by Sorta.Fit on 2026-05-04 10:05."),
        )
        adapter = _adapter(comments=comments)
        runner = DocumenterRunner(config, adapter)

        with patch("sortafit.runners.documenter.setup_worktree") as mock_wt, \
             patch("sortafit.runners.documenter.resolve_chain_base", return_value=None):
            result = runner.process_card("TEST-1")

        assert result == "skipped"
        mock_wt.assert_not_called()


class TestWorktreeRunnersRunClaudeInTarget:
    """The code/documenter runners must run Claude in the target's worktree
    (under the target repo), never in sorta.fit's own directory."""

    @patch("sortafit.runners.code.find_gh", return_value="gh")
    def test_code_runs_claude_in_worktree(self, mock_gh, tmp_path):
        config = _cfg(tmp_path)
        worktree = str(tmp_path / "target-wt")
        adapter = _adapter()
        runner = CodeRunner(config, adapter)
        captured = {}

        def _capture(template, extra_vars, work_dir="", card_key=""):
            captured["work_dir"] = work_dir
            return (0, "impl")

        with patch("sortafit.runners.code.setup_worktree", return_value=worktree), \
             patch("sortafit.runners.code.resolve_chain_base", return_value=None), \
             patch.object(runner, "_check_dependencies", return_value=False), \
             patch.object(runner, "_render_and_run_claude", side_effect=_capture), \
             patch.object(runner, "_handle_pr", return_value="https://x/pr/1"), \
             patch.object(runner, "_transition"), \
             patch.object(runner, "_remove_worktree"), \
             patch.object(runner, "_resolve_if_conflicting"), \
             patch("sortafit.runners.code.enforce_protected_paths", return_value=False), \
             patch("sortafit.runners.code.enforce_diff_limits", return_value=False), \
             patch("sortafit.runners.code.subprocess.run",
                   return_value=MagicMock(returncode=0, stdout="abc123\n", stderr="")):
            runner.process_card("TEST-1")

        assert captured["work_dir"] == worktree

    @patch("sortafit.runners.documenter.find_gh", return_value="gh")
    def test_documenter_runs_claude_in_worktree(self, mock_gh, tmp_path):
        config = _cfg(tmp_path)
        worktree = str(tmp_path / "target-docs-wt")
        adapter = _adapter()
        runner = DocumenterRunner(config, adapter)
        captured = {}

        def _capture(template, extra_vars, work_dir="", card_key=""):
            captured["work_dir"] = work_dir
            return (0, "docs")

        with patch("sortafit.runners.documenter.setup_worktree", return_value=worktree), \
             patch("sortafit.runners.documenter.resolve_chain_base", return_value=None), \
             patch.object(runner, "_check_dependencies", return_value=False), \
             patch.object(runner, "_render_and_run_claude", side_effect=_capture), \
             patch.object(runner, "_transition"), \
             patch.object(runner, "_remove_worktree"), \
             patch("sortafit.runners.documenter.enforce_protected_paths", return_value=False), \
             patch("sortafit.runners.documenter.enforce_diff_limits", return_value=False), \
             patch("sortafit.runners.documenter.subprocess.run",
                   return_value=MagicMock(returncode=0, stdout="abc123\n", stderr="")):
            runner.process_card("TEST-1")

        assert captured["work_dir"] == worktree
