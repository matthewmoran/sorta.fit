"""Unit tests for dry-run mode across all runners and shared infrastructure."""
import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from sortafit.config import Config
from sortafit.runners.base import BaseRunner


def _make_config(tmp_path, dry_run=True, chain_enabled=False):
    config = Config(
        board_adapter="jira",
        board_domain="test.atlassian.net",
        board_project_key="TEST",
        board_api_token="test-token-do-not-use",
        target_repo=str(tmp_path),
        git_base_branch="main",
        event_logging="on",
        dry_run=dry_run,
        deps_check_enabled=True,
        deps_chain_enabled=chain_enabled,
        runner_refine_from="10000",
        runner_refine_to="10070",
        runner_architect_from="10070",
        runner_architect_to="10071",
        runner_triage_from="10000",
        runner_triage_to="10070",
        runner_code_from="10069",
        runner_code_to="10036",
        runner_review_from="10036",
        runner_review_to="",
        runner_bounce_from="10036",
        runner_bounce_to="10069",
        runner_merge_from="10036",
        runner_merge_to="10037",
        runner_documenter_from="10037",
        runner_documenter_to="10037",
        merge_strategy="merge",
        sorta_root=str(tmp_path),
        # These dry-run tests exercise the worktree runners without configuring
        # .claude write permissions; the precheck has its own dedicated tests.
        permission_precheck=False,
    )
    (tmp_path / ".sorta").mkdir(exist_ok=True)
    (tmp_path / "prompts").mkdir(exist_ok=True)
    for tmpl in ["refine.md", "triage.md", "architect.md", "code.md",
                 "review.md", "documenter.md"]:
        (tmp_path / "prompts" / tmpl).write_text(f"Implement {{{{CARD_KEY}}}}")
    return config


def _report_entries(tmp_path):
    """Parse all dry-run report entries from the JSONL file."""
    report = tmp_path / ".sorta" / "dry-run-report.jsonl"
    if not report.exists():
        return []
    lines = report.read_text(encoding="utf-8").strip().splitlines()
    return [json.loads(line) for line in lines if line.strip()]


# ---------------------------------------------------------------------------
# Dry-run report entry structure
# ---------------------------------------------------------------------------

class TestDryRunReportStructure:
    def test_report_entry_has_required_fields(self, tmp_path):
        from sortafit.runner_lib import dry_run_log
        config = _make_config(tmp_path)
        dry_run_log(config, "test_runner", "TEST-1", "transition",
                    target_status="10070", verb="refined")
        entries = _report_entries(tmp_path)
        assert len(entries) == 1
        entry = entries[0]
        assert "timestamp" in entry
        assert entry["runner"] == "test_runner"
        assert entry["card_key"] == "TEST-1"
        assert entry["action"] == "transition"
        assert "details" in entry
        assert entry["details"]["target_status"] == "10070"
        assert entry["details"]["verb"] == "refined"

    def test_report_entry_timestamp_is_iso8601(self, tmp_path):
        from datetime import datetime
        from sortafit.runner_lib import dry_run_log
        config = _make_config(tmp_path)
        dry_run_log(config, "test_runner", "TEST-1", "push")
        entries = _report_entries(tmp_path)
        ts = entries[0]["timestamp"]
        assert ts.endswith("Z")
        datetime.fromisoformat(ts.replace("Z", "+00:00"))

    def test_report_appends_not_overwrites(self, tmp_path):
        from sortafit.runner_lib import dry_run_log
        config = _make_config(tmp_path)
        dry_run_log(config, "runner1", "TEST-1", "push")
        dry_run_log(config, "runner2", "TEST-2", "transition")
        entries = _report_entries(tmp_path)
        assert len(entries) == 2

    def test_report_failure_does_not_raise(self, tmp_path):
        from sortafit.runner_lib import dry_run_log
        config = Config(
            board_adapter="jira", board_domain="test.atlassian.net",
            board_project_key="TEST", target_repo=str(tmp_path),
            sorta_root="/nonexistent/readonly/path", dry_run=True,
        )
        dry_run_log(config, "test", "TEST-1", "push")


