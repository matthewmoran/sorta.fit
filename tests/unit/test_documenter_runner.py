"""Unit tests for sortafit.runners.documenter — dependency branch chaining."""
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from sortafit.config import Config
from sortafit.runners.documenter import DocumenterRunner


def _make_config(tmp_path, chain_enabled=False, max_diff_files=0, max_diff_lines=0):
    config = Config(
        board_adapter="jira",
        board_domain="test.atlassian.net",
        board_project_key="TEST",
        board_api_token="test-token-do-not-use",
        target_repo=str(tmp_path),
        git_base_branch="main",
        event_logging="on",
        deps_check_enabled=True,
        deps_chain_enabled=chain_enabled,
        runner_documenter_from="10037",
        runner_documenter_to="10037",
        docs_dir="docs",
        docs_organize_by="feature",
        max_diff_files=max_diff_files,
        max_diff_lines=max_diff_lines,
        sorta_root=str(tmp_path),
        # These tests mock setup_worktree and the target repos have no
        # .claude settings; the write-permission precheck has its own tests.
        permission_precheck=False,
    )
    (tmp_path / ".sorta").mkdir(exist_ok=True)
    (tmp_path / "prompts").mkdir(exist_ok=True)
    (tmp_path / "prompts" / "documenter.md").write_text(
        "Document {{CARD_KEY}} on {{BASE_BRANCH}}"
    )
    return config


def _subprocess_side_effect():
    """Return a side_effect function for subprocess calls in process_card."""
    def _side_effect(cmd, **kwargs):
        if "log" in cmd:
            return MagicMock(returncode=0, stdout="abc123 commit msg\n", stderr="")
        if "push" in cmd:
            return MagicMock(returncode=0, stdout="", stderr="")
        if "pr" in cmd and "create" in cmd:
            return MagicMock(
                returncode=0,
                stdout="https://github.com/org/repo/pull/5\n",
                stderr="",
            )
        return MagicMock(returncode=0, stdout="", stderr="")
    return _side_effect


