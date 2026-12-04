"""Tests for the bounce runner's rework-after-review detection and failure classification."""
import json
from unittest.mock import MagicMock, call, patch

import pytest

from sortafit.config import Config
from sortafit.failure_classifier import FailureCategory
from sortafit.runners.bounce import BounceRunner


def _make_config(**overrides):
    defaults = dict(
        board_adapter="jira",
        board_domain="test.atlassian.net",
        board_api_token="test-token-do-not-use",
        board_project_key="TEST",
        target_repo="/tmp/repo",
        sorta_root="/tmp/sorta",
        runner_bounce_from="10109",
        runner_bounce_to="10110",
        runner_merge_from="10120",
        runner_review_to_rejected="10109",
        max_bounces=3,
        max_conflict_bounces=3,
        runner_bounce_escalate="",
        runner_bounce_to_architect="",
        max_cards_bounce=10,
        event_logging="off",
    )
    defaults.update(overrides)
    return Config(**defaults)


@pytest.fixture
def mock_adapter():
    adapter = MagicMock()
    adapter.get_cards_in_status.return_value = []
    return adapter


@pytest.fixture
def bounce_runner(mock_adapter):
    config = _make_config()
    with patch("sortafit.runners.bounce.find_gh", return_value="gh"):
        runner = BounceRunner(config, mock_adapter)
    return runner