# ---------------------------------------------------------------------------
# BaseRunner._dry_run_log helper
# ---------------------------------------------------------------------------

class TestBaseRunnerDryRunLog:
    def test_dry_run_log_writes_entry(self, tmp_path):
        config = _make_config(tmp_path)
        adapter = MagicMock()

        from sortafit.runners.refine import RefineRunner
        runner = RefineRunner(config, adapter)
        runner._dry_run_log("TEST-1", "update_description", content_length="500")

        entries = _report_entries(tmp_path)
        assert len(entries) == 1
        assert entries[0]["runner"] == "refine"
        assert entries[0]["action"] == "update_description"
        assert entries[0]["details"]["content_length"] == "500"


# ---------------------------------------------------------------------------
# RefineRunner dry-run
# ---------------------------------------------------------------------------

class TestRefineRunnerDryRun:
    def test_process_card_succeeds_without_writes(self, tmp_path):
        from sortafit.runners.refine import RefineRunner
        config = _make_config(tmp_path)
        adapter = MagicMock()
        adapter.get_card_title.return_value = "Test Title"
        adapter.get_card_description.return_value = "Description"
        adapter.get_card_comments.return_value = ""
        runner = RefineRunner(config, adapter)

        with patch.object(runner, "_render_and_run_claude", return_value=(0, "Refined spec")), \
             patch.object(runner, "_transition"):
            result = runner.process_card("TEST-1")

        assert result == "success"
        adapter.update_description.assert_not_called()
        adapter.add_comment.assert_not_called()

    def test_claude_still_invoked(self, tmp_path):
        from sortafit.runners.refine import RefineRunner
        config = _make_config(tmp_path)
        adapter = MagicMock()
        adapter.get_card_title.return_value = "Test Title"
        adapter.get_card_description.return_value = "Description"
        adapter.get_card_comments.return_value = ""
        runner = RefineRunner(config, adapter)

        with patch.object(runner, "_render_and_run_claude", return_value=(0, "Refined spec")) as mock_claude, \
             patch.object(runner, "_transition"):
            runner.process_card("TEST-1")

        mock_claude.assert_called_once()

    def test_writes_report_entries(self, tmp_path):
        from sortafit.runners.refine import RefineRunner
        config = _make_config(tmp_path)
        adapter = MagicMock()
        adapter.get_card_title.return_value = "Test Title"
        adapter.get_card_description.return_value = "Description"
        adapter.get_card_comments.return_value = ""
        runner = RefineRunner(config, adapter)

        with patch.object(runner, "_render_and_run_claude", return_value=(0, "Refined spec")), \
             patch.object(runner, "_transition"):
            runner.process_card("TEST-1")

        entries = _report_entries(tmp_path)
        actions = [e["action"] for e in entries]
        assert "update_description" in actions
        assert "add_comment" in actions


# ---------------------------------------------------------------------------
# TriageRunner dry-run
# ---------------------------------------------------------------------------

class TestTriageRunnerDryRun:
    def test_process_card_succeeds_without_writes(self, tmp_path):
        from sortafit.runners.triage import TriageRunner
        config = _make_config(tmp_path)
        config.runner_triage_filter_type = ""
        adapter = MagicMock()
        adapter.get_card_title.return_value = "Bug Title"
        adapter.get_card_description.return_value = "Bug Description"
        runner = TriageRunner(config, adapter)

        with patch.object(runner, "_render_and_run_claude", return_value=(0, "Triage analysis")), \
             patch.object(runner, "_transition"):
            result = runner.process_card("TEST-1")

        assert result == "success"
        adapter.update_description.assert_not_called()
        adapter.add_comment.assert_not_called()

    def test_claude_still_invoked(self, tmp_path):
        from sortafit.runners.triage import TriageRunner
        config = _make_config(tmp_path)
        config.runner_triage_filter_type = ""
        adapter = MagicMock()
        adapter.get_card_title.return_value = "Bug Title"
        adapter.get_card_description.return_value = "Bug Description"
        runner = TriageRunner(config, adapter)

        with patch.object(runner, "_render_and_run_claude", return_value=(0, "Analysis")) as mock_claude, \
             patch.object(runner, "_transition"):
            runner.process_card("TEST-1")

        mock_claude.assert_called_once()