class TestDocumenterRunnerBranchChaining:
    """Tests for DocumenterRunner branch chaining behavior."""

    @patch("sortafit.runners.documenter.find_gh", return_value="gh")
    def test_uses_dep_branch_for_worktree(self, mock_find_gh, tmp_path):
        config = _make_config(tmp_path, chain_enabled=True)
        adapter = MagicMock()
        adapter.get_card_title.return_value = "Feature Title"
        adapter.get_card_description.return_value = "Description"
        adapter.get_card_comments.return_value = ""
        runner = DocumenterRunner(config, adapter)

        with patch("sortafit.runners.documenter.setup_worktree") as mock_wt, \
             patch("sortafit.runners.documenter.resolve_chain_base") as mock_chain, \
             patch.object(runner, "_render_and_run_claude") as mock_claude, \
             patch("subprocess.run", side_effect=_subprocess_side_effect()), \
             patch.object(runner, "_transition"), \
             patch.object(runner, "_remove_worktree"):

            mock_chain.return_value = "claude/TEST-1-parent"
            mock_wt.return_value = str(tmp_path / "worktree")
            mock_claude.return_value = (0, "docs result")

            result = runner.process_card("TEST-2")

        assert result == "success"
        mock_wt.assert_called_once()
        call_kwargs = mock_wt.call_args
        assert call_kwargs[1].get("base_ref") == "origin/claude/TEST-1-parent"

    @patch("sortafit.runners.documenter.find_gh", return_value="gh")
    def test_uses_dep_branch_as_pr_base(self, mock_find_gh, tmp_path):
        config = _make_config(tmp_path, chain_enabled=True)
        adapter = MagicMock()
        adapter.get_card_title.return_value = "Feature Title"
        adapter.get_card_description.return_value = "Description"
        adapter.get_card_comments.return_value = ""
        runner = DocumenterRunner(config, adapter)

        with patch("sortafit.runners.documenter.setup_worktree") as mock_wt, \
             patch("sortafit.runners.documenter.resolve_chain_base") as mock_chain, \
             patch.object(runner, "_render_and_run_claude") as mock_claude, \
             patch("subprocess.run", side_effect=_subprocess_side_effect()) as mock_run, \
             patch.object(runner, "_transition"), \
             patch.object(runner, "_remove_worktree"):

            mock_chain.return_value = "claude/TEST-1-parent"
            mock_wt.return_value = str(tmp_path / "worktree")
            mock_claude.return_value = (0, "docs result")

            runner.process_card("TEST-2")

        pr_create_calls = [
            c for c in mock_run.call_args_list
            if "pr" in str(c) and "create" in str(c)
        ]
        assert len(pr_create_calls) == 1
        pr_cmd = pr_create_calls[0][0][0]
        base_idx = pr_cmd.index("--base")
        assert pr_cmd[base_idx + 1] == "claude/TEST-1-parent"

    @patch("sortafit.runners.documenter.find_gh", return_value="gh")
    def test_passes_dep_branch_as_base_branch_template_var(self, mock_find_gh, tmp_path):
        config = _make_config(tmp_path, chain_enabled=True)
        adapter = MagicMock()
        adapter.get_card_title.return_value = "Feature Title"
        adapter.get_card_description.return_value = "Description"
        adapter.get_card_comments.return_value = ""
        runner = DocumenterRunner(config, adapter)

        with patch("sortafit.runners.documenter.setup_worktree") as mock_wt, \
             patch("sortafit.runners.documenter.resolve_chain_base") as mock_chain, \
             patch.object(runner, "_render_and_run_claude") as mock_claude, \
             patch("subprocess.run", side_effect=_subprocess_side_effect()), \
             patch.object(runner, "_transition"), \
             patch.object(runner, "_remove_worktree"):

            mock_chain.return_value = "claude/TEST-1-parent"
            mock_wt.return_value = str(tmp_path / "worktree")
            mock_claude.return_value = (0, "docs result")

            runner.process_card("TEST-2")

        claude_call = mock_claude.call_args
        template_vars = claude_call[0][1]
        assert template_vars["BASE_BRANCH"] == "claude/TEST-1-parent"

    @patch("sortafit.runners.documenter.find_gh", return_value="gh")
    def test_skips_card_when_chain_resolves_but_label_blocked(self, mock_find_gh, tmp_path):
        """When chain resolves but card has label-based blockers, skip the card."""
        config = _make_config(tmp_path, chain_enabled=True)
        adapter = MagicMock()
        adapter.get_card_title.return_value = "Feature Title"
        adapter.get_card_description.return_value = "Description"
        adapter.get_card_comments.return_value = ""
        runner = DocumenterRunner(config, adapter)

        with patch("sortafit.runners.documenter.resolve_chain_base") as mock_chain, \
             patch("sortafit.runners.documenter.has_label_blockers") as mock_labels:

            mock_chain.return_value = "claude/TEST-1-parent"
            mock_labels.return_value = True
            result = runner.process_card("TEST-2")

        assert result == "skipped"
        mock_labels.assert_called_once_with("TEST-2", adapter, config)

    @patch("sortafit.runners.documenter.find_gh", return_value="gh")
    def test_falls_back_to_base_branch_when_no_chain(self, mock_find_gh, tmp_path):
        config = _make_config(tmp_path, chain_enabled=True)
        adapter = MagicMock()
        adapter.get_card_title.return_value = "Feature Title"
        adapter.get_card_description.return_value = "Description"
        adapter.get_card_comments.return_value = ""
        runner = DocumenterRunner(config, adapter)

        with patch("sortafit.runners.documenter.setup_worktree") as mock_wt, \
             patch("sortafit.runners.documenter.resolve_chain_base") as mock_chain, \
             patch.object(runner, "_check_dependencies", return_value=False), \
             patch.object(runner, "_render_and_run_claude") as mock_claude, \
             patch("subprocess.run", side_effect=_subprocess_side_effect()), \
             patch.object(runner, "_transition"), \
             patch.object(runner, "_remove_worktree"):

            mock_chain.return_value = None
            mock_wt.return_value = str(tmp_path / "worktree")
            mock_claude.return_value = (0, "docs result")

            runner.process_card("TEST-2")

        call_kwargs = mock_wt.call_args
        assert call_kwargs[1].get("base_ref") is None
        claude_call = mock_claude.call_args
        template_vars = claude_call[0][1]
        assert template_vars["BASE_BRANCH"] == "main"

    @patch("sortafit.runners.documenter.find_gh", return_value="gh")
    def test_checks_deps_when_no_chain(self, mock_find_gh, tmp_path):
        """When resolve_chain_base returns None, _check_dependencies is called."""
        config = _make_config(tmp_path, chain_enabled=True)
        adapter = MagicMock()
        adapter.get_card_title.return_value = "Feature Title"
        adapter.get_card_description.return_value = "Description"
        adapter.get_card_comments.return_value = ""
        runner = DocumenterRunner(config, adapter)

        with patch("sortafit.runners.documenter.resolve_chain_base") as mock_chain, \
             patch.object(runner, "_check_dependencies", return_value=True) as mock_deps:

            mock_chain.return_value = None
            result = runner.process_card("TEST-2")

        assert result == "skipped"
        mock_deps.assert_called_once_with("TEST-2")

    @patch("sortafit.runners.documenter.find_gh", return_value="gh")
    def test_skips_dep_check_when_chain_resolves(self, mock_find_gh, tmp_path):
        """When resolve_chain_base returns a branch, _check_dependencies is skipped."""
        config = _make_config(tmp_path, chain_enabled=True)
        adapter = MagicMock()
        adapter.get_card_title.return_value = "Feature Title"
        adapter.get_card_description.return_value = "Description"
        adapter.get_card_comments.return_value = ""
        runner = DocumenterRunner(config, adapter)

        with patch("sortafit.runners.documenter.setup_worktree") as mock_wt, \
             patch("sortafit.runners.documenter.resolve_chain_base") as mock_chain, \
             patch.object(runner, "_render_and_run_claude") as mock_claude, \
             patch.object(runner, "_check_dependencies") as mock_deps, \
             patch("subprocess.run", side_effect=_subprocess_side_effect()), \
             patch.object(runner, "_transition"), \
             patch.object(runner, "_remove_worktree"):

            mock_chain.return_value = "claude/TEST-1-parent"
            mock_wt.return_value = str(tmp_path / "worktree")
            mock_claude.return_value = (0, "docs result")

            runner.process_card("TEST-2")

        mock_deps.assert_not_called()

    @patch("sortafit.runners.documenter.find_gh", return_value="gh")
    def test_commit_count_uses_dep_branch_as_base(self, mock_find_gh, tmp_path):
        config = _make_config(tmp_path, chain_enabled=True)
        adapter = MagicMock()
        adapter.get_card_title.return_value = "Feature Title"
        adapter.get_card_description.return_value = "Description"
        adapter.get_card_comments.return_value = ""
        runner = DocumenterRunner(config, adapter)

        git_log_calls = []

        def _tracking_side_effect(cmd, **kwargs):
            if "log" in cmd:
                git_log_calls.append(cmd)
                return MagicMock(returncode=0, stdout="abc123 commit msg\n", stderr="")
            if "push" in cmd:
                return MagicMock(returncode=0, stdout="", stderr="")
            if "pr" in cmd and "create" in cmd:
                return MagicMock(
                    returncode=0,
                    stdout="https://github.com/org/repo/pull/5\n",
                    stderr="",
                )
            return MagicMock(returncode=0, stdout="", stderr="")

        with patch("sortafit.runners.documenter.setup_worktree") as mock_wt, \
             patch("sortafit.runners.documenter.resolve_chain_base") as mock_chain, \
             patch.object(runner, "_render_and_run_claude") as mock_claude, \
             patch("subprocess.run", side_effect=_tracking_side_effect), \
             patch.object(runner, "_transition"), \
             patch.object(runner, "_remove_worktree"):

            mock_chain.return_value = "claude/TEST-1-parent"
            mock_wt.return_value = str(tmp_path / "worktree")
            mock_claude.return_value = (0, "docs result")

            runner.process_card("TEST-2")

        assert len(git_log_calls) == 1
        log_range = [a for a in git_log_calls[0] if ".." in a][0]
        assert log_range.startswith("origin/claude/TEST-1-parent..")


