"""Unit tests for sortafit.runners.code — dependency branch chaining."""
from pathlib import Path
from unittest.mock import ANY, MagicMock, patch

import pytest

from sortafit.config import Config
from sortafit.runners.code import CodeRunner


def _make_config(tmp_path, chain_enabled=False, check_enabled=True,
                  max_diff_files=0, max_diff_lines=0):
    config = Config(
        board_adapter="jira",
        board_domain="test.atlassian.net",
        board_project_key="TEST",
        board_api_token="test-token-do-not-use",
        target_repo=str(tmp_path),
        git_base_branch="main",
        event_logging="on",
        deps_check_enabled=check_enabled,
        deps_chain_enabled=chain_enabled,
        runner_code_from="10069",
        runner_code_to="10036",
        max_diff_files=max_diff_files,
        max_diff_lines=max_diff_lines,
        sorta_root=str(tmp_path),
        # These tests mock setup_worktree and the target repos have no
        # .claude settings; the write-permission precheck is exercised by its
        # own dedicated tests (TestCodeRunnerWritePermissionPrecheck).
        permission_precheck=False,
    )
    (tmp_path / ".sorta").mkdir(exist_ok=True)
    (tmp_path / "prompts").mkdir(exist_ok=True)
    (tmp_path / "prompts" / "code.md").write_text("Implement {{CARD_KEY}} on {{BASE_BRANCH}}")
    return config


def _subprocess_side_effect():
    """Return a side_effect function for subprocess calls in process_card."""
    def _side_effect(cmd, **kwargs):
        if "log" in cmd:
            return MagicMock(returncode=0, stdout="abc123 commit msg\n", stderr="")
        if "push" in cmd:
            return MagicMock(returncode=0, stdout="", stderr="")
        return MagicMock(returncode=0, stdout="", stderr="")
    return _side_effect