# ---------------------------------------------------------------------------
# ArchitectRunner dry-run
# ---------------------------------------------------------------------------

class TestArchitectRunnerDryRun:
    def test_process_card_succeeds_without_writes(self, tmp_path):
        from sortafit.runners.architect import ArchitectRunner
        config = _make_config(tmp_path)
        adapter = MagicMock()
        adapter.get_card_title.return_value = "Feature Title"
        adapter.get_card_description.return_value = "Description"
        adapter.get_card_comments.return_value = ""
        runner = ArchitectRunner(config, adapter)

        with patch.object(runner, "_check_dependencies", return_value=False), \
             patch.object(runner, "_render_and_run_claude", return_value=(0, "Arch plan")), \
             patch.object(runner, "_transition"):
            result = runner.process_card("TEST-1")

        assert result == "success"
        adapter.update_description.assert_not_called()
        adapter.add_comment.assert_not_called()

    def test_claude_still_invoked(self, tmp_path):
        from sortafit.runners.architect import ArchitectRunner
        config = _make_config(tmp_path)
        adapter = MagicMock()
        adapter.get_card_title.return_value = "Feature Title"
        adapter.get_card_description.return_value = "Description"
        adapter.get_card_comments.return_value = ""
        runner = ArchitectRunner(config, adapter)

        with patch.object(runner, "_check_dependencies", return_value=False), \
             patch.object(runner, "_render_and_run_claude", return_value=(0, "Plan")) as mock_claude, \
             patch.object(runner, "_transition"):
            runner.process_card("TEST-1")

        mock_claude.assert_called_once()


# ---------------------------------------------------------------------------
# CodeRunner dry-run
# ---------------------------------------------------------------------------

