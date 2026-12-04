"""Integration tests for the bounce→classify→route flow."""
import json
from unittest.mock import MagicMock, patch

from sortafit.config import Config
from sortafit.runners.bounce import BounceRunner


def _make_config(tmp_path, **overrides):
    defaults = dict(
        board_adapter="jira",
        board_domain="test.atlassian.net",
        board_api_token="test-token-do-not-use",
        board_project_key="TEST",
        target_repo="/tmp/repo",
        sorta_root=str(tmp_path),
        runner_bounce_from="10109",
        runner_bounce_to="10110",
        runner_bounce_to_architect="10071",
        max_bounces=3,
        runner_bounce_escalate="",
        max_cards_bounce=10,
        event_logging="on",
    )
    defaults.update(overrides)
    return Config(**defaults)


def _gh_stub(review_body, reviewed_oid="c2", head_oid="c2"):
    """``subprocess.run`` stand-in answering each gh call with its own shape.

    A single catch-all ``return_value`` (the review markdown for *every*
    call) only passed because ``json.loads`` failed inside
    ``_has_commits_after_last_review``. Answer that call with real JSON --
    the last CHANGES_REQUESTED review was on the PR's current HEAD, i.e. no
    rework since -- and the review-body query with the review text.
    """
    def _run(cmd, *args, **kwargs):
        argv = [str(c) for c in cmd] if isinstance(cmd, list) else [str(cmd)]
        if "reviews,commits" in argv:
            payload = {
                "reviews": [{"state": "CHANGES_REQUESTED",
                             "commit": {"oid": reviewed_oid}}],
                "commits": [{"oid": "c1"}, {"oid": head_oid}],
            }
            return MagicMock(returncode=0, stdout=json.dumps(payload), stderr="")
        if "--jq" in argv and any("CHANGES_REQUESTED" in a for a in argv):
            return MagicMock(returncode=0, stdout=review_body, stderr="")
        return MagicMock(returncode=0, stdout="", stderr="")
    return _run


def _make_adapter():
    adapter = MagicMock()
    adapter.get_cards_in_status.return_value = []
    return adapter