class TestCodeRunnerBranchChaining:
    """Tests for CodeRunner branch chaining behavior."""

    @patch("sortafit.runners.code.find_gh", return_value="gh")
    def test_uses_dep_branch_for_worktree_when_chaining(self, mock_find_gh, tmp_path):
        config = _make_config(tmp_path, chain_enabled=True)
        adapter = MagicMock()
        adapter.get_card_title.return_value = "Feature Title"
        adapter.get_card_description.return_value = "Description"
        adapter.get_card_comments.return_value = ""
        runner = CodeRunner(config, adapter)

        with patch("sortafit.runners.code.setup_worktree") as mock_wt, \
             patch("sortafit.runners.code.resolve_chain_base") as mock_chain, \
             patch.object(runner, "_render_and_run_claude") as mock_claude, \
             patch("subprocess.run", side_effect=_subprocess_side_effect()), \
             patch.object(runner, "_handle_pr", return_value="https://github.com/org/repo/pull/1"), \
             patch.object(runner, "_transition"), \
             patch.object(runner, "_remove_worktree"):

            mock_chain.return_value = "claude/TEST-1-parent"
            mock_wt.return_value = str(tmp_path / "worktree")
            mock_claude.return_value = (0, "implementation result")

            result = runner.process_card("TEST-2")

        assert result == "success"
        mock_wt.assert_called_once()
        call_kwargs = mock_wt.call_args
        assert call_kwargs[1].get("base_ref") == "origin/claude/TEST-1-parent"

    @patch("sortafit.runners.code.find_gh", return_value="gh")
    def test_uses_dep_branch_as_pr_base(self, mock_find_gh, tmp_path):
        config = _make_config(tmp_path, chain_enabled=True)
        adapter = MagicMock()
        adapter.get_card_title.return_value = "Feature Title"
        adapter.get_card_description.return_value = "Description"
        adapter.get_card_comments.return_value = ""
        runner = CodeRunner(config, adapter)

        with patch("sortafit.runners.code.setup_worktree") as mock_wt, \
             patch("sortafit.runners.code.resolve_chain_base") as mock_chain, \
             patch.object(runner, "_render_and_run_claude") as mock_claude, \
             patch("subprocess.run", side_effect=_subprocess_side_effect()), \
             patch.object(runner, "_handle_pr") as mock_pr, \
             patch.object(runner, "_transition"), \
             patch.object(runner, "_remove_worktree"):

            mock_chain.return_value = "claude/TEST-1-parent"
            mock_wt.return_value = str(tmp_path / "worktree")
            mock_claude.return_value = (0, "implementation result")
            mock_pr.return_value = "https://github.com/org/repo/pull/1"

            runner.process_card("TEST-2")

        call_args = mock_pr.call_args
        assert call_args[1].get("pr_base") == "claude/TEST-1-parent"

    @patch("sortafit.runners.code.find_gh", return_value="gh")
    def test_passes_dep_branch_as_base_branch_template_var(self, mock_find_gh, tmp_path):
        config = _make_config(tmp_path, chain_enabled=True)
        adapter = MagicMock()
        adapter.get_card_title.return_value = "Feature Title"
        adapter.get_card_description.return_value = "Description"
        adapter.get_card_comments.return_value = ""
        runner = CodeRunner(config, adapter)

        with patch("sortafit.runners.code.setup_worktree") as mock_wt, \
             patch("sortafit.runners.code.resolve_chain_base") as mock_chain, \
             patch.object(runner, "_render_and_run_claude") as mock_claude, \
             patch("subprocess.run", side_effect=_subprocess_side_effect()), \
             patch.object(runner, "_handle_pr", return_value="https://github.com/org/repo/pull/1"), \
             patch.object(runner, "_transition"), \
             patch.object(runner, "_remove_worktree"):

            mock_chain.return_value = "claude/TEST-1-parent"
            mock_wt.return_value = str(tmp_path / "worktree")
            mock_claude.return_value = (0, "implementation result")

            runner.process_card("TEST-2")

        claude_call = mock_claude.call_args
        template_vars = claude_call[0][1]
        assert template_vars["BASE_BRANCH"] == "claude/TEST-1-parent"

    @patch("sortafit.runners.code.find_gh", return_value="gh")
    def test_falls_back_to_base_branch_when_no_chain(self, mock_find_gh, tmp_path):
        config = _make_config(tmp_path, chain_enabled=True)
        adapter = MagicMock()
        adapter.get_card_title.return_value = "Feature Title"
        adapter.get_card_description.return_value = "Description"
        adapter.get_card_comments.return_value = ""
        runner = CodeRunner(config, adapter)

        with patch("sortafit.runners.code.setup_worktree") as mock_wt, \
             patch("sortafit.runners.code.resolve_chain_base") as mock_chain, \
             patch.object(runner, "_render_and_run_claude") as mock_claude, \
             patch.object(runner, "_check_dependencies", return_value=False), \
             patch("subprocess.run", side_effect=_subprocess_side_effect()), \
             patch.object(runner, "_handle_pr", return_value="https://github.com/org/repo/pull/1"), \
             patch.object(runner, "_transition"), \
             patch.object(runner, "_remove_worktree"):

            mock_chain.return_value = None
            mock_wt.return_value = str(tmp_path / "worktree")
            mock_claude.return_value = (0, "implementation result")

            runner.process_card("TEST-2")

        call_kwargs = mock_wt.call_args
        assert call_kwargs[1].get("base_ref") is None

    @patch("sortafit.runners.code.find_gh", return_value="gh")
    def test_skips_dep_check_when_chain_resolves(self, mock_find_gh, tmp_path):
        """When resolve_chain_base returns a branch, _check_dependencies is skipped."""
        config = _make_config(tmp_path, chain_enabled=True)
        adapter = MagicMock()
        adapter.get_card_title.return_value = "Feature Title"
        adapter.get_card_description.return_value = "Description"
        adapter.get_card_comments.return_value = ""
        runner = CodeRunner(config, adapter)

        with patch("sortafit.runners.code.setup_worktree") as mock_wt, \
             patch("sortafit.runners.code.resolve_chain_base") as mock_chain, \
             patch.object(runner, "_render_and_run_claude") as mock_claude, \
             patch.object(runner, "_check_dependencies") as mock_deps, \
             patch("subprocess.run", side_effect=_subprocess_side_effect()), \
             patch.object(runner, "_handle_pr", return_value="https://github.com/org/repo/pull/1"), \
             patch.object(runner, "_transition"), \
             patch.object(runner, "_remove_worktree"):

            mock_chain.return_value = "claude/TEST-1-parent"
            mock_wt.return_value = str(tmp_path / "worktree")
            mock_claude.return_value = (0, "implementation result")

            runner.process_card("TEST-2")

        mock_deps.assert_not_called()

    @patch("sortafit.runners.code.find_gh", return_value="gh")
    def test_checks_deps_when_no_chain(self, mock_find_gh, tmp_path):
        """When resolve_chain_base returns None, _check_dependencies is called."""
        config = _make_config(tmp_path, chain_enabled=True)
        adapter = MagicMock()
        adapter.get_card_title.return_value = "Feature Title"
        runner = CodeRunner(config, adapter)

        with patch("sortafit.runners.code.resolve_chain_base") as mock_chain, \
             patch.object(runner, "_check_dependencies", return_value=True) as mock_deps:

            mock_chain.return_value = None
            result = runner.process_card("TEST-2")

        assert result == "skipped"
        mock_deps.assert_called_once_with("TEST-2")

    @patch("sortafit.runners.code.find_gh", return_value="gh")
    def test_skips_card_when_chain_resolves_but_label_blocked(self, mock_find_gh, tmp_path):
        """When chain resolves but card has label-based blockers, skip the card."""
        config = _make_config(tmp_path, chain_enabled=True)
        adapter = MagicMock()
        adapter.get_card_title.return_value = "Feature Title"
        runner = CodeRunner(config, adapter)

        with patch("sortafit.runners.code.resolve_chain_base") as mock_chain, \
             patch("sortafit.runners.code.has_label_blockers") as mock_labels:

            mock_chain.return_value = "claude/TEST-1-parent"
            mock_labels.return_value = True
            result = runner.process_card("TEST-2")

        assert result == "skipped"
        mock_labels.assert_called_once_with("TEST-2", adapter, config)

    @patch("sortafit.runners.code.find_gh", return_value="gh")
    def test_proceeds_when_chain_resolves_no_label_blockers(self, mock_find_gh, tmp_path):
        """When chain resolves and no label blockers, proceed normally."""
        config = _make_config(tmp_path, chain_enabled=True)
        adapter = MagicMock()
        adapter.get_card_title.return_value = "Feature Title"
        adapter.get_card_description.return_value = "Description"
        adapter.get_card_comments.return_value = ""
        runner = CodeRunner(config, adapter)

        with patch("sortafit.runners.code.setup_worktree") as mock_wt, \
             patch("sortafit.runners.code.resolve_chain_base") as mock_chain, \
             patch("sortafit.runners.code.has_label_blockers") as mock_labels, \
             patch.object(runner, "_render_and_run_claude") as mock_claude, \
             patch("subprocess.run", side_effect=_subprocess_side_effect()), \
             patch.object(runner, "_handle_pr", return_value="https://github.com/org/repo/pull/1"), \
             patch.object(runner, "_transition"), \
             patch.object(runner, "_remove_worktree"):

            mock_chain.return_value = "claude/TEST-1-parent"
            mock_labels.return_value = False
            mock_wt.return_value = str(tmp_path / "worktree")
            mock_claude.return_value = (0, "implementation result")

            result = runner.process_card("TEST-2")

        assert result == "success"

    @patch("sortafit.runners.code.find_gh", return_value="gh")
    def test_mixed_deps_chain_resolves_but_label_blocks(self, mock_find_gh, tmp_path):
        """Full flow: card has standard dep (chained) and label dep (blocking).

        Standard dep TEST-1 has an open PR → resolve_chain_base returns a branch.
        Label dep TEST-3 is unresolved → has_label_blockers returns True.
        Card should be skipped even though chaining resolved the standard dep.
        """
        config = _make_config(tmp_path, chain_enabled=True)
        adapter = MagicMock()
        adapter.get_card_title.return_value = "Feature Title"
        runner = CodeRunner(config, adapter)

        with patch("sortafit.runners.code.resolve_chain_base") as mock_chain, \
             patch("sortafit.runners.code.has_label_blockers") as mock_labels, \
             patch.object(runner, "_check_dependencies") as mock_deps:

            mock_chain.return_value = "claude/TEST-1-parent"
            mock_labels.return_value = True  # Label dep blocks
            result = runner.process_card("TEST-2")

        assert result == "skipped"
        mock_labels.assert_called_once()
        mock_deps.assert_not_called()

    @patch("sortafit.runners.code.find_gh", return_value="gh")
    def test_commit_count_uses_dep_branch_as_base(self, mock_find_gh, tmp_path):
        config = _make_config(tmp_path, chain_enabled=True)
        adapter = MagicMock()
        adapter.get_card_title.return_value = "Feature Title"
        adapter.get_card_description.return_value = "Description"
        adapter.get_card_comments.return_value = ""
        runner = CodeRunner(config, adapter)

        git_log_calls = []

        def _tracking_side_effect(cmd, **kwargs):
            if "log" in cmd:
                git_log_calls.append(cmd)
                return MagicMock(returncode=0, stdout="abc123 commit msg\n", stderr="")
            if "push" in cmd:
                return MagicMock(returncode=0, stdout="", stderr="")
            return MagicMock(returncode=0, stdout="", stderr="")

        with patch("sortafit.runners.code.setup_worktree") as mock_wt, \
             patch("sortafit.runners.code.resolve_chain_base") as mock_chain, \
             patch.object(runner, "_render_and_run_claude") as mock_claude, \
             patch("subprocess.run", side_effect=_tracking_side_effect), \
             patch.object(runner, "_handle_pr", return_value="https://github.com/org/repo/pull/1"), \
             patch.object(runner, "_transition"), \
             patch.object(runner, "_remove_worktree"):

            mock_chain.return_value = "claude/TEST-1-parent"
            mock_wt.return_value = str(tmp_path / "worktree")
            mock_claude.return_value = (0, "implementation result")

            runner.process_card("TEST-2")

        assert len(git_log_calls) == 1
        log_range = [a for a in git_log_calls[0] if ".." in a][0]
        assert log_range.startswith("origin/claude/TEST-1-parent..")