class TestDocumenterRunnerDiffSizeCheck:
    """Tests for diff size limit enforcement in the documenter runner."""

    @patch("sortafit.runners.documenter.find_gh", return_value="gh")
    def test_fails_when_diff_limits_exceeded(self, mock_find_gh, tmp_path):
        config = _make_config(tmp_path, max_diff_files=50, max_diff_lines=0)
        adapter = MagicMock()
        adapter.get_card_title.return_value = "Feature Title"
        adapter.get_card_description.return_value = "Description"
        adapter.get_card_comments.return_value = ""
        runner = DocumenterRunner(config, adapter)

        with patch("sortafit.runners.documenter.setup_worktree") as mock_wt, \
             patch("sortafit.runners.documenter.resolve_chain_base") as mock_chain, \
             patch.object(runner, "_render_and_run_claude") as mock_claude, \
             patch.object(runner, "_check_dependencies", return_value=False), \
             patch("sortafit.runners.documenter.enforce_diff_limits", return_value=True) as mock_enforce, \
             patch("subprocess.run", side_effect=_subprocess_side_effect()), \
             patch.object(runner, "_remove_worktree"):

            mock_chain.return_value = None
            mock_wt.return_value = str(tmp_path / "worktree")
            mock_claude.return_value = (0, "docs result")

            result = runner.process_card("TEST-1")

        assert result == "failed"
        mock_enforce.assert_called_once()

    @patch("sortafit.runners.documenter.find_gh", return_value="gh")
    def test_proceeds_when_within_limits(self, mock_find_gh, tmp_path):
        config = _make_config(tmp_path, max_diff_files=50, max_diff_lines=2000)
        adapter = MagicMock()
        adapter.get_card_title.return_value = "Feature Title"
        adapter.get_card_description.return_value = "Description"
        adapter.get_card_comments.return_value = ""
        runner = DocumenterRunner(config, adapter)

        with patch("sortafit.runners.documenter.setup_worktree") as mock_wt, \
             patch("sortafit.runners.documenter.resolve_chain_base") as mock_chain, \
             patch.object(runner, "_render_and_run_claude") as mock_claude, \
             patch.object(runner, "_check_dependencies", return_value=False), \
             patch("sortafit.runners.documenter.enforce_diff_limits", return_value=False) as mock_enforce, \
             patch("subprocess.run", side_effect=_subprocess_side_effect()), \
             patch.object(runner, "_transition"), \
             patch.object(runner, "_remove_worktree"):

            mock_chain.return_value = None
            mock_wt.return_value = str(tmp_path / "worktree")
            mock_claude.return_value = (0, "docs result")

            result = runner.process_card("TEST-1")

        assert result == "success"
        mock_enforce.assert_called_once()

    @patch("sortafit.runners.documenter.find_gh", return_value="gh")
    def test_skips_check_when_limits_zero(self, mock_find_gh, tmp_path):
        config = _make_config(tmp_path, max_diff_files=0, max_diff_lines=0)
        adapter = MagicMock()
        adapter.get_card_title.return_value = "Feature Title"
        adapter.get_card_description.return_value = "Description"
        adapter.get_card_comments.return_value = ""
        runner = DocumenterRunner(config, adapter)

        with patch("sortafit.runners.documenter.setup_worktree") as mock_wt, \
             patch("sortafit.runners.documenter.resolve_chain_base") as mock_chain, \
             patch.object(runner, "_render_and_run_claude") as mock_claude, \
             patch.object(runner, "_check_dependencies", return_value=False), \
             patch("sortafit.runners.documenter.enforce_diff_limits", return_value=False) as mock_enforce, \
             patch("subprocess.run", side_effect=_subprocess_side_effect()), \
             patch.object(runner, "_transition"), \
             patch.object(runner, "_remove_worktree"):

            mock_chain.return_value = None
            mock_wt.return_value = str(tmp_path / "worktree")
            mock_claude.return_value = (0, "docs result")

            result = runner.process_card("TEST-1")

        assert result == "success"
        mock_enforce.assert_called_once()


