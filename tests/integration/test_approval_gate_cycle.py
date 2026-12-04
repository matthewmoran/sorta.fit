"""Integration test for the HITL approval gate across two polling cycles.

Cycle 1: card hits the merge runner with a configured ``merge:pre-merge``
gate, no decision exists yet → a webhook is posted, a pending record is
written, and the card returns ``"skipped"``.

Between cycles: an operator records an ``approved`` decision via the
approval store (mirroring what ``sortafit approve`` would do).

Cycle 2: same card, same runner — gate now reads the recorded decision
and returns ``"approved"``, so the merge proceeds. Dry-run is kept off
across both cycles so the test genuinely exercises the persisted-
decision read path; the underlying ``gh pr merge`` invocation is
stubbed at the ``subprocess.run`` boundary instead.
"""
from __future__ import annotations

from unittest.mock import MagicMock, patch

import responses

from sortafit.approval_store import read_decision, record_decision
from sortafit.comment_thread import format_thread
from sortafit.config import Config
from sortafit.runners.merge import MergeRunner


SLACK_URL = "https://hooks.slack.com/services/T0/B0/test"
PR_THREAD = format_thread([
    "PR opened: https://github.com/o/r/pull/9 — Sorta.Fit 2026-01-01 10:00",
])


def _config(tmp_path) -> Config:
    cfg = Config(
        board_adapter="jira",
        board_domain="test.atlassian.net",
        board_project_key="TEST",
        target_repo=str(tmp_path),
        sorta_root=str(tmp_path),
        merge_strategy="merge",
        event_logging="on",
        approval_gates={"merge": ["pre-merge"]},
        slack_webhook_url=SLACK_URL,
        runner_merge_from="10036",
        runner_merge_to="10037",
        adapter_transitions={"TRANSITION_TO_10037": "5"},
    )
    (tmp_path / ".sorta").mkdir(exist_ok=True)
    return cfg


class TestApprovalGateAcrossCycles:
    @responses.activate
    @patch("sortafit.runners.merge.find_gh", return_value="gh")
    def test_pending_then_approved_lets_merge_proceed(
        self, mock_find_gh, tmp_path,
    ):
        responses.add(responses.POST, SLACK_URL, status=200)
        cfg = _config(tmp_path)
        adapter = MagicMock()
        adapter.get_card_title.return_value = "TitleA"
        adapter.get_card_comments.return_value = PR_THREAD
        runner = MergeRunner(cfg, adapter)

        # Cycle 1: gate posts the webhook, writes a pending record, and
        # the runner returns ``"skipped"``.
        with patch("sortafit.runners.merge.check_pr_review_state", return_value=True):
            outcome = runner.process_card("TEST-1")
        assert outcome == "skipped"

        # The webhook must have been called and a pending record written.
        assert len(responses.calls) == 1
        record = read_decision(tmp_path, "TEST-1", "pre-merge")
        assert record is not None
        assert record.status == "pending"
        correlation = record.correlation_id

        # Operator approves.
        record_decision(
            tmp_path, "TEST-1", "pre-merge",
            status="approved", decided_by="ops",
            correlation_id=correlation, runner_name="merge",
        )

        # Cycle 2: keep ``dry_run=False`` so we genuinely exercise the
        # persisted-decision read path. Stub ``subprocess.run`` so the
        # merge command never shells out to ``gh``, and stub ``notify``
        # so the unrelated post-merge ``card_completed`` Slack post
        # doesn't fold into the approval webhook call count.
        adapter.add_comment.reset_mock()
        merge_result = MagicMock(returncode=0, stdout="", stderr="")
        with patch("sortafit.runners.merge.check_pr_review_state", return_value=True), \
             patch("sortafit.runners.merge.subprocess.run", return_value=merge_result), \
             patch("sortafit.notifications.notify"):
            outcome = runner.process_card("TEST-1")
        assert outcome == "success"
        # Webhook count unchanged — we did not re-post the approval request.
        assert len(responses.calls) == 1
        # Approvals are single-use: the record is gone once the merge ran.
        assert read_decision(tmp_path, "TEST-1", "pre-merge") is None

    @responses.activate
    @patch("sortafit.runners.merge.find_gh", return_value="gh")
    def test_pending_then_rejected_blocks_merge(
        self, mock_find_gh, tmp_path,
    ):
        responses.add(responses.POST, SLACK_URL, status=200)
        cfg = _config(tmp_path)
        adapter = MagicMock()
        adapter.get_card_title.return_value = "TitleA"
        adapter.get_card_comments.return_value = PR_THREAD
        runner = MergeRunner(cfg, adapter)

        with patch("sortafit.runners.merge.check_pr_review_state", return_value=True):
            outcome = runner.process_card("TEST-1")
        assert outcome == "skipped"

        record = read_decision(tmp_path, "TEST-1", "pre-merge")
        assert record is not None

        record_decision(
            tmp_path, "TEST-1", "pre-merge",
            status="rejected", reason="defer",
            correlation_id=record.correlation_id, runner_name="merge",
        )

        adapter.add_comment.reset_mock()
        with patch("sortafit.runners.merge.check_pr_review_state", return_value=True):
            outcome = runner.process_card("TEST-1")
        assert outcome == "failed"
        # The gate explanatory comment must appear on the card.
        comments_posted = [
            call.args[1] for call in adapter.add_comment.call_args_list
        ]
        assert any("rejected" in c.lower() for c in comments_posted)

        # Cycle 3: the rejection was already notified -- the card waits
        # quietly ("skipped": no repeated comment, failed event or pickup
        # notice) until a human replies.
        adapter.add_comment.reset_mock()
        with patch("sortafit.runners.merge.check_pr_review_state", return_value=True):
            outcome = runner.process_card("TEST-1")
        assert outcome == "skipped"
        adapter.add_comment.assert_not_called()