class TestCodeRunnerDiffSizeCheck:
    """Tests for diff size limit enforcement in the code runner."""

    @patch("sortafit.runners.code.find_gh", return_value="gh")
    def test_fails_when_diff_limits_exceeded(self, mock_find_gh, tmp_path):
        config = _make_config(tmp_path, max_diff_files=50, max_diff_lines=0)
        adapter = MagicMock()
        adapter.get_card_title.return_value = "Feature Title"
        adapter.get_card_description.return_value = "Description"
        adapter.get_card_comments.return_value = ""
        runner = CodeRunner(config, adapter)

        with patch("sortafit.runners.code.setup_worktree") as mock_wt, \
             patch("sortafit.runners.code.resolve_chain_base") as mock_chain, \
             patch.object(runner, "_render_and_run_claude") as mock_claude, \
             patch.object(runner, "_check_dependencies", return_value=False), \
             patch("sortafit.runners.code.enforce_diff_limits", return_value=True) as mock_enforce, \
             patch("subprocess.run", side_effect=_subprocess_side_effect()), \
             patch.object(runner, "_remove_worktree"):

            mock_chain.return_value = None
            mock_wt.return_value = str(tmp_path / "worktree")
            mock_claude.return_value = (0, "implementation result")

            result = runner.process_card("TEST-1")

        assert result == "failed"
        mock_enforce.assert_called_once()

    @patch("sortafit.runners.code.find_gh", return_value="gh")
    def test_proceeds_when_within_limits(self, mock_find_gh, tmp_path):
        config = _make_config(tmp_path, max_diff_files=50, max_diff_lines=2000)
        adapter = MagicMock()
        adapter.get_card_title.return_value = "Feature Title"
        adapter.get_card_description.return_value = "Description"
        adapter.get_card_comments.return_value = ""
        runner = CodeRunner(config, adapter)

        with patch("sortafit.runners.code.setup_worktree") as mock_wt, \
             patch("sortafit.runners.code.resolve_chain_base") as mock_chain, \
             patch.object(runner, "_render_and_run_claude") as mock_claude, \
             patch.object(runner, "_check_dependencies", return_value=False), \
             patch("sortafit.runners.code.enforce_diff_limits", return_value=False) as mock_enforce, \
             patch("subprocess.run", side_effect=_subprocess_side_effect()), \
             patch.object(runner, "_handle_pr", return_value="https://github.com/org/repo/pull/1"), \
             patch.object(runner, "_transition"), \
             patch.object(runner, "_remove_worktree"):

            mock_chain.return_value = None
            mock_wt.return_value = str(tmp_path / "worktree")
            mock_claude.return_value = (0, "implementation result")

            result = runner.process_card("TEST-1")

        assert result == "success"
        mock_enforce.assert_called_once()

    @patch("sortafit.runners.code.find_gh", return_value="gh")
    def test_skips_check_when_limits_zero(self, mock_find_gh, tmp_path):
        config = _make_config(tmp_path, max_diff_files=0, max_diff_lines=0)
        adapter = MagicMock()
        adapter.get_card_title.return_value = "Feature Title"
        adapter.get_card_description.return_value = "Description"
        adapter.get_card_comments.return_value = ""
        runner = CodeRunner(config, adapter)

        with patch("sortafit.runners.code.setup_worktree") as mock_wt, \
             patch("sortafit.runners.code.resolve_chain_base") as mock_chain, \
             patch.object(runner, "_render_and_run_claude") as mock_claude, \
             patch.object(runner, "_check_dependencies", return_value=False), \
             patch("sortafit.runners.code.enforce_diff_limits", return_value=False) as mock_enforce, \
             patch("subprocess.run", side_effect=_subprocess_side_effect()), \
             patch.object(runner, "_handle_pr", return_value="https://github.com/org/repo/pull/1"), \
             patch.object(runner, "_transition"), \
             patch.object(runner, "_remove_worktree"):

            mock_chain.return_value = None
            mock_wt.return_value = str(tmp_path / "worktree")
            mock_claude.return_value = (0, "implementation result")

            result = runner.process_card("TEST-1")

        assert result == "success"
        mock_enforce.assert_called_once()


