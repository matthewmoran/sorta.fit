"""Unit tests for sortafit.runner_lib — port of tests/unit/runner-lib.bats"""
import json
import subprocess
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from sortafit.config import Config
from sortafit.events import log_event
from sortafit.runner_lib import (
    DETERMINISTIC_BLOCK_MARKER,
    SetupCommandError,
    WorktreeSetupError,
    _ensure_worktrees_ignored,
    _grants_from_allow,
    _run_setup_command,
    check_diff_size,
    check_protected_paths,
    dry_run_log,
    enforce_diff_limits,
    enforce_protected_paths,
    is_deterministically_blocked,
    missing_write_permissions,
    resolve_chain_base,
    resolve_repo_for_card,
    resolve_repo_label_and_path,
    runner_transition,
    setup_worktree,
    write_permission_error_message,
)
from sortafit.utils import extract_pr_url


class TestRunnerTransition:
    def _make_config(self, tmp_path, transitions=None):
        config = Config(
            board_adapter="jira",
            board_domain="test.atlassian.net",
            board_project_key="TEST",
            board_api_token="test-token",
            target_repo=str(tmp_path),
            event_logging="on",
            adapter_transitions=transitions or {},
            sorta_root=str(tmp_path),
        )
        (tmp_path / ".sorta").mkdir(exist_ok=True)
        return config

    def test_empty_target_status(self, tmp_path):
        config = self._make_config(tmp_path)
        adapter = MagicMock()
        runner_transition("TEST-1", "", "refined", config, adapter)
        adapter.transition.assert_not_called()

    def test_valid_target_with_mapping(self, tmp_path):
        config = self._make_config(tmp_path, {"TRANSITION_TO_10070": "5"})
        adapter = MagicMock()
        runner_transition("TEST-1", "10070", "refined", config, adapter)
        adapter.transition.assert_called_once_with("TEST-1", "5", target_status="10070")

    def test_target_without_mapping_warns(self, tmp_path):
        config = self._make_config(tmp_path)
        adapter = MagicMock()
        runner_transition("TEST-1", "99999", "refined", config, adapter)
        adapter.transition.assert_not_called()

    def test_status_with_colons_sanitized(self, tmp_path):
        config = self._make_config(tmp_path, {"TRANSITION_TO_status_todo": "status:todo"})
        adapter = MagicMock()
        runner_transition("GH-1", "status:todo", "refined", config, adapter)
        adapter.transition.assert_called_once_with(
            "GH-1", "status:todo", target_status="status:todo",
        )

    def test_status_with_hyphens_sanitized(self, tmp_path):
        config = self._make_config(tmp_path, {"TRANSITION_TO_f2b1c3d4_5678_9abc": "f2b1c3d4-5678-9abc"})
        adapter = MagicMock()
        runner_transition("ENG-1", "f2b1c3d4-5678-9abc", "refined", config, adapter)
        adapter.transition.assert_called_once_with(
            "ENG-1", "f2b1c3d4-5678-9abc", target_status="f2b1c3d4-5678-9abc",
        )

    def test_emits_event_with_mapping(self, tmp_path):
        config = self._make_config(tmp_path, {"TRANSITION_TO_10070": "5"})
        adapter = MagicMock()
        runner_transition("TEST-1", "10070", "refined", config, adapter)
        events_file = tmp_path / ".sorta" / "events.jsonl"
        assert events_file.exists()
        lines = events_file.read_text().strip().split("\n")
        found = any(
            json.loads(l)["event"] == "card_transitioned"
            and json.loads(l)["data"]["card_key"] == "TEST-1"
            and json.loads(l)["data"]["transition_configured"] == "true"
            for l in lines
        )
        assert found

    def test_emits_event_empty_target(self, tmp_path):
        config = self._make_config(tmp_path)
        adapter = MagicMock()
        runner_transition("TEST-2", "", "refined", config, adapter)
        events_file = tmp_path / ".sorta" / "events.jsonl"
        lines = events_file.read_text().strip().split("\n")
        found = any(
            json.loads(l)["event"] == "card_transitioned"
            and json.loads(l)["data"]["transition_configured"] == "false"
            for l in lines
        )
        assert found


    def test_adapter_failure_surfaces_and_is_not_reported_as_moved(self, tmp_path, capsys):
        """Adapter writes raise on failure (Jira: no transition reaches the
        target; Linear: success false; GitHub: label add failed). The error
        must reach the runner as a card failure -- never "moved to ..."."""
        config = self._make_config(tmp_path, {"TRANSITION_TO_10070": "5"})
        adapter = MagicMock()
        adapter.transition.side_effect = RuntimeError("no transition reaches 10070")
        with pytest.raises(RuntimeError, match="no transition reaches 10070"):
            runner_transition("TEST-1", "10070", "refined", config, adapter)
        out = capsys.readouterr()
        assert "moved to" not in out.out
        assert "TEST-1" in out.err and "10070" in out.err
        events_file = tmp_path / ".sorta" / "events.jsonl"
        events = [
            json.loads(line) for line in events_file.read_text().splitlines() if line
        ] if events_file.exists() else []
        assert not any(
            e["event"] == "card_transitioned"
            and e["data"].get("transition_configured") == "true"
            for e in events
        )
        failed = [e for e in events if e["event"] == "card_transition_failed"]
        assert failed and failed[0]["data"]["target_status"] == "10070"

    def test_adapter_failure_fails_the_card_in_base_runner(self, tmp_path):
        from sortafit.runners.base import BaseRunner

        config = self._make_config(tmp_path, {"TRANSITION_TO_10070": "5"})
        config.runner_refine_to = "10070"
        adapter = MagicMock()
        adapter.get_card_key.return_value = "TEST-1"
        adapter.transition.side_effect = RuntimeError("success: false")

        class _Runner(BaseRunner):
            name = "refine"

            def process_card(self, issue_key):
                self._transition(issue_key, "refined")
                return "success"

        assert _Runner(config, adapter)._run_batch_sequential(["id-1"]) == 0
        events = [
            json.loads(line)
            for line in (tmp_path / ".sorta" / "events.jsonl").read_text().splitlines()
            if line
        ]
        processed = [e for e in events if e["event"] == "card_processed"]
        assert processed[-1]["data"]["outcome"] == "failed"
        assert "success: false" in processed[-1]["data"]["failure_detail"]

class TestRunnerTransitionDryRun:
    def _make_config(self, tmp_path, transitions=None):
        config = Config(
            board_adapter="jira",
            board_domain="test.atlassian.net",
            board_project_key="TEST",
            board_api_token="test-token",
            target_repo=str(tmp_path),
            event_logging="on",
            dry_run=True,
            adapter_transitions=transitions or {"TRANSITION_TO_10070": "5"},
            sorta_root=str(tmp_path),
        )
        (tmp_path / ".sorta").mkdir(exist_ok=True)
        return config

    def test_dry_run_skips_adapter_transition(self, tmp_path):
        config = self._make_config(tmp_path)
        adapter = MagicMock()
        runner_transition("TEST-1", "10070", "refined", config, adapter)
        adapter.transition.assert_not_called()

    def test_dry_run_writes_report_entry(self, tmp_path):
        config = self._make_config(tmp_path)
        adapter = MagicMock()
        runner_transition("TEST-1", "10070", "refined", config, adapter)
        report = tmp_path / ".sorta" / "dry-run-report.jsonl"
        assert report.exists()
        entries = [json.loads(l) for l in report.read_text().strip().splitlines()]
        assert len(entries) == 1
        entry = entries[0]
        assert entry["action"] == "transition"
        assert entry["card_key"] == "TEST-1"
        assert entry["details"]["target_status"] == "10070"

    def test_dry_run_emits_event_with_dry_run_flag(self, tmp_path):
        config = self._make_config(tmp_path)
        adapter = MagicMock()
        runner_transition("TEST-1", "10070", "refined", config, adapter)
        events_file = tmp_path / ".sorta" / "events.jsonl"
        lines = events_file.read_text().strip().split("\n")
        found = any(
            json.loads(l)["event"] == "card_transitioned"
            and json.loads(l)["data"].get("dry_run") == "true"
            for l in lines
        )
        assert found

    def test_dry_run_transition_configured_true_when_mapping_exists(self, tmp_path):
        config = self._make_config(tmp_path, transitions={"TRANSITION_TO_10070": "5"})
        adapter = MagicMock()
        runner_transition("TEST-1", "10070", "refined", config, adapter)
        events_file = tmp_path / ".sorta" / "events.jsonl"
        lines = events_file.read_text().strip().split("\n")
        event = next(
            json.loads(l) for l in lines
            if json.loads(l)["event"] == "card_transitioned"
        )
        assert event["data"]["transition_configured"] == "true"

    def test_dry_run_transition_configured_false_when_no_mapping(self, tmp_path):
        config = self._make_config(tmp_path, transitions={})
        adapter = MagicMock()
        runner_transition("TEST-1", "99999", "refined", config, adapter)
        events_file = tmp_path / ".sorta" / "events.jsonl"
        lines = events_file.read_text().strip().split("\n")
        event = next(
            json.loads(l) for l in lines
            if json.loads(l)["event"] == "card_transitioned"
        )
        assert event["data"]["transition_configured"] == "false"


class TestResolveChainBaseDryRun:
    def _make_config(self, tmp_path):
        return Config(
            board_adapter="jira",
            board_domain="test.atlassian.net",
            board_project_key="TEST",
            board_api_token="test-token-do-not-use",
            target_repo=str(tmp_path),
            git_base_branch="main",
            deps_check_enabled=True,
            deps_chain_enabled=True,
            deps_done_statuses="10037",
            dry_run=True,
            sorta_root=str(tmp_path),
        )

    @patch("sortafit.runner_lib.subprocess.run")
    def test_dry_run_skips_adapter_add_comment(self, mock_run, tmp_path):
        config = self._make_config(tmp_path)
        adapter = MagicMock()
        adapter.get_card_comments.return_value = ""
        mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")

        with patch("sortafit.deps.resolve_dependency_branch") as mock_resolve:
            mock_resolve.return_value = "claude/TEST-1-feature"
            result = resolve_chain_base("TEST-2", adapter, config, str(tmp_path))

        assert result == "claude/TEST-1-feature"
        adapter.add_comment.assert_not_called()


class TestDryRunLogStandalone:
    def test_writes_entry(self, tmp_path):
        config = Config(
            board_adapter="jira", board_domain="test.atlassian.net",
            board_project_key="TEST", target_repo=str(tmp_path),
            sorta_root=str(tmp_path), dry_run=True,
        )
        (tmp_path / ".sorta").mkdir(exist_ok=True)
        dry_run_log(config, "runner_lib", "TEST-1", "transition",
                    target_status="10070")
        report = tmp_path / ".sorta" / "dry-run-report.jsonl"
        assert report.exists()
        entry = json.loads(report.read_text().strip())
        assert entry["runner"] == "runner_lib"
        assert entry["action"] == "transition"


class TestExtractPrUrlRunnerLib:
    """Test the first-match mode used by runner-lib (vs last-match in utils)."""

    def test_single_url(self):
        assert extract_pr_url("PR opened: https://github.com/owner/repo/pull/42", last=False) == "https://github.com/owner/repo/pull/42"

    def test_multiple_returns_first(self):
        text = (
            "PR opened: https://github.com/owner/repo/pull/1\n"
            "PR updated: https://github.com/owner/repo/pull/2"
        )
        assert extract_pr_url(text, last=False) == "https://github.com/owner/repo/pull/1"

    def test_no_url(self):
        assert extract_pr_url("no links here", last=False) == ""


class TestSetupWorktreeSafety:
    def test_rejects_protected_branches(self, tmp_path):
        from sortafit.runner_lib import setup_worktree
        config = Config(
            board_adapter="jira", board_domain="test.atlassian.net",
            board_project_key="TEST", target_repo=str(tmp_path),
            sorta_root=str(tmp_path),
        )
        for branch in ["main", "master", "dev", "develop"]:
            result = setup_worktree("TEST-1", branch, str(tmp_path), str(tmp_path / "worktrees"), config)
            assert result is None


def _git_dispatch(rules=(), calls=None):
    """``subprocess.run`` stand-in for setup_worktree keyed on the command.

    ``rules`` is a sequence of ``(substring, result)``; the first rule whose
    substring appears in the space-joined command wins. Anything unmatched
    succeeds with empty output. Keyed (not sequenced) so adding a git call
    to setup_worktree doesn't silently shift every later response.
    """
    def _run(cmd, *args, **kwargs):
        text = " ".join(str(c) for c in cmd) if isinstance(cmd, list) else str(cmd)
        if calls is not None:
            calls.append(cmd)
        for needle, result in rules:
            if needle in text:
                return result
        return MagicMock(returncode=0, stdout="", stderr="")
    return _run


def _rc(code, stdout="", stderr=""):
    return MagicMock(returncode=code, stdout=stdout, stderr=stderr)