class TestDocumenterRunnerMultiRepoRouting:
    """The documenter runner must use the per-card resolved repo path."""

    def _multi_repo_config(self, tmp_path):
        config = _make_config(tmp_path)
        config.target_repos = {
            "frontend": str(tmp_path / "frontend"),
            "backend": str(tmp_path / "backend"),
        }
        config.default_repo = "frontend"
        return config

    @patch("sortafit.runners.documenter.find_gh", return_value="gh")
    def test_routes_card_to_labelled_repo(self, mock_find_gh, tmp_path):
        config = self._multi_repo_config(tmp_path)
        adapter = MagicMock()
        adapter.get_card_title.return_value = "Backend feature"
        adapter.get_card_description.return_value = "Description"
        adapter.get_card_comments.return_value = ""
        adapter.get_card_labels.return_value = ["repo:backend"]
        runner = DocumenterRunner(config, adapter)

        captured = {"calls": []}

        def _track(cmd, **kwargs):
            captured["calls"].append(cmd)
            if "log" in cmd:
                return MagicMock(returncode=0, stdout="abc123 commit msg\n", stderr="")
            if "pr" in cmd and "create" in cmd:
                return MagicMock(returncode=0, stdout="https://github.com/o/r/pull/5\n", stderr="")
            return MagicMock(returncode=0, stdout="", stderr="")

        with patch("sortafit.runners.documenter.setup_worktree") as mock_wt, \
             patch("sortafit.runners.documenter.resolve_chain_base", return_value=None), \
             patch.object(runner, "_check_dependencies", return_value=False), \
             patch.object(runner, "_render_and_run_claude", return_value=(0, "docs")), \
             patch("sortafit.runners.documenter.subprocess.run", side_effect=_track), \
             patch.object(runner, "_transition"), \
             patch.object(runner, "_remove_worktree"), \
             patch("sortafit.runners.documenter.enforce_protected_paths", return_value=False), \
             patch("sortafit.runners.documenter.enforce_diff_limits", return_value=False):
            mock_wt.return_value = str(tmp_path / "worktree")
            result = runner.process_card("TEST-1")

        assert result == "success"
        backend_path = str(tmp_path / "backend")
        assert runner._repo_root == backend_path
        fetch_calls = [c for c in captured["calls"] if "fetch" in c]
        assert any(backend_path in c for c in fetch_calls)
        wt_call = mock_wt.call_args
        assert wt_call[0][2] == backend_path

    @patch("sortafit.runners.documenter.find_gh", return_value="gh")
    def test_routes_card_to_default_repo_without_label(self, mock_find_gh, tmp_path):
        config = self._multi_repo_config(tmp_path)
        adapter = MagicMock()
        adapter.get_card_title.return_value = "No label"
        adapter.get_card_description.return_value = "Description"
        adapter.get_card_comments.return_value = ""
        adapter.get_card_labels.return_value = ["bug"]
        runner = DocumenterRunner(config, adapter)

        with patch("sortafit.runners.documenter.setup_worktree") as mock_wt, \
             patch("sortafit.runners.documenter.resolve_chain_base", return_value=None), \
             patch.object(runner, "_check_dependencies", return_value=False), \
             patch.object(runner, "_render_and_run_claude", return_value=(0, "docs")), \
             patch("sortafit.runners.documenter.subprocess.run",
                   return_value=MagicMock(returncode=0, stdout="abc123\n", stderr="")), \
             patch.object(runner, "_transition"), \
             patch.object(runner, "_remove_worktree"), \
             patch("sortafit.runners.documenter.enforce_protected_paths", return_value=False), \
             patch("sortafit.runners.documenter.enforce_diff_limits", return_value=False):
            mock_wt.return_value = str(tmp_path / "worktree")
            runner.process_card("TEST-1")

        assert runner._repo_root == str(tmp_path / "frontend")

    @patch("sortafit.runners.documenter.find_gh", return_value="gh")
    def test_gh_pr_create_uses_resolved_repo_cwd(self, mock_find_gh, tmp_path):
        """``gh pr create`` resolves the target repo from cwd. The
        documenter must pass ``cwd=self._repo_root`` so the docs PR is
        opened against the per-card resolved repo, not whichever repo
        the polling loop is sitting in."""
        config = self._multi_repo_config(tmp_path)
        adapter = MagicMock()
        adapter.get_card_title.return_value = "Backend feature"
        adapter.get_card_description.return_value = "Description"
        adapter.get_card_comments.return_value = ""
        adapter.get_card_labels.return_value = ["repo:backend"]
        runner = DocumenterRunner(config, adapter)

        backend_path = str(tmp_path / "backend")
        captured = {"calls": []}

        def _track(cmd, **kwargs):
            captured["calls"].append((cmd, kwargs))
            if "log" in cmd:
                return MagicMock(returncode=0, stdout="abc123 commit msg\n", stderr="")
            if "pr" in cmd and "create" in cmd:
                return MagicMock(
                    returncode=0,
                    stdout="https://github.com/o/r/pull/5\n",
                    stderr="",
                )
            return MagicMock(returncode=0, stdout="", stderr="")

        with patch("sortafit.runners.documenter.setup_worktree") as mock_wt, \
             patch("sortafit.runners.documenter.resolve_chain_base", return_value=None), \
             patch.object(runner, "_check_dependencies", return_value=False), \
             patch.object(runner, "_render_and_run_claude", return_value=(0, "docs")), \
             patch("sortafit.runners.documenter.subprocess.run", side_effect=_track), \
             patch.object(runner, "_transition"), \
             patch.object(runner, "_remove_worktree"), \
             patch("sortafit.runners.documenter.enforce_protected_paths", return_value=False), \
             patch("sortafit.runners.documenter.enforce_diff_limits", return_value=False):
            mock_wt.return_value = str(tmp_path / "worktree")
            runner.process_card("TEST-1")

        gh_pr_create_calls = [
            (cmd, kw) for cmd, kw in captured["calls"]
            if cmd and cmd[0] == "gh" and "pr" in cmd and "create" in cmd
        ]
        assert gh_pr_create_calls, "expected gh pr create invocation"
        for cmd, kw in gh_pr_create_calls:
            assert kw.get("cwd") == backend_path, (
                f"gh pr create missing cwd=backend_path: {cmd}"
            )


