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
        # No per-card routing state is left on the shared runner instance.
        assert not hasattr(runner, "_repo_root")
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

        assert mock_wt.call_args[0][2] == str(tmp_path / "frontend")

    @patch("sortafit.runners.documenter.find_gh", return_value="gh")
    def test_gh_pr_create_uses_resolved_repo_cwd(self, mock_find_gh, tmp_path):
        """``gh pr create`` resolves the target repo from cwd. The
        documenter must pass the per-card repo as ``cwd`` so the docs PR is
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


# ---------------------------------------------------------------------------
# Behavioural fixes (bugs 2, 7, 9, 15, 16, 21)
# ---------------------------------------------------------------------------

import threading  # noqa: E402

from sortafit.comment_thread import format_thread  # noqa: E402
from sortafit.runner_lib import DETERMINISTIC_BLOCK_MARKER  # noqa: E402


def _doc_patches(runner, tmp_path, subprocess_fake, real_guardrails=False):
    from contextlib import ExitStack
    stack = ExitStack()
    stack.enter_context(patch("sortafit.runners.documenter.setup_worktree",
                              return_value=str(tmp_path / "worktree")))
    stack.enter_context(patch("sortafit.runners.documenter.resolve_chain_base", return_value=None))
    stack.enter_context(patch.object(runner, "_check_dependencies", return_value=False))
    stack.enter_context(patch("sortafit.runners.documenter.subprocess.run", side_effect=subprocess_fake))
    if not real_guardrails:
        stack.enter_context(patch("sortafit.runners.documenter.enforce_protected_paths", return_value=False))
        stack.enter_context(patch("sortafit.runners.documenter.enforce_diff_limits", return_value=False))
    return stack


def _adapter(comments=""):
    adapter = MagicMock()
    adapter.get_card_title.return_value = "Feature Title"
    adapter.get_card_description.return_value = "Description"
    adapter.get_card_comments.return_value = comments
    return adapter


class TestDocumenterFailurePaths:
    @pytest.mark.parametrize("which", ["enforce_protected_paths", "enforce_diff_limits"])
    @patch("sortafit.runners.documenter.find_gh", return_value="gh")
    def test_guardrail_violation_is_deterministic(self, _gh, which, tmp_path):
        """Bug 7: a guardrail violation parks the card with the block marker."""
        config = _make_config(tmp_path)
        adapter = _adapter()
        runner = DocumenterRunner(config, adapter)
        calls = []

        def _fake(cmd, **kwargs):
            calls.append(cmd)
            return _subprocess_side_effect()(cmd, **kwargs)

        def _violate(repo_root, base_ref, branch, cfg, adapter_arg, key, runner_name):
            adapter_arg.add_comment(key, "Sorta.Fit: PR too large \u2014 900 files changed")
            return True

        other = ({"enforce_protected_paths", "enforce_diff_limits"} - {which}).pop()
        with _doc_patches(runner, tmp_path, _fake, real_guardrails=True), \
             patch(f"sortafit.runners.documenter.{which}", side_effect=_violate), \
             patch(f"sortafit.runners.documenter.{other}", return_value=False), \
             patch.object(runner, "_render_and_run_claude", return_value=(0, "docs")), \
             patch.object(runner, "_transition") as mock_transition:
            result = runner.process_card("TEST-1")

        assert result == "failed"
        assert not [c for c in calls if "push" in c]
        mock_transition.assert_not_called()
        assert adapter.add_comment.call_count == 1
        posted = adapter.add_comment.call_args[0][1]
        assert "900 files changed" in posted
        assert DETERMINISTIC_BLOCK_MARKER in posted

    @patch("sortafit.runners.documenter.find_gh", return_value="gh")
    def test_pr_creation_failure_does_not_transition(self, _gh, tmp_path):
        """Bug 9: a failed ``gh pr create`` returns failed and leaves the card."""
        config = _make_config(tmp_path)
        adapter = _adapter()
        runner = DocumenterRunner(config, adapter)

        def _fake(cmd, **kwargs):
            if "pr" in cmd and "create" in cmd:
                return MagicMock(returncode=1, stdout="", stderr="GraphQL error")
            return _subprocess_side_effect()(cmd, **kwargs)

        with _doc_patches(runner, tmp_path, _fake), \
             patch.object(runner, "_render_and_run_claude", return_value=(0, "docs")), \
             patch.object(runner, "_transition") as mock_transition:
            result = runner.process_card("TEST-1")

        assert result == "failed"
        mock_transition.assert_not_called()

    @patch("sortafit.runners.documenter.find_gh", return_value="gh")
    def test_exception_still_removes_worktree(self, _gh, tmp_path):
        """Bug 15."""
        config = _make_config(tmp_path)
        runner = DocumenterRunner(config, _adapter())

        with _doc_patches(runner, tmp_path, _subprocess_side_effect()), \
             patch.object(runner, "_render_and_run_claude", side_effect=RuntimeError("boom")), \
             patch.object(runner, "_remove_worktree") as mock_rm:
            with pytest.raises(RuntimeError):
                runner.process_card("TEST-1")

        mock_rm.assert_called_once_with(str(tmp_path / "worktree"), str(tmp_path))

    @patch("sortafit.runners.documenter.find_gh", return_value="gh")
    def test_worktree_failure_logs_no_duplicate_event(self, _gh, tmp_path):
        """Bug 16: BaseRunner owns the failed card_processed event."""
        import json as _json
        config = _make_config(tmp_path)
        runner = DocumenterRunner(config, _adapter())

        with patch("sortafit.runners.documenter.setup_worktree", return_value=None), \
             patch("sortafit.runners.documenter.resolve_chain_base", return_value=None), \
             patch.object(runner, "_check_dependencies", return_value=False), \
             patch("sortafit.runners.documenter.subprocess.run",
                   return_value=MagicMock(returncode=0, stdout="", stderr="")):
            assert runner.process_card("TEST-1") == "failed"

        events_file = tmp_path / ".sorta" / "events.jsonl"
        events = [
            _json.loads(line)["event"]
            for line in (events_file.read_text().splitlines() if events_file.exists() else [])
        ]
        assert "card_processed" not in events


class TestDocumenterParallelRepoIsolation:
    """Bug 2: two cards for two repos in flight at once keep their own repo."""

    @patch("sortafit.runners.documenter.find_gh", return_value="gh")
    def test_two_cards_two_repos_concurrently(self, _gh, tmp_path):
        frontend = str(tmp_path / "frontend")
        backend = str(tmp_path / "backend")
        config = _make_config(tmp_path)
        config.target_repos = {"frontend": frontend, "backend": backend}
        config.default_repo = "frontend"
        config.max_concurrent_cards = 2
        config.max_cards_documenter = 5
        config.max_skip_retries = 1

        cards = {
            "FE-1": ("repo:frontend", "## Relevant Files\n- web/app.ts -- ui\n"),
            "BE-1": ("repo:backend", "## Relevant Files\n- api/server.py -- api\n"),
        }
        lane = list(cards)
        adapter = MagicMock()
        adapter.get_cards_in_status.side_effect = (
            lambda status, max_count=10, start_at=0: lane[start_at:start_at + max_count]
        )
        adapter.get_card_key.side_effect = lambda i: i
        adapter.get_card_title.side_effect = lambda k: f"Title {k}"
        adapter.get_card_description.side_effect = lambda k: cards[k][1]
        adapter.get_card_comments.side_effect = lambda k, for_prompt=False: "No comments"
        adapter.get_card_labels.side_effect = lambda k: [cards[k][0]]
        runner = DocumenterRunner(config, adapter)

        calls = []
        lock = threading.Lock()

        def _fake(cmd, **kwargs):
            with lock:
                calls.append((list(cmd), kwargs))
            if "log" in cmd:
                return MagicMock(returncode=0, stdout="c0ffee docs\n", stderr="")
            if "pr" in cmd and "create" in cmd:
                return MagicMock(returncode=0, stdout="https://github.com/o/r/pull/9\n", stderr="")
            return MagicMock(returncode=0, stdout="", stderr="")

        barrier = threading.Barrier(2, timeout=10)

        def _claude(template, extra_vars, work_dir="", card_key=""):
            barrier.wait()
            return (0, f"docs {card_key}")

        def _worktree(issue_key, branch, repo_root, worktree_dir, cfg, base_ref=None):
            return str(Path(worktree_dir) / issue_key)

        with patch("sortafit.runners.documenter.setup_worktree", side_effect=_worktree), \
             patch("sortafit.runners.documenter.resolve_chain_base", return_value=None), \
             patch.object(runner, "_check_dependencies", return_value=False), \
             patch("sortafit.runners.documenter.subprocess.run", side_effect=_fake), \
             patch("sortafit.runners.documenter.enforce_protected_paths", return_value=False), \
             patch("sortafit.runners.documenter.enforce_diff_limits", return_value=False), \
             patch.object(runner, "_render_and_run_claude", side_effect=_claude), \
             patch.object(runner, "_transition"), \
             patch.object(runner, "_snapshot_prompts"):
            processed = runner.run()

        assert processed == 2
        for key, repo in {"FE-1": frontend, "BE-1": backend}.items():
            worktree = str(Path(repo) / ".worktrees" / key)
            pushes = [c for c, _ in calls if "push" in c and worktree in c]
            assert len(pushes) == 1, key
            creates = [kw for c, kw in calls if "create" in c and any(key in p for p in c)]
            assert creates and all(kw.get("cwd") == repo for kw in creates)
            logs = [c for c, _ in calls if "log" in c and any(key in p for p in c)]
            assert logs and all(c[2] == repo for c in logs)


class TestDocumenterLaneStarvation:
    """Bug 21: with FROM == TO, documented cards stay in the lane forever;
    they must not use up the batch/skip-retry budget and starve new cards."""

    def _runner(self, tmp_path, lane, documented):
        config = _make_config(tmp_path)
        config.max_cards_documenter = 5
        config.max_skip_retries = 3
        adapter = MagicMock()
        adapter.get_cards_in_status.side_effect = (
            lambda status, max_count=10, start_at=0: lane[start_at:start_at + max_count]
        )
        adapter.get_card_key.side_effect = lambda i: f"K-{i}"
        adapter.get_card_comments.side_effect = lambda key, for_prompt=False: (
            "Docs PR opened: https://github.com/o/r/pull/1 -- Sorta.Fit 2026"
            if key in documented else "No comments"
        )
        with patch("sortafit.runners.documenter.find_gh", return_value="gh"):
            runner = DocumenterRunner(config, adapter)
        return runner, adapter

    def test_new_card_behind_many_documented_cards_is_processed(self, tmp_path):
        lane = list(range(1, 32))  # 30 documented cards, then a new one
        documented = {f"K-{i}" for i in range(1, 31)}
        runner, adapter = self._runner(tmp_path, lane, documented)
        seen = []

        def _process(self_, issue_key):
            seen.append(issue_key)
            return "success"

        with patch.object(DocumenterRunner, "process_card", _process), \
             patch.object(runner, "_snapshot_prompts"):
            processed = runner.run()

        assert processed == 1
        assert seen == ["K-31"]

    def test_documented_cards_are_remembered_across_cycles(self, tmp_path):
        lane = list(range(1, 12))
        documented = {f"K-{i}" for i in range(1, 11)}
        runner, adapter = self._runner(tmp_path, lane, documented)

        with patch.object(DocumenterRunner, "process_card", lambda s, k: "success"), \
             patch.object(runner, "_snapshot_prompts"):
            runner.run()

        adapter.get_card_comments.reset_mock()
        runner2, _ = self._runner(tmp_path, lane, documented)
        runner2.adapter = adapter
        with patch.object(DocumenterRunner, "process_card", lambda s, k: "success"), \
             patch.object(runner2, "_snapshot_prompts"):
            runner2.run()

        checked = {c[0][0] for c in adapter.get_card_comments.call_args_list}
        assert not (checked & documented)


class TestDocumenterWorktreeSetupErrors:
    @patch("sortafit.runners.documenter.find_gh", return_value="gh")
    def test_branch_sync_error_is_posted_and_deterministic(self, _gh, tmp_path):
        from sortafit.runner_lib import BranchSyncError
        config = _make_config(tmp_path)
        adapter = _adapter()
        runner = DocumenterRunner(config, adapter)

        with patch("sortafit.runners.documenter.setup_worktree",
                   side_effect=BranchSyncError("docs branch diverged; merge origin first")), \
             patch("sortafit.runners.documenter.resolve_chain_base", return_value=None), \
             patch.object(runner, "_check_dependencies", return_value=False), \
             patch("sortafit.runners.documenter.subprocess.run",
                   return_value=MagicMock(returncode=0, stdout="", stderr="")):
            assert runner.process_card("TEST-1") == "failed"

        posted = adapter.add_comment.call_args[0][1]
        assert "docs branch diverged" in posted
        assert DETERMINISTIC_BLOCK_MARKER in posted


# ---------------------------------------------------------------------------
# Re-review fixes: serialized ref updates, Claude timeouts, scoped done cache
# ---------------------------------------------------------------------------

from sortafit.runner_lib import repo_git_lock  # noqa: E402


class TestDocumenterRefUpdatesAreSerialized:
    """Item 1: the per-card base fetch goes through the per-repo serialized
    helper, and the push holds the same lock."""

    @patch("sortafit.runners.documenter.find_gh", return_value="gh")
    def test_fetch_uses_serialized_helper(self, _gh, tmp_path):
        config = _make_config(tmp_path)
        runner = DocumenterRunner(config, _adapter())

        with _doc_patches(runner, tmp_path, _subprocess_side_effect()), \
             patch("sortafit.runners.documenter.fetch_base_branch",
                   return_value=MagicMock(returncode=0, stdout="", stderr="")) as mock_fetch, \
             patch.object(runner, "_render_and_run_claude", return_value=(0, "docs")), \
             patch.object(runner, "_transition"):
            assert runner.process_card("TEST-1") == "success"

        mock_fetch.assert_called_once_with(str(tmp_path), "main")

    @patch("sortafit.runners.documenter.find_gh", return_value="gh")
    def test_fetch_and_push_hold_the_repo_lock(self, _gh, tmp_path):
        config = _make_config(tmp_path)
        runner = DocumenterRunner(config, _adapter())
        held = []

        def _fake(cmd, **kwargs):
            if cmd and cmd[0] == "git" and ("fetch" in cmd or "push" in cmd):
                verb = "fetch" if "fetch" in cmd else "push"
                held.append((verb, repo_git_lock(str(tmp_path)).locked()))
            return _subprocess_side_effect()(cmd, **kwargs)

        with _doc_patches(runner, tmp_path, _fake), \
             patch.object(runner, "_render_and_run_claude", return_value=(0, "docs")), \
             patch.object(runner, "_transition"):
            assert runner.process_card("TEST-1") == "success"

        assert ("fetch", True) in held
        assert ("push", True) in held
        assert all(locked for _, locked in held), held


class TestDocumenterClaudeTimeout:
    """Item 5: a CLAUDE_TIMEOUT_MINUTES kill parks the card instead of
    re-running it from scratch every cycle."""

    @patch("sortafit.runners.documenter.find_gh", return_value="gh")
    def test_timeout_is_deterministic(self, _gh, tmp_path):
        config = _make_config(tmp_path)
        adapter = _adapter()
        runner = DocumenterRunner(config, adapter)

        with _doc_patches(runner, tmp_path, _subprocess_side_effect()), \
             patch("sortafit.runners.documenter.get_last_stderr",
                   return_value="Claude timed out after 60m and was killed (CLAUDE_TIMEOUT_MINUTES)."), \
             patch.object(runner, "_render_and_run_claude", return_value=(1, "")), \
             patch.object(runner, "_transition") as mock_transition:
            assert runner.process_card("TEST-1") == "failed"

        mock_transition.assert_not_called()
        posted = adapter.add_comment.call_args[0][1]
        assert "CLAUDE_TIMEOUT_MINUTES" in posted
        assert "`---`" in posted
        assert DETERMINISTIC_BLOCK_MARKER in posted
        assert runner._last_failure_category == "timeout"

    @patch("sortafit.runners.documenter.find_gh", return_value="gh")
    def test_other_failure_is_not_deterministic(self, _gh, tmp_path):
        config = _make_config(tmp_path)
        adapter = _adapter()
        runner = DocumenterRunner(config, adapter)

        with _doc_patches(runner, tmp_path, _subprocess_side_effect()), \
             patch("sortafit.runners.documenter.get_last_stderr", return_value="boom"), \
             patch.object(runner, "_render_and_run_claude", return_value=(1, "")):
            assert runner.process_card("TEST-1") == "failed"

        posted = adapter.add_comment.call_args[0][1]
        assert "documentation generation failed" in posted
        assert DETERMINISTIC_BLOCK_MARKER not in posted


class TestDocumenterDoneCacheIsScoped:
    """Item 10: ``.sorta/documenter-done.json`` entries are scoped by adapter
    and project, so a numeric id from another board/project never hides a
    card; old bare-id entries are ignored."""

    def _runner(self, tmp_path, lane, documented, project="TEST"):
        config = _make_config(tmp_path)
        config.board_project_key = project
        config.max_cards_documenter = 5
        config.max_skip_retries = 1
        adapter = MagicMock()
        adapter.get_cards_in_status.side_effect = (
            lambda status, max_count=10, start_at=0: lane[start_at:start_at + max_count]
        )
        adapter.get_card_key.side_effect = lambda i: f"K-{i}"
        adapter.get_card_comments.side_effect = lambda key, for_prompt=False: (
            "Docs PR opened: https://github.com/o/r/pull/1 -- Sorta.Fit 2026"
            if key in documented else "No comments"
        )
        with patch("sortafit.runners.documenter.find_gh", return_value="gh"):
            runner = DocumenterRunner(config, adapter)
        return runner, adapter

    def _cache(self, tmp_path):
        import json as _json
        (tmp_path / ".sorta").mkdir(exist_ok=True)
        return tmp_path / ".sorta" / "documenter-done.json", _json

    def test_entries_are_written_with_adapter_and_project_scope(self, tmp_path):
        path, json_ = self._cache(tmp_path)
        runner, _ = self._runner(tmp_path, [1, 2], {"K-1"})
        with patch.object(DocumenterRunner, "process_card", lambda s, k: "success"), \
             patch.object(runner, "_snapshot_prompts"):
            runner.run()
        assert json_.loads(path.read_text()) == ["jira:TEST:1"]

    def test_bare_legacy_ids_are_ignored(self, tmp_path):
        path, json_ = self._cache(tmp_path)
        path.write_text(json_.dumps(["1", "2"]))
        runner, adapter = self._runner(tmp_path, [1, 2], set())
        seen = []
        with patch.object(DocumenterRunner, "process_card",
                          lambda s, k: seen.append(k) or "success"), \
             patch.object(runner, "_snapshot_prompts"):
            runner.run()
        # The bare ids hid nothing: both cards were checked and processed.
        assert seen == ["K-1", "K-2"]
        assert "1" not in json_.loads(path.read_text())

    def test_other_project_entries_do_not_hide_cards_and_are_kept(self, tmp_path):
        path, json_ = self._cache(tmp_path)
        path.write_text(json_.dumps(["jira:OTHER:1", "jira:TEST:2"]))
        runner, adapter = self._runner(tmp_path, [1, 2], set())
        seen = []
        with patch.object(DocumenterRunner, "process_card",
                          lambda s, k: seen.append(k) or "success"), \
             patch.object(runner, "_snapshot_prompts"):
            runner.run()
        # Card 1 belongs to this project: OTHER's entry must not hide it.
        # Card 2 is remembered for this project: hidden.
        assert seen == ["K-1"]

        runner2, _ = self._runner(tmp_path, [3], {"K-3"})
        with patch.object(DocumenterRunner, "process_card", lambda s, k: "success"), \
             patch.object(runner2, "_snapshot_prompts"):
            runner2.run()
        saved = set(json_.loads(path.read_text()))
        assert {"jira:OTHER:1", "jira:TEST:2", "jira:TEST:3"} <= saved