class TestBounceClassifyRouteFlow:
    """Integration test: full bounce→classify→route for distinct categories."""

    def test_style_rejection_bounces_to_code_lane(self, tmp_path):
        """Style-only review rejection → card routes to runner_bounce_to (code lane)."""
        (tmp_path / ".sorta").mkdir(exist_ok=True)

        adapter = _make_adapter()
        adapter.get_card_title.return_value = "Style Issue Card"
        adapter.get_card_comments.return_value = (
            "PR opened: https://github.com/o/r/pull/42\n"
        )

        config = _make_config(tmp_path)

        review_body = (
            "## Code Review\n\n"
            "### 1. Inconsistent naming\n"
            "- **File and line**: src/foo.py line 10\n"
            "- **Severity**: Warning\n"
            "- **What**: Variable naming doesn't follow project conventions\n"
            "- **Fix**: Rename `myVar` to `my_var`\n\n"
            "### 2. Unused import\n"
            "- **File and line**: src/foo.py line 1\n"
            "- **Severity**: Warning\n"
            "- **What**: Import `os` is unused\n"
            "- **Fix**: Remove the unused import\n"
        )

        with patch("sortafit.runners.bounce.find_gh", return_value="gh"), \
             patch("sortafit.runners.bounce.check_pr_review_state", return_value=True), \
             patch("subprocess.run") as mock_run, \
             patch("sortafit.runners.bounce.runner_transition") as mock_bounce_rt, \
             patch("sortafit.runner_lib.runner_transition") as mock_base_rt:
            mock_run.side_effect = _gh_stub(review_body)
            runner = BounceRunner(config, adapter)
            result = runner.process_card("TEST-10")

        assert result == "success"
        mock_bounce_rt.assert_not_called()
        mock_base_rt.assert_called_once()
        call_args = mock_base_rt.call_args
        assert call_args[0][1] == "10110"
        assert call_args[0][2] == "bounced"

        comment_text = adapter.add_comment.call_args[0][1]
        assert "Review Rejection Style" in comment_text

        events_file = tmp_path / ".sorta" / "events.jsonl"
        lines = events_file.read_text().strip().split("\n")
        bounce_events = [
            json.loads(l) for l in lines
            if json.loads(l)["event"] == "bounce_triggered"
        ]
        assert bounce_events[0]["data"]["failure_category"] == "review_rejection_style"

    def test_logic_rejection_bounces_to_architect_lane(self, tmp_path):
        """Logic-level review rejection → card routes to runner_bounce_to_architect."""
        (tmp_path / ".sorta").mkdir(exist_ok=True)

        adapter = _make_adapter()
        adapter.get_card_title.return_value = "Logic Issue Card"
        adapter.get_card_comments.return_value = (
            "PR opened: https://github.com/o/r/pull/99\n"
        )

        config = _make_config(tmp_path)

        review_body = (
            "## Code Review\n\n"
            "### 1. Missing edge case\n"
            "- **File and line**: src/handler.py line 55\n"
            "- **Severity**: Critical\n"
            "- **What**: The handler does not validate null input, causing incorrect behavior\n"
            "- **Fix**: Add null validation before processing\n\n"
            "### 2. Security vulnerability\n"
            "- **File and line**: src/db.py line 22\n"
            "- **Severity**: Critical\n"
            "- **What**: SQL injection vulnerability in query builder\n"
            "- **Fix**: Use parameterized queries\n"
        )

        with patch("sortafit.runners.bounce.find_gh", return_value="gh"), \
             patch("sortafit.runners.bounce.check_pr_review_state", return_value=True), \
             patch("subprocess.run") as mock_run, \
             patch("sortafit.runners.bounce.runner_transition") as mock_transition:
            mock_run.side_effect = _gh_stub(review_body)
            runner = BounceRunner(config, adapter)
            result = runner.process_card("TEST-20")

        assert result == "success"
        mock_transition.assert_called_once()
        call_args = mock_transition.call_args
        assert call_args[0][1] == "10071"
        assert call_args[0][2] == "bounced-to-architect"

        comment_text = adapter.add_comment.call_args[0][1]
        assert "Review Rejection Logic" in comment_text

        events_file = tmp_path / ".sorta" / "events.jsonl"
        lines = events_file.read_text().strip().split("\n")
        bounce_events = [
            json.loads(l) for l in lines
            if json.loads(l)["event"] == "bounce_triggered"
        ]
        assert bounce_events[0]["data"]["failure_category"] == "review_rejection_logic"

    def test_rework_after_review_is_not_bounced(self, tmp_path):
        """New commits after the CHANGES_REQUESTED review mean the PR needs
        re-review, not another bounce. Only reachable when the reviews/commits
        JSON actually parses."""
        (tmp_path / ".sorta").mkdir(exist_ok=True)
        adapter = _make_adapter()
        adapter.get_card_title.return_value = "Reworked Card"
        adapter.get_card_comments.return_value = (
            "PR opened: https://github.com/o/r/pull/7\n"
        )
        config = _make_config(tmp_path)

        with patch("sortafit.runners.bounce.find_gh", return_value="gh"), \
             patch("sortafit.runners.bounce.check_pr_review_state", return_value=True), \
             patch("subprocess.run") as mock_run, \
             patch("sortafit.runners.bounce.runner_transition") as mock_transition:
            mock_run.side_effect = _gh_stub("- **Severity**: Critical\n",
                                            reviewed_oid="c1", head_oid="c2")
            runner = BounceRunner(config, adapter)
            result = runner.process_card("TEST-30")

        assert result == "skipped"
        mock_transition.assert_not_called()
        adapter.add_comment.assert_not_called()