class TestCodeRunnerMultiRepoRouting:
    """The code runner must use the per-card resolved repo path."""

    def _multi_repo_config(self, tmp_path):
        config = _make_config(tmp_path)
        config.target_repos = {
            "frontend": str(tmp_path / "frontend"),
            "backend": str(tmp_path / "backend"),
        }
        config.default_repo = "frontend"
        return config

    @patch("sortafit.runners.code.find_gh", return_value="gh")
    def test_routes_card_to_labelled_repo(self, mock_find_gh, tmp_path):
        config = self._multi_repo_config(tmp_path)
        adapter = MagicMock()
        adapter.get_card_title.return_value = "Backend feature"
        adapter.get_card_description.return_value = "Description"
        adapter.get_card_comments.return_value = ""
        adapter.get_card_labels.return_value = ["repo:backend"]
        runner = CodeRunner(config, adapter)

        captured = {"calls": []}

        def _track(cmd, **kwargs):
            captured["calls"].append(cmd)
            if "log" in cmd:
                return MagicMock(returncode=0, stdout="abc123 commit msg\n", stderr="")
            return MagicMock(returncode=0, stdout="", stderr="")

        with patch("sortafit.runners.code.setup_worktree") as mock_wt, \
             patch("sortafit.runners.code.resolve_chain_base", return_value=None), \
             patch.object(runner, "_check_dependencies", return_value=False), \
             patch.object(runner, "_render_and_run_claude", return_value=(0, "impl")), \
             patch("sortafit.runners.code.subprocess.run", side_effect=_track), \
             patch.object(runner, "_handle_pr", return_value="https://github.com/o/r/pull/1"), \
             patch.object(runner, "_transition"), \
             patch.object(runner, "_remove_worktree"), \
             patch("sortafit.runners.code.enforce_protected_paths", return_value=False), \
             patch("sortafit.runners.code.enforce_diff_limits", return_value=False):
            mock_wt.return_value = str(tmp_path / "worktree")
            result = runner.process_card("TEST-1")

        assert result == "success"
        backend_path = str(tmp_path / "backend")
        assert runner._repo_root == backend_path
        # The per-card fetch must run against the resolved backend repo.
        fetch_calls = [c for c in captured["calls"] if "fetch" in c]
        assert any(backend_path in c for c in fetch_calls)
        # setup_worktree receives the backend repo path as repo_root (3rd positional arg).
        wt_call = mock_wt.call_args
        assert wt_call[0][2] == backend_path

    @patch("sortafit.runners.code.find_gh", return_value="gh")
    def test_routes_card_to_default_repo_without_label(self, mock_find_gh, tmp_path):
        config = self._multi_repo_config(tmp_path)
        adapter = MagicMock()
        adapter.get_card_title.return_value = "No label"
        adapter.get_card_description.return_value = "Description"
        adapter.get_card_comments.return_value = ""
        adapter.get_card_labels.return_value = ["bug"]
        runner = CodeRunner(config, adapter)

        with patch("sortafit.runners.code.setup_worktree") as mock_wt, \
             patch("sortafit.runners.code.resolve_chain_base", return_value=None), \
             patch.object(runner, "_check_dependencies", return_value=False), \
             patch.object(runner, "_render_and_run_claude", return_value=(0, "impl")), \
             patch("sortafit.runners.code.subprocess.run",
                   return_value=MagicMock(returncode=0, stdout="abc123\n", stderr="")), \
             patch.object(runner, "_handle_pr", return_value="https://github.com/o/r/pull/1"), \
             patch.object(runner, "_transition"), \
             patch.object(runner, "_remove_worktree"), \
             patch("sortafit.runners.code.enforce_protected_paths", return_value=False), \
             patch("sortafit.runners.code.enforce_diff_limits", return_value=False):
            mock_wt.return_value = str(tmp_path / "worktree")
            runner.process_card("TEST-1")

        assert runner._repo_root == str(tmp_path / "frontend")

    @patch("sortafit.runners.code.find_gh", return_value="gh")
    def test_label_fetch_failure_falls_back_to_default(self, mock_find_gh, tmp_path):
        config = self._multi_repo_config(tmp_path)
        adapter = MagicMock()
        adapter.get_card_title.return_value = "Label fetch fails"
        adapter.get_card_description.return_value = "Description"
        adapter.get_card_comments.return_value = ""
        adapter.get_card_labels.side_effect = RuntimeError("API down")
        runner = CodeRunner(config, adapter)

        with patch("sortafit.runners.code.setup_worktree") as mock_wt, \
             patch("sortafit.runners.code.resolve_chain_base", return_value=None), \
             patch.object(runner, "_check_dependencies", return_value=False), \
             patch.object(runner, "_render_and_run_claude", return_value=(0, "impl")), \
             patch("sortafit.runners.code.subprocess.run",
                   return_value=MagicMock(returncode=0, stdout="abc123\n", stderr="")), \
             patch.object(runner, "_handle_pr", return_value="https://github.com/o/r/pull/1"), \
             patch.object(runner, "_transition"), \
             patch.object(runner, "_remove_worktree"), \
             patch("sortafit.runners.code.enforce_protected_paths", return_value=False), \
             patch("sortafit.runners.code.enforce_diff_limits", return_value=False):
            mock_wt.return_value = str(tmp_path / "worktree")
            result = runner.process_card("TEST-1")

        # Resolver swallows the exception and falls back; the runner does
        # not crash. Falls back to default_repo (frontend) since the
        # registry is non-empty.
        assert result == "success"
        assert runner._repo_root == str(tmp_path / "frontend")

    @patch("sortafit.runners.code.find_gh", return_value="gh")
    def test_per_card_fetch_failure_returns_failed(self, mock_find_gh, tmp_path):
        config = self._multi_repo_config(tmp_path)
        adapter = MagicMock()
        adapter.get_card_title.return_value = "Fetch fails"
        adapter.get_card_labels.return_value = ["repo:backend"]
        runner = CodeRunner(config, adapter)

        def _fetch_fails(cmd, **kwargs):
            if "fetch" in cmd:
                return MagicMock(returncode=1, stdout="", stderr="not found")
            return MagicMock(returncode=0, stdout="", stderr="")

        with patch("sortafit.runners.code.subprocess.run", side_effect=_fetch_fails):
            result = runner.process_card("TEST-1")

        assert result == "failed"
        assert runner._repo_root == str(tmp_path / "backend")

    @patch("sortafit.runners.code.find_gh", return_value="gh")
    def test_gh_pr_calls_use_resolved_repo_cwd(self, mock_find_gh, tmp_path):
        """``gh`` resolves the target repo from cwd. Without ``cwd=`` it
        would target whatever repo the polling loop is sitting in, which
        in multi-repo mode is the wrong repo. Every ``gh pr ...`` call in
        the code runner must pass ``cwd=self._repo_root`` so the PR
        operations target the per-card resolved repo."""
        config = self._multi_repo_config(tmp_path)
        adapter = MagicMock()
        adapter.get_card_title.return_value = "Backend feature"
        adapter.get_card_description.return_value = "Description"
        adapter.get_card_comments.return_value = ""
        adapter.get_card_labels.return_value = ["repo:backend"]
        runner = CodeRunner(config, adapter)

        backend_path = str(tmp_path / "backend")
        captured = {"calls": []}

        def _track(cmd, **kwargs):
            captured["calls"].append((cmd, kwargs))
            if "log" in cmd:
                return MagicMock(returncode=0, stdout="abc123 commit msg\n", stderr="")
            if "pr" in cmd and "list" in cmd:
                # Return null so _handle_pr falls into _create_new_pr.
                return MagicMock(returncode=0, stdout="", stderr="")
            if "pr" in cmd and "create" in cmd:
                return MagicMock(
                    returncode=0,
                    stdout="https://github.com/o/r/pull/1\n",
                    stderr="",
                )
            return MagicMock(returncode=0, stdout="", stderr="")

        with patch("sortafit.runners.code.setup_worktree") as mock_wt, \
             patch("sortafit.runners.code.resolve_chain_base", return_value=None), \
             patch.object(runner, "_check_dependencies", return_value=False), \
             patch.object(runner, "_render_and_run_claude", return_value=(0, "impl")), \
             patch("sortafit.runners.code.subprocess.run", side_effect=_track), \
             patch.object(runner, "_resolve_if_conflicting"), \
             patch.object(runner, "_transition"), \
             patch.object(runner, "_remove_worktree"), \
             patch("sortafit.runners.code.enforce_protected_paths", return_value=False), \
             patch("sortafit.runners.code.enforce_diff_limits", return_value=False):
            mock_wt.return_value = str(tmp_path / "worktree")
            runner.process_card("TEST-1")

        # Every ``gh pr ...`` invocation must have cwd=backend_path.
        gh_calls = [
            (cmd, kw) for cmd, kw in captured["calls"]
            if cmd and cmd[0] == "gh" and "pr" in cmd
        ]
        assert gh_calls, "expected at least one gh pr invocation"
        for cmd, kw in gh_calls:
            assert kw.get("cwd") == backend_path, (
                f"gh pr call missing cwd=backend_path: {cmd}"
            )


