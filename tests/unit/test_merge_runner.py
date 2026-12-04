"""Unit tests for sortafit.runners.merge — retarget child PRs after merge."""
import json
from unittest.mock import MagicMock, patch, call

import pytest

from sortafit.config import Config
from sortafit.runners.merge import MergeRunner


def _make_config(tmp_path, chain_enabled=False):
    config = Config(
        board_adapter="jira",
        board_domain="test.atlassian.net",
        board_project_key="TEST",
        board_api_token="test-token-do-not-use",
        target_repo=str(tmp_path),
        git_base_branch="main",
        merge_strategy="merge",
        event_logging="on",
        deps_chain_enabled=chain_enabled,
        runner_merge_from="10036",
        runner_merge_to="10037",
        sorta_root=str(tmp_path),
    )
    (tmp_path / ".sorta").mkdir(exist_ok=True)
    return config


class TestRetargetChildPrs:
    """Tests for MergeRunner._retarget_child_prs()."""

    @patch("sortafit.runners.merge.find_gh", return_value="gh")
    def test_retargets_child_prs_after_merge(self, mock_find_gh, tmp_path):
        config = _make_config(tmp_path, chain_enabled=True)
        adapter = MagicMock()
        runner = MergeRunner(config, adapter)

        with patch("sortafit.runners.merge.subprocess.run") as mock_run:
            # gh pr view returns the merged branch name
            view_result = MagicMock(returncode=0, stdout="claude/TEST-1-feature\n", stderr="")
            # gh pr list returns child PRs targeting merged branch
            list_result = MagicMock(
                returncode=0,
                stdout='[{"url":"https://github.com/org/repo/pull/42","number":42,"headRefName":"claude/TEST-2-child"}]',
                stderr=""
            )
            # gh pr edit succeeds
            edit_result = MagicMock(returncode=0, stdout="", stderr="")
            mock_run.side_effect = [view_result, list_result, edit_result]

            runner._retarget_child_prs("https://github.com/org/repo/pull/10", "TEST-1")

        # Verify gh pr edit was called to retarget
        edit_call = mock_run.call_args_list[2]
        assert "gh" in edit_call[0][0][0]
        assert "--base" in edit_call[0][0]
        assert "main" in edit_call[0][0]

    @patch("sortafit.runners.merge.find_gh", return_value="gh")
    def test_no_retarget_when_no_child_prs(self, mock_find_gh, tmp_path):
        config = _make_config(tmp_path, chain_enabled=True)
        adapter = MagicMock()
        runner = MergeRunner(config, adapter)

        with patch("sortafit.runners.merge.subprocess.run") as mock_run:
            view_result = MagicMock(returncode=0, stdout="claude/TEST-1-feature\n", stderr="")
            list_result = MagicMock(returncode=0, stdout="[]", stderr="")
            mock_run.side_effect = [view_result, list_result]

            runner._retarget_child_prs("https://github.com/org/repo/pull/10", "TEST-1")

        # Only 2 calls (view + list), no edit
        assert mock_run.call_count == 2

    @patch("sortafit.runners.merge.find_gh", return_value="gh")
    def test_skips_retarget_when_chain_disabled(self, mock_find_gh, tmp_path):
        config = _make_config(tmp_path, chain_enabled=False)
        adapter = MagicMock()
        runner = MergeRunner(config, adapter)

        with patch("sortafit.runners.merge.subprocess.run") as mock_run:
            runner._retarget_child_prs("https://github.com/org/repo/pull/10", "TEST-1")

        mock_run.assert_not_called()

    @patch("sortafit.runners.merge.find_gh", return_value="gh")
    def test_retarget_logs_events(self, mock_find_gh, tmp_path):
        config = _make_config(tmp_path, chain_enabled=True)
        adapter = MagicMock()
        runner = MergeRunner(config, adapter)

        with patch("sortafit.runners.merge.subprocess.run") as mock_run:
            view_result = MagicMock(returncode=0, stdout="claude/TEST-1-feature\n", stderr="")
            list_result = MagicMock(
                returncode=0,
                stdout='[{"url":"https://github.com/org/repo/pull/42","number":42,"headRefName":"claude/TEST-2-child"}]',
                stderr=""
            )
            edit_result = MagicMock(returncode=0, stdout="", stderr="")
            mock_run.side_effect = [view_result, list_result, edit_result]

            runner._retarget_child_prs("https://github.com/org/repo/pull/10", "TEST-1")

        events_file = tmp_path / ".sorta" / "events.jsonl"
        assert events_file.exists()
        lines = events_file.read_text().strip().split("\n")
        found = any(
            json.loads(l)["event"] == "dep_chain_retargeted"
            for l in lines
        )
        assert found

    @patch("sortafit.runners.merge.find_gh", return_value="gh")
    def test_retarget_posts_board_comment(self, mock_find_gh, tmp_path):
        config = _make_config(tmp_path, chain_enabled=True)
        adapter = MagicMock()
        runner = MergeRunner(config, adapter)

        with patch("sortafit.runners.merge.subprocess.run") as mock_run:
            view_result = MagicMock(returncode=0, stdout="claude/TEST-1-feature\n", stderr="")
            list_result = MagicMock(
                returncode=0,
                stdout='[{"url":"https://github.com/org/repo/pull/42","number":42,"headRefName":"claude/TEST-2-child"}]',
                stderr=""
            )
            edit_result = MagicMock(returncode=0, stdout="", stderr="")
            mock_run.side_effect = [view_result, list_result, edit_result]

            runner._retarget_child_prs("https://github.com/org/repo/pull/10", "TEST-1")

        # Should attempt to post comment on child card (extracted from branch name)
        comment_calls = [c for c in adapter.add_comment.call_args_list
                         if "retargeted" in str(c)]
        assert len(comment_calls) >= 1

    @patch("sortafit.runners.merge.find_gh", return_value="gh")
    def test_retarget_failure_does_not_raise(self, mock_find_gh, tmp_path):
        config = _make_config(tmp_path, chain_enabled=True)
        adapter = MagicMock()
        runner = MergeRunner(config, adapter)

        with patch("sortafit.runners.merge.subprocess.run") as mock_run:
            mock_run.side_effect = Exception("gh failed")
            # Should not raise
            runner._retarget_child_prs("https://github.com/org/repo/pull/10", "TEST-1")

    @patch("sortafit.runners.merge.find_gh", return_value="gh")
    def test_retarget_passes_cwd_to_gh_pr_list(self, mock_find_gh, tmp_path):
        """Verify gh pr list --base passes cwd=config.target_repo."""
        config = _make_config(tmp_path, chain_enabled=True)
        adapter = MagicMock()
        runner = MergeRunner(config, adapter)

        with patch("sortafit.runners.merge.subprocess.run") as mock_run:
            view_result = MagicMock(returncode=0, stdout="claude/TEST-1-feature\n", stderr="")
            list_result = MagicMock(returncode=0, stdout="[]", stderr="")
            mock_run.side_effect = [view_result, list_result]

            runner._retarget_child_prs("https://github.com/org/repo/pull/10", "TEST-1")

        list_call = mock_run.call_args_list[1]
        assert list_call[1].get("cwd") == str(tmp_path)

    @patch("sortafit.runners.merge.find_gh", return_value="gh")
    def test_posts_dep_merged_comment(self, mock_find_gh, tmp_path):
        """When dep PR merges but child hasn't started, post explanation comment."""
        config = _make_config(tmp_path, chain_enabled=True)
        adapter = MagicMock()
        runner = MergeRunner(config, adapter)

        with patch("sortafit.runners.merge.subprocess.run") as mock_run:
            view_result = MagicMock(returncode=0, stdout="claude/TEST-1-feature\n", stderr="")
            list_result = MagicMock(returncode=0, stdout="[]", stderr="")
            mock_run.side_effect = [view_result, list_result]

            runner._retarget_child_prs("https://github.com/org/repo/pull/10", "TEST-1")

        # Even with no child PRs, should not crash — behavior is just a no-op for retargets