class TestCodeRunnerDryRun:
    def _subprocess_side_effect(self):
        def _side_effect(cmd, **kwargs):
            if "log" in cmd:
                return MagicMock(returncode=0, stdout="abc123 commit msg\n", stderr="")
            return MagicMock(returncode=0, stdout="", stderr="")
        return _side_effect

    @patch("sortafit.runners.code.find_gh", return_value="gh")
    def test_process_card_succeeds_without_push_or_pr(self, mock_find_gh, tmp_path):
        from sortafit.runners.code import CodeRunner
        config = _make_config(tmp_path)
        adapter = MagicMock()
        adapter.get_card_title.return_value = "Feature Title"
        adapter.get_card_description.return_value = "Description"
        adapter.get_card_comments.return_value = ""
        runner = CodeRunner(config, adapter)

        with patch("sortafit.runners.code.setup_worktree") as mock_wt, \
             patch("sortafit.runners.code.resolve_chain_base", return_value=None), \
             patch.object(runner, "_check_dependencies", return_value=False), \
             patch.object(runner, "_render_and_run_claude", return_value=(0, "impl")), \
             patch("subprocess.run", side_effect=self._subprocess_side_effect()), \
             patch.object(runner, "_transition"), \
             patch.object(runner, "_remove_worktree"):

            mock_wt.return_value = str(tmp_path / "worktree")
            result = runner.process_card("TEST-1")

        assert result == "success"
        adapter.add_comment.assert_not_called()

    @patch("sortafit.runners.code.find_gh", return_value="gh")
    def test_setup_worktree_still_called(self, mock_find_gh, tmp_path):
        from sortafit.runners.code import CodeRunner
        config = _make_config(tmp_path)
        adapter = MagicMock()
        adapter.get_card_title.return_value = "Feature Title"
        adapter.get_card_description.return_value = "Description"
        adapter.get_card_comments.return_value = ""
        runner = CodeRunner(config, adapter)

        with patch("sortafit.runners.code.setup_worktree") as mock_wt, \
             patch("sortafit.runners.code.resolve_chain_base", return_value=None), \
             patch.object(runner, "_check_dependencies", return_value=False), \
             patch.object(runner, "_render_and_run_claude", return_value=(0, "impl")), \
             patch("subprocess.run", side_effect=self._subprocess_side_effect()), \
             patch.object(runner, "_transition"), \
             patch.object(runner, "_remove_worktree"):

            mock_wt.return_value = str(tmp_path / "worktree")
            runner.process_card("TEST-1")

        mock_wt.assert_called_once()

    @patch("sortafit.runners.code.find_gh", return_value="gh")
    def test_claude_still_invoked(self, mock_find_gh, tmp_path):
        from sortafit.runners.code import CodeRunner
        config = _make_config(tmp_path)
        adapter = MagicMock()
        adapter.get_card_title.return_value = "Feature Title"
        adapter.get_card_description.return_value = "Description"
        adapter.get_card_comments.return_value = ""
        runner = CodeRunner(config, adapter)

        with patch("sortafit.runners.code.setup_worktree") as mock_wt, \
             patch("sortafit.runners.code.resolve_chain_base", return_value=None), \
             patch.object(runner, "_check_dependencies", return_value=False), \
             patch.object(runner, "_render_and_run_claude", return_value=(0, "impl")) as mock_claude, \
             patch("subprocess.run", side_effect=self._subprocess_side_effect()), \
             patch.object(runner, "_transition"), \
             patch.object(runner, "_remove_worktree"):

            mock_wt.return_value = str(tmp_path / "worktree")
            runner.process_card("TEST-1")

        mock_claude.assert_called_once()

    @patch("sortafit.runners.code.find_gh", return_value="gh")
    def test_no_git_push_subprocess(self, mock_find_gh, tmp_path):
        from sortafit.runners.code import CodeRunner
        config = _make_config(tmp_path)
        adapter = MagicMock()
        adapter.get_card_title.return_value = "Feature Title"
        adapter.get_card_description.return_value = "Description"
        adapter.get_card_comments.return_value = ""
        runner = CodeRunner(config, adapter)

        subprocess_calls = []
        def _tracking(cmd, **kwargs):
            subprocess_calls.append(cmd)
            if "log" in cmd:
                return MagicMock(returncode=0, stdout="abc123 commit\n", stderr="")
            return MagicMock(returncode=0, stdout="", stderr="")

        with patch("sortafit.runners.code.setup_worktree") as mock_wt, \
             patch("sortafit.runners.code.resolve_chain_base", return_value=None), \
             patch.object(runner, "_check_dependencies", return_value=False), \
             patch.object(runner, "_render_and_run_claude", return_value=(0, "impl")), \
             patch("subprocess.run", side_effect=_tracking), \
             patch.object(runner, "_transition"), \
             patch.object(runner, "_remove_worktree"):

            mock_wt.return_value = str(tmp_path / "worktree")
            runner.process_card("TEST-1")

        push_calls = [c for c in subprocess_calls if "push" in c]
        assert len(push_calls) == 0

    @patch("sortafit.runners.code.find_gh", return_value="gh")
    def test_writes_report_entries(self, mock_find_gh, tmp_path):
        from sortafit.runners.code import CodeRunner
        config = _make_config(tmp_path)
        adapter = MagicMock()
        adapter.get_card_title.return_value = "Feature Title"
        adapter.get_card_description.return_value = "Description"
        adapter.get_card_comments.return_value = ""
        runner = CodeRunner(config, adapter)

        with patch("sortafit.runners.code.setup_worktree") as mock_wt, \
             patch("sortafit.runners.code.resolve_chain_base", return_value=None), \
             patch.object(runner, "_check_dependencies", return_value=False), \
             patch.object(runner, "_render_and_run_claude", return_value=(0, "impl")), \
             patch("subprocess.run", side_effect=self._subprocess_side_effect()), \
             patch.object(runner, "_transition"), \
             patch.object(runner, "_remove_worktree"):

            mock_wt.return_value = str(tmp_path / "worktree")
            runner.process_card("TEST-1")

        entries = _report_entries(tmp_path)
        actions = [e["action"] for e in entries]
        assert "push" in actions
        assert "pr_create" in actions

    @patch("sortafit.runners.code.find_gh", return_value="gh")
    def test_dry_run_logs_pr_update_for_existing_pr(self, mock_find_gh, tmp_path):
        from sortafit.runners.code import CodeRunner
        config = _make_config(tmp_path)
        adapter = MagicMock()
        adapter.get_card_title.return_value = "Feature Title"
        adapter.get_card_description.return_value = "Description"
        adapter.get_card_comments.return_value = ""
        runner = CodeRunner(config, adapter)

        def _side_effect(cmd, **kwargs):
            if isinstance(cmd, list) and "log" in cmd:
                return MagicMock(returncode=0, stdout="abc123 commit msg\n", stderr="")
            if isinstance(cmd, list) and "pr" in cmd and "list" in cmd:
                return MagicMock(returncode=0, stdout="https://github.com/org/repo/pull/5\n", stderr="")
            return MagicMock(returncode=0, stdout="", stderr="")

        with patch("sortafit.runners.code.setup_worktree") as mock_wt, \
             patch("sortafit.runners.code.resolve_chain_base", return_value=None), \
             patch.object(runner, "_check_dependencies", return_value=False), \
             patch.object(runner, "_render_and_run_claude", return_value=(0, "impl")), \
             patch("subprocess.run", side_effect=_side_effect), \
             patch.object(runner, "_transition"), \
             patch.object(runner, "_remove_worktree"):

            mock_wt.return_value = str(tmp_path / "worktree")
            runner.process_card("TEST-1")

        entries = _report_entries(tmp_path)
        actions = [e["action"] for e in entries]
        assert "pr_update" in actions
        assert "pr_create" not in actions

    @patch("sortafit.runners.code.find_gh", return_value="gh")
    def test_commit_count_still_works_on_local_branch(self, mock_find_gh, tmp_path):
        from sortafit.runners.code import CodeRunner
        config = _make_config(tmp_path)
        adapter = MagicMock()
        adapter.get_card_title.return_value = "Feature Title"
        adapter.get_card_description.return_value = "Description"
        adapter.get_card_comments.return_value = ""
        runner = CodeRunner(config, adapter)

        log_calls = []
        def _tracking(cmd, **kwargs):
            if "log" in cmd:
                log_calls.append(cmd)
                return MagicMock(returncode=0, stdout="abc123 commit\n", stderr="")
            return MagicMock(returncode=0, stdout="", stderr="")

        with patch("sortafit.runners.code.setup_worktree") as mock_wt, \
             patch("sortafit.runners.code.resolve_chain_base", return_value=None), \
             patch.object(runner, "_check_dependencies", return_value=False), \
             patch.object(runner, "_render_and_run_claude", return_value=(0, "impl")), \
             patch("subprocess.run", side_effect=_tracking), \
             patch.object(runner, "_transition"), \
             patch.object(runner, "_remove_worktree"):

            mock_wt.return_value = str(tmp_path / "worktree")
            runner.process_card("TEST-1")

        assert len(log_calls) == 1