class TestHasCommitsAfterLastReview:
    """Tests for BounceRunner._has_commits_after_last_review."""

    def test_new_commits_after_review(self, bounce_runner):
        """Should return True when PR HEAD differs from last reviewed commit."""
        gh_output = json.dumps({
            "reviews": [
                {"state": "CHANGES_REQUESTED", "commit": {"oid": "abc123"}},
            ],
            "commits": [
                {"oid": "abc123"},
                {"oid": "def456"},
            ],
        })
        with patch("subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(returncode=0, stdout=gh_output)
            assert bounce_runner._has_commits_after_last_review("https://github.com/o/r/pull/1") is True

    def test_no_commits_after_review(self, bounce_runner):
        """Should return False when PR HEAD matches the reviewed commit."""
        gh_output = json.dumps({
            "reviews": [
                {"state": "CHANGES_REQUESTED", "commit": {"oid": "abc123"}},
            ],
            "commits": [
                {"oid": "abc123"},
            ],
        })
        with patch("subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(returncode=0, stdout=gh_output)
            assert bounce_runner._has_commits_after_last_review("https://github.com/o/r/pull/1") is False

    def test_multiple_reviews_uses_last(self, bounce_runner):
        """Should compare against the last CHANGES_REQUESTED review, not the first."""
        gh_output = json.dumps({
            "reviews": [
                {"state": "CHANGES_REQUESTED", "commit": {"oid": "aaa111"}},
                {"state": "CHANGES_REQUESTED", "commit": {"oid": "bbb222"}},
            ],
            "commits": [
                {"oid": "aaa111"},
                {"oid": "bbb222"},
                {"oid": "ccc333"},
            ],
        })
        with patch("subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(returncode=0, stdout=gh_output)
            assert bounce_runner._has_commits_after_last_review("https://github.com/o/r/pull/1") is True

    def test_multiple_reviews_head_matches_last(self, bounce_runner):
        """Should return False when HEAD matches the last review even if earlier reviews differ."""
        gh_output = json.dumps({
            "reviews": [
                {"state": "CHANGES_REQUESTED", "commit": {"oid": "aaa111"}},
                {"state": "CHANGES_REQUESTED", "commit": {"oid": "bbb222"}},
            ],
            "commits": [
                {"oid": "aaa111"},
                {"oid": "bbb222"},
            ],
        })
        with patch("subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(returncode=0, stdout=gh_output)
            assert bounce_runner._has_commits_after_last_review("https://github.com/o/r/pull/1") is False

    def test_no_changes_requested_reviews(self, bounce_runner):
        """Should return False when there are no CHANGES_REQUESTED reviews."""
        gh_output = json.dumps({
            "reviews": [
                {"state": "APPROVED", "commit": {"oid": "abc123"}},
            ],
            "commits": [
                {"oid": "def456"},
            ],
        })
        with patch("subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(returncode=0, stdout=gh_output)
            assert bounce_runner._has_commits_after_last_review("https://github.com/o/r/pull/1") is False

    def test_no_reviews(self, bounce_runner):
        """Should return False when there are no reviews at all."""
        gh_output = json.dumps({"reviews": [], "commits": [{"oid": "abc123"}]})
        with patch("subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(returncode=0, stdout=gh_output)
            assert bounce_runner._has_commits_after_last_review("https://github.com/o/r/pull/1") is False

    def test_no_commits(self, bounce_runner):
        """Should return False when there are no commits."""
        gh_output = json.dumps({
            "reviews": [{"state": "CHANGES_REQUESTED", "commit": {"oid": "abc123"}}],
            "commits": [],
        })
        with patch("subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(returncode=0, stdout=gh_output)
            assert bounce_runner._has_commits_after_last_review("https://github.com/o/r/pull/1") is False

    def test_gh_failure(self, bounce_runner):
        """Should return False when gh command fails."""
        with patch("subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(returncode=1, stdout="")
            assert bounce_runner._has_commits_after_last_review("https://github.com/o/r/pull/1") is False

    def test_gh_exception(self, bounce_runner):
        """Should return False when gh command raises an exception."""
        with patch("subprocess.run", side_effect=Exception("timeout")):
            assert bounce_runner._has_commits_after_last_review("https://github.com/o/r/pull/1") is False

    def test_missing_commit_field_in_review(self, bounce_runner):
        """Should return False when review has no commit field."""
        gh_output = json.dumps({
            "reviews": [{"state": "CHANGES_REQUESTED"}],
            "commits": [{"oid": "abc123"}],
        })
        with patch("subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(returncode=0, stdout=gh_output)
            assert bounce_runner._has_commits_after_last_review("https://github.com/o/r/pull/1") is False


def _setup_bounceable_card(mock_adapter, review_body="Some review feedback"):
    """Set up mock adapter for a card that should be bounced."""
    mock_adapter.get_card_title.return_value = "Test Card"
    mock_adapter.get_card_comments.return_value = (
        "PR opened: https://github.com/o/r/pull/1\n"
    )


class TestBounceFailureClassification:
    """Tests for failure classification integration in the bounce runner."""

    def _make_runner(self, mock_adapter, **config_overrides):
        config = _make_config(event_logging="on", **config_overrides)
        with patch("sortafit.runners.bounce.find_gh", return_value="gh"):
            return BounceRunner(config, mock_adapter)

    def test_bounce_includes_failure_category_in_event(self, mock_adapter, tmp_path):
        """Verify the bounce_triggered event includes failure_category."""
        runner = self._make_runner(
            mock_adapter, sorta_root=str(tmp_path),
        )
        (tmp_path / ".sorta").mkdir(exist_ok=True)

        _setup_bounceable_card(mock_adapter)
        review_body = (
            "### 1. Naming issue\n"
            "- **Severity**: Warning\n"
            "- **What**: Inconsistent naming convention\n"
            "- **Fix**: Rename for consistency\n"
        )

        with patch("sortafit.runners.bounce.check_pr_review_state", return_value=True), \
             patch("subprocess.run") as mock_run, \
             patch("sortafit.runners.bounce.runner_transition"):
            mock_run.return_value = MagicMock(returncode=0, stdout=review_body)
            runner.process_card("TEST-1")

        events_file = tmp_path / ".sorta" / "events.jsonl"
        assert events_file.exists()
        lines = events_file.read_text().strip().split("\n")
        bounce_events = [
            json.loads(l) for l in lines
            if json.loads(l)["event"] == "bounce_triggered"
        ]
        assert len(bounce_events) == 1
        assert "failure_category" in bounce_events[0]["data"]

    def test_bounce_includes_failure_category_in_comment(self, mock_adapter):
        """Verify the bounce comment includes the human-readable category."""
        runner = self._make_runner(mock_adapter)
        _setup_bounceable_card(mock_adapter)

        review_body = (
            "### 1. Wrong behavior\n"
            "- **Severity**: Critical\n"
            "- **What**: Function returns incorrect result for negative input\n"
            "- **Fix**: Handle negative values\n"
        )

        with patch("sortafit.runners.bounce.check_pr_review_state", return_value=True), \
             patch("subprocess.run") as mock_run, \
             patch("sortafit.runners.bounce.runner_transition"):
            mock_run.return_value = MagicMock(returncode=0, stdout=review_body)
            runner.process_card("TEST-1")

        add_comment_call = mock_adapter.add_comment.call_args
        comment_text = add_comment_call[0][1]
        assert "Failure type:" in comment_text

    def test_logic_failure_routes_to_architect(self, mock_adapter):
        """When runner_bounce_to_architect is set and review has logic issues, route there."""
        runner = self._make_runner(
            mock_adapter, runner_bounce_to_architect="10071",
        )
        _setup_bounceable_card(mock_adapter)

        review_body = (
            "### 1. Missing edge case\n"
            "- **Severity**: Critical\n"
            "- **What**: Missing edge case handling for null values\n"
            "- **Fix**: Add null checks\n"
        )

        with patch("sortafit.runners.bounce.check_pr_review_state", return_value=True), \
             patch("subprocess.run") as mock_run, \
             patch("sortafit.runners.bounce.runner_transition") as mock_transition:
            mock_run.return_value = MagicMock(returncode=0, stdout=review_body)
            runner.process_card("TEST-1")

        mock_transition.assert_called_once()
        call_args = mock_transition.call_args
        assert call_args[0][1] == "10071"
        assert call_args[0][2] == "bounced-to-architect"

    def test_style_failure_routes_to_code_lane(self, mock_adapter):
        """Style failures use the normal runner_bounce_to transition."""
        runner = self._make_runner(
            mock_adapter, runner_bounce_to_architect="10071",
        )
        _setup_bounceable_card(mock_adapter)

        review_body = (
            "### 1. Naming issue\n"
            "- **Severity**: Warning\n"
            "- **What**: Variable naming violates project convention\n"
            "- **Fix**: Rename for consistency\n"
        )

        with patch("sortafit.runners.bounce.check_pr_review_state", return_value=True), \
             patch("subprocess.run") as mock_run, \
             patch("sortafit.runners.bounce.runner_transition") as mock_bounce_rt, \
             patch("sortafit.runner_lib.runner_transition") as mock_base_rt:
            mock_run.return_value = MagicMock(returncode=0, stdout=review_body)
            runner.process_card("TEST-1")

        mock_bounce_rt.assert_not_called()
        mock_base_rt.assert_called_once()
        call_args = mock_base_rt.call_args
        assert call_args[0][1] == "10110"
        assert call_args[0][2] == "bounced"

    def test_logic_failure_no_architect_config_falls_back(self, mock_adapter):
        """When runner_bounce_to_architect is empty, logic failures route to runner_bounce_to."""
        runner = self._make_runner(
            mock_adapter, runner_bounce_to_architect="",
        )
        _setup_bounceable_card(mock_adapter)

        review_body = (
            "### 1. Wrong algorithm\n"
            "- **Severity**: Critical\n"
            "- **What**: Algorithm produces incorrect results\n"
            "- **Fix**: Use correct algorithm\n"
        )

        with patch("sortafit.runners.bounce.check_pr_review_state", return_value=True), \
             patch("subprocess.run") as mock_run, \
             patch("sortafit.runners.bounce.runner_transition") as mock_bounce_rt, \
             patch("sortafit.runner_lib.runner_transition") as mock_base_rt:
            mock_run.return_value = MagicMock(returncode=0, stdout=review_body)
            runner.process_card("TEST-1")

        mock_bounce_rt.assert_not_called()
        mock_base_rt.assert_called_once()
        call_args = mock_base_rt.call_args
        assert call_args[0][1] == "10110"
        assert call_args[0][2] == "bounced"

    def test_escalation_still_fires_regardless_of_category(self, mock_adapter):
        """MAX_BOUNCES escalation fires when the PR is rejected yet again."""
        runner = self._make_runner(
            mock_adapter,
            max_bounces=2,
            runner_bounce_escalate="10099",
        )
        mock_adapter.get_card_title.return_value = "Test Card"
        mock_adapter.get_card_comments.return_value = (
            "PR opened: https://github.com/o/r/pull/1\n"
            "Bounced by Sorta\n"
            "Bounced by Sorta\n"
        )

        with patch("sortafit.runners.bounce.check_pr_review_state", return_value=True), \
             patch("subprocess.run") as mock_run, \
             patch("sortafit.runners.bounce.runner_transition") as mock_rt:
            mock_run.return_value = MagicMock(returncode=0, stdout="still wrong")
            result = runner.process_card("TEST-1")

        assert result == "success"
        mock_rt.assert_called_once()
        call_args = mock_rt.call_args
        assert call_args[0][1] == "10099"
        assert call_args[0][2] == "escalated"

    def test_approved_last_rework_is_not_escalated(self, mock_adapter):
        """Bug 5: a card whose last allowed rework was approved must not be
        escalated -- the PR state is evaluated before the bounce budget."""
        runner = self._make_runner(
            mock_adapter,
            max_bounces=2,
            runner_bounce_escalate="10099",
        )
        mock_adapter.get_card_title.return_value = "Test Card"
        mock_adapter.get_card_comments.return_value = (
            "PR opened: https://github.com/o/r/pull/1\n"
            "Bounced by Sorta\n"
            "Bounced by Sorta\n"
            "Code Review \u2014 Approved (https://github.com/o/r/pull/1)\n"
        )

        with patch("sortafit.runners.bounce.check_pr_review_state", return_value=False), \
             patch("subprocess.run") as mock_run, \
             patch("sortafit.runners.bounce.runner_transition") as mock_rt, \
             patch("sortafit.runner_lib.runner_transition") as mock_base_rt:
            mock_run.return_value = MagicMock(returncode=1, stdout="")
            result = runner.process_card("TEST-1")

        assert result == "skipped"
        mock_rt.assert_not_called()
        mock_base_rt.assert_not_called()
        mock_adapter.add_comment.assert_not_called()

    def test_null_review_body_classified_as_unknown(self, mock_adapter):
        """When gh returns the literal string 'null', classification should be UNKNOWN."""
        runner = self._make_runner(
            mock_adapter, runner_bounce_to_architect="10071",
        )
        _setup_bounceable_card(mock_adapter)

        # First subprocess call: _has_commits_after_last_review
        # Second subprocess call: review body fetch (returns "null")
        has_commits_response = MagicMock(
            returncode=0,
            stdout=json.dumps({
                "reviews": [{"state": "CHANGES_REQUESTED", "commit": {"oid": "abc"}}],
                "commits": [{"oid": "abc"}],
            }),
        )
        null_review_response = MagicMock(returncode=0, stdout="null")

        with patch("sortafit.runners.bounce.check_pr_review_state", return_value=True), \
             patch("subprocess.run", side_effect=[has_commits_response, null_review_response]), \
             patch("sortafit.runners.bounce.runner_transition") as mock_bounce_rt, \
             patch("sortafit.runner_lib.runner_transition") as mock_base_rt:
            runner.process_card("TEST-1")

        # Should NOT route to architect — "null" is no signal
        mock_bounce_rt.assert_not_called()
        mock_base_rt.assert_called_once()
        call_args = mock_base_rt.call_args
        assert call_args[0][1] == "10110"
        assert call_args[0][2] == "bounced"

    def test_classify_from_comments_fallback_on_gh_failure(self, mock_adapter, tmp_path):
        """When gh fails in _classify_from_comments, fall back to card comments."""
        runner = self._make_runner(
            mock_adapter,
            max_bounces=1,
            runner_bounce_escalate="10099",
            sorta_root=str(tmp_path),
        )
        (tmp_path / ".sorta").mkdir(exist_ok=True)

        review_in_comments = (
            "### 1. Naming issue\n"
            "- **Severity**: Warning\n"
            "- **What**: Inconsistent naming convention\n"
            "- **Fix**: Rename for consistency\n"
        )
        mock_adapter.get_card_title.return_value = "Test Card"
        mock_adapter.get_card_comments.return_value = (
            "PR opened: https://github.com/o/r/pull/1\n"
            "Bounced by Sorta\n"
            "Code Review \u2014 Changes Requested (https://github.com/o/r/pull/1)\n\n"
            f"{review_in_comments}"
        )

        with patch("sortafit.runners.bounce.check_pr_review_state", return_value=False), \
             patch("subprocess.run") as mock_run, \
             patch("sortafit.runners.bounce.runner_transition"):
            mock_run.return_value = MagicMock(returncode=1, stdout="")
            runner.process_card("TEST-1")

        events_file = tmp_path / ".sorta" / "events.jsonl"
        lines = events_file.read_text().strip().split("\n")
        escalated_events = [
            json.loads(l) for l in lines
            if json.loads(l)["event"] == "bounce_escalated"
        ]
        assert len(escalated_events) == 1
        assert escalated_events[0]["data"]["failure_category"] == "review_rejection_style"

    def test_escalation_includes_failure_category(self, mock_adapter, tmp_path):
        """Verify escalation events include the last failure category."""
        runner = self._make_runner(
            mock_adapter,
            max_bounces=1,
            runner_bounce_escalate="10099",
            sorta_root=str(tmp_path),
        )
        (tmp_path / ".sorta").mkdir(exist_ok=True)

        mock_adapter.get_card_title.return_value = "Test Card"
        mock_adapter.get_card_comments.return_value = (
            "PR opened: https://github.com/o/r/pull/1\n"
            "Bounced by Sorta\n"
        )

        review_body = (
            "### 1. Security issue\n"
            "- **Severity**: Critical\n"
            "- **What**: SQL injection vulnerability\n"
            "- **Fix**: Use parameterized queries\n"
        )

        with patch("sortafit.runners.bounce.check_pr_review_state", return_value=True), \
             patch("subprocess.run") as mock_run, \
             patch("sortafit.runners.bounce.runner_transition"):
            mock_run.return_value = MagicMock(returncode=0, stdout=review_body)
            runner.process_card("TEST-1")

        events_file = tmp_path / ".sorta" / "events.jsonl"
        lines = events_file.read_text().strip().split("\n")
        escalated_events = [
            json.loads(l) for l in lines
            if json.loads(l)["event"] == "bounce_escalated"
        ]
        assert len(escalated_events) == 1
        assert "failure_category" in escalated_events[0]["data"]


# Helpers shared by the merge-conflict tests --------------------------------


def _gh_view_result(mergeable: str) -> MagicMock:
    return MagicMock(
        returncode=0,
        stdout=json.dumps(
            {"mergeable": mergeable, "mergeStateStatus": "DIRTY"}
        ),
        stderr="",
    )


_PR_URL = "https://github.com/o/r/pull/42"
_COMMENTS_WITH_PR = f"PR opened: {_PR_URL}\n"


class TestMergeConflictBounce:
    """Tests for BounceRunner's merge-conflict pass over runner_merge_from."""

    def test_mergeable_pr_is_skipped(self, bounce_runner, mock_adapter):
        mock_adapter.get_card_comments.return_value = _COMMENTS_WITH_PR
        with patch("subprocess.run") as mock_run:
            mock_run.return_value = _gh_view_result("MERGEABLE")
            outcome = bounce_runner._check_and_bounce_conflict("TEST-1")
        assert outcome == "skipped"
        mock_adapter.add_comment.assert_not_called()
        # Only the gh pr view call — no rebase, no second view.
        assert mock_run.call_count == 1

    def test_no_pr_url_is_skipped(self, bounce_runner, mock_adapter):
        mock_adapter.get_card_comments.return_value = "No PR mentioned"
        with patch("subprocess.run") as mock_run:
            outcome = bounce_runner._check_and_bounce_conflict("TEST-1")
        assert outcome == "skipped"
        mock_run.assert_not_called()
        mock_adapter.add_comment.assert_not_called()

    def test_unknown_mergeable_is_skipped(self, bounce_runner, mock_adapter):
        """GitHub returns UNKNOWN while it's still computing — don't bounce."""
        mock_adapter.get_card_comments.return_value = _COMMENTS_WITH_PR
        with patch("subprocess.run") as mock_run:
            mock_run.return_value = _gh_view_result("UNKNOWN")
            outcome = bounce_runner._check_and_bounce_conflict("TEST-1")
        assert outcome == "skipped"
        mock_adapter.add_comment.assert_not_called()
        # Only the initial query — no rebase attempt on UNKNOWN.
        assert mock_run.call_count == 1

    def test_auto_rebase_resolves_conflict(self, bounce_runner, mock_adapter):
        """gh pr update-branch succeeds and the re-query reports MERGEABLE."""
        mock_adapter.get_card_comments.return_value = _COMMENTS_WITH_PR
        side_effect = [
            _gh_view_result("CONFLICTING"),               # initial detection
            MagicMock(returncode=0, stdout="", stderr=""),  # update-branch ok
            _gh_view_result("MERGEABLE"),                  # re-query clean
        ]
        with patch("subprocess.run", side_effect=side_effect):
            outcome = bounce_runner._check_and_bounce_conflict("TEST-1")
        assert outcome == "skipped"
        mock_adapter.add_comment.assert_not_called()
        mock_adapter.transition.assert_not_called()

    def test_auto_rebase_fails_first_bounce(self, bounce_runner, mock_adapter):
        """Auto-rebase fails → first conflict bounce posts comment and transitions."""
        mock_adapter.get_card_comments.return_value = _COMMENTS_WITH_PR
        # Adapter config: transition entry for the code-agent lane (runner_bounce_to=10110).
        bounce_runner.config.adapter_transitions = {"TRANSITION_TO_10110": "31"}
        side_effect = [
            _gh_view_result("CONFLICTING"),                              # detection
            MagicMock(returncode=1, stdout="", stderr="conflict"),        # rebase fails
        ]
        with patch("subprocess.run", side_effect=side_effect):
            outcome = bounce_runner._check_and_bounce_conflict("TEST-1")
        assert outcome == "success"
        mock_adapter.add_comment.assert_called_once()
        comment_text = mock_adapter.add_comment.call_args[0][1]
        assert "Conflict bounced by Sorta.Fit" in comment_text
        assert "attempt 1/3" in comment_text
        assert "sortafit-retry-category: merge_conflict" in comment_text
        # Transitioned directly to the code-agent lane (runner_bounce_to = 10110)
        # so the code runner picks the card up on the next cycle.
        mock_adapter.transition.assert_called_once_with("TEST-1", "31", target_status="10110")

    def test_attempt_count_uses_only_conflict_marker(
        self, bounce_runner, mock_adapter,
    ):
        """Review-rejection markers must NOT increment the conflict counter."""
        mock_adapter.get_card_comments.return_value = (
            _COMMENTS_WITH_PR
            + "Bounced by Sorta.Fit on 2026-01-01 12:00 (attempt 1/3).\n"
            + "Bounced by Sorta.Fit on 2026-01-02 12:00 (attempt 2/3).\n"
            + "Conflict bounced by Sorta.Fit on 2026-01-03 12:00 (attempt 1/3).\n"
        )
        bounce_runner.config.adapter_transitions = {"TRANSITION_TO_10110": "31"}
        side_effect = [
            _gh_view_result("CONFLICTING"),
            MagicMock(returncode=1, stdout="", stderr="conflict"),
        ]
        with patch("subprocess.run", side_effect=side_effect):
            bounce_runner._check_and_bounce_conflict("TEST-1")
        # 1 prior conflict marker + this one = attempt 2/3, NOT 4/3.
        comment_text = mock_adapter.add_comment.call_args[0][1]
        assert "attempt 2/3" in comment_text

    def test_escalates_after_max_conflict_bounces(
        self, bounce_runner, mock_adapter,
    ):
        bounce_runner.config.runner_bounce_escalate = "10130"
        bounce_runner.config.adapter_transitions = {"TRANSITION_TO_10130": "33"}
        bounce_runner._escalate_to = "10130"
        prior_bounces = "\n".join(
            f"Conflict bounced by Sorta.Fit on 2026-01-0{i} (attempt {i}/3)."
            for i in range(1, 4)
        )
        mock_adapter.get_card_comments.return_value = (
            _COMMENTS_WITH_PR + prior_bounces
        )
        side_effect = [
            _gh_view_result("CONFLICTING"),
            MagicMock(returncode=1, stdout="", stderr="conflict"),
        ]
        with patch("subprocess.run", side_effect=side_effect):
            outcome = bounce_runner._check_and_bounce_conflict("TEST-1")
        assert outcome == "success"
        comment_text = mock_adapter.add_comment.call_args[0][1]
        assert "Conflict escalated by Sorta.Fit" in comment_text
        mock_adapter.transition.assert_called_once_with("TEST-1", "33", target_status="10130")

    def test_escalation_is_idempotent(self, bounce_runner, mock_adapter):
        """An already-escalated card should not re-escalate."""
        prior = (
            "Conflict bounced by Sorta.Fit (attempt 1/3).\n"
            "Conflict bounced by Sorta.Fit (attempt 2/3).\n"
            "Conflict bounced by Sorta.Fit (attempt 3/3).\n"
            "Conflict escalated by Sorta.Fit on 2026-01-04.\n"
        )
        mock_adapter.get_card_comments.return_value = _COMMENTS_WITH_PR + prior
        side_effect = [
            _gh_view_result("CONFLICTING"),
            MagicMock(returncode=1, stdout="", stderr="conflict"),
        ]
        with patch("subprocess.run", side_effect=side_effect):
            outcome = bounce_runner._check_and_bounce_conflict("TEST-1")
        assert outcome == "skipped"
        mock_adapter.add_comment.assert_not_called()
        mock_adapter.transition.assert_not_called()

    def test_dry_run_does_not_post_or_transition(
        self, bounce_runner, mock_adapter, tmp_path,
    ):
        bounce_runner.config.dry_run = True
        bounce_runner.config.sorta_root = str(tmp_path)
        mock_adapter.get_card_comments.return_value = _COMMENTS_WITH_PR
        side_effect = [
            _gh_view_result("CONFLICTING"),
            MagicMock(returncode=1, stdout="", stderr="conflict"),
        ]
        with patch("subprocess.run", side_effect=side_effect):
            outcome = bounce_runner._check_and_bounce_conflict("TEST-1")
        assert outcome == "success"
        mock_adapter.add_comment.assert_not_called()
        mock_adapter.transition.assert_not_called()

    def test_run_merge_lane_pass_iterates_cards(
        self, bounce_runner, mock_adapter,
    ):
        mock_adapter.get_cards_in_status.return_value = ["1001", "1002"]
        mock_adapter.get_card_key.side_effect = ["TEST-1", "TEST-2"]
        # First card mergeable, second card no PR URL — both should be skipped.
        comments_by_key = {
            "TEST-1": _COMMENTS_WITH_PR,
            "TEST-2": "no pr here",
        }
        mock_adapter.get_card_comments.side_effect = (
            lambda k: comments_by_key[k]
        )
        with patch("subprocess.run") as mock_run:
            mock_run.return_value = _gh_view_result("MERGEABLE")
            cards = bounce_runner._run_merge_lane_pass()
        assert cards == 0
        # Only TEST-1 hits gh — TEST-2 has no PR URL so we never call gh.
        assert mock_run.call_count == 1

    def test_run_merge_lane_pass_no_config_is_noop(
        self, bounce_runner, mock_adapter,
    ):
        bounce_runner.config.runner_merge_from = ""
        cards = bounce_runner._run_merge_lane_pass()
        assert cards == 0
        mock_adapter.get_cards_in_status.assert_not_called()

    def test_pr_is_conflicting_handles_gh_failure(self, bounce_runner):
        with patch("subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(
                returncode=1, stdout="", stderr="auth error",
            )
            assert bounce_runner._pr_is_conflicting(_PR_URL) is False

    def test_attempt_auto_rebase_returns_false_on_failure(self, bounce_runner):
        with patch("subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(
                returncode=1, stdout="", stderr="merge conflict",
            )
            assert bounce_runner._attempt_auto_rebase(_PR_URL) is False

    def test_attempt_auto_rebase_returns_true_on_success(self, bounce_runner):
        with patch("subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(
                returncode=0, stdout="", stderr="",
            )
            assert bounce_runner._attempt_auto_rebase(_PR_URL) is True


class TestMaxConflictBouncesConfig:
    """The MAX_CONFLICT_BOUNCES env var must propagate independently of MAX_BOUNCES."""

    def test_default_is_three(self):
        config = _make_config()
        assert config.max_conflict_bounces == 3

    def test_loads_from_env(self, tmp_path, monkeypatch):
        from sortafit.config import load_config

        # Build a minimal valid env file.
        env_path = tmp_path / ".env"
        repo = tmp_path / "repo"
        repo.mkdir()
        import subprocess as _sp
        _sp.run(["git", "init", "--quiet"], cwd=repo, check=True)
        _sp.run(["git", "config", "user.email", "t@t.com"], cwd=repo, check=True)
        _sp.run(["git", "config", "user.name", "t"], cwd=repo, check=True)
        (repo / ".gitkeep").touch()
        _sp.run(["git", "add", "."], cwd=repo, check=True)
        _sp.run(["git", "commit", "-qm", "init"], cwd=repo, check=True)
        env_path.write_text(
            "BOARD_ADAPTER=jira\n"
            "BOARD_DOMAIN=test.atlassian.net\n"
            "BOARD_API_TOKEN=t\n"
            "BOARD_PROJECT_KEY=TEST\n"
            f"TARGET_REPO={repo}\n"
            "MAX_BOUNCES=5\n"
            "MAX_CONFLICT_BOUNCES=7\n"
        )
        (tmp_path / "adapters").mkdir(exist_ok=True)
        (tmp_path / "adapters" / "jira.config.sh").write_text("")
        config = load_config(env_path, tmp_path)
        assert config.max_bounces == 5
        assert config.max_conflict_bounces == 7


# ---------------------------------------------------------------------------
# Bugs 3b, 11, 13
# ---------------------------------------------------------------------------

from sortafit.comment_thread import format_thread  # noqa: E402


class TestFallbackClassifiesFullReview:
    """Bug 11: when the bot could only comment (no formal GitHub review), the
    classifier and the bounce comment must get the whole review, not just
    the ``Code Review —`` header line."""

    def test_full_body_reaches_classifier_and_feedback(self, tmp_path):
        config = _make_config(event_logging="on", sorta_root=str(tmp_path))
        (tmp_path / ".sorta").mkdir(exist_ok=True)
        adapter = MagicMock()
        adapter.get_card_title.return_value = "Card"
        adapter.get_card_comments.return_value = format_thread([
            "PR opened: https://github.com/o/r/pull/1 — Sorta.Fit 2026",
            "Code Review — Changes Requested (https://github.com/o/r/pull/1)\n\n"
            "### 1. Naming\n- **Severity**: Warning\n"
            "- **What**: Inconsistent naming convention in helpers\n"
            "- **Fix**: Rename for consistency\n",
        ])
        with patch("sortafit.runners.bounce.find_gh", return_value="gh"):
            runner = BounceRunner(config, adapter)

        with patch("sortafit.runners.bounce.check_pr_review_state", return_value=False), \
             patch("subprocess.run", return_value=MagicMock(returncode=1, stdout="")), \
             patch("sortafit.runner_lib.runner_transition"):
            assert runner.process_card("TEST-1") == "success"

        posted = adapter.add_comment.call_args[0][1]
        assert "Inconsistent naming convention" in posted
        assert "sortafit-retry-category: review_rejection_style" in posted


class TestBounceDryRunAutoRebase:
    """Bug 13: ``gh pr update-branch`` pushes to the PR branch, so it must
    not run in dry-run mode."""

    def test_dry_run_skips_update_branch(self, mock_adapter, tmp_path):
        config = _make_config(dry_run=True, sorta_root=str(tmp_path))
        (tmp_path / ".sorta").mkdir(exist_ok=True)
        with patch("sortafit.runners.bounce.find_gh", return_value="gh"):
            runner = BounceRunner(config, mock_adapter)
        mock_adapter.get_card_comments.return_value = _COMMENTS_WITH_PR
        calls = []

        def _fake(cmd, **kwargs):
            calls.append(cmd)
            return _gh_view_result("CONFLICTING")

        with patch("subprocess.run", side_effect=_fake), \
             patch("sortafit.runners.bounce.runner_transition"):
            runner._check_and_bounce_conflict("TEST-1")

        assert not [c for c in calls if "update-branch" in c]
        report = (tmp_path / ".sorta" / "dry-run-report.jsonl").read_text()
        assert "update_branch" in report


class TestBounceClearsApprovals:
    """Bug 3b: an approval is for one version of the code -- a bounce means
    the code will change, so stored approvals for the card are dropped."""

    def _approve_both(self, root):
        from sortafit.approval_store import record_decision
        for checkpoint in ("pre-pr", "pre-merge"):
            record_decision(root, "TEST-1", checkpoint, status="approved",
                            decided_by="cli", runner_name="x", correlation_id="c")

    def test_review_bounce_clears_approvals(self, mock_adapter, tmp_path):
        from sortafit.approval_store import read_decision
        config = _make_config(sorta_root=str(tmp_path))
        self._approve_both(tmp_path)
        with patch("sortafit.runners.bounce.find_gh", return_value="gh"):
            runner = BounceRunner(config, mock_adapter)
        _setup_bounceable_card(mock_adapter)

        with patch("sortafit.runners.bounce.check_pr_review_state", return_value=True), \
             patch("subprocess.run", return_value=MagicMock(returncode=0, stdout="fix it")), \
             patch("sortafit.runner_lib.runner_transition"):
            assert runner.process_card("TEST-1") == "success"

        assert read_decision(tmp_path, "TEST-1", "pre-pr") is None
        assert read_decision(tmp_path, "TEST-1", "pre-merge") is None

    def test_conflict_bounce_clears_approvals(self, mock_adapter, tmp_path):
        from sortafit.approval_store import read_decision
        config = _make_config(sorta_root=str(tmp_path))
        self._approve_both(tmp_path)
        with patch("sortafit.runners.bounce.find_gh", return_value="gh"):
            runner = BounceRunner(config, mock_adapter)
        mock_adapter.get_card_comments.return_value = _COMMENTS_WITH_PR

        def _fake(cmd, **kwargs):
            if "update-branch" in cmd:
                return MagicMock(returncode=1, stdout="", stderr="conflict")
            return _gh_view_result("CONFLICTING")

        with patch("subprocess.run", side_effect=_fake), \
             patch("sortafit.runners.bounce.runner_transition"):
            assert runner._check_and_bounce_conflict("TEST-1") == "success"

        assert read_decision(tmp_path, "TEST-1", "pre-pr") is None
        assert read_decision(tmp_path, "TEST-1", "pre-merge") is None


class TestBounceMarksCardStarted:
    def test_pickup_notice_precedes_bounce_notice(self, mock_adapter, tmp_path):
        config = _make_config(sorta_root=str(tmp_path))
        with patch("sortafit.runners.bounce.find_gh", return_value="gh"):
            runner = BounceRunner(config, mock_adapter)
        _setup_bounceable_card(mock_adapter)
        order = []

        with patch("sortafit.runners.bounce.check_pr_review_state", return_value=True), \
             patch("subprocess.run", return_value=MagicMock(returncode=0, stdout="fix")), \
             patch.object(runner, "_mark_card_started",
                          side_effect=lambda key=None: order.append("started")), \
             patch("sortafit.notifications.notify",
                   side_effect=lambda cfg, event, **kw: order.append(event)), \
             patch("sortafit.runner_lib.runner_transition"):
            assert runner.process_card("TEST-1") == "success"

        assert order.index("started") < order.index("card_bounced")


class TestRetryMarkerSurvivesTruncation:
    """Re-review: Jira truncates oversized comments from the end, which cut
    off the retry marker appended after a long embedded review, so smart
    retry silently fell back to the plain code prompt."""

    def _bounce(self, tmp_path, review_body):
        config = _make_config(event_logging="on", sorta_root=str(tmp_path))
        (tmp_path / ".sorta").mkdir(exist_ok=True)
        adapter = MagicMock()
        adapter.get_card_title.return_value = "Card"
        adapter.get_card_comments.return_value = format_thread([
            "PR opened: https://github.com/o/r/pull/1 — Sorta.Fit 2026",
            "Code Review — Changes Requested (https://github.com/o/r/pull/1)\n\n"
            + review_body,
        ])
        with patch("sortafit.runners.bounce.find_gh", return_value="gh"):
            runner = BounceRunner(config, adapter)
        with patch("sortafit.runners.bounce.check_pr_review_state", return_value=False), \
             patch("subprocess.run", return_value=MagicMock(returncode=1, stdout="")), \
             patch("sortafit.runner_lib.runner_transition"):
            assert runner.process_card("TEST-1") == "success"
        return adapter.add_comment.call_args[0][1]

    def test_marker_is_on_the_second_line(self, tmp_path):
        posted = self._bounce(tmp_path, "- **Severity:** Critical\n- **What**: broken\n")
        lines = posted.split("\n")
        assert lines[0].startswith("Bounced by Sorta.Fit")
        assert "sortafit-retry-category:" in lines[1]

    def test_long_review_is_capped(self, tmp_path):
        from sortafit.comment_thread import FEEDBACK_MAX_CHARS
        review = "".join(
            f"### {i}. Issue\n- **Severity:** Warning\n- **What**: {'x' * 120}\n\n"
            for i in range(200)
        )
        posted = self._bounce(tmp_path, review)
        assert len(posted) < FEEDBACK_MAX_CHARS + 1000
        assert "sortafit-retry-category:" in posted.split("\n")[1]