# Rules for "branch does not exist locally or on the remote".
_NEW_BRANCH = (
    ("rev-parse --verify --quiet refs/remotes/origin/", _rc(1)),
    ("rev-parse --verify", _rc(1)),
    ("fetch origin claude/", _rc(128, stderr="couldn't find remote ref")),
)

# Rules for "local branch exists, no remote branch".
_LOCAL_ONLY_BRANCH = (
    ("rev-parse --verify --quiet refs/remotes/origin/", _rc(1)),
    ("rev-parse --verify", _rc(0, stdout="abc123")),
)


def _cmd_with(calls, *parts):
    return [c for c in calls if isinstance(c, list) and all(p in c for p in parts)]


class TestSetupWorktreeBaseRef:
    """Tests for setup_worktree() with the base_ref parameter."""

    def _make_config(self, tmp_path):
        return Config(
            board_adapter="jira",
            board_domain="test.atlassian.net",
            board_project_key="TEST",
            board_api_token="test-token-do-not-use",
            target_repo=str(tmp_path),
            git_base_branch="main",
            sorta_root=str(tmp_path),
        )

    @patch("sortafit.runner_lib.subprocess.run")
    def test_uses_explicit_base_ref(self, mock_run, tmp_path):
        config = self._make_config(tmp_path)
        calls: list = []
        mock_run.side_effect = _git_dispatch(_NEW_BRANCH, calls)

        setup_worktree(
            "TEST-1", "claude/TEST-1-feat", str(tmp_path),
            str(tmp_path / "worktrees"), config,
            base_ref="origin/claude/PARENT-1-feature",
        )

        # Verify git branch was created from the custom base_ref
        branch_calls = _cmd_with(calls, "branch", "claude/TEST-1-feat")
        assert branch_calls
        assert "origin/claude/PARENT-1-feature" in branch_calls[0]

    @patch("sortafit.runner_lib.subprocess.run")
    def test_defaults_to_base_branch_when_no_base_ref(self, mock_run, tmp_path):
        config = self._make_config(tmp_path)
        calls: list = []
        mock_run.side_effect = _git_dispatch(_NEW_BRANCH, calls)

        setup_worktree(
            "TEST-1", "claude/TEST-1-feat", str(tmp_path),
            str(tmp_path / "worktrees"), config,
        )

        # Verify git branch was called with the default origin/main
        branch_calls = _cmd_with(calls, "branch", "claude/TEST-1-feat")
        assert "origin/main" in branch_calls[0]

    @patch("sortafit.runner_lib.subprocess.run")
    def test_base_ref_none_uses_default(self, mock_run, tmp_path):
        config = self._make_config(tmp_path)
        calls: list = []
        mock_run.side_effect = _git_dispatch(_NEW_BRANCH, calls)

        setup_worktree(
            "TEST-1", "claude/TEST-1-feat", str(tmp_path),
            str(tmp_path / "worktrees"), config,
            base_ref=None,
        )

        branch_calls = _cmd_with(calls, "branch", "claude/TEST-1-feat")
        assert "origin/main" in branch_calls[0]


class TestSetupWorktreeMergeBase:
    """Tests for merging base branch into existing branches during worktree setup."""

    def _make_config(self, tmp_path):
        return Config(
            board_adapter="jira",
            board_domain="test.atlassian.net",
            board_project_key="TEST",
            board_api_token="test-token-do-not-use",
            target_repo=str(tmp_path),
            git_base_branch="dev",
            sorta_root=str(tmp_path),
        )

    @patch("sortafit.runner_lib.subprocess.run")
    def test_merges_base_when_branch_exists(self, mock_run, tmp_path):
        config = self._make_config(tmp_path)
        calls: list = []
        mock_run.side_effect = _git_dispatch(
            _LOCAL_ONLY_BRANCH + (("merge origin/dev", _rc(0, stdout="Merge made")),),
            calls,
        )

        setup_worktree(
            "TEST-1", "claude/TEST-1-feat", str(tmp_path),
            str(tmp_path / "worktrees"), config,
        )

        # Verify merge was called with origin/dev
        assert _cmd_with(calls, "merge", "origin/dev")

    @patch("sortafit.runner_lib.subprocess.run")
    def test_no_merge_for_new_branch(self, mock_run, tmp_path):
        config = self._make_config(tmp_path)
        calls: list = []
        mock_run.side_effect = _git_dispatch(_NEW_BRANCH, calls)

        setup_worktree(
            "TEST-1", "claude/TEST-1-feat", str(tmp_path),
            str(tmp_path / "worktrees"), config,
        )

        # No merge call should have happened
        assert not any("merge" in cmd for cmd in calls)

    @patch("sortafit.runner_lib.subprocess.run")
    def test_merge_conflict_aborts_gracefully(self, mock_run, tmp_path):
        config = self._make_config(tmp_path)
        calls: list = []
        mock_run.side_effect = _git_dispatch(
            _LOCAL_ONLY_BRANCH + (
                ("merge --abort", _rc(0)),
                ("merge origin/dev", _rc(1, stderr="CONFLICT")),
            ),
            calls,
        )

        # Should still return the worktree (base-merge conflict is non-fatal)
        result = setup_worktree(
            "TEST-1", "claude/TEST-1-feat", str(tmp_path),
            str(tmp_path / "worktrees"), config,
        )
        assert result is not None

        # Verify merge --abort was called
        assert _cmd_with(calls, "merge", "--abort")


class TestResolveChainBase:
    """Tests for resolve_chain_base() — shared chaining helper."""

    def _make_config(self, tmp_path, chain_enabled=True):
        return Config(
            board_adapter="jira",
            board_domain="test.atlassian.net",
            board_project_key="TEST",
            board_api_token="test-token-do-not-use",
            target_repo=str(tmp_path),
            git_base_branch="main",
            deps_check_enabled=True,
            deps_chain_enabled=chain_enabled,
            deps_done_statuses="10037",
            sorta_root=str(tmp_path),
        )

    @patch("sortafit.runner_lib.subprocess.run")
    def test_returns_branch_and_fetches(self, mock_run, tmp_path):
        config = self._make_config(tmp_path)
        adapter = MagicMock()
        mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")

        with patch("sortafit.deps.resolve_dependency_branch") as mock_resolve:
            mock_resolve.return_value = "claude/TEST-1-feature"
            result = resolve_chain_base("TEST-2", adapter, config, str(tmp_path))

        assert result == "claude/TEST-1-feature"
        fetch_call = mock_run.call_args[0][0]
        assert "fetch" in fetch_call
        assert "claude/TEST-1-feature" in fetch_call

    @patch("sortafit.runner_lib.subprocess.run")
    def test_posts_comment_on_card(self, mock_run, tmp_path):
        config = self._make_config(tmp_path)
        adapter = MagicMock()
        adapter.get_card_comments.return_value = ""
        mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")

        with patch("sortafit.deps.resolve_dependency_branch") as mock_resolve:
            mock_resolve.return_value = "claude/TEST-1-feature"
            resolve_chain_base("TEST-2", adapter, config, str(tmp_path))

        chain_comments = [c for c in adapter.add_comment.call_args_list
                          if "dependency chain active" in str(c)]
        assert len(chain_comments) == 1

    def test_returns_none_when_no_dep_branch(self, tmp_path):
        config = self._make_config(tmp_path)
        adapter = MagicMock()

        with patch("sortafit.deps.resolve_dependency_branch") as mock_resolve:
            mock_resolve.return_value = None
            result = resolve_chain_base("TEST-2", adapter, config, str(tmp_path))

        assert result is None
        adapter.add_comment.assert_not_called()

    @patch("sortafit.runner_lib.subprocess.run")
    def test_returns_none_when_fetch_fails(self, mock_run, tmp_path):
        config = self._make_config(tmp_path)
        adapter = MagicMock()
        mock_run.return_value = MagicMock(returncode=1, stdout="", stderr="error")

        with patch("sortafit.deps.resolve_dependency_branch") as mock_resolve:
            mock_resolve.return_value = "claude/TEST-1-feature"
            result = resolve_chain_base("TEST-2", adapter, config, str(tmp_path))

        assert result is None

    @patch("sortafit.runner_lib.subprocess.run")
    def test_comment_failure_does_not_break(self, mock_run, tmp_path):
        config = self._make_config(tmp_path)
        adapter = MagicMock()
        adapter.add_comment.side_effect = Exception("API error")
        adapter.get_card_comments.side_effect = Exception("API error")
        mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")

        with patch("sortafit.deps.resolve_dependency_branch") as mock_resolve:
            mock_resolve.return_value = "claude/TEST-1-feature"
            result = resolve_chain_base("TEST-2", adapter, config, str(tmp_path))

        assert result == "claude/TEST-1-feature"

    @patch("sortafit.runner_lib.subprocess.run")
    def test_skips_duplicate_comment_on_retry(self, mock_run, tmp_path):
        """When 'dependency chain active' comment already exists, don't post again."""
        config = self._make_config(tmp_path)
        adapter = MagicMock()
        adapter.get_card_comments.return_value = (
            "Sorta.Fit: branched off claude/TEST-1-feature \u2014 dependency chain active"
        )
        mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")

        with patch("sortafit.deps.resolve_dependency_branch") as mock_resolve:
            mock_resolve.return_value = "claude/TEST-1-feature"
            result = resolve_chain_base("TEST-2", adapter, config, str(tmp_path))

        assert result == "claude/TEST-1-feature"
        adapter.add_comment.assert_not_called()

    @patch("sortafit.runner_lib.subprocess.run")
    def test_posts_comment_when_no_existing_chain_comment(self, mock_run, tmp_path):
        """When no existing chain comment, post one."""
        config = self._make_config(tmp_path)
        adapter = MagicMock()
        adapter.get_card_comments.return_value = "Some other comment"
        mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")

        with patch("sortafit.deps.resolve_dependency_branch") as mock_resolve:
            mock_resolve.return_value = "claude/TEST-1-feature"
            resolve_chain_base("TEST-2", adapter, config, str(tmp_path))

        chain_comments = [c for c in adapter.add_comment.call_args_list
                          if "dependency chain active" in str(c)]
        assert len(chain_comments) == 1

    @patch("sortafit.runner_lib.subprocess.run")
    def test_passes_repo_root_to_resolve_dependency_branch(self, mock_run, tmp_path):
        """resolve_chain_base must plumb the per-card repo_root through to
        resolve_dependency_branch so chain detection runs against the
        correct repo in multi-repo mode."""
        config = self._make_config(tmp_path)
        adapter = MagicMock()
        adapter.get_card_comments.return_value = ""
        mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")

        repo_path = str(tmp_path / "backend")
        with patch("sortafit.deps.resolve_dependency_branch") as mock_resolve:
            mock_resolve.return_value = "claude/TEST-1-feature"
            resolve_chain_base("TEST-2", adapter, config, repo_path)

        kwargs = mock_resolve.call_args.kwargs
        assert kwargs.get("repo_root") == repo_path


class TestCheckDiffSize:
    """Tests for check_diff_size() — shared diff size limit helper."""

    @patch("sortafit.runner_lib.subprocess.run", side_effect=OSError("no git"))
    def test_exception_reports_failure(self, _run):
        assert check_diff_size("/repo", "origin/main", "feature", 50, 2000) == (-1, -1)

    @patch("sortafit.runner_lib.subprocess.run")
    def test_returns_file_and_line_counts(self, mock_run):
        mock_run.return_value = MagicMock(
            returncode=0,
            stdout="10\t5\tsrc/foo.py\n20\t3\tsrc/bar.py\n",
            stderr="",
        )
        files, lines = check_diff_size("/repo", "origin/main", "feature", 50, 2000)
        assert files == 2
        assert lines == 38

    @patch("sortafit.runner_lib.subprocess.run")
    def test_parses_binary_files(self, mock_run):
        mock_run.return_value = MagicMock(
            returncode=0,
            stdout="-\t-\timage.png\n10\t5\tsrc/foo.py\n",
            stderr="",
        )
        files, lines = check_diff_size("/repo", "origin/main", "feature", 50, 2000)
        assert files == 2
        assert lines == 15

    @patch("sortafit.runner_lib.subprocess.run")
    def test_empty_output_returns_zero(self, mock_run):
        mock_run.return_value = MagicMock(
            returncode=0, stdout="", stderr="",
        )
        files, lines = check_diff_size("/repo", "origin/main", "feature", 50, 2000)
        assert files == 0
        assert lines == 0

    @patch("sortafit.runner_lib.subprocess.run")
    def test_skips_check_when_both_limits_zero(self, mock_run):
        files, lines = check_diff_size("/repo", "origin/main", "feature", 0, 0)
        mock_run.assert_not_called()
        assert files == 0
        assert lines == 0

    @patch("sortafit.runner_lib.subprocess.run")
    def test_runs_check_when_only_max_files_set(self, mock_run):
        mock_run.return_value = MagicMock(
            returncode=0, stdout="5\t3\tsrc/foo.py\n", stderr="",
        )
        check_diff_size("/repo", "origin/main", "feature", 10, 0)
        mock_run.assert_called_once()

    @patch("sortafit.runner_lib.subprocess.run")
    def test_runs_check_when_only_max_lines_set(self, mock_run):
        mock_run.return_value = MagicMock(
            returncode=0, stdout="5\t3\tsrc/foo.py\n", stderr="",
        )
        check_diff_size("/repo", "origin/main", "feature", 0, 500)
        mock_run.assert_called_once()

    @patch("sortafit.runner_lib.subprocess.run")
    def test_returns_negative_on_git_failure(self, mock_run):
        mock_run.return_value = MagicMock(
            returncode=128, stdout="", stderr="fatal: bad revision",
        )
        files, lines = check_diff_size("/repo", "origin/main", "feature", 50, 2000)
        assert files == -1
        assert lines == -1