# ---------------------------------------------------------------------------
# ReviewRunner dry-run
# ---------------------------------------------------------------------------

class TestReviewRunnerDryRun:
    @patch("sortafit.runners.review.find_gh", return_value="gh")
    def test_process_card_succeeds_without_writes(self, mock_find_gh, tmp_path):
        from sortafit.runners.review import ReviewRunner
        config = _make_config(tmp_path)
        adapter = MagicMock()
        adapter.get_card_comments.return_value = "PR opened: https://github.com/org/repo/pull/1"
        runner = ReviewRunner(config, adapter)

        with patch.object(runner, "_render_and_run_claude", return_value=(0, "VERDICT: APPROVE\nLGTM")), \
             patch("subprocess.run") as mock_sub, \
             patch.object(runner, "_transition"):

            mock_sub.return_value = MagicMock(returncode=0, stdout="some diff\n", stderr="")
            result = runner.process_card("TEST-1")

        assert result == "success"
        adapter.add_comment.assert_not_called()

    @patch("sortafit.runners.review.find_gh", return_value="gh")
    def test_no_gh_pr_review_subprocess(self, mock_find_gh, tmp_path):
        from sortafit.runners.review import ReviewRunner
        config = _make_config(tmp_path)
        adapter = MagicMock()
        adapter.get_card_comments.return_value = "PR opened: https://github.com/org/repo/pull/1"
        runner = ReviewRunner(config, adapter)

        subprocess_calls = []
        original_run = None

        def _tracking(cmd, **kwargs):
            subprocess_calls.append(cmd)
            return MagicMock(returncode=0, stdout="diff content\n", stderr="")

        with patch.object(runner, "_render_and_run_claude", return_value=(0, "VERDICT: APPROVE\nLGTM")), \
             patch("subprocess.run", side_effect=_tracking), \
             patch.object(runner, "_transition"):
            result = runner.process_card("TEST-1")

        pr_review_calls = [c for c in subprocess_calls
                           if isinstance(c, list) and "review" in c]
        assert len(pr_review_calls) == 0

    @patch("sortafit.runners.review.find_gh", return_value="gh")
    def test_writes_report_entries(self, mock_find_gh, tmp_path):
        from sortafit.runners.review import ReviewRunner
        config = _make_config(tmp_path)
        adapter = MagicMock()
        adapter.get_card_comments.return_value = "PR opened: https://github.com/org/repo/pull/1"
        runner = ReviewRunner(config, adapter)

        with patch.object(runner, "_render_and_run_claude", return_value=(0, "VERDICT: APPROVE\nLGTM")), \
             patch("subprocess.run", return_value=MagicMock(returncode=0, stdout="diff\n", stderr="")), \
             patch.object(runner, "_transition"):
            runner.process_card("TEST-1")

        entries = _report_entries(tmp_path)
        actions = [e["action"] for e in entries]
        assert "pr_review" in actions
        assert "add_comment" in actions