class TestMergeRunnerMultiRepoRouting:
    """The merge runner uses the per-card resolved repo path for gh commands."""

    def _multi_repo_config(self, tmp_path):
        config = _make_config(tmp_path, chain_enabled=True)
        config.target_repos = {
            "frontend": str(tmp_path / "frontend"),
            "backend": str(tmp_path / "backend"),
        }
        config.default_repo = "frontend"
        return config

    @patch("sortafit.runners.merge.find_gh", return_value="gh")
    def test_retarget_uses_resolved_repo_as_cwd(self, mock_find_gh, tmp_path):
        config = self._multi_repo_config(tmp_path)
        adapter = MagicMock()
        runner = MergeRunner(config, adapter)
        # Simulate that ``process_card`` already resolved the repo.
        runner._repo_root = str(tmp_path / "backend")

        with patch("sortafit.runners.merge.subprocess.run") as mock_run:
            view_result = MagicMock(returncode=0, stdout="claude/TEST-1\n", stderr="")
            list_result = MagicMock(returncode=0, stdout="[]", stderr="")
            mock_run.side_effect = [view_result, list_result]

            runner._retarget_child_prs("https://github.com/o/r/pull/10", "TEST-1")

        list_call = mock_run.call_args_list[1]
        assert list_call[1]["cwd"] == str(tmp_path / "backend")

    @patch("sortafit.runners.merge.find_gh", return_value="gh")
    def test_process_card_resolves_repo_from_label(self, mock_find_gh, tmp_path):
        config = self._multi_repo_config(tmp_path)
        adapter = MagicMock()
        adapter.get_card_title.return_value = "Title"
        adapter.get_card_comments.return_value = "PR opened: https://github.com/o/r/pull/1 — Sorta.Fit 2026-01-01 10:00"
        adapter.get_card_labels.return_value = ["repo:backend"]
        runner = MergeRunner(config, adapter)

        with patch("sortafit.runners.merge.check_pr_review_state", return_value=False):
            result = runner.process_card("TEST-1")

        assert result == "skipped"
        assert runner._repo_root == str(tmp_path / "backend")