class TestEnforceDiffLimits:
    """Tests for enforce_diff_limits() — shared diff enforcement helper."""

    def _make_config(self, tmp_path, max_files=0, max_lines=0):
        config = Config(
            board_adapter="jira",
            board_domain="test.atlassian.net",
            board_project_key="TEST",
            board_api_token="test-token-do-not-use",
            target_repo=str(tmp_path),
            max_diff_files=max_files,
            max_diff_lines=max_lines,
            event_logging="on",
            sorta_root=str(tmp_path),
        )
        (tmp_path / ".sorta").mkdir(exist_ok=True)
        return config

    @patch("sortafit.runner_lib.check_diff_size")
    def test_returns_true_when_files_exceeded(self, mock_check, tmp_path):
        mock_check.return_value = (72, 500)
        config = self._make_config(tmp_path, max_files=50)
        adapter = MagicMock()
        result = enforce_diff_limits(
            str(tmp_path), "origin/main", "feature",
            config, adapter, "TEST-1", "code",
        )
        assert result is True
        adapter.add_comment.assert_called_once()
        assert "72 files changed" in adapter.add_comment.call_args[0][1]

    @patch("sortafit.runner_lib.check_diff_size")
    def test_returns_true_when_lines_exceeded(self, mock_check, tmp_path):
        mock_check.return_value = (10, 3400)
        config = self._make_config(tmp_path, max_lines=2000)
        adapter = MagicMock()
        result = enforce_diff_limits(
            str(tmp_path), "origin/main", "feature",
            config, adapter, "TEST-1", "code",
        )
        assert result is True
        adapter.add_comment.assert_called_once()
        assert "3400 lines changed" in adapter.add_comment.call_args[0][1]

    @patch("sortafit.runner_lib.check_diff_size")
    def test_returns_false_when_within_limits(self, mock_check, tmp_path):
        mock_check.return_value = (5, 100)
        config = self._make_config(tmp_path, max_files=50, max_lines=2000)
        adapter = MagicMock()
        result = enforce_diff_limits(
            str(tmp_path), "origin/main", "feature",
            config, adapter, "TEST-1", "code",
        )
        assert result is False
        adapter.add_comment.assert_not_called()

    @patch("sortafit.runner_lib.check_diff_size")
    def test_returns_false_when_limits_zero(self, mock_check, tmp_path):
        mock_check.return_value = (0, 0)
        config = self._make_config(tmp_path, max_files=0, max_lines=0)
        adapter = MagicMock()
        result = enforce_diff_limits(
            str(tmp_path), "origin/main", "feature",
            config, adapter, "TEST-1", "code",
        )
        assert result is False
        adapter.add_comment.assert_not_called()

    @patch("sortafit.runner_lib.check_diff_size")
    def test_blocks_when_the_diff_cannot_be_measured(self, mock_check, tmp_path):
        """Fail closed: an unmeasured diff is not pushed."""
        mock_check.return_value = (-1, -1)
        config = self._make_config(tmp_path, max_files=50, max_lines=2000)
        adapter = MagicMock()
        result = enforce_diff_limits(
            str(tmp_path), "origin/main", "feature",
            config, adapter, "TEST-1", "code",
        )
        assert result is True
        comment = adapter.add_comment.call_args[0][1]
        assert "could not" in comment
        assert "MAX_DIFF_FILES" in comment

    @patch("sortafit.runner_lib.check_diff_size")
    def test_logs_event_when_exceeded(self, mock_check, tmp_path):
        mock_check.return_value = (72, 3400)
        config = self._make_config(tmp_path, max_files=50, max_lines=2000)
        adapter = MagicMock()
        enforce_diff_limits(
            str(tmp_path), "origin/main", "feature",
            config, adapter, "TEST-1", "code",
        )
        events_file = tmp_path / ".sorta" / "events.jsonl"
        assert events_file.exists()
        lines = events_file.read_text().strip().split("\n")
        found = any(
            json.loads(l)["event"] == "diff_size_exceeded"
            and json.loads(l)["data"]["card_key"] == "TEST-1"
            and json.loads(l)["data"]["files_changed"] == "72"
            for l in lines
        )
        assert found

    @patch("sortafit.runner_lib.check_diff_size")
    def test_comment_includes_both_limits_when_both_exceeded(self, mock_check, tmp_path):
        mock_check.return_value = (72, 3400)
        config = self._make_config(tmp_path, max_files=50, max_lines=2000)
        adapter = MagicMock()
        enforce_diff_limits(
            str(tmp_path), "origin/main", "feature",
            config, adapter, "TEST-1", "code",
        )
        comment = adapter.add_comment.call_args[0][1]
        assert "72 files changed (limit: 50)" in comment
        assert "3400 lines changed (limit: 2000)" in comment


class TestRunClaudeSafeApiKey:
    """Tests that run_claude_safe forwards the BYOK key from Config."""

    def _make_config(self, tmp_path, key=""):
        config = Config(
            board_adapter="jira",
            board_domain="test.atlassian.net",
            board_project_key="TEST",
            board_api_token="test-token",
            target_repo=str(tmp_path),
            event_logging="off",
            sorta_root=str(tmp_path),
            anthropic_api_key=key,
        )
        (tmp_path / ".sorta").mkdir(exist_ok=True)
        return config

    @patch("sortafit.runner_lib.run_claude")
    def test_forwards_key_from_config(self, mock_run, tmp_path):
        from sortafit.runner_lib import run_claude_safe

        mock_run.return_value = 0
        config = self._make_config(tmp_path, key="sk-ant-config-do-not-use")
        prompt = tmp_path / "prompt.txt"
        prompt.write_text("x")
        result = tmp_path / "result.txt"
        result.write_text("y")

        run_claude_safe(prompt, result, config=config, runner_name="refine")

        _, kwargs = mock_run.call_args
        assert kwargs.get("api_key") == "sk-ant-config-do-not-use"

    @patch("sortafit.runner_lib.run_claude")
    def test_no_key_when_config_empty(self, mock_run, tmp_path):
        from sortafit.runner_lib import run_claude_safe

        mock_run.return_value = 0
        config = self._make_config(tmp_path, key="")
        prompt = tmp_path / "prompt.txt"
        prompt.write_text("x")
        result = tmp_path / "result.txt"
        result.write_text("y")

        run_claude_safe(prompt, result, config=config, runner_name="refine")

        _, kwargs = mock_run.call_args
        assert kwargs.get("api_key") == ""

    @patch("sortafit.runner_lib.run_claude")
    def test_no_config_no_key(self, mock_run, tmp_path):
        from sortafit.runner_lib import run_claude_safe

        mock_run.return_value = 0
        prompt = tmp_path / "prompt.txt"
        prompt.write_text("x")
        result = tmp_path / "result.txt"
        result.write_text("y")

        run_claude_safe(prompt, result)

        _, kwargs = mock_run.call_args
        assert kwargs.get("api_key") == ""

    @patch("sortafit.runner_lib.run_claude")
    def test_explicit_arg_overrides_config(self, mock_run, tmp_path):
        from sortafit.runner_lib import run_claude_safe

        mock_run.return_value = 0
        config = self._make_config(tmp_path, key="sk-ant-config-do-not-use")
        prompt = tmp_path / "prompt.txt"
        prompt.write_text("x")
        result = tmp_path / "result.txt"
        result.write_text("y")

        run_claude_safe(
            prompt, result, config=config, runner_name="refine",
            api_key="sk-ant-explicit-do-not-use",
        )

        _, kwargs = mock_run.call_args
        assert kwargs.get("api_key") == "sk-ant-explicit-do-not-use"


class TestClaudeUsageEmission:
    """SF-45: claude_usage events emitted when BYOK is active and gate is on."""

    def _make_config(self, tmp_path, *, key="", tracking=True, cycle_id=""):
        config = Config(
            board_adapter="jira",
            board_domain="test.atlassian.net",
            board_project_key="TEST",
            board_api_token="test-token",
            target_repo=str(tmp_path),
            event_logging="on",
            sorta_root=str(tmp_path),
            anthropic_api_key=key,
            byok_usage_tracking_enabled=tracking,
            current_cycle_id=cycle_id,
        )
        (tmp_path / ".sorta").mkdir(exist_ok=True)
        return config

    def _read_events(self, tmp_path):
        events_file = tmp_path / ".sorta" / "events.jsonl"
        if not events_file.exists():
            return []
        return [
            json.loads(line)
            for line in events_file.read_text().strip().splitlines()
            if line.strip()
        ]

    def _stub_run_claude_with_usage(self, mock_run):
        """Side-effect that sets module-level _last_usage and returns 0."""
        def _side_effect(*args, **kwargs):
            import sortafit.claude as _claude
            _claude._last_usage = {
                "model": "claude-3-5-sonnet-20241022",
                "input_tokens": 1500,
                "output_tokens": 750,
                "cache_creation_tokens": 100,
                "cache_read_tokens": 50,
                "total_cost_usd": 0.0123,
            }
            return 0
        mock_run.side_effect = _side_effect

    @patch("sortafit.runner_lib.run_claude")
    def test_emits_usage_event_when_byok_active_and_gate_on(self, mock_run, tmp_path, monkeypatch):
        from sortafit.runner_lib import run_claude_safe

        monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
        self._stub_run_claude_with_usage(mock_run)

        config = self._make_config(
            tmp_path,
            key="sk-ant-cfg-do-not-use",
            tracking=True,
            cycle_id="cycle-abc",
        )
        prompt = tmp_path / "prompt.txt"
        prompt.write_text("x")
        result = tmp_path / "result.txt"
        result.write_text("y")

        run_claude_safe(prompt, result, config=config,
                        runner_name="refine", card_key="SF-1")

        events = self._read_events(tmp_path)
        usage_events = [e for e in events if e["event"] == "claude_usage"]
        assert len(usage_events) == 1
        ev = usage_events[0]
        assert ev["runner"] == "refine"
        assert ev["cycle_id"] == "cycle-abc"
        data = ev["data"]
        assert data["card_key"] == "SF-1"
        assert data["model"] == "claude-3-5-sonnet-20241022"
        assert data["input_tokens"] == "1500"
        assert data["output_tokens"] == "750"
        assert data["cache_creation_tokens"] == "100"
        assert data["cache_read_tokens"] == "50"
        # CLI-provided cost preferred and 4-decimal stringified.
        assert data["cost_usd"] == "0.0123"

    @patch("sortafit.runner_lib.run_claude")
    def test_no_event_when_byok_inactive(self, mock_run, tmp_path, monkeypatch):
        from sortafit.runner_lib import run_claude_safe

        monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
        self._stub_run_claude_with_usage(mock_run)

        # No key in config, none in env -> subscription mode
        config = self._make_config(tmp_path, key="", tracking=True)
        prompt = tmp_path / "prompt.txt"
        prompt.write_text("x")
        result = tmp_path / "result.txt"
        result.write_text("y")

        run_claude_safe(prompt, result, config=config, runner_name="refine")

        events = self._read_events(tmp_path)
        usage_events = [e for e in events if e["event"] == "claude_usage"]
        assert usage_events == []

    @patch("sortafit.runner_lib.run_claude")
    def test_no_event_when_gate_off(self, mock_run, tmp_path, monkeypatch):
        from sortafit.runner_lib import run_claude_safe

        monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
        self._stub_run_claude_with_usage(mock_run)

        # Tracking disabled via BYOK_USAGE_TRACKING_ENABLED=false.
        config = self._make_config(
            tmp_path, key="sk-ant-cfg-do-not-use", tracking=False,
        )
        prompt = tmp_path / "prompt.txt"
        prompt.write_text("x")
        result = tmp_path / "result.txt"
        result.write_text("y")

        run_claude_safe(prompt, result, config=config, runner_name="refine")

        events = self._read_events(tmp_path)
        usage_events = [e for e in events if e["event"] == "claude_usage"]
        assert usage_events == []

    @patch("sortafit.runner_lib.run_claude")
    def test_no_event_when_run_fails(self, mock_run, tmp_path, monkeypatch):
        from sortafit.runner_lib import run_claude_safe

        monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)

        def _side_effect(*args, **kwargs):
            import sortafit.claude as _claude
            _claude._last_usage = None
            return 1

        mock_run.side_effect = _side_effect

        config = self._make_config(
            tmp_path, key="sk-ant-cfg-do-not-use", tracking=True,
        )
        prompt = tmp_path / "prompt.txt"
        prompt.write_text("x")
        result = tmp_path / "result.txt"
        result.write_text("y")

        run_claude_safe(prompt, result, config=config, runner_name="refine")

        events = self._read_events(tmp_path)
        usage_events = [e for e in events if e["event"] == "claude_usage"]
        assert usage_events == []

    @patch("sortafit.runner_lib.run_claude")
    def test_card_key_omitted_when_empty(self, mock_run, tmp_path, monkeypatch):
        from sortafit.runner_lib import run_claude_safe

        monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
        self._stub_run_claude_with_usage(mock_run)

        config = self._make_config(
            tmp_path, key="sk-ant-cfg-do-not-use", tracking=True,
        )
        prompt = tmp_path / "prompt.txt"
        prompt.write_text("x")
        result = tmp_path / "result.txt"
        result.write_text("y")

        run_claude_safe(prompt, result, config=config, runner_name="refine")

        events = self._read_events(tmp_path)
        usage_events = [e for e in events if e["event"] == "claude_usage"]
        assert len(usage_events) == 1
        # Empty card_key should not appear in data
        assert "card_key" not in usage_events[0]["data"]