# ---------------------------------------------------------------------------
# MergeRunner dry-run
# ---------------------------------------------------------------------------

class TestMergeRunnerDryRun:
    @patch("sortafit.runners.merge.find_gh", return_value="gh")
    @patch("sortafit.runners.merge.check_pr_review_state", return_value=True)
    def test_process_card_succeeds_without_merge(self, mock_review, mock_find_gh, tmp_path):
        from sortafit.runners.merge import MergeRunner
        config = _make_config(tmp_path)
        adapter = MagicMock()
        adapter.get_card_title.return_value = "Feature"
        adapter.get_card_comments.return_value = "PR opened: https://github.com/org/repo/pull/1"
        runner = MergeRunner(config, adapter)

        with patch("subprocess.run") as mock_sub, \
             patch.object(runner, "_transition"):

            mock_sub.return_value = MagicMock(returncode=0, stdout="", stderr="")
            result = runner.process_card("TEST-1")

        assert result == "success"
        adapter.add_comment.assert_not_called()

    @patch("sortafit.runners.merge.find_gh", return_value="gh")
    @patch("sortafit.runners.merge.check_pr_review_state", return_value=True)
    def test_no_gh_pr_merge_subprocess(self, mock_review, mock_find_gh, tmp_path):
        from sortafit.runners.merge import MergeRunner
        config = _make_config(tmp_path)
        adapter = MagicMock()
        adapter.get_card_title.return_value = "Feature"
        adapter.get_card_comments.return_value = "PR opened: https://github.com/org/repo/pull/1"
        runner = MergeRunner(config, adapter)

        subprocess_calls = []

        def _tracking(cmd, **kwargs):
            subprocess_calls.append(cmd)
            return MagicMock(returncode=0, stdout="", stderr="")

        with patch("subprocess.run", side_effect=_tracking), \
             patch.object(runner, "_transition"):
            runner.process_card("TEST-1")

        merge_calls = [c for c in subprocess_calls
                       if isinstance(c, list) and "merge" in c]
        assert len(merge_calls) == 0

    @patch("sortafit.runners.merge.find_gh", return_value="gh")
    @patch("sortafit.runners.merge.check_pr_review_state", return_value=True)
    def test_writes_report_entries(self, mock_review, mock_find_gh, tmp_path):
        from sortafit.runners.merge import MergeRunner
        config = _make_config(tmp_path)
        adapter = MagicMock()
        adapter.get_card_title.return_value = "Feature"
        adapter.get_card_comments.return_value = "PR opened: https://github.com/org/repo/pull/1"
        runner = MergeRunner(config, adapter)

        with patch("subprocess.run", return_value=MagicMock(returncode=0, stdout="", stderr="")), \
             patch.object(runner, "_transition"):
            runner.process_card("TEST-1")

        entries = _report_entries(tmp_path)
        actions = [e["action"] for e in entries]
        assert "pr_merge" in actions
        assert "add_comment" in actions

    @patch("sortafit.runners.merge.find_gh", return_value="gh")
    @patch("sortafit.runners.merge.check_pr_review_state", return_value=True)
    def test_dry_run_logs_retarget_child_prs(self, mock_review, mock_find_gh, tmp_path):
        from sortafit.runners.merge import MergeRunner
        config = _make_config(tmp_path, chain_enabled=True)
        adapter = MagicMock()
        adapter.get_card_title.return_value = "Feature"
        adapter.get_card_comments.return_value = "PR opened: https://github.com/org/repo/pull/1"
        runner = MergeRunner(config, adapter)

        with patch("subprocess.run", return_value=MagicMock(returncode=0, stdout="", stderr="")), \
             patch.object(runner, "_transition"):
            runner.process_card("TEST-1")

        entries = _report_entries(tmp_path)
        actions = [e["action"] for e in entries]
        assert "retarget_child_prs" in actions

    @patch("sortafit.runners.merge.find_gh", return_value="gh")
    @patch("sortafit.runners.merge.check_pr_review_state", return_value=True)
    def test_dry_run_logs_promotion_pr(self, mock_review, mock_find_gh, tmp_path):
        from sortafit.runners.merge import MergeRunner
        config = _make_config(tmp_path)
        config.git_release_branch = "release"
        adapter = MagicMock()
        adapter.get_card_title.return_value = "Feature"
        adapter.get_card_comments.return_value = "PR opened: https://github.com/org/repo/pull/1"
        runner = MergeRunner(config, adapter)

        with patch("subprocess.run", return_value=MagicMock(returncode=0, stdout="", stderr="")), \
             patch.object(runner, "_transition"):
            runner.process_card("TEST-1")

        entries = _report_entries(tmp_path)
        actions = [e["action"] for e in entries]
        assert "create_promotion_pr" in actions
        promo_entry = [e for e in entries if e["action"] == "create_promotion_pr"][0]
        assert promo_entry["details"]["base"] == "main"
        assert promo_entry["details"]["release"] == "release"

    @patch("sortafit.runners.merge.find_gh", return_value="gh")
    @patch("sortafit.runners.merge.check_pr_review_state", return_value=True)
    def test_dry_run_skips_promotion_log_when_no_release_branch(self, mock_review, mock_find_gh, tmp_path):
        from sortafit.runners.merge import MergeRunner
        config = _make_config(tmp_path)
        adapter = MagicMock()
        adapter.get_card_title.return_value = "Feature"
        adapter.get_card_comments.return_value = "PR opened: https://github.com/org/repo/pull/1"
        runner = MergeRunner(config, adapter)

        with patch("subprocess.run", return_value=MagicMock(returncode=0, stdout="", stderr="")), \
             patch.object(runner, "_transition"):
            runner.process_card("TEST-1")

        entries = _report_entries(tmp_path)
        actions = [e["action"] for e in entries]
        assert "create_promotion_pr" not in actions