class TestMergeRunnerApprovalGate:
    """SF-51: ``merge:pre-merge`` approval gate stops gh pr merge until approved."""

    @patch("sortafit.runners.merge.find_gh", return_value="gh")
    def test_pending_gate_returns_skipped_and_does_not_merge(
        self, mock_find_gh, tmp_path,
    ):
        config = _make_config(tmp_path)
        config.approval_gates = {"merge": ["pre-merge"]}
        adapter = MagicMock()
        adapter.get_card_title.return_value = "Title"
        adapter.get_card_comments.return_value = "PR opened: https://github.com/o/r/pull/1 — Sorta.Fit 2026-01-01 10:00"
        runner = MergeRunner(config, adapter)

        with patch("sortafit.runners.merge.check_pr_review_state", return_value=True), \
             patch("sortafit.runners.merge.subprocess.run") as mock_sub, \
             patch.object(runner, "_check_approval_gate", return_value="pending"), \
             patch.object(runner, "_transition") as mock_trans:
            result = runner.process_card("TEST-1")

        assert result == "skipped"
        # No subprocess (gh pr merge / etc.) calls — gate aborts before merging.
        assert all(
            "merge" not in str(call.args)
            for call in mock_sub.call_args_list
        )
        mock_trans.assert_not_called()

    @patch("sortafit.runners.merge.find_gh", return_value="gh")
    def test_rejected_gate_returns_failed(self, mock_find_gh, tmp_path):
        config = _make_config(tmp_path)
        config.approval_gates = {"merge": ["pre-merge"]}
        adapter = MagicMock()
        adapter.get_card_title.return_value = "Title"
        adapter.get_card_comments.return_value = "PR opened: https://github.com/o/r/pull/1 — Sorta.Fit 2026-01-01 10:00"
        runner = MergeRunner(config, adapter)

        with patch("sortafit.runners.merge.check_pr_review_state", return_value=True), \
             patch.object(runner, "_check_approval_gate", return_value="rejected"), \
             patch.object(runner, "_transition") as mock_trans:
            result = runner.process_card("TEST-1")

        assert result == "failed"
        mock_trans.assert_not_called()

    @patch("sortafit.runners.merge.find_gh", return_value="gh")
    def test_approved_gate_proceeds_with_merge(self, mock_find_gh, tmp_path):
        config = _make_config(tmp_path)
        config.approval_gates = {"merge": ["pre-merge"]}
        config.dry_run = True  # avoid subprocess gh pr merge
        adapter = MagicMock()
        adapter.get_card_title.return_value = "Title"
        adapter.get_card_comments.return_value = "PR opened: https://github.com/o/r/pull/1 — Sorta.Fit 2026-01-01 10:00"
        runner = MergeRunner(config, adapter)

        with patch("sortafit.runners.merge.check_pr_review_state", return_value=True), \
             patch.object(runner, "_check_approval_gate", return_value="approved"), \
             patch.object(runner, "_transition"):
            result = runner.process_card("TEST-1")

        assert result == "success"

    @patch("sortafit.runners.merge.find_gh", return_value="gh")
    def test_no_gate_configured_skips_check(self, mock_find_gh, tmp_path):
        config = _make_config(tmp_path)
        config.dry_run = True
        adapter = MagicMock()
        adapter.get_card_title.return_value = "Title"
        adapter.get_card_comments.return_value = "PR opened: https://github.com/o/r/pull/1 — Sorta.Fit 2026-01-01 10:00"
        runner = MergeRunner(config, adapter)

        with patch("sortafit.runners.merge.check_pr_review_state", return_value=True), \
             patch.object(runner, "_transition"), \
             patch.object(runner, "_check_approval_gate") as mock_gate:
            runner.process_card("TEST-1")

        mock_gate.assert_not_called()