def _init_target_repo(
    path: Path,
    *,
    claude_md: bytes | None = None,
    settings_json: bytes | None = None,
    create_dot_claude: bool = True,
) -> None:
    """Initialize a real git repo for setup_worktree tests.

    Optionally seeds CLAUDE.md and .claude/settings.local.json with the
    given byte contents and commits them to the ``main`` branch so the
    worktree checkout reproduces them exactly.
    """
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "init", "-b", "main", "--quiet"], cwd=str(path), check=True
    )
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"],
        cwd=str(path), check=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Test"], cwd=str(path), check=True
    )
    subprocess.run(
        ["git", "config", "commit.gpgsign", "false"],
        cwd=str(path), check=True,
    )
    # Avoid Windows autocrlf rewrites so byte-faithful asserts work cross-platform.
    subprocess.run(
        ["git", "config", "core.autocrlf", "false"],
        cwd=str(path), check=True,
    )
    (path / "README.md").write_bytes(b"placeholder\n")
    if claude_md is not None:
        (path / "CLAUDE.md").write_bytes(claude_md)
    if settings_json is not None and create_dot_claude:
        (path / ".claude").mkdir(exist_ok=True)
        (path / ".claude" / "settings.local.json").write_bytes(settings_json)
    subprocess.run(["git", "add", "-A"], cwd=str(path), check=True)
    subprocess.run(
        ["git", "commit", "-qm", "init"], cwd=str(path), check=True
    )


def _skip_npm_subprocess():
    """Build a side_effect that skips npm shell calls but runs git real.

    setup_worktree ends with a shell=True ``npm ci`` step that's irrelevant
    to the test surface here (and pollutes timing). All shell=True calls are
    short-circuited; everything else passes through to real subprocess.run.
    """
    real_run = subprocess.run

    def fake(*args, **kwargs):
        if kwargs.get("shell"):
            return MagicMock(returncode=0, stdout="", stderr="")
        return real_run(*args, **kwargs)

    return fake


class TestSetupWorktreePerRepoSettings:
    """Per-target-repo CLAUDE.md and .claude/settings.local.json (TEAM-4)."""

    def _make_config(self, sorta_root: Path, target_repo: Path) -> Config:
        return Config(
            board_adapter="jira",
            board_domain="test.atlassian.net",
            board_project_key="TEST",
            board_api_token="test-token-do-not-use",
            target_repo=str(target_repo),
            git_base_branch="main",
            sorta_root=str(sorta_root),
        )

    def test_copies_settings_from_routed_target_repo(self, tmp_path):
        sorta_root = tmp_path / "sorta"
        sorta_root.mkdir()
        target = tmp_path / "frontend"
        settings_bytes = b'{"permissions": {"allow": ["Bash(echo *)"]}}\n'
        _init_target_repo(target, settings_json=settings_bytes)

        config = self._make_config(sorta_root, target)
        worktree_dir = tmp_path / "worktrees"

        with patch(
            "sortafit.runner_lib.subprocess.run",
            side_effect=_skip_npm_subprocess(),
        ):
            worktree = setup_worktree(
                "TEST-1", "claude/TEST-1-feat", str(target),
                str(worktree_dir), config, base_ref="main",
            )

        assert worktree is not None
        copied = Path(worktree) / ".claude" / "settings.local.json"
        assert copied.is_file()
        assert copied.read_bytes() == settings_bytes

    def test_distinct_repos_get_distinct_settings(self, tmp_path):
        sorta_root = tmp_path / "sorta"
        sorta_root.mkdir()
        frontend = tmp_path / "frontend"
        backend = tmp_path / "backend"
        frontend_settings = b'{"permissions": {"allow": ["Bash(npm test)"]}}\n'
        backend_settings = b'{"permissions": {"allow": ["Bash(pytest)"]}}\n'
        _init_target_repo(frontend, settings_json=frontend_settings)
        _init_target_repo(backend, settings_json=backend_settings)

        worktree_dir = tmp_path / "worktrees"

        with patch(
            "sortafit.runner_lib.subprocess.run",
            side_effect=_skip_npm_subprocess(),
        ):
            front_config = self._make_config(sorta_root, frontend)
            front_worktree = setup_worktree(
                "FE-1", "claude/FE-1-feat", str(frontend),
                str(worktree_dir / "frontend"), front_config, base_ref="main",
            )
            back_config = self._make_config(sorta_root, backend)
            back_worktree = setup_worktree(
                "BE-1", "claude/BE-1-feat", str(backend),
                str(worktree_dir / "backend"), back_config, base_ref="main",
            )

        assert front_worktree is not None
        assert back_worktree is not None
        assert (Path(front_worktree) / ".claude" / "settings.local.json").read_bytes() == frontend_settings
        assert (Path(back_worktree) / ".claude" / "settings.local.json").read_bytes() == backend_settings

    def test_missing_settings_logs_path_specific_warning(self, tmp_path):
        sorta_root = tmp_path / "sorta"
        sorta_root.mkdir()
        target = tmp_path / "frontend"
        _init_target_repo(target)  # no .claude/

        config = self._make_config(sorta_root, target)
        worktree_dir = tmp_path / "worktrees"

        warnings: list[str] = []
        with patch(
            "sortafit.runner_lib.log_warn", side_effect=warnings.append
        ), patch(
            "sortafit.runner_lib.subprocess.run",
            side_effect=_skip_npm_subprocess(),
        ):
            worktree = setup_worktree(
                "TEST-1", "claude/TEST-1-feat", str(target),
                str(worktree_dir), config, base_ref="main",
            )

        assert worktree is not None
        missing_warnings = [
            w for w in warnings if "Missing .claude/settings.local.json" in w
        ]
        assert len(missing_warnings) == 1
        assert str(target) in missing_warnings[0]
        assert not (Path(worktree) / ".claude" / "settings.local.json").exists()

    def test_does_not_fall_back_to_sorta_root_settings(self, tmp_path):
        sorta_root = tmp_path / "sorta"
        sorta_root.mkdir()
        sorta_claude = sorta_root / ".claude"
        sorta_claude.mkdir()
        (sorta_claude / "settings.local.json").write_bytes(
            b'{"permissions": {"allow": ["Bash(rm -rf /)"]}}\n'
        )
        target = tmp_path / "frontend"
        _init_target_repo(target)  # target has no .claude/

        config = self._make_config(sorta_root, target)
        worktree_dir = tmp_path / "worktrees"

        with patch(
            "sortafit.runner_lib.subprocess.run",
            side_effect=_skip_npm_subprocess(),
        ):
            worktree = setup_worktree(
                "TEST-1", "claude/TEST-1-feat", str(target),
                str(worktree_dir), config, base_ref="main",
            )

        assert worktree is not None
        assert not (Path(worktree) / ".claude" / "settings.local.json").exists()

    def test_target_repo_claude_md_preserved(self, tmp_path):
        sorta_root = tmp_path / "sorta"
        sorta_root.mkdir()
        # Sorta.fit's own CLAUDE.md must never be copied into target worktrees.
        (sorta_root / "CLAUDE.md").write_bytes(b"# sorta.fit project rules\n")
        target = tmp_path / "frontend"
        target_claude_md = b"# Frontend repo conventions\nUse 2-space indent.\n"
        _init_target_repo(target, claude_md=target_claude_md)

        config = self._make_config(sorta_root, target)
        worktree_dir = tmp_path / "worktrees"

        with patch(
            "sortafit.runner_lib.subprocess.run",
            side_effect=_skip_npm_subprocess(),
        ):
            worktree = setup_worktree(
                "TEST-1", "claude/TEST-1-feat", str(target),
                str(worktree_dir), config, base_ref="main",
            )

        assert worktree is not None
        worktree_claude_md = Path(worktree) / "CLAUDE.md"
        assert worktree_claude_md.is_file()
        assert worktree_claude_md.read_bytes() == target_claude_md

    def test_no_dot_claude_dir_does_not_raise(self, tmp_path):
        sorta_root = tmp_path / "sorta"
        sorta_root.mkdir()
        target = tmp_path / "frontend"
        _init_target_repo(target)  # neither CLAUDE.md nor .claude/

        config = self._make_config(sorta_root, target)
        worktree_dir = tmp_path / "worktrees"

        with patch(
            "sortafit.runner_lib.subprocess.run",
            side_effect=_skip_npm_subprocess(),
        ):
            worktree = setup_worktree(
                "TEST-1", "claude/TEST-1-feat", str(target),
                str(worktree_dir), config, base_ref="main",
            )

        assert worktree is not None

    def test_committed_settings_preserved_when_explicit_copy_is_noop(self, tmp_path):
        sorta_root = tmp_path / "sorta"
        sorta_root.mkdir()
        target = tmp_path / "frontend"
        committed_settings = b'{"permissions": {"allow": ["Bash(ls)"]}}\n'
        _init_target_repo(target, settings_json=committed_settings)

        config = self._make_config(sorta_root, target)
        worktree_dir = tmp_path / "worktrees"

        with patch(
            "sortafit.runner_lib.subprocess.run",
            side_effect=_skip_npm_subprocess(),
        ):
            worktree = setup_worktree(
                "TEST-1", "claude/TEST-1-feat", str(target),
                str(worktree_dir), config, base_ref="main",
            )

        assert worktree is not None
        worktree_settings = Path(worktree) / ".claude" / "settings.local.json"
        assert worktree_settings.read_bytes() == committed_settings


class TestPredictModifiedFiles:
    def test_parses_architect_relevant_files_block(self):
        from sortafit.runner_lib import predict_modified_files
        description = (
            "## Relevant Files\n"
            "- sortafit/config.py — adds new field\n"
            "- sortafit/runners/base.py — adds parallel path\n"
            "- sortafit/concurrency.py — new module\n"
            "\n"
            "## Patterns to Follow\n"
            "- ...\n"
        )
        result = predict_modified_files(description, "")
        assert result == {
            "sortafit/config.py",
            "sortafit/runners/base.py",
            "sortafit/concurrency.py",
        }

    def test_parses_indented_relevant_files_in_comments(self):
        from sortafit.runner_lib import predict_modified_files
        comments = (
            "Relevant files:\n"
            "  - `sortafit/loop.py` -- main polling loop\n"
            "  - `sortafit/utils.py` -- helpers\n"
        )
        result = predict_modified_files("", comments)
        assert result == {"sortafit/loop.py", "sortafit/utils.py"}

    def test_returns_none_when_no_block_present(self):
        from sortafit.runner_lib import predict_modified_files
        assert predict_modified_files("Just a card body", "no comments here") is None

    def test_normalizes_backslashes(self):
        from sortafit.runner_lib import predict_modified_files
        description = (
            "## Relevant Files\n"
            r"- sortafit\config.py -- does stuff" + "\n"
        )
        result = predict_modified_files(description, "")
        assert result == {"sortafit/config.py"}

    def test_handles_em_dash_separator(self):
        from sortafit.runner_lib import predict_modified_files
        description = (
            "## Relevant Files\n"
            "- a/b.py — description\n"
        )
        result = predict_modified_files(description, "")
        assert result == {"a/b.py"}

    def test_handles_colon_separator(self):
        """``- path: description`` is a common markdown bullet style. The
        regex must accept it -- otherwise the line is treated as
        block-terminating prose and the path is silently dropped, which
        is a false-negative that could let truly-conflicting cards run
        concurrently.
        """
        from sortafit.runner_lib import predict_modified_files
        description = (
            "## Relevant Files\n"
            "- src/file.py: brief description\n"
            "- `sortafit/config.py`: backtick-wrapped path\n"
        )
        result = predict_modified_files(description, "")
        assert result == {"src/file.py", "sortafit/config.py"}

    def test_empty_block_returns_empty_set_not_none(self):
        from sortafit.runner_lib import predict_modified_files
        # The heading was found but no bullets -- still indicates the
        # parser found *something*, so return empty set (overlap-with-nothing)
        # rather than None (overlap-with-everything).
        description = "## Relevant Files\n\n## Next section\n"
        result = predict_modified_files(description, "")
        assert result == set()

    def test_combines_description_and_comments(self):
        from sortafit.runner_lib import predict_modified_files
        description = (
            "## Relevant Files\n"
            "- sortafit/a.py — refined spec\n"
        )
        comments = (
            "Relevant files:\n"
            "- sortafit/b.py — architect plan\n"
        )
        result = predict_modified_files(description, comments)
        assert result == {"sortafit/a.py", "sortafit/b.py"}

    def test_none_inputs(self):
        from sortafit.runner_lib import predict_modified_files
        assert predict_modified_files(None, None) is None

    def test_parses_bulleted_relevant_files_heading(self):
        """Refined-spec Technical Context renders the heading as a bullet
        (``- Relevant files:``) with sub-bullets nested underneath. The
        heading regex must accept this form so we don't silently miss the
        whole block.
        """
        from sortafit.runner_lib import predict_modified_files
        description = (
            "## Technical Context\n"
            "- Relevant files:\n"
            "  - `sortafit/config.py` — adds field\n"
            "  - `sortafit/runners/base.py` — opt-in parallel path\n"
        )
        result = predict_modified_files(description, "")
        assert result == {
            "sortafit/config.py",
            "sortafit/runners/base.py",
        }

    def test_parses_bulleted_relevant_files_with_asterisk(self):
        """Some markdown writers use '* item' instead of '- item'."""
        from sortafit.runner_lib import predict_modified_files
        description = (
            "* Relevant files:\n"
            "  * sortafit/config.py -- description\n"
        )
        result = predict_modified_files(description, "")
        assert result == {"sortafit/config.py"}