# ---------------------------------------------------------------------------
# DocumenterRunner dry-run
# ---------------------------------------------------------------------------

class TestDocumenterRunnerDryRun:
    def _subprocess_side_effect(self):
        def _side_effect(cmd, **kwargs):
            if isinstance(cmd, list) and "log" in cmd:
                return MagicMock(returncode=0, stdout="abc123 commit msg\n", stderr="")
            return MagicMock(returncode=0, stdout="", stderr="")
        return _side_effect

    @patch("sortafit.runners.documenter.find_gh", return_value="gh")
    def test_process_card_succeeds_without_push_or_pr(self, mock_find_gh, tmp_path):
        from sortafit.runners.documenter import DocumenterRunner
        config = _make_config(tmp_path)
        adapter = MagicMock()
        adapter.get_card_title.return_value = "Feature Title"
        adapter.get_card_description.return_value = "Description"
        adapter.get_card_comments.return_value = ""
        runner = DocumenterRunner(config, adapter)

        with patch("sortafit.runners.documenter.setup_worktree") as mock_wt, \
             patch("sortafit.runners.documenter.resolve_chain_base", return_value=None), \
             patch.object(runner, "_check_dependencies", return_value=False), \
             patch.object(runner, "_render_and_run_claude", return_value=(0, "docs")), \
             patch("subprocess.run", side_effect=self._subprocess_side_effect()), \
             patch.object(runner, "_transition"), \
             patch.object(runner, "_remove_worktree"):

            mock_wt.return_value = str(tmp_path / "worktree")
            result = runner.process_card("TEST-1")

        assert result == "success"
        adapter.add_comment.assert_not_called()

    @patch("sortafit.runners.documenter.find_gh", return_value="gh")
    def test_setup_worktree_still_called(self, mock_find_gh, tmp_path):
        from sortafit.runners.documenter import DocumenterRunner
        config = _make_config(tmp_path)
        adapter = MagicMock()
        adapter.get_card_title.return_value = "Feature Title"
        adapter.get_card_description.return_value = "Description"
        adapter.get_card_comments.return_value = ""
        runner = DocumenterRunner(config, adapter)

        with patch("sortafit.runners.documenter.setup_worktree") as mock_wt, \
             patch("sortafit.runners.documenter.resolve_chain_base", return_value=None), \
             patch.object(runner, "_check_dependencies", return_value=False), \
             patch.object(runner, "_render_and_run_claude", return_value=(0, "docs")), \
             patch("subprocess.run", side_effect=self._subprocess_side_effect()), \
             patch.object(runner, "_transition"), \
             patch.object(runner, "_remove_worktree"):

            mock_wt.return_value = str(tmp_path / "worktree")
            runner.process_card("TEST-1")

        mock_wt.assert_called_once()