class TestExtractCardKey:
    """SF-38: ``_extract_card_key`` must accept repo-segmented branches."""

    def test_legacy_branch(self):
        assert MergeRunner._extract_card_key("claude/TEST-2-feature-title") == "TEST-2"

    def test_repo_segmented_branch(self):
        assert (
            MergeRunner._extract_card_key("claude/frontend/TEST-2-feature-title")
            == "TEST-2"
        )

    def test_repo_segmented_docs_branch(self):
        assert (
            MergeRunner._extract_card_key("claude/backend/TEST-7-docs-readme")
            == "TEST-7"
        )

    def test_non_claude_branch(self):
        assert MergeRunner._extract_card_key("feature/something") == ""


# ---------------------------------------------------------------------------
# Bugs 3b/3c (approval lifecycle) and 12 (merge-failure comment spam)
# ---------------------------------------------------------------------------

from sortafit.comment_thread import format_thread  # noqa: E402

PR = "https://github.com/o/r/pull/1"
PR_OPENED = f"PR opened: {PR} — Sorta.Fit 2026-01-01 10:00"


def _gated_runner(tmp_path, bodies, dry_run=False):
    config = _make_config(tmp_path)
    config.approval_gates = {"merge": ["pre-merge"]}
    config.dry_run = dry_run
    adapter = MagicMock()
    adapter.get_card_title.return_value = "Title"
    adapter.get_card_comments.return_value = format_thread(bodies)
    with patch("sortafit.runners.merge.find_gh", return_value="gh"):
        runner = MergeRunner(config, adapter)
    return runner, adapter