class TestCodeRunnerRepoSegmentedBranchAndWorktree:
    """SF-38: branch name + worktree path include the resolved repo label."""

    def _multi_repo_config(self, tmp_path):
        config = _make_config(tmp_path)
        config.target_repos = {
            "frontend": str(tmp_path / "frontend"),
            "backend": str(tmp_path / "backend"),
        }
        config.default_repo = "frontend"
        return config

    @patch("sortafit.runners.code.find_gh", return_value="gh")
    def test_branch_includes_repo_label_segment(self, mock_find_gh, tmp_path):
        config = self._multi_repo_config(tmp_path)
        adapter = MagicMock()
        adapter.get_card_title.return_value = "Backend feature"
        adapter.get_card_description.return_value = "Description"
        adapter.get_card_comments.return_value = ""
        adapter.get_card_labels.return_value = ["repo:backend"]
        runner = CodeRunner(config, adapter)

        with patch("sortafit.runners.code.setup_worktree") as mock_wt, \
             patch("sortafit.runners.code.resolve_chain_base", return_value=None), \
             patch.object(runner, "_check_dependencies", return_value=False), \
             patch.object(runner, "_render_and_run_claude", return_value=(0, "impl")), \
             patch("sortafit.runners.code.subprocess.run",
                   return_value=MagicMock(returncode=0, stdout="abc123\n", stderr="")), \
             patch.object(runner, "_handle_pr", return_value="https://x/pr/1"), \
             patch.object(runner, "_transition"), \
             patch.object(runner, "_remove_worktree"), \
             patch.object(runner, "_resolve_if_conflicting"), \
             patch("sortafit.runners.code.enforce_protected_paths", return_value=False), \
             patch("sortafit.runners.code.enforce_diff_limits", return_value=False):
            mock_wt.return_value = str(tmp_path / "worktree")
            runner.process_card("TEST-1")

        wt_call = mock_wt.call_args
        # Positional args: (issue_key, branch_name, repo_root, worktree_dir, config)
        branch_name = wt_call[0][1]
        worktree_dir = wt_call[0][3]
        assert branch_name.startswith("claude/backend/TEST-1-")
        # Worktrees relocated under the resolved target repo (not sorta.fit).
        assert worktree_dir == str(Path(config.target_repos["backend"]) / ".worktrees")

    @patch("sortafit.runners.code.find_gh", return_value="gh")
    def test_legacy_branch_when_registry_empty(self, mock_find_gh, tmp_path):
        """Single-repo (legacy) deployments must keep the original branch path."""
        config = _make_config(tmp_path)  # no target_repos / default_repo
        adapter = MagicMock()
        adapter.get_card_title.return_value = "Single repo"
        adapter.get_card_description.return_value = "Description"
        adapter.get_card_comments.return_value = ""
        runner = CodeRunner(config, adapter)

        with patch("sortafit.runners.code.setup_worktree") as mock_wt, \
             patch("sortafit.runners.code.resolve_chain_base", return_value=None), \
             patch.object(runner, "_check_dependencies", return_value=False), \
             patch.object(runner, "_render_and_run_claude", return_value=(0, "impl")), \
             patch("sortafit.runners.code.subprocess.run",
                   return_value=MagicMock(returncode=0, stdout="abc123\n", stderr="")), \
             patch.object(runner, "_handle_pr", return_value="https://x/pr/1"), \
             patch.object(runner, "_transition"), \
             patch.object(runner, "_remove_worktree"), \
             patch.object(runner, "_resolve_if_conflicting"), \
             patch("sortafit.runners.code.enforce_protected_paths", return_value=False), \
             patch("sortafit.runners.code.enforce_diff_limits", return_value=False):
            mock_wt.return_value = str(tmp_path / "worktree")
            runner.process_card("TEST-1")

        wt_call = mock_wt.call_args
        branch_name = wt_call[0][1]
        worktree_dir = wt_call[0][3]
        assert branch_name.startswith("claude/TEST-1-")
        assert "backend" not in branch_name
        assert "frontend" not in branch_name
        # Single-repo: worktree relocated under the target repo.
        assert worktree_dir == str(Path(config.target_repo) / ".worktrees")

    @patch("sortafit.runners.code.find_gh", return_value="gh")
    def test_unlabeled_card_uses_default_repo_segment(self, mock_find_gh, tmp_path):
        """A card without a ``repo:`` label routes to default_repo and
        produces the default repo's branch segment."""
        config = self._multi_repo_config(tmp_path)
        adapter = MagicMock()
        adapter.get_card_title.return_value = "No label"
        adapter.get_card_description.return_value = "Description"
        adapter.get_card_comments.return_value = ""
        adapter.get_card_labels.return_value = ["bug"]
        runner = CodeRunner(config, adapter)

        with patch("sortafit.runners.code.setup_worktree") as mock_wt, \
             patch("sortafit.runners.code.resolve_chain_base", return_value=None), \
             patch.object(runner, "_check_dependencies", return_value=False), \
             patch.object(runner, "_render_and_run_claude", return_value=(0, "impl")), \
             patch("sortafit.runners.code.subprocess.run",
                   return_value=MagicMock(returncode=0, stdout="abc123\n", stderr="")), \
             patch.object(runner, "_handle_pr", return_value="https://x/pr/1"), \
             patch.object(runner, "_transition"), \
             patch.object(runner, "_remove_worktree"), \
             patch.object(runner, "_resolve_if_conflicting"), \
             patch("sortafit.runners.code.enforce_protected_paths", return_value=False), \
             patch("sortafit.runners.code.enforce_diff_limits", return_value=False):
            mock_wt.return_value = str(tmp_path / "worktree")
            runner.process_card("TEST-1")

        wt_call = mock_wt.call_args
        branch_name = wt_call[0][1]
        worktree_dir = wt_call[0][3]
        assert branch_name.startswith("claude/frontend/TEST-1-")
        assert worktree_dir == str(Path(config.target_repos["frontend"]) / ".worktrees")