# ---------------------------------------------------------------------------
# BounceRunner dry-run
# ---------------------------------------------------------------------------

class TestBounceRunnerDryRun:
    @patch("sortafit.runners.bounce.find_gh", return_value="gh")
    @patch("sortafit.runners.bounce.check_pr_review_state", return_value=True)
    def test_process_card_succeeds_without_adapter_writes(self, mock_review, mock_find_gh, tmp_path):
        from sortafit.runners.bounce import BounceRunner
        config = _make_config(tmp_path)
        adapter = MagicMock()
        adapter.get_card_title.return_value = "Feature"
        adapter.get_card_comments.return_value = "PR opened: https://github.com/org/repo/pull/1"
        runner = BounceRunner(config, adapter)

        with patch.object(runner, "_has_commits_after_last_review", return_value=False), \
             patch("subprocess.run") as mock_sub, \
             patch.object(runner, "_transition"):

            mock_sub.return_value = MagicMock(
                returncode=0, stdout='"review feedback"', stderr=""
            )
            result = runner.process_card("TEST-1")

        assert result == "success"
        adapter.add_comment.assert_not_called()


# ---------------------------------------------------------------------------
# Edge cases
# ---------------------------------------------------------------------------

class TestDryRunEdgeCases:
    def test_no_cards_produces_empty_report(self, tmp_path):
        """Dry-run with no cards in lane produces no report (no crash)."""
        from sortafit.runners.refine import RefineRunner
        config = _make_config(tmp_path)
        adapter = MagicMock()
        adapter.get_cards_in_status.return_value = []
        runner = RefineRunner(config, adapter)

        runner.run()

        report = tmp_path / ".sorta" / "dry-run-report.jsonl"
        if report.exists():
            assert report.read_text().strip() == ""
        else:
            pass  # No report file is also acceptable when no actions suppressed