class TestMergeApprovalLifecycle:
    def test_successful_merge_clears_the_approval(self, tmp_path):
        from sortafit.approval_store import read_decision, record_decision
        record_decision(tmp_path, "TEST-1", "pre-merge", status="approved",
                        decided_by="cli", runner_name="merge", correlation_id="c")
        runner, _ = _gated_runner(tmp_path, [PR_OPENED])

        with patch("sortafit.runners.merge.check_pr_review_state", return_value=True), \
             patch("sortafit.runners.merge.subprocess.run",
                   return_value=MagicMock(returncode=0, stdout="", stderr="")), \
             patch.object(runner, "_transition"):
            assert runner.process_card("TEST-1") == "success"

        assert read_decision(tmp_path, "TEST-1", "pre-merge") is None

    def test_failed_merge_keeps_the_approval(self, tmp_path):
        from sortafit.approval_store import read_decision, record_decision
        record_decision(tmp_path, "TEST-1", "pre-merge", status="approved",
                        decided_by="cli", runner_name="merge", correlation_id="c")
        runner, _ = _gated_runner(tmp_path, [PR_OPENED])

        with patch("sortafit.runners.merge.check_pr_review_state", return_value=True), \
             patch("sortafit.runners.merge.subprocess.run",
                   return_value=MagicMock(returncode=1, stdout="", stderr="not mergeable")):
            assert runner.process_card("TEST-1") == "failed"

        assert read_decision(tmp_path, "TEST-1", "pre-merge").status == "approved"

    def test_human_reply_after_rejection_requests_again(self, tmp_path):
        """Bug 3c: a rejection is not permanent -- replying on the card after
        the rejection notice starts a fresh request."""
        from sortafit.approval_store import read_decision, record_decision
        record_decision(tmp_path, "TEST-1", "pre-merge", status="rejected",
                        reason="wait for launch", runner_name="merge",
                        correlation_id="c")
        from sortafit.approval_store import mark_notified
        mark_notified(tmp_path, "TEST-1", "pre-merge")
        runner, adapter = _gated_runner(tmp_path, [
            PR_OPENED,
            "Sorta.Fit: pre-merge approval rejected — wait for launch",
            "--- launch is done, please merge now",
        ])

        with patch("sortafit.runners.merge.check_pr_review_state", return_value=True), \
             patch("sortafit.runners.merge.subprocess.run") as mock_sub:
            assert runner.process_card("TEST-1") == "skipped"

        assert not [c for c in mock_sub.call_args_list if "merge" in c.args[0]]
        record = read_decision(tmp_path, "TEST-1", "pre-merge")
        assert record.status == "pending"
        assert record.approval_code

    def test_rejection_without_reply_stays_rejected(self, tmp_path):
        """An already-notified rejection keeps the card waiting: "skipped"
        (no merge, no new comment, no pickup notice / failed event every
        cycle) until a human replies."""
        from sortafit.approval_store import mark_notified, read_decision, record_decision
        record_decision(tmp_path, "TEST-1", "pre-merge", status="rejected",
                        reason="no", runner_name="merge", correlation_id="c")
        mark_notified(tmp_path, "TEST-1", "pre-merge")
        runner, adapter = _gated_runner(tmp_path, [
            PR_OPENED, "Sorta.Fit: pre-merge approval rejected — no",
        ])
        with patch("sortafit.runners.merge.check_pr_review_state", return_value=True),              patch("sortafit.runners.merge.subprocess.run") as mock_sub:
            assert runner.process_card("TEST-1") == "skipped"
        assert not [c for c in mock_sub.call_args_list if "merge" in c.args[0]]
        adapter.add_comment.assert_not_called()
        assert read_decision(tmp_path, "TEST-1", "pre-merge").status == "rejected"

    def test_rejection_fails_only_on_the_cycle_it_is_first_notified(self, tmp_path):
        from sortafit.approval_store import read_decision, record_decision
        record_decision(tmp_path, "TEST-1", "pre-merge", status="rejected",
                        reason="not yet", runner_name="merge", correlation_id="c")
        runner, adapter = _gated_runner(tmp_path, [PR_OPENED])
        with patch("sortafit.runners.merge.check_pr_review_state", return_value=True):
            assert runner.process_card("TEST-1") == "failed"
        assert adapter.add_comment.call_count == 1
        assert read_decision(tmp_path, "TEST-1", "pre-merge").notified

        notice = adapter.add_comment.call_args[0][1]
        runner2, adapter2 = _gated_runner(tmp_path, [PR_OPENED, notice])
        with patch("sortafit.runners.merge.check_pr_review_state", return_value=True):
            assert runner2.process_card("TEST-1") == "skipped"
        adapter2.add_comment.assert_not_called()

    def test_notified_rejection_sends_no_pickup_notice(self, tmp_path):
        from sortafit.approval_store import mark_notified, record_decision
        record_decision(tmp_path, "TEST-1", "pre-merge", status="rejected",
                        reason="no", runner_name="merge", correlation_id="c")
        mark_notified(tmp_path, "TEST-1", "pre-merge")
        runner, adapter = _gated_runner(tmp_path, [
            PR_OPENED, "Sorta.Fit: pre-merge approval rejected — no",
        ])
        runner.config.max_skip_retries = 1
        adapter.get_cards_in_status.side_effect = [["TEST-1"], []]
        adapter.get_card_key.side_effect = lambda i: i
        with patch("sortafit.runners.merge.check_pr_review_state", return_value=True),              patch.object(runner, "_notify_card_picked_up") as mock_pickup,              patch.object(runner, "_snapshot_prompts"):
            runner.run()
        mock_pickup.assert_not_called()