class TestCodeRunnerApprovalGate:
    """SF-51: ``code:pre-pr`` approval gate stops PR creation until approved."""

    @patch("sortafit.runners.code.find_gh", return_value="gh")
    def test_pending_gate_returns_skipped_and_does_not_create_pr(
        self, mock_find_gh, tmp_path,
    ):
        config = _make_config(tmp_path)
        config.approval_gates = {"code": ["pre-pr"]}
        adapter = MagicMock()
        adapter.get_card_title.return_value = "Feature Title"
        adapter.get_card_description.return_value = "Description"
        adapter.get_card_comments.return_value = ""
        runner = CodeRunner(config, adapter)

        with patch("sortafit.runners.code.setup_worktree") as mock_wt, \
             patch("sortafit.runners.code.resolve_chain_base", return_value=None), \
             patch.object(runner, "_render_and_run_claude") as mock_claude, \
             patch.object(runner, "_check_dependencies", return_value=False), \
             patch("subprocess.run", side_effect=_subprocess_side_effect()), \
             patch("sortafit.runners.code.enforce_protected_paths", return_value=False), \
             patch("sortafit.runners.code.enforce_diff_limits", return_value=False), \
             patch.object(runner, "_handle_pr") as mock_pr, \
             patch.object(runner, "_transition") as mock_trans, \
             patch.object(runner, "_remove_worktree") as mock_rm, \
             patch.object(runner, "_check_approval_gate", return_value="pending"):
            mock_wt.return_value = str(tmp_path / "worktree")
            mock_claude.return_value = (0, "implementation result")

            result = runner.process_card("TEST-1")

        assert result == "skipped"
        mock_pr.assert_not_called()
        mock_trans.assert_not_called()
        mock_rm.assert_called_once()

    @patch("sortafit.runners.code.find_gh", return_value="gh")
    def test_rejected_gate_returns_failed_and_does_not_create_pr(
        self, mock_find_gh, tmp_path,
    ):
        config = _make_config(tmp_path)
        config.approval_gates = {"code": ["pre-pr"]}
        adapter = MagicMock()
        adapter.get_card_title.return_value = "Feature Title"
        adapter.get_card_description.return_value = "Description"
        adapter.get_card_comments.return_value = ""
        runner = CodeRunner(config, adapter)

        with patch("sortafit.runners.code.setup_worktree") as mock_wt, \
             patch("sortafit.runners.code.resolve_chain_base", return_value=None), \
             patch.object(runner, "_render_and_run_claude") as mock_claude, \
             patch.object(runner, "_check_dependencies", return_value=False), \
             patch("subprocess.run", side_effect=_subprocess_side_effect()), \
             patch("sortafit.runners.code.enforce_protected_paths", return_value=False), \
             patch("sortafit.runners.code.enforce_diff_limits", return_value=False), \
             patch.object(runner, "_handle_pr") as mock_pr, \
             patch.object(runner, "_transition") as mock_trans, \
             patch.object(runner, "_remove_worktree") as mock_rm, \
             patch.object(runner, "_check_approval_gate", return_value="rejected"):
            mock_wt.return_value = str(tmp_path / "worktree")
            mock_claude.return_value = (0, "implementation result")

            result = runner.process_card("TEST-1")

        assert result == "failed"
        mock_pr.assert_not_called()
        mock_trans.assert_not_called()
        mock_rm.assert_called_once()

    @patch("sortafit.runners.code.find_gh", return_value="gh")
    def test_approved_gate_continues_to_pr(self, mock_find_gh, tmp_path):
        config = _make_config(tmp_path)
        config.approval_gates = {"code": ["pre-pr"]}
        adapter = MagicMock()
        adapter.get_card_title.return_value = "Feature Title"
        adapter.get_card_description.return_value = "Description"
        adapter.get_card_comments.return_value = ""
        runner = CodeRunner(config, adapter)

        with patch("sortafit.runners.code.setup_worktree") as mock_wt, \
             patch("sortafit.runners.code.resolve_chain_base", return_value=None), \
             patch.object(runner, "_render_and_run_claude") as mock_claude, \
             patch.object(runner, "_check_dependencies", return_value=False), \
             patch("subprocess.run", side_effect=_subprocess_side_effect()), \
             patch("sortafit.runners.code.enforce_protected_paths", return_value=False), \
             patch("sortafit.runners.code.enforce_diff_limits", return_value=False), \
             patch.object(runner, "_handle_pr", return_value="https://example/pr/1") as mock_pr, \
             patch.object(runner, "_transition"), \
             patch.object(runner, "_remove_worktree"), \
             patch.object(runner, "_resolve_if_conflicting"), \
             patch.object(runner, "_check_approval_gate", return_value="approved"):
            mock_wt.return_value = str(tmp_path / "worktree")
            mock_claude.return_value = (0, "implementation result")

            result = runner.process_card("TEST-1")

        assert result == "success"
        mock_pr.assert_called_once()

    @patch("sortafit.runners.code.find_gh", return_value="gh")
    def test_no_gate_configured_skips_check(self, mock_find_gh, tmp_path):
        """When ``approval_gates`` is empty, the gate helper is never invoked."""
        config = _make_config(tmp_path)
        # explicitly leave config.approval_gates as the default {}.
        adapter = MagicMock()
        adapter.get_card_title.return_value = "Feature Title"
        adapter.get_card_description.return_value = "Description"
        adapter.get_card_comments.return_value = ""
        runner = CodeRunner(config, adapter)

        with patch("sortafit.runners.code.setup_worktree") as mock_wt, \
             patch("sortafit.runners.code.resolve_chain_base", return_value=None), \
             patch.object(runner, "_render_and_run_claude") as mock_claude, \
             patch.object(runner, "_check_dependencies", return_value=False), \
             patch("subprocess.run", side_effect=_subprocess_side_effect()), \
             patch("sortafit.runners.code.enforce_protected_paths", return_value=False), \
             patch("sortafit.runners.code.enforce_diff_limits", return_value=False), \
             patch.object(runner, "_handle_pr", return_value="https://example/pr/1"), \
             patch.object(runner, "_transition"), \
             patch.object(runner, "_remove_worktree"), \
             patch.object(runner, "_resolve_if_conflicting"), \
             patch.object(runner, "_check_approval_gate") as mock_gate:
            mock_wt.return_value = str(tmp_path / "worktree")
            mock_claude.return_value = (0, "implementation result")

            runner.process_card("TEST-1")

        mock_gate.assert_not_called()

    @patch("sortafit.runners.code.find_gh", return_value="gh")
    def test_pending_record_short_circuits_before_claude_runs(
        self, mock_find_gh, tmp_path,
    ):
        """When a previous cycle posted a pending pre-pr record and no
        decision has landed yet, the next cycle MUST skip without
        re-running Claude. Without this guard each polling cycle would
        burn API credits regenerating the same diff while waiting for
        approval.
        """
        from sortafit.approval_store import write_request

        config = _make_config(tmp_path)
        config.approval_gates = {"code": ["pre-pr"]}
        write_request(
            tmp_path, "TEST-1", "pre-pr",
            runner_name="code", correlation_id="abc12345",
        )
        adapter = MagicMock()
        adapter.get_card_title.return_value = "Feature Title"
        adapter.get_card_description.return_value = "Description"
        adapter.get_card_comments.return_value = ""
        runner = CodeRunner(config, adapter)

        with patch("sortafit.runners.code.setup_worktree") as mock_wt, \
             patch("sortafit.runners.code.resolve_chain_base", return_value=None), \
             patch.object(runner, "_render_and_run_claude") as mock_claude, \
             patch.object(runner, "_check_dependencies", return_value=False), \
             patch.object(runner, "_handle_pr") as mock_pr, \
             patch.object(runner, "_remove_worktree"):
            result = runner.process_card("TEST-1")

        assert result == "skipped"
        mock_claude.assert_not_called()
        mock_wt.assert_not_called()
        mock_pr.assert_not_called()

    @patch("sortafit.runners.code.find_gh", return_value="gh")
    def test_rejected_record_short_circuits_before_claude_runs(
        self, mock_find_gh, tmp_path,
    ):
        """A persisted rejected record must also short-circuit so the
        runner returns ``"failed"`` without re-running Claude.
        """
        from sortafit.approval_store import record_decision

        config = _make_config(tmp_path)
        config.approval_gates = {"code": ["pre-pr"]}
        record_decision(
            tmp_path, "TEST-1", "pre-pr",
            status="rejected", reason="not now",
            runner_name="code", correlation_id="abc12345",
        )
        adapter = MagicMock()
        adapter.get_card_title.return_value = "Feature Title"
        adapter.get_card_description.return_value = "Description"
        adapter.get_card_comments.return_value = ""
        runner = CodeRunner(config, adapter)

        with patch("sortafit.runners.code.setup_worktree") as mock_wt, \
             patch("sortafit.runners.code.resolve_chain_base", return_value=None), \
             patch.object(runner, "_render_and_run_claude") as mock_claude, \
             patch.object(runner, "_check_dependencies", return_value=False), \
             patch.object(runner, "_handle_pr") as mock_pr, \
             patch.object(runner, "_remove_worktree"):
            result = runner.process_card("TEST-1")

        assert result == "failed"
        mock_claude.assert_not_called()
        mock_wt.assert_not_called()
        mock_pr.assert_not_called()