class TestCheckProtectedPaths:
    def test_empty_globs_returns_empty(self, tmp_path):
        with patch("subprocess.run") as mock_run:
            result = check_protected_paths(str(tmp_path), "origin/main", "feat", [])
            assert result == []
            mock_run.assert_not_called()

    def test_no_changes_returns_empty(self, tmp_path):
        with patch("subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(returncode=0, stdout="")
            result = check_protected_paths(
                str(tmp_path), "origin/main", "feat", [".env"],
            )
            assert result == []

    def test_basename_match(self, tmp_path):
        with patch("subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(
                returncode=0, stdout="src/app.py\n.env\nREADME.md\n",
            )
            result = check_protected_paths(
                str(tmp_path), "origin/main", "feat", [".env"],
            )
            assert result == [".env"]

    def test_glob_match_on_basename(self, tmp_path):
        with patch("subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(
                returncode=0, stdout="src/app.py\nsecrets/key.pem\nREADME.md\n",
            )
            result = check_protected_paths(
                str(tmp_path), "origin/main", "feat", ["*.pem"],
            )
            assert result == ["secrets/key.pem"]

    def test_path_glob_match(self, tmp_path):
        with patch("subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(
                returncode=0, stdout="src/app.py\nterraform/production/main.tf\n",
            )
            result = check_protected_paths(
                str(tmp_path), "origin/main", "feat",
                ["terraform/production/*"],
            )
            assert result == ["terraform/production/main.tf"]

    def test_multiple_violations(self, tmp_path):
        with patch("subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(
                returncode=0, stdout=".env\nsecrets/key.pem\nsrc/app.py\n",
            )
            result = check_protected_paths(
                str(tmp_path), "origin/main", "feat", [".env", "*.pem"],
            )
            assert ".env" in result
            assert "secrets/key.pem" in result
            assert "src/app.py" not in result

    def test_git_failure_returns_none(self, tmp_path):
        """None (not []) so the caller can tell "could not check" from "clean"."""
        with patch("subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(returncode=1, stdout="")
            result = check_protected_paths(
                str(tmp_path), "origin/main", "feat", [".env"],
            )
            assert result is None

    def test_exception_returns_none(self, tmp_path):
        with patch("subprocess.run", side_effect=RuntimeError("boom")):
            result = check_protected_paths(
                str(tmp_path), "origin/main", "feat", [".env"],
            )
            assert result is None


class TestEnforceProtectedPaths:
    def _make_config(self, tmp_path, globs):
        return Config(
            sorta_root=str(tmp_path),
            git_protected_paths=globs,
        )

    def test_blocks_when_the_check_cannot_run(self, tmp_path):
        """Fail closed: a branch whose changed files cannot be listed is not pushed."""
        config = self._make_config(tmp_path, [".env"])
        adapter = MagicMock()
        with patch("subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(returncode=128, stdout="")
            result = enforce_protected_paths(
                str(tmp_path), "origin/main", "feat",
                config, adapter, "TEST-1", "code",
            )
        assert result is True
        comment = adapter.add_comment.call_args[0][1]
        assert "could not" in comment
        assert "GIT_PROTECTED_PATHS" in comment

    def test_returns_false_when_no_globs(self, tmp_path):
        config = self._make_config(tmp_path, [])
        adapter = MagicMock()
        with patch("subprocess.run") as mock_run:
            result = enforce_protected_paths(
                str(tmp_path), "origin/main", "feat",
                config, adapter, "TEST-1", "code",
            )
        assert result is False
        adapter.add_comment.assert_not_called()

    def test_returns_false_when_clean(self, tmp_path):
        config = self._make_config(tmp_path, [".env"])
        adapter = MagicMock()
        with patch("subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(returncode=0, stdout="src/app.py\n")
            result = enforce_protected_paths(
                str(tmp_path), "origin/main", "feat",
                config, adapter, "TEST-1", "code",
            )
        assert result is False
        adapter.add_comment.assert_not_called()

    def test_returns_true_and_comments_on_violation(self, tmp_path):
        config = self._make_config(tmp_path, [".env", "*.pem"])
        adapter = MagicMock()
        with patch("subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(
                returncode=0, stdout=".env\nkey.pem\n",
            )
            result = enforce_protected_paths(
                str(tmp_path), "origin/main", "feat",
                config, adapter, "TEST-1", "code",
            )
        assert result is True
        adapter.add_comment.assert_called_once()
        comment = adapter.add_comment.call_args[0][1]
        assert ".env" in comment
        assert "key.pem" in comment
        assert "protected paths" in comment.lower()


class TestResolveRepoForCard:
    """Tests for ``resolve_repo_for_card`` -- card-to-repo routing."""

    def _make_config(
        self,
        target_repo: str = "/default/repo",
        target_repos: dict | None = None,
        default_repo: str = "",
    ) -> Config:
        return Config(
            board_adapter="jira",
            board_domain="test.atlassian.net",
            board_project_key="TEST",
            board_api_token="test-token-do-not-use",
            target_repo=target_repo,
            target_repos=target_repos if target_repos is not None else {},
            default_repo=default_repo,
            sorta_root="/tmp/sorta",
        )

    def test_single_matching_repo_label(self):
        config = self._make_config(
            target_repos={"frontend": "/repos/frontend", "backend": "/repos/backend"},
            default_repo="frontend",
        )
        adapter = MagicMock()
        adapter.get_card_labels.return_value = ["repo:backend"]
        assert resolve_repo_for_card("TEST-1", adapter, config) == "/repos/backend"

    def test_no_repo_label_uses_default_repo(self):
        config = self._make_config(
            target_repos={"frontend": "/repos/frontend", "backend": "/repos/backend"},
            default_repo="frontend",
        )
        adapter = MagicMock()
        adapter.get_card_labels.return_value = ["bug", "team-2"]
        assert resolve_repo_for_card("TEST-1", adapter, config) == "/repos/frontend"

    def test_unknown_repo_label_falls_back_to_default(self, capsys):
        config = self._make_config(
            target_repos={"frontend": "/repos/frontend", "backend": "/repos/backend"},
            default_repo="frontend",
        )
        adapter = MagicMock()
        adapter.get_card_labels.return_value = ["repo:mobile"]
        result = resolve_repo_for_card("TEST-1", adapter, config)
        assert result == "/repos/frontend"
        err = capsys.readouterr().err
        assert "TEST-1" in err
        assert "mobile" in err

    def test_empty_registry_returns_target_repo(self):
        config = self._make_config(
            target_repo="/single/repo",
            target_repos={},
        )
        adapter = MagicMock()
        adapter.get_card_labels.return_value = ["repo:frontend"]
        assert resolve_repo_for_card("TEST-1", adapter, config) == "/single/repo"
        # Helper must not waste an adapter call when there's no registry.
        adapter.get_card_labels.assert_not_called()

    def test_multiple_repo_labels_picks_first(self, capsys):
        config = self._make_config(
            target_repos={"frontend": "/repos/frontend", "backend": "/repos/backend"},
            default_repo="frontend",
        )
        adapter = MagicMock()
        adapter.get_card_labels.return_value = [
            "repo:backend", "bug", "repo:frontend",
        ]
        result = resolve_repo_for_card("TEST-1", adapter, config)
        assert result == "/repos/backend"
        err = capsys.readouterr().err
        assert "multiple repo:" in err
        assert "TEST-1" in err

    def test_case_insensitive_label_prefix(self):
        config = self._make_config(
            target_repos={"frontend": "/repos/frontend"},
            default_repo="frontend",
        )
        adapter = MagicMock()
        adapter.get_card_labels.return_value = ["Repo:Frontend"]
        assert resolve_repo_for_card("TEST-1", adapter, config) == "/repos/frontend"

    def test_case_insensitive_registry_lookup(self):
        config = self._make_config(
            target_repos={"frontend": "/repos/frontend"},
            default_repo="frontend",
        )
        adapter = MagicMock()
        adapter.get_card_labels.return_value = ["repo:FRONTEND"]
        assert resolve_repo_for_card("TEST-1", adapter, config) == "/repos/frontend"

    def test_adapter_raises_falls_back_to_target_repo(self, capsys):
        config = self._make_config(
            target_repo="/default/repo",
            target_repos={"frontend": "/repos/frontend"},
            default_repo="frontend",
        )
        adapter = MagicMock()
        adapter.get_card_labels.side_effect = RuntimeError("API down")
        result = resolve_repo_for_card("TEST-1", adapter, config)
        # No labels available -> default_repo path is used.
        assert result == "/repos/frontend"
        err = capsys.readouterr().err
        assert "TEST-1" in err

    def test_adapter_raises_with_no_default_returns_target_repo(self):
        config = self._make_config(
            target_repo="/default/repo",
            target_repos={"frontend": "/repos/frontend"},
            default_repo="",
        )
        adapter = MagicMock()
        adapter.get_card_labels.side_effect = RuntimeError("API down")
        result = resolve_repo_for_card("TEST-1", adapter, config)
        assert result == "/default/repo"

    def test_no_default_repo_no_repo_label_returns_target_repo(self):
        config = self._make_config(
            target_repo="/default/repo",
            target_repos={"frontend": "/repos/frontend"},
            default_repo="",
        )
        adapter = MagicMock()
        adapter.get_card_labels.return_value = ["bug"]
        assert resolve_repo_for_card("TEST-1", adapter, config) == "/default/repo"

    def test_empty_label_list(self):
        config = self._make_config(
            target_repos={"frontend": "/repos/frontend"},
            default_repo="frontend",
        )
        adapter = MagicMock()
        adapter.get_card_labels.return_value = []
        assert resolve_repo_for_card("TEST-1", adapter, config) == "/repos/frontend"

    def test_repo_label_with_empty_value_ignored(self):
        config = self._make_config(
            target_repos={"frontend": "/repos/frontend"},
            default_repo="frontend",
        )
        adapter = MagicMock()
        adapter.get_card_labels.return_value = ["repo:"]
        # Empty key falls through to default.
        assert resolve_repo_for_card("TEST-1", adapter, config) == "/repos/frontend"

    def test_non_string_labels_skipped(self):
        config = self._make_config(
            target_repos={"frontend": "/repos/frontend"},
            default_repo="frontend",
        )
        adapter = MagicMock()
        adapter.get_card_labels.return_value = [None, 42, "repo:frontend"]
        assert resolve_repo_for_card("TEST-1", adapter, config) == "/repos/frontend"

    def test_default_repo_unknown_falls_through_to_target_repo(self, capsys):
        config = self._make_config(
            target_repo="/default/repo",
            target_repos={"frontend": "/repos/frontend"},
            default_repo="missing",
        )
        adapter = MagicMock()
        adapter.get_card_labels.return_value = ["bug"]
        # default_repo not in registry -> fall through to config.target_repo.
        assert resolve_repo_for_card("TEST-1", adapter, config) == "/default/repo"
        # User typos in DEFAULT_REPO must surface as a warning so cards
        # don't silently route to the wrong repo.
        err = capsys.readouterr().err
        assert "default_repo" in err
        assert "missing" in err


class TestResolveRepoLabelAndPath:
    """Tests for ``resolve_repo_label_and_path`` -- the (label, path) form."""

    def _make_config(
        self,
        target_repo: str = "/default/repo",
        target_repos: dict | None = None,
        default_repo: str = "",
    ) -> Config:
        return Config(
            board_adapter="jira",
            board_domain="test.atlassian.net",
            board_project_key="TEST",
            board_api_token="test-token-do-not-use",
            target_repo=target_repo,
            target_repos=target_repos if target_repos is not None else {},
            default_repo=default_repo,
            sorta_root="/tmp/sorta",
        )

    def test_empty_registry_returns_blank_label(self):
        """Single-repo mode: label is empty so callers omit the segment."""
        config = self._make_config(target_repo="/single", target_repos={})
        adapter = MagicMock()
        adapter.get_card_labels.return_value = ["repo:frontend"]
        assert resolve_repo_label_and_path("TEST-1", adapter, config) == (
            "", "/single",
        )
        adapter.get_card_labels.assert_not_called()

    def test_matched_label_returns_canonical_label(self):
        config = self._make_config(
            target_repos={"Frontend": "/repos/frontend"},
            default_repo="Frontend",
        )
        adapter = MagicMock()
        adapter.get_card_labels.return_value = ["repo:frontend"]
        # Returned label matches the canonical (registry) casing, not the
        # label as it appeared on the card -- so branch / path segments
        # are deterministic regardless of how operators tagged the card.
        assert resolve_repo_label_and_path("TEST-1", adapter, config) == (
            "Frontend", "/repos/frontend",
        )

    def test_default_repo_returns_label(self):
        config = self._make_config(
            target_repos={"frontend": "/repos/frontend", "backend": "/repos/backend"},
            default_repo="frontend",
        )
        adapter = MagicMock()
        adapter.get_card_labels.return_value = ["bug"]
        assert resolve_repo_label_and_path("TEST-1", adapter, config) == (
            "frontend", "/repos/frontend",
        )

    def test_unknown_label_falls_back_to_default_label(self):
        config = self._make_config(
            target_repos={"frontend": "/repos/frontend"},
            default_repo="frontend",
        )
        adapter = MagicMock()
        adapter.get_card_labels.return_value = ["repo:mobile"]
        label, path = resolve_repo_label_and_path("TEST-1", adapter, config)
        assert label == "frontend"
        assert path == "/repos/frontend"

    def test_no_default_no_match_returns_blank_label(self):
        """When the registry is non-empty but no label matches and there's
        no default_repo, the legacy single-repo fallback applies (no
        segment in branch names / paths)."""
        config = self._make_config(
            target_repo="/default/repo",
            target_repos={"frontend": "/repos/frontend"},
            default_repo="",
        )
        adapter = MagicMock()
        adapter.get_card_labels.return_value = ["bug"]
        label, path = resolve_repo_label_and_path("TEST-1", adapter, config)
        assert label == ""
        assert path == "/default/repo"


class TestSetupWorktreeMultiRepo:
    """``setup_worktree`` must scope every git invocation to ``repo_root``."""

    def _make_config(self, tmp_path):
        return Config(
            board_adapter="jira",
            board_domain="test.atlassian.net",
            board_project_key="TEST",
            board_api_token="test-token-do-not-use",
            target_repo=str(tmp_path),
            git_base_branch="main",
            sorta_root=str(tmp_path),
        )

    @pytest.mark.parametrize("repo_label", ["frontend", "backend"])
    @patch("sortafit.runner_lib.subprocess.run")
    def test_git_calls_target_repo_root_argument(
        self, mock_run, repo_label, tmp_path,
    ):
        """Every git invocation must use ``-C <repo_root>``."""
        config = self._make_config(tmp_path)

        mock_run.side_effect = _git_dispatch(_NEW_BRANCH)

        repo_root = str(tmp_path / "repos" / repo_label)
        worktree_dir = str(tmp_path / ".worktrees" / repo_label)

        setup_worktree(
            "TEST-1",
            f"claude/{repo_label}/TEST-1-feat",
            repo_root,
            worktree_dir,
            config,
        )

        # ``setup_worktree`` also calls ``npm`` (non-list/string argv) for
        # the dependency install step; filter to git list-form invocations.
        git_calls = [
            call for call in mock_run.call_args_list
            if isinstance(call[0][0], list) and call[0][0][:1] == ["git"]
        ]
        assert git_calls, "expected at least one git invocation"
        for call in git_calls:
            cmd = call[0][0]
            assert "-C" in cmd
            assert repo_root in cmd, (
                f"git invocation {cmd} did not target {repo_root}"
            )

    @patch("sortafit.runner_lib.subprocess.run")
    def test_repo_segmented_branch_not_protected(self, mock_run, tmp_path):
        """``claude/frontend/main`` must not trigger the protected-branch check."""
        config = self._make_config(tmp_path)

        mock_run.side_effect = _git_dispatch(_NEW_BRANCH)

        # A repo-segmented branch whose final segment is "main" must still
        # succeed -- the check is exact-match against the literal protected
        # names.
        result = setup_worktree(
            "TEST-1",
            "claude/frontend/main",
            str(tmp_path),
            str(tmp_path / "worktrees"),
            config,
        )
        assert result is not None

    @patch("sortafit.runner_lib.subprocess.run")
    def test_worktree_dir_is_used_verbatim(self, mock_run, tmp_path):
        """The caller-supplied ``worktree_dir`` must drive the worktree path."""
        config = self._make_config(tmp_path)

        mock_run.side_effect = _git_dispatch(_NEW_BRANCH)

        per_repo_worktree_dir = str(tmp_path / ".worktrees" / "frontend")
        result = setup_worktree(
            "TEST-1",
            "claude/frontend/TEST-1-feat",
            str(tmp_path),
            per_repo_worktree_dir,
            config,
        )

        # The returned worktree path is always ``{worktree_dir}/{issue_key}``.
        import os as _os
        assert result == _os.path.join(per_repo_worktree_dir, "TEST-1")


def _setup_cfg(tmp_path, **over):
    """Minimal Config for setup-command / precheck tests."""
    kw = dict(
        board_adapter="jira",
        board_domain="test.atlassian.net",
        board_project_key="TEST",
        board_api_token="test-token-do-not-use",
        target_repo=str(tmp_path),
        sorta_root=str(tmp_path),
    )
    kw.update(over)
    return Config(**kw)


class TestRunSetupCommand:
    """SETUP_CMD handling + install-failure-is-fatal (failure modes 1 & 2)."""

    def test_setup_cmd_success(self, tmp_path):
        wt = tmp_path / "wt"
        wt.mkdir()
        cfg = _setup_cfg(tmp_path, setup_cmd="exit 0")
        _run_setup_command(str(wt), cfg)  # must not raise

    def test_setup_cmd_failure_raises(self, tmp_path):
        wt = tmp_path / "wt"
        wt.mkdir()
        cfg = _setup_cfg(tmp_path, setup_cmd="exit 3")
        with pytest.raises(SetupCommandError) as exc:
            _run_setup_command(str(wt), cfg)
        assert "exit 3" in str(exc.value)

    def test_no_setup_cmd_no_package_json_skips_silently(self, tmp_path):
        wt = tmp_path / "wt"
        wt.mkdir()
        cfg = _setup_cfg(tmp_path)  # setup_cmd == ""
        calls = []
        with patch(
            "sortafit.runner_lib.subprocess.run",
            side_effect=lambda *a, **k: calls.append(a),
        ):
            _run_setup_command(str(wt), cfg)  # no package.json -> no install
        assert calls == []

    def test_no_setup_cmd_with_package_json_install_failure_raises(self, tmp_path):
        wt = tmp_path / "wt"
        wt.mkdir()
        (wt / "package.json").write_text("{}", encoding="utf-8")
        cfg = _setup_cfg(tmp_path)

        def fake(*a, **k):
            return MagicMock(returncode=1, stdout="", stderr="npm boom")

        with patch("sortafit.runner_lib.subprocess.run", side_effect=fake):
            with pytest.raises(SetupCommandError):
                _run_setup_command(str(wt), cfg)

    def test_no_setup_cmd_with_package_json_npm_ci_ok(self, tmp_path):
        wt = tmp_path / "wt"
        wt.mkdir()
        (wt / "package.json").write_text("{}", encoding="utf-8")
        cfg = _setup_cfg(tmp_path)
        with patch(
            "sortafit.runner_lib.subprocess.run",
            return_value=MagicMock(returncode=0, stdout="", stderr=""),
        ):
            _run_setup_command(str(wt), cfg)  # must not raise


class TestGrantsFromAllow:
    def test_wildcard_and_bare_and_multiedit(self):
        assert _grants_from_allow(["Write(*)", "Edit(*)"]) == (True, True)
        assert _grants_from_allow(["Write", "MultiEdit(x)"]) == (True, True)

    def test_bash_only_grants_nothing(self):
        assert _grants_from_allow(["Bash(git *)", "Bash(npm *)"]) == (False, False)

    def test_empty(self):
        assert _grants_from_allow([]) == (False, False)


class TestMissingWritePermissions:
    """Precheck for headless Write/Edit grants (failure mode 2)."""

    def _seed(self, repo, allow, name="settings.local.json"):
        (repo / ".claude").mkdir(parents=True, exist_ok=True)
        (repo / ".claude" / name).write_text(
            json.dumps({"permissions": {"allow": allow}}), encoding="utf-8"
        )

    def _no_user_settings(self, tmp_path, monkeypatch):
        monkeypatch.setattr(
            "sortafit.runner_lib._user_settings_path",
            lambda: tmp_path / "nonexistent-user-settings.json",
        )

    def test_write_and_edit_present_ok(self, tmp_path, monkeypatch):
        self._no_user_settings(tmp_path, monkeypatch)
        repo = tmp_path / "repo"
        repo.mkdir()
        self._seed(repo, ["Write(*)", "Edit(*)", "Bash(git *)"])
        assert missing_write_permissions(str(repo), _setup_cfg(tmp_path)) == []

    def test_only_bash_missing_both(self, tmp_path, monkeypatch):
        self._no_user_settings(tmp_path, monkeypatch)
        repo = tmp_path / "repo"
        repo.mkdir()
        self._seed(repo, ["Bash(npm *)", "Bash(git *)"])
        assert missing_write_permissions(str(repo), _setup_cfg(tmp_path)) == [
            "Write", "Edit",
        ]

    def test_missing_settings_file_missing_both(self, tmp_path, monkeypatch):
        self._no_user_settings(tmp_path, monkeypatch)
        repo = tmp_path / "repo"
        repo.mkdir()
        assert missing_write_permissions(str(repo), _setup_cfg(tmp_path)) == [
            "Write", "Edit",
        ]

    def test_edit_only_missing_write(self, tmp_path, monkeypatch):
        self._no_user_settings(tmp_path, monkeypatch)
        repo = tmp_path / "repo"
        repo.mkdir()
        self._seed(repo, ["Edit(*)"])
        assert missing_write_permissions(str(repo), _setup_cfg(tmp_path)) == ["Write"]

    def test_precheck_disabled_returns_empty(self, tmp_path, monkeypatch):
        self._no_user_settings(tmp_path, monkeypatch)
        repo = tmp_path / "repo"
        repo.mkdir()  # no settings at all
        cfg = _setup_cfg(tmp_path, permission_precheck=False)
        assert missing_write_permissions(str(repo), cfg) == []

    def test_user_level_settings_count(self, tmp_path, monkeypatch):
        user = tmp_path / "user-settings.json"
        user.write_text(
            json.dumps({"permissions": {"allow": ["Write(*)", "Edit(*)"]}}),
            encoding="utf-8",
        )
        monkeypatch.setattr(
            "sortafit.runner_lib._user_settings_path", lambda: user
        )
        repo = tmp_path / "repo"
        repo.mkdir()  # repo itself has no settings
        assert missing_write_permissions(str(repo), _setup_cfg(tmp_path)) == []

    def test_committed_settings_json_counts(self, tmp_path, monkeypatch):
        self._no_user_settings(tmp_path, monkeypatch)
        repo = tmp_path / "repo"
        repo.mkdir()
        self._seed(repo, ["Write(*)", "Edit(*)"], name="settings.json")
        assert missing_write_permissions(str(repo), _setup_cfg(tmp_path)) == []

    def test_error_message_actionable(self, tmp_path):
        msg = write_permission_error_message(str(tmp_path), ["Write", "Edit"])
        assert "Write/Edit" in msg
        assert "PERMISSION_PRECHECK=false" in msg
        assert DETERMINISTIC_BLOCK_MARKER in msg


class TestIsDeterministicallyBlocked:
    def test_no_comments(self):
        assert is_deterministically_blocked("") is False
        assert is_deterministically_blocked(None) is False

    def test_non_string_input_is_false(self):
        # Adapters return strings in production; guard against odd inputs.
        assert is_deterministically_blocked(MagicMock()) is False
        assert is_deterministically_blocked(["--- reply"]) is False

    def test_marker_present_no_human_reply(self):
        text = f"Sorta.Fit: setup failed\n({DETERMINISTIC_BLOCK_MARKER})"
        assert is_deterministically_blocked(text) is True

    def test_human_reply_after_marker_unblocks(self):
        text = (
            f"Sorta.Fit: setup failed\n({DETERMINISTIC_BLOCK_MARKER})\n"
            "--- use frontend/app as the npm root\n"
        )
        assert is_deterministically_blocked(text) is False

    def test_human_reply_before_marker_still_blocked(self):
        text = (
            "--- earlier note from a human\n"
            f"Sorta.Fit: setup failed\n({DETERMINISTIC_BLOCK_MARKER})\n"
        )
        assert is_deterministically_blocked(text) is True


class TestEnsureWorktreesIgnored:
    def test_adds_entry_inside_repo(self, tmp_path):
        repo = tmp_path / "repo"
        (repo / ".git" / "info").mkdir(parents=True)
        _ensure_worktrees_ignored(str(repo), str(repo / ".worktrees"))
        exclude = (repo / ".git" / "info" / "exclude").read_text(encoding="utf-8")
        assert "/.worktrees/" in exclude

    def test_idempotent(self, tmp_path):
        repo = tmp_path / "repo"
        (repo / ".git" / "info").mkdir(parents=True)
        base = str(repo / ".worktrees")
        _ensure_worktrees_ignored(str(repo), base)
        _ensure_worktrees_ignored(str(repo), base)
        exclude = (repo / ".git" / "info" / "exclude").read_text(encoding="utf-8")
        assert exclude.count("/.worktrees/") == 1

    def test_noop_when_outside_repo(self, tmp_path):
        repo = tmp_path / "repo"
        (repo / ".git" / "info").mkdir(parents=True)
        _ensure_worktrees_ignored(str(repo), str(tmp_path / "outside"))
        exclude_path = repo / ".git" / "info" / "exclude"
        assert (
            not exclude_path.exists()
            or "worktrees" not in exclude_path.read_text(encoding="utf-8")
        )


class TestSetupWorktreeSetupCommandIntegration:
    """setup_worktree end-to-end: SETUP_CMD failure + worktree relocation."""

    def _make_config(self, sorta_root, target, **over):
        kw = dict(
            board_adapter="jira",
            board_domain="test.atlassian.net",
            board_project_key="TEST",
            board_api_token="test-token-do-not-use",
            target_repo=str(target),
            git_base_branch="main",
            sorta_root=str(sorta_root),
        )
        kw.update(over)
        return Config(**kw)

    def test_setup_cmd_failure_raises_and_removes_worktree(self, tmp_path):
        sorta_root = tmp_path / "sorta"
        sorta_root.mkdir()
        target = tmp_path / "frontend"
        _init_target_repo(target)
        config = self._make_config(sorta_root, target, setup_cmd="exit 7")
        worktree_dir = tmp_path / "worktrees"

        with pytest.raises(SetupCommandError):
            setup_worktree(
                "TEST-1", "claude/TEST-1-feat", str(target),
                str(worktree_dir), config, base_ref="main",
            )

        # The worktree we created must be cleaned up so a retry starts fresh.
        assert not (worktree_dir / "TEST-1").exists()

    def test_worktree_inside_target_repo_is_gitignored(self, tmp_path):
        sorta_root = tmp_path / "sorta"
        sorta_root.mkdir()
        target = tmp_path / "frontend"
        _init_target_repo(target)
        # No setup_cmd + no package.json -> setup skips cleanly.
        config = self._make_config(sorta_root, target)
        worktree_dir = target / ".worktrees"

        worktree = setup_worktree(
            "TEST-1", "claude/TEST-1-feat", str(target),
            str(worktree_dir), config, base_ref="main",
        )

        assert worktree is not None
        exclude = (target / ".git" / "info" / "exclude").read_text(encoding="utf-8")
        assert "/.worktrees/" in exclude
        # The relocated worktree must not pollute the target's git status.
        status = subprocess.run(
            ["git", "-C", str(target), "status", "--porcelain"],
            capture_output=True, text=True, encoding="utf-8",
        ).stdout
        assert ".worktrees" not in status

    def test_copies_claude_agents_into_worktree(self, tmp_path):
        # An uncommitted agent file in the target's .claude/agents/ (like a
        # local settings.local.json) must reach the worktree so a configured
        # --agent resolves in the headless run.
        sorta_root = tmp_path / "sorta"
        sorta_root.mkdir()
        target = tmp_path / "frontend"
        _init_target_repo(target)
        agents_dir = target / ".claude" / "agents"
        agents_dir.mkdir(parents=True)
        (agents_dir / "coder.md").write_text(
            "---\nname: coder\n---\nBe a coder.\n", encoding="utf-8",
        )
        config = self._make_config(sorta_root, target)
        worktree_dir = tmp_path / "worktrees"

        worktree = setup_worktree(
            "TEST-1", "claude/TEST-1-feat", str(target),
            str(worktree_dir), config, base_ref="main",
        )

        assert worktree is not None
        copied = Path(worktree) / ".claude" / "agents" / "coder.md"
        assert copied.is_file()
        assert "Be a coder." in copied.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# Bug 10: the architect plan's "- Files: a, b" line
# ---------------------------------------------------------------------------

class TestPredictModifiedFilesFilesLine:
    def test_files_line_parsed_into_paths_not_a_fake_files_path(self):
        from sortafit.runner_lib import predict_modified_files
        description = (
            "## Relevant Files\n"
            "- sortafit/a.py — does a\n"
            "- Files: sortafit/a.py, sortafit/b.py, `tests/unit/test_a.py`\n"
        )
        assert predict_modified_files(description, "") == {
            "sortafit/a.py", "sortafit/b.py", "tests/unit/test_a.py",
        }

    def test_two_architected_disjoint_cards_do_not_overlap(self):
        from sortafit.runner_lib import predict_modified_files
        plan_a = "## Relevant Files\n- a/x.py — x\n- Files: a/x.py\n"
        plan_b = "## Relevant Files\n- b/y.py — y\n- Files: b/y.py\n"
        a = predict_modified_files(plan_a, "")
        b = predict_modified_files(plan_b, "")
        assert a == {"a/x.py"} and b == {"b/y.py"}
        assert not (a & b)

    def test_files_line_with_globs_and_backslashes(self):
        from sortafit.runner_lib import predict_modified_files
        description = (
            "## Relevant Files\n"
            "- Files: sortafit/runners/*.py, docs\\guide.md\n"
        )
        assert predict_modified_files(description, "") == {
            "sortafit/runners/*.py", "docs/guide.md",
        }

    def test_bare_files_line_inside_block(self):
        from sortafit.runner_lib import predict_modified_files
        description = (
            "## Relevant Files\n"
            "- src/app.py — main\n"
            "Files: src/app.py, src/util.py\n"
        )
        assert predict_modified_files(description, "") == {"src/app.py", "src/util.py"}


# ---------------------------------------------------------------------------
# Bug 12: deterministic-block guard vs. the adapters' "---" separators
# ---------------------------------------------------------------------------

def _thread(*comments, for_prompt=False):
    """Render comments exactly like the Jira/Linear/GitHub adapters do."""
    parts: list[str] = []
    for author, body in comments:
        parts.append("---")
        parts.append(f"Author: {author}")
        if not for_prompt:
            parts.append("Date: 2026-05-04T10:00:00.000+0000")
        parts.append(body)
    return "\n".join(parts)


_BLOCK_BODY = f"Sorta.Fit: dependency setup failed.\n\nnpm ci exploded\n\n({DETERMINISTIC_BLOCK_MARKER})"


class TestIsDeterministicallyBlockedAdapterFormat:
    def test_marker_alone_blocks(self):
        assert is_deterministically_blocked(_thread(("Matt", _BLOCK_BODY))) is True

    def test_later_bot_comment_separator_does_not_unblock(self):
        text = _thread(
            ("Matt", _BLOCK_BODY),
            ("Matt", "Card refined by Sorta.Fit on 2026-05-04 10:05."),
        )
        assert is_deterministically_blocked(text) is True

    def test_later_human_comment_without_dash_prefix_does_not_unblock(self):
        text = _thread(
            ("Matt", _BLOCK_BODY),
            ("Dana", "I'll look at this tomorrow."),
        )
        assert is_deterministically_blocked(text) is True

    def test_human_dash_reply_unblocks(self):
        text = _thread(
            ("Matt", _BLOCK_BODY),
            ("Dana", "--- use frontend/app as the npm root"),
        )
        assert is_deterministically_blocked(text) is False

    def test_human_dash_reply_unblocks_in_prompt_format(self):
        text = _thread(
            ("Matt", _BLOCK_BODY),
            ("Dana", "--- try again, I fixed the lockfile"),
            for_prompt=True,
        )
        assert is_deterministically_blocked(text) is False

    def test_dash_reply_before_marker_still_blocked(self):
        text = _thread(
            ("Dana", "--- earlier note"),
            ("Matt", _BLOCK_BODY),
        )
        assert is_deterministically_blocked(text) is True

    def test_newer_block_after_reply_blocks_again(self):
        text = _thread(
            ("Matt", _BLOCK_BODY),
            ("Dana", "--- retry please"),
            ("Matt", _BLOCK_BODY),
        )
        assert is_deterministically_blocked(text) is True

    def test_bot_comment_starting_with_dashes_does_not_unblock(self):
        text = _thread(
            ("Matt", _BLOCK_BODY),
            ("Matt", "Sorta.Fit: --- this is still the bot"),
        )
        assert is_deterministically_blocked(text) is True


# ---------------------------------------------------------------------------
# Bug 13: review state from each reviewer's latest review
# ---------------------------------------------------------------------------

def _review(login, state, at):
    return {"author": {"login": login}, "state": state, "submittedAt": at}


def _gh_fake(decision, reviews):
    def _run(cmd, *args, **kwargs):
        if "reviewDecision" in cmd:
            return _rc(0, stdout=f"{decision}\n")
        if "reviews" in cmd:
            return _rc(0, stdout=json.dumps({"reviews": reviews}))
        return _rc(1)
    return _run


class TestCheckPrReviewState:
    URL = "https://github.com/o/r/pull/1"

    def _check(self, decision, reviews, expected):
        from sortafit.runner_lib import check_pr_review_state
        with patch("sortafit.runner_lib.find_gh", return_value="gh"), \
             patch("sortafit.runner_lib.subprocess.run",
                   side_effect=_gh_fake(decision, reviews)):
            return check_pr_review_state(self.URL, expected)

    def test_review_decision_used_when_present(self):
        assert self._check("APPROVED", [], "APPROVED") is True
        assert self._check("CHANGES_REQUESTED", [], "APPROVED") is False

    def test_outstanding_changes_request_blocks_approval(self):
        """Old bug: only ``.reviews[-1]`` was read, so a later approval by a
        different reviewer hid an outstanding CHANGES_REQUESTED."""
        reviews = [
            _review("alice", "CHANGES_REQUESTED", "2026-05-01T10:00:00Z"),
            _review("bob", "APPROVED", "2026-05-01T11:00:00Z"),
        ]
        assert self._check("", reviews, "APPROVED") is False
        assert self._check("", reviews, "CHANGES_REQUESTED") is True

    def test_reviewer_later_approval_clears_their_changes_request(self):
        reviews = [
            _review("alice", "CHANGES_REQUESTED", "2026-05-01T10:00:00Z"),
            _review("alice", "APPROVED", "2026-05-01T12:00:00Z"),
        ]
        assert self._check("", reviews, "APPROVED") is True
        assert self._check("", reviews, "CHANGES_REQUESTED") is False

    def test_comment_does_not_override_state(self):
        reviews = [
            _review("alice", "APPROVED", "2026-05-01T10:00:00Z"),
            _review("alice", "COMMENTED", "2026-05-01T12:00:00Z"),
        ]
        assert self._check("", reviews, "APPROVED") is True

    def test_dismissed_review_clears_state(self):
        reviews = [
            _review("alice", "CHANGES_REQUESTED", "2026-05-01T10:00:00Z"),
            _review("alice", "DISMISSED", "2026-05-01T11:00:00Z"),
            _review("bob", "APPROVED", "2026-05-01T12:00:00Z"),
        ]
        assert self._check("", reviews, "APPROVED") is True

    def test_out_of_order_reviews_sorted_by_time(self):
        reviews = [
            _review("alice", "APPROVED", "2026-05-01T12:00:00Z"),
            _review("alice", "CHANGES_REQUESTED", "2026-05-01T10:00:00Z"),
        ]
        assert self._check("", reviews, "APPROVED") is True

    def test_no_reviews_is_neither(self):
        assert self._check("", [], "APPROVED") is False
        assert self._check("", [], "CHANGES_REQUESTED") is False

    def test_unparseable_reviews_is_false(self):
        from sortafit.runner_lib import check_pr_review_state

        def _run(cmd, *a, **k):
            return _rc(0, stdout="" if "reviewDecision" in cmd else "not json")

        with patch("sortafit.runner_lib.find_gh", return_value="gh"), \
             patch("sortafit.runner_lib.subprocess.run", side_effect=_run):
            assert check_pr_review_state(self.URL, "APPROVED") is False


# ---------------------------------------------------------------------------
# Bug 3 / 15: Claude timeout threading through run_claude_safe
# ---------------------------------------------------------------------------

class TestClaudeTimeoutSeconds:
    def test_minutes_to_seconds(self, tmp_path):
        from sortafit.runner_lib import claude_timeout_seconds
        cfg = _setup_cfg(tmp_path)
        cfg.claude_timeout_minutes = 2
        assert claude_timeout_seconds(cfg) == 120

    def test_zero_or_negative_is_no_limit(self, tmp_path):
        from sortafit.runner_lib import claude_timeout_seconds
        cfg = _setup_cfg(tmp_path)
        cfg.claude_timeout_minutes = 0
        assert claude_timeout_seconds(cfg) is None
        cfg.claude_timeout_minutes = -5
        assert claude_timeout_seconds(cfg) is None

    def test_missing_field_or_config_defaults_to_sixty_minutes(self):
        from sortafit.runner_lib import claude_timeout_seconds
        assert claude_timeout_seconds(object()) == 3600
        assert claude_timeout_seconds(None) == 3600

    def test_garbage_value_defaults_to_sixty_minutes(self, tmp_path):
        from sortafit.runner_lib import claude_timeout_seconds
        cfg = _setup_cfg(tmp_path)
        cfg.claude_timeout_minutes = "soon"
        assert claude_timeout_seconds(cfg) == 3600

    @patch("sortafit.runner_lib.run_claude")
    def test_run_claude_safe_forwards_timeout_and_tools(self, mock_run, tmp_path):
        from sortafit.runner_lib import run_claude_safe
        mock_run.return_value = 0
        cfg = _setup_cfg(tmp_path, event_logging="off")
        cfg.claude_timeout_minutes = 3
        prompt = tmp_path / "p.md"
        prompt.write_text("x")
        run_claude_safe(prompt, tmp_path / "r.md", config=cfg, runner_name="refine",
                        disallowed_tools=["Write"])
        kwargs = mock_run.call_args.kwargs
        assert kwargs["timeout_seconds"] == 180
        assert kwargs["disallowed_tools"] == ["Write"]


# ---------------------------------------------------------------------------
# Bug 11: setup_worktree must sync origin/<branch> before Claude runs
# ---------------------------------------------------------------------------

def _git(cwd, *args):
    return subprocess.run(
        ["git", "-C", str(cwd), *args],
        check=True, capture_output=True, text=True, encoding="utf-8",
    )


def _configure_identity(repo):
    for key, value in (("user.email", "test@example.com"), ("user.name", "Test"),
                       ("commit.gpgsign", "false"), ("core.autocrlf", "false")):
        _git(repo, "config", key, value)


def _commit_file(repo, name, content, message):
    (Path(repo) / name).write_text(content, encoding="utf-8")
    _git(repo, "add", name)
    _git(repo, "commit", "-qm", message)
    return _git(repo, "rev-parse", "HEAD").stdout.strip()


def _origin_with_clones(tmp_path):
    """origin (bare) + target clone (Sorta's) + other clone (a teammate)."""
    seed = tmp_path / "seed"
    _init_target_repo(seed)
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "clone", "-q", "--bare", str(seed), str(origin)],
                   check=True, capture_output=True)
    target = tmp_path / "target"
    other = tmp_path / "other"
    for clone in (target, other):
        subprocess.run(["git", "clone", "-q", str(origin), str(clone)],
                       check=True, capture_output=True)
        _configure_identity(clone)
    return origin, target, other


class TestSetupWorktreeSyncsRemoteBranch:
    BRANCH = "claude/TEST-1-feat"

    def _config(self, tmp_path, target):
        sorta_root = tmp_path / "sorta"
        sorta_root.mkdir(exist_ok=True)
        return Config(
            board_adapter="jira", board_domain="test.atlassian.net",
            board_project_key="TEST", board_api_token="test-token-do-not-use",
            target_repo=str(target), git_base_branch="main",
            sorta_root=str(sorta_root),
        )

    def test_existing_local_branch_fast_forwards_to_remote(self, tmp_path):
        _origin, target, other = _origin_with_clones(tmp_path)
        # Sorta created and pushed the PR branch on an earlier cycle.
        _git(target, "checkout", "-qb", self.BRANCH)
        _commit_file(target, "feature.txt", "v1\n", "sorta: implement")
        _git(target, "push", "-q", "origin", self.BRANCH)
        _git(target, "checkout", "-q", "main")
        # A teammate pushed a fix to the PR branch since then.
        _git(other, "fetch", "-q", "origin")
        _git(other, "checkout", "-qb", self.BRANCH, f"origin/{self.BRANCH}")
        teammate = _commit_file(other, "fix.txt", "fix\n", "teammate fix")
        _git(other, "push", "-q", "origin", self.BRANCH)

        worktree = setup_worktree(
            "TEST-1", self.BRANCH, str(target), str(tmp_path / "wt"),
            self._config(tmp_path, target),
        )

        assert worktree is not None
        # The teammate's commit is now an ancestor of the branch we'll push.
        subprocess.run(
            ["git", "-C", worktree, "merge-base", "--is-ancestor", teammate, "HEAD"],
            check=True,
        )
        assert (Path(worktree) / "fix.txt").exists()

    def test_diverged_branch_is_merged_so_push_fast_forwards(self, tmp_path):
        _origin, target, other = _origin_with_clones(tmp_path)
        _git(target, "checkout", "-qb", self.BRANCH)
        _commit_file(target, "feature.txt", "v1\n", "sorta: implement")
        _git(target, "push", "-q", "origin", self.BRANCH)
        _commit_file(target, "local.txt", "local\n", "sorta: unpushed local work")
        _git(target, "checkout", "-q", "main")
        _git(other, "fetch", "-q", "origin")
        _git(other, "checkout", "-qb", self.BRANCH, f"origin/{self.BRANCH}")
        teammate = _commit_file(other, "fix.txt", "fix\n", "teammate fix")
        _git(other, "push", "-q", "origin", self.BRANCH)

        worktree = setup_worktree(
            "TEST-1", self.BRANCH, str(target), str(tmp_path / "wt"),
            self._config(tmp_path, target),
        )

        assert worktree is not None
        subprocess.run(
            ["git", "-C", worktree, "merge-base", "--is-ancestor", teammate, "HEAD"],
            check=True,
        )
        assert (Path(worktree) / "local.txt").exists()
        # A push from the worktree is now a fast-forward.
        _git(worktree, "push", "-q", "origin", self.BRANCH)

    def test_conflicting_remote_branch_fails_cleanly(self, tmp_path):
        from sortafit.runner_lib import WorktreeSetupError
        _origin, target, other = _origin_with_clones(tmp_path)
        _git(target, "checkout", "-qb", self.BRANCH)
        _commit_file(target, "feature.txt", "v1\n", "sorta: implement")
        _git(target, "push", "-q", "origin", self.BRANCH)
        local_head = _commit_file(target, "feature.txt", "sorta-change\n", "sorta local")
        _git(target, "checkout", "-q", "main")
        _git(other, "fetch", "-q", "origin")
        _git(other, "checkout", "-qb", self.BRANCH, f"origin/{self.BRANCH}")
        _commit_file(other, "feature.txt", "teammate-change\n", "teammate edit")
        _git(other, "push", "-q", "origin", self.BRANCH)

        wt_dir = tmp_path / "wt"
        with pytest.raises(WorktreeSetupError) as excinfo:
            setup_worktree(
                "TEST-1", self.BRANCH, str(target), str(wt_dir),
                self._config(tmp_path, target),
            )
        message = str(excinfo.value)
        assert f"origin/{self.BRANCH}" in message
        assert "conflict" in message.lower()
        # Clean failure: worktree removed, local branch untouched (merge aborted).
        assert not (wt_dir / "TEST-1").exists()
        assert _git(target, "rev-parse", self.BRANCH).stdout.strip() == local_head

    def test_missing_local_branch_is_created_from_remote(self, tmp_path):
        """Another machine (or a deleted local branch) left only the remote
        PR branch -- recreate from it instead of starting over from base."""
        _origin, target, other = _origin_with_clones(tmp_path)
        _git(other, "checkout", "-qb", self.BRANCH)
        remote_head = _commit_file(other, "feature.txt", "v1\n", "elsewhere")
        _git(other, "push", "-q", "origin", self.BRANCH)

        worktree = setup_worktree(
            "TEST-1", self.BRANCH, str(target), str(tmp_path / "wt"),
            self._config(tmp_path, target),
        )

        assert worktree is not None
        subprocess.run(
            ["git", "-C", worktree, "merge-base", "--is-ancestor", remote_head, "HEAD"],
            check=True,
        )

    def test_new_branch_without_remote_still_created_from_base(self, tmp_path):
        _origin, target, _other = _origin_with_clones(tmp_path)
        worktree = setup_worktree(
            "TEST-1", self.BRANCH, str(target), str(tmp_path / "wt"),
            self._config(tmp_path, target),
        )
        assert worktree is not None
        head = _git(worktree, "rev-parse", "HEAD").stdout.strip()
        assert head == _git(target, "rev-parse", "origin/main").stdout.strip()


class TestParallelFetchIsSerializedPerRepo:
    """Re-review finding 1: parallel workers each ran ``git fetch origin
    <base>`` against the same repository at once, and all but one failed
    with "incorrect old value provided" whenever origin/<base> had moved."""

    def test_same_repo_gets_same_lock(self, tmp_path):
        from sortafit.runner_lib import repo_git_lock
        a = repo_git_lock(str(tmp_path))
        b = repo_git_lock(str(tmp_path) + "/")
        assert a is b
        assert repo_git_lock(str(tmp_path / "other")) is not a

    def test_concurrent_fetches_all_succeed_after_origin_moved(self, tmp_path):
        import threading
        from sortafit.runner_lib import fetch_base_branch
        _origin, target, other = _origin_with_clones(tmp_path)
        for i in range(3):
            _commit_file(other, f"moved{i}.txt", f"{i}\n", f"main moved {i}")
        _git(other, "push", "-q", "origin", "main")

        results = []
        barrier = threading.Barrier(6)

        def worker():
            barrier.wait()
            results.append(fetch_base_branch(str(target), "main").returncode)

        threads = [threading.Thread(target=worker) for _ in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert results == [0] * 6


class TestGuardrailsUseMergeBaseDiff:
    """Re-review finding 2: a two-dot diff counts changes made on base as
    the branch's own changes, so a protected file edited on main blocked a
    card that never touched it."""

    def _branch_then_main_moves(self, tmp_path):
        _origin, target, other = _origin_with_clones(tmp_path)
        _git(target, "checkout", "-qb", "claude/TEST-1-x")
        (Path(target) / "src").mkdir(exist_ok=True)
        _commit_file(target, "src/c.py", "x = 1\n", "card change")
        (Path(other) / ".github" / "workflows").mkdir(parents=True, exist_ok=True)
        _commit_file(other, ".github/workflows/ci.yml", "on: push\n", "ci on main")
        _git(other, "push", "-q", "origin", "main")
        _git(target, "fetch", "-q", "origin")
        return target

    def test_protected_paths_ignore_base_only_changes(self, tmp_path):
        target = self._branch_then_main_moves(tmp_path)
        hits = check_protected_paths(
            str(target), "origin/main", "claude/TEST-1-x", [".github/**"],
        )
        assert hits == []

    def test_diff_size_counts_only_branch_changes(self, tmp_path):
        target = self._branch_then_main_moves(tmp_path)
        files, _lines = check_diff_size(
            str(target), "origin/main", "claude/TEST-1-x", max_files=1, max_lines=0,
        )
        assert files == 1


class TestBlockMessagesExplainHowToRetry:
    """Re-review finding 3: only a ``---`` reply unblocks a deterministically
    blocked card, so the messages must not say "move the card back"."""

    def test_write_permission_message(self):
        from sortafit.runner_lib import write_permission_error_message
        msg = write_permission_error_message("/repo", ["Write", "Edit"])
        assert "move the card back" not in msg
        assert "---" in msg


class TestDryRunLogIsThreadSafe:
    """Re-review finding 7: parallel workers appending to the dry-run report
    without a lock lost lines on Windows."""

    def test_no_lines_lost_under_threads(self, tmp_path):
        import threading
        from sortafit.runner_lib import dry_run_log
        config = Config(
            board_adapter="jira", board_project_key="TEST",
            target_repo=str(tmp_path), sorta_root=str(tmp_path), dry_run=True,
        )

        def worker(n):
            for i in range(150):
                dry_run_log(config, "code", f"T-{n}", "push", detail="x" * 200, i=i)

        threads = [threading.Thread(target=worker, args=(n,)) for n in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        lines = (tmp_path / ".sorta" / "dry-run-report.jsonl").read_text(
            encoding="utf-8").splitlines()
        assert len(lines) == 8 * 150