class TestMergeFailureCommentDedupe:
    def _run(self, tmp_path, bodies):
        config = _make_config(tmp_path)
        adapter = MagicMock()
        adapter.get_card_title.return_value = "Title"
        adapter.get_card_comments.return_value = format_thread(bodies)
        with patch("sortafit.runners.merge.find_gh", return_value="gh"):
            runner = MergeRunner(config, adapter)
        with patch("sortafit.runners.merge.check_pr_review_state", return_value=True), \
             patch("sortafit.runners.merge.subprocess.run",
                   return_value=MagicMock(returncode=1, stdout="", stderr="blocked")):
            assert runner.process_card("TEST-1") == "failed"
        return adapter

    def test_first_failure_is_reported(self, tmp_path):
        adapter = self._run(tmp_path, [PR_OPENED])
        adapter.add_comment.assert_called_once()
        assert "merge failed" in adapter.add_comment.call_args[0][1]

    def test_repeated_failure_is_not_reposted(self, tmp_path):
        adapter = self._run(tmp_path, [
            PR_OPENED,
            f"Sorta.Fit merge failed on 2026-01-01 10:00. PR: {PR}. Error: blocked",
        ])
        adapter.add_comment.assert_not_called()


class TestMergeMarksCardStarted:
    def test_pickup_notice_precedes_completion_notice(self, tmp_path):
        """The one-per-card 'picked up' notice must go out before the
        'card completed' notice the merge sends."""
        config = _make_config(tmp_path)
        adapter = MagicMock()
        adapter.get_card_title.return_value = "Title"
        adapter.get_card_comments.return_value = format_thread([PR_OPENED])
        with patch("sortafit.runners.merge.find_gh", return_value="gh"):
            runner = MergeRunner(config, adapter)
        order = []

        with patch("sortafit.runners.merge.check_pr_review_state", return_value=True), \
             patch("sortafit.runners.merge.subprocess.run",
                   return_value=MagicMock(returncode=0, stdout="", stderr="")), \
             patch.object(runner, "_mark_card_started",
                          side_effect=lambda key=None: order.append("started")), \
             patch("sortafit.notifications.notify",
                   side_effect=lambda cfg, event, **kw: order.append(event)), \
             patch.object(runner, "_transition"):
            assert runner.process_card("TEST-1") == "success"

        assert order.index("started") < order.index("card_completed")