class TestCardCommentApprovalNeedsChatCode:
    """Bug 3d end to end: the card only ever shows a notice; an approval
    reply must quote the secret code that went to chat."""

    @responses.activate
    @patch("sortafit.runners.merge.find_gh", return_value="gh")
    def test_reply_with_chat_code_approves_but_public_id_does_not(
        self, mock_find_gh, tmp_path,
    ):
        import json

        responses.add(responses.POST, SLACK_URL, status=200)
        cfg = _config(tmp_path)
        adapter = MagicMock()
        adapter.get_card_title.return_value = "TitleA"
        thread = ["PR opened: https://github.com/o/r/pull/9 — Sorta.Fit 2026-01-01 10:00"]
        adapter.get_card_comments.side_effect = (
            lambda key, for_prompt=False: format_thread(thread, for_prompt=for_prompt)
        )
        runner = MergeRunner(cfg, adapter)

        with patch("sortafit.runners.merge.check_pr_review_state", return_value=True):
            assert runner.process_card("TEST-1") == "skipped"

        record = read_decision(tmp_path, "TEST-1", "pre-merge")
        slack_text = json.loads(responses.calls[0].request.body)["text"]
        card_notice = adapter.add_comment.call_args[0][1]
        assert record.approval_code in slack_text
        assert record.approval_code not in card_notice

        # Someone who can only see the card quotes the public request id.
        thread.append(card_notice)
        thread.append(f"Sorta.Fit-Approve: {record.correlation_id}")
        with patch("sortafit.runners.merge.check_pr_review_state", return_value=True):
            assert runner.process_card("TEST-1") == "skipped"

        # The approver who saw the chat message quotes the secret code.
        thread.append(f"Sorta.Fit-Approve: {record.approval_code}")
        merge_result = MagicMock(returncode=0, stdout="", stderr="")
        with patch("sortafit.runners.merge.check_pr_review_state", return_value=True), \
             patch("sortafit.runners.merge.subprocess.run", return_value=merge_result), \
             patch("sortafit.notifications.notify"):
            assert runner.process_card("TEST-1") == "success"