class TestDocumenterRunnerRepoSegmentedBranchAndWorktree:
    """SF-38: docs branch + worktree path include the resolved repo label."""

    def _multi_repo_config(self, tmp_path):
        config = _make_config(tmp_path)
        config.target_repos = {
            "frontend": str(tmp_path / "frontend"),
            "backend": str(tmp_path / "backend"),
        }
        config.default_repo = "frontend"
        return config

    @patch("sortafit.runners.documenter.find_gh", return_value="gh")
    def test_branch_includes_repo_label_segment(self, mock_find_gh, tmp_path):
        config = self._multi_repo_config(tmp_path)
        adapter = MagicMock()
        adapter.get_card_title.return_value = "Backend docs"
        adapter.get_card_description.return_value = "Description"
        adapter.get_card_comments.return_value = ""
        adapter.get_card_labels.return_value = ["repo:backend"]
        runner = DocumenterRunner(config, adapter)

        with patch("sortafit.runners.documenter.setup_worktree") as mock_wt, \
             patch("sortafit.runners.documenter.resolve_chain_base", return_value=None), \
             patch.object(runner, "_check_dependencies", return_value=False), \
             patch.object(runner, "_render_and_run_claude", return_value=(0, "docs")), \
             patch("sortafit.runners.documenter.subprocess.run",
                   return_value=MagicMock(returncode=0, stdout="abc123\n", stderr="")), \
             patch.object(runner, "_transition"), \
             patch.object(runner, "_remove_worktree"), \
             patch("sortafit.runners.documenter.enforce_protected_paths", return_value=False), \
             patch("sortafit.runners.documenter.enforce_diff_limits", return_value=False):
            mock_wt.return_value = str(tmp_path / "worktree")
            runner.process_card("TEST-1")

        wt_call = mock_wt.call_args
        branch_name = wt_call[0][1]
        worktree_dir = wt_call[0][3]
        assert branch_name.startswith("claude/backend/TEST-1-docs-")
        # Worktrees relocated under the resolved target repo (not sorta.fit).
        assert worktree_dir == str(Path(config.target_repos["backend"]) / ".worktrees")

    @patch("sortafit.runners.documenter.find_gh", return_value="gh")
    def test_legacy_branch_when_registry_empty(self, mock_find_gh, tmp_path):
        """Single-repo (legacy) deployments must keep the original docs branch path."""
        config = _make_config(tmp_path)  # no target_repos / default_repo
        adapter = MagicMock()
        adapter.get_card_title.return_value = "Single repo"
        adapter.get_card_description.return_value = "Description"
        adapter.get_card_comments.return_value = ""
        runner = DocumenterRunner(config, adapter)

        with patch("sortafit.runners.documenter.setup_worktree") as mock_wt, \
             patch("sortafit.runners.documenter.resolve_chain_base", return_value=None), \
             patch.object(runner, "_check_dependencies", return_value=False), \
             patch.object(runner, "_render_and_run_claude", return_value=(0, "docs")), \
             patch("sortafit.runners.documenter.subprocess.run",
                   return_value=MagicMock(returncode=0, stdout="abc123\n", stderr="")), \
             patch.object(runner, "_transition"), \
             patch.object(runner, "_remove_worktree"), \
             patch("sortafit.runners.documenter.enforce_protected_paths", return_value=False), \
             patch("sortafit.runners.documenter.enforce_diff_limits", return_value=False):
            mock_wt.return_value = str(tmp_path / "worktree")
            runner.process_card("TEST-1")

        wt_call = mock_wt.call_args
        branch_name = wt_call[0][1]
        worktree_dir = wt_call[0][3]
        assert branch_name.startswith("claude/TEST-1-docs-")
        assert "backend" not in branch_name
        assert "frontend" not in branch_name
        # Single-repo: worktree relocated under the target repo.
        assert worktree_dir == str(Path(config.target_repo) / ".worktrees")
