"""Unit tests for sortafit.approval_gate -- HITL gate logic."""
from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

import pytest

from sortafit.approval_gate import (
    APPROVED,
    DISABLED,
    PENDING,
    REJECTED,
    check_gate,
)
from sortafit.approval_store import read_decision, record_path, write_request
from sortafit.config import Config


SLACK_URL = "https://hooks.slack.com/services/T0/B0/test"


def _config(tmp_path, **overrides) -> Config:
    cfg = Config(
        board_adapter="jira",
        board_domain="test.atlassian.net",
        board_project_key="TEST",
        target_repo=str(tmp_path),
        sorta_root=str(tmp_path),
        approval_gates={"code": ["pre-pr"], "merge": ["pre-merge"]},
    )
    (tmp_path / ".sorta").mkdir(exist_ok=True)
    for k, v in overrides.items():
        setattr(cfg, k, v)
    return cfg


def _adapter(comments: str = "") -> MagicMock:
    adapter = MagicMock()
    adapter.get_card_comments.return_value = comments
    adapter.get_card_title.return_value = "Some card"
    return adapter


class TestGateDisabled:
    def test_disabled_when_runner_not_in_config(self, tmp_path):
        cfg = _config(tmp_path, approval_gates={"code": ["pre-pr"]})
        result = check_gate(
            cfg, _adapter(),
            runner_name="merge", card_key="TEST-1", checkpoint="pre-merge",
        )
        assert result == DISABLED

    def test_disabled_when_checkpoint_not_in_runner_list(self, tmp_path):
        cfg = _config(tmp_path, approval_gates={"code": ["other"]})
        result = check_gate(
            cfg, _adapter(),
            runner_name="code", card_key="TEST-1", checkpoint="pre-pr",
        )
        assert result == DISABLED


class TestFirstEncounter:
    def test_first_encounter_returns_pending_and_persists(self, tmp_path):
        cfg = _config(tmp_path, slack_webhook_url=SLACK_URL)
        adapter = _adapter()
        with patch(
            "sortafit.approval_gate.post_approval_request",
            return_value=["slack"],
        ) as mock_post:
            result = check_gate(
                cfg, adapter,
                runner_name="code", card_key="TEST-1",
                checkpoint="pre-pr",
            )
        assert result == PENDING
        mock_post.assert_called_once()
        record = read_decision(tmp_path, "TEST-1", "pre-pr")
        assert record is not None
        assert record.status == PENDING
        assert record.correlation_id

    def test_first_encounter_logs_approval_requested_event(self, tmp_path):
        cfg = _config(tmp_path, slack_webhook_url=SLACK_URL)
        adapter = _adapter()
        with patch(
            "sortafit.approval_gate.post_approval_request",
            return_value=["slack"],
        ):
            check_gate(
                cfg, adapter,
                runner_name="code", card_key="TEST-1",
                checkpoint="pre-pr",
            )
        events_file = tmp_path / ".sorta" / "events.jsonl"
        assert events_file.exists()
        entries = [
            json.loads(line)
            for line in events_file.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        approval_events = [e for e in entries if e["event"] == "approval_requested"]
        assert approval_events
        assert approval_events[0]["data"]["card_key"] == "TEST-1"
        assert approval_events[0]["data"]["checkpoint"] == "pre-pr"

    def test_first_encounter_posts_card_comment(self, tmp_path):
        cfg = _config(tmp_path, slack_webhook_url=SLACK_URL)
        adapter = _adapter()
        with patch(
            "sortafit.approval_gate.post_approval_request",
            return_value=["slack"],
        ):
            check_gate(
                cfg, adapter,
                runner_name="code", card_key="TEST-1",
                checkpoint="pre-pr",
            )
        adapter.add_comment.assert_called_once()
        body = adapter.add_comment.call_args[0][1]
        assert "Sorta.Fit-Approve" in body
        assert "Sorta.Fit-Reject" in body


class TestApprovalCodeIsSecret:
    """Anyone who can comment on the card must not be able to approve: the
    secret approval code goes to chat + the runner log, never the card."""

    def test_card_comment_never_contains_the_approval_code(self, tmp_path, capsys):
        cfg = _config(tmp_path, slack_webhook_url=SLACK_URL)
        adapter = _adapter()
        with patch(
            "sortafit.approval_gate.post_approval_request",
            return_value=["slack"],
        ) as mock_post:
            check_gate(
                cfg, adapter,
                runner_name="code", card_key="TEST-1", checkpoint="pre-pr",
            )
        record = read_decision(tmp_path, "TEST-1", "pre-pr")
        assert record.approval_code
        assert record.approval_code != record.correlation_id
        assert len(record.approval_code) >= 16
        body = adapter.add_comment.call_args[0][1]
        assert record.approval_code not in body
        # The secret is delivered to the chat backend...
        assert mock_post.call_args.kwargs["approval_code"] == record.approval_code
        # ...and printed to the runner log.
        out = capsys.readouterr()
        assert record.approval_code in (out.out + out.err)

    def test_code_not_in_events(self, tmp_path):
        cfg = _config(tmp_path, slack_webhook_url=SLACK_URL)
        with patch(
            "sortafit.approval_gate.post_approval_request",
            return_value=["slack"],
        ):
            check_gate(
                cfg, _adapter(),
                runner_name="code", card_key="TEST-1", checkpoint="pre-pr",
            )
        record = read_decision(tmp_path, "TEST-1", "pre-pr")
        events = (tmp_path / ".sorta" / "events.jsonl").read_text(encoding="utf-8")
        assert record.approval_code not in events

    def test_no_webhook_comment_points_to_cli(self, tmp_path):
        cfg = _config(tmp_path)  # no chat backend
        adapter = _adapter()
        check_gate(
            cfg, adapter,
            runner_name="code", card_key="TEST-1", checkpoint="pre-pr",
        )
        body = adapter.add_comment.call_args[0][1]
        assert "sortafit approve TEST-1 pre-pr" in body
        record = read_decision(tmp_path, "TEST-1", "pre-pr")
        assert record.approval_code not in body

    def test_quoting_the_public_correlation_id_does_not_approve(self, tmp_path):
        cfg = _config(tmp_path)
        _pending(tmp_path)
        adapter = _adapter(comments="Sorta.Fit-Approve: abc12345")
        result = check_gate(
            cfg, adapter,
            runner_name="code", card_key="TEST-1", checkpoint="pre-pr",
        )
        assert result == PENDING

    def test_legacy_record_without_code_ignores_card_comments(self, tmp_path):
        cfg = _config(tmp_path)
        write_request(
            tmp_path, "TEST-1", "pre-pr",
            runner_name="code", correlation_id="abc12345",
        )
        adapter = _adapter(comments="Sorta.Fit-Approve: abc12345")
        result = check_gate(
            cfg, adapter,
            runner_name="code", card_key="TEST-1", checkpoint="pre-pr",
        )
        assert result == PENDING


class TestHeadShaPinning:
    """A request is pinned to the commit that was shown for approval."""

    def test_first_encounter_records_head_sha_and_context(self, tmp_path):
        cfg = _config(tmp_path)
        check_gate(
            cfg, _adapter(),
            runner_name="code", card_key="TEST-1", checkpoint="pre-pr",
            head_sha="abc123", context={"branch": "claude/TEST-1-x"},
        )
        record = read_decision(tmp_path, "TEST-1", "pre-pr")
        assert record.head_sha == "abc123"
        assert record.context == {"branch": "claude/TEST-1-x"}

    def test_approval_for_other_sha_becomes_new_request(self, tmp_path):
        cfg = _config(tmp_path)
        _pending(tmp_path, head_sha="old-sha")
        from sortafit.approval_store import record_decision as record_dec
        record_dec(tmp_path, "TEST-1", "pre-pr", status="approved", decided_by="cli")
        adapter = _adapter()
        result = check_gate(
            cfg, adapter,
            runner_name="code", card_key="TEST-1", checkpoint="pre-pr",
            head_sha="new-sha",
        )
        assert result == PENDING
        record = read_decision(tmp_path, "TEST-1", "pre-pr")
        assert record.status == PENDING
        assert record.head_sha == "new-sha"
        assert record.approval_code != "s3cr3t-code"

    def test_approval_for_same_sha_is_approved(self, tmp_path):
        cfg = _config(tmp_path)
        _pending(tmp_path, head_sha="same-sha")
        from sortafit.approval_store import record_decision as record_dec
        record_dec(tmp_path, "TEST-1", "pre-pr", status="approved", decided_by="cli")
        result = check_gate(
            cfg, _adapter(),
            runner_name="code", card_key="TEST-1", checkpoint="pre-pr",
            head_sha="same-sha",
        )
        assert result == APPROVED


class TestHumanReplyAfterRejection:
    def test_detects_reply_after_rejection_notice(self):
        from sortafit.approval_gate import human_replied_after_rejection
        from sortafit.comment_thread import format_thread
        thread = format_thread([
            "Sorta.Fit: pre-pr approval rejected — too risky",
            "--- split the migration into its own PR first",
        ])
        assert human_replied_after_rejection(thread, "pre-pr") is True

    def test_no_reply_after_rejection_notice(self):
        from sortafit.approval_gate import human_replied_after_rejection
        from sortafit.comment_thread import format_thread
        thread = format_thread([
            "--- earlier chatter",
            "Sorta.Fit: pre-pr approval rejected — too risky",
        ])
        assert human_replied_after_rejection(thread, "pre-pr") is False

    def test_other_checkpoint_notice_ignored(self):
        from sortafit.approval_gate import human_replied_after_rejection
        from sortafit.comment_thread import format_thread
        thread = format_thread([
            "Sorta.Fit: pre-merge approval rejected — later",
            "--- reply",
        ])
        assert human_replied_after_rejection(thread, "pre-pr") is False


class TestPendingDoesNotRePost:
    def test_subsequent_pending_does_not_repost(self, tmp_path):
        cfg = _config(tmp_path, slack_webhook_url=SLACK_URL)
        write_request(
            tmp_path, "TEST-1", "pre-pr",
            runner_name="code", correlation_id="abc12345",
        )
        adapter = _adapter()
        with patch(
            "sortafit.approval_gate.post_approval_request",
        ) as mock_post:
            result = check_gate(
                cfg, adapter,
                runner_name="code", card_key="TEST-1",
                checkpoint="pre-pr",
            )
        assert result == PENDING
        mock_post.assert_not_called()


def _pending(tmp_path, code="s3cr3t-code", **kw):
    """Write a pending request carrying a secret approval code."""
    write_request(
        tmp_path, "TEST-1", "pre-pr",
        runner_name="code", correlation_id="abc12345",
        approval_code=code, **kw,
    )


class TestApproveViaComment:
    def test_approve_via_card_comment(self, tmp_path):
        cfg = _config(tmp_path)
        _pending(tmp_path)
        adapter = _adapter(comments="Sorta.Fit-Approve: s3cr3t-code")
        result = check_gate(
            cfg, adapter,
            runner_name="code", card_key="TEST-1",
            checkpoint="pre-pr",
        )
        assert result == APPROVED
        record = read_decision(tmp_path, "TEST-1", "pre-pr")
        assert record.status == APPROVED

    def test_reject_via_card_comment_records_reason(self, tmp_path):
        cfg = _config(tmp_path)
        _pending(tmp_path)
        adapter = _adapter(
            comments="Sorta.Fit-Reject: s3cr3t-code not ready for review",
        )
        result = check_gate(
            cfg, adapter,
            runner_name="code", card_key="TEST-1",
            checkpoint="pre-pr",
        )
        assert result == REJECTED
        record = read_decision(tmp_path, "TEST-1", "pre-pr")
        assert record.status == REJECTED
        assert "not ready" in record.reason

    def test_unrelated_code_stays_pending(self, tmp_path):
        cfg = _config(tmp_path)
        _pending(tmp_path)
        adapter = _adapter(comments="Sorta.Fit-Approve: someone-else")
        result = check_gate(
            cfg, adapter,
            runner_name="code", card_key="TEST-1",
            checkpoint="pre-pr",
        )
        assert result == PENDING

    def test_later_approve_overrides_earlier_reject(self, tmp_path):
        """Approver changes their mind: textually-last decision wins."""
        cfg = _config(tmp_path)
        _pending(tmp_path)
        comments = (
            "Sorta.Fit-Reject: s3cr3t-code wrong call\n"
            "Sorta.Fit-Approve: s3cr3t-code"
        )
        adapter = _adapter(comments=comments)
        result = check_gate(
            cfg, adapter,
            runner_name="code", card_key="TEST-1",
            checkpoint="pre-pr",
        )
        assert result == APPROVED

    def test_later_reject_overrides_earlier_approve(self, tmp_path):
        """Mirror case: a later reject overrides an earlier approve."""
        cfg = _config(tmp_path)
        _pending(tmp_path)
        comments = (
            "Sorta.Fit-Approve: s3cr3t-code\n"
            "Sorta.Fit-Reject: s3cr3t-code actually no"
        )
        adapter = _adapter(comments=comments)
        result = check_gate(
            cfg, adapter,
            runner_name="code", card_key="TEST-1",
            checkpoint="pre-pr",
        )
        assert result == REJECTED
        record = read_decision(tmp_path, "TEST-1", "pre-pr")
        assert "actually no" in record.reason


class TestPersistedDecision:
    def test_already_approved_returns_approved(self, tmp_path):
        cfg = _config(tmp_path)
        from sortafit.approval_store import record_decision as record_dec
        record_dec(
            tmp_path, "TEST-1", "pre-pr",
            status="approved", decided_by="cli",
            runner_name="code", correlation_id="abc",
        )
        adapter = _adapter()
        result = check_gate(
            cfg, adapter,
            runner_name="code", card_key="TEST-1",
            checkpoint="pre-pr",
        )
        assert result == APPROVED
        # Should not need to scan comments for an already-decided record.
        adapter.get_card_comments.assert_not_called()

    def test_already_rejected_returns_rejected_and_comments(self, tmp_path):
        cfg = _config(tmp_path)
        from sortafit.approval_store import record_decision as record_dec
        record_dec(
            tmp_path, "TEST-1", "pre-pr",
            status="rejected", reason="not now",
            runner_name="code", correlation_id="abc",
        )
        adapter = _adapter()
        result = check_gate(
            cfg, adapter,
            runner_name="code", card_key="TEST-1",
            checkpoint="pre-pr",
        )
        assert result == REJECTED
        adapter.add_comment.assert_called_once()
        body = adapter.add_comment.call_args[0][1]
        assert "rejected" in body.lower()
        assert "not now" in body

    def test_rejected_record_only_comments_once_across_cycles(self, tmp_path):
        """A persisted rejected record must NOT spam the card with the
        same explanatory comment on every polling cycle. After the first
        observation we mark the record as ``notified=True`` so subsequent
        cycles return ``"rejected"`` without re-commenting or re-emitting
        the ``approval_rejected`` event.
        """
        import json
        cfg = _config(tmp_path)
        from sortafit.approval_store import record_decision as record_dec
        record_dec(
            tmp_path, "TEST-1", "pre-pr",
            status="rejected", reason="not now",
            runner_name="code", correlation_id="abc",
        )
        adapter = _adapter()

        # Cycle 1: comment posted, event emitted, record marked notified.
        result1 = check_gate(
            cfg, adapter,
            runner_name="code", card_key="TEST-1", checkpoint="pre-pr",
        )
        # Cycle 2: same record on disk — must be a no-op for both side effects.
        result2 = check_gate(
            cfg, adapter,
            runner_name="code", card_key="TEST-1", checkpoint="pre-pr",
        )
        # Cycle 3: still no extra comment, still no extra event.
        result3 = check_gate(
            cfg, adapter,
            runner_name="code", card_key="TEST-1", checkpoint="pre-pr",
        )

        assert result1 == REJECTED
        assert result2 == REJECTED
        assert result3 == REJECTED
        # Comment posted exactly once across all three cycles.
        assert adapter.add_comment.call_count == 1

        events_file = tmp_path / ".sorta" / "events.jsonl"
        entries = [
            json.loads(line)
            for line in events_file.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        rejected_events = [
            e for e in entries if e["event"] == "approval_rejected"
        ]
        assert len(rejected_events) == 1


class TestDryRun:
    def test_dry_run_returns_approved_without_posting(self, tmp_path):
        cfg = _config(tmp_path, slack_webhook_url=SLACK_URL, dry_run=True)
        adapter = _adapter()
        with patch(
            "sortafit.approval_gate.post_approval_request",
        ) as mock_post:
            result = check_gate(
                cfg, adapter,
                runner_name="code", card_key="TEST-1",
                checkpoint="pre-pr",
            )
        assert result == APPROVED
        mock_post.assert_not_called()
        # No persisted record either — dry run should not pollute disk state
        assert not record_path(tmp_path, "TEST-1", "pre-pr").exists()

    def test_dry_run_writes_dry_run_log(self, tmp_path):
        cfg = _config(tmp_path, dry_run=True)
        adapter = _adapter()
        result = check_gate(
            cfg, adapter,
            runner_name="code", card_key="TEST-1",
            checkpoint="pre-pr",
        )
        assert result == APPROVED
        report = tmp_path / ".sorta" / "dry-run-report.jsonl"
        assert report.exists()
        lines = [
            json.loads(l)
            for l in report.read_text(encoding="utf-8").splitlines()
            if l.strip()
        ]
        assert any(
            entry.get("action") == "approval_request"
            for entry in lines
        )


class TestNoWebhookFallback:
    def test_no_webhook_still_returns_pending(self, tmp_path):
        cfg = _config(tmp_path)  # no slack/teams URL
        adapter = _adapter()
        result = check_gate(
            cfg, adapter,
            runner_name="code", card_key="TEST-1",
            checkpoint="pre-pr",
        )
        assert result == PENDING
        record = read_decision(tmp_path, "TEST-1", "pre-pr")
        assert record is not None
        assert record.status == PENDING
        # Card comment is the only path forward — must be posted
        adapter.add_comment.assert_called_once()


class TestLegacyPendingRequestWarning:
    """Item 9: a pending request created before approval codes existed can
    only be decided from the CLI, but its old card notice told people to
    reply with the request id. Warn once (per card/checkpoint) with the
    exact command instead of ignoring those replies silently."""

    @pytest.fixture(autouse=True)
    def _fresh_warning_state(self):
        from sortafit import approval_gate
        approval_gate._LEGACY_WARNED.clear()
        yield
        approval_gate._LEGACY_WARNED.clear()

    def _legacy(self, tmp_path, card="TEST-1", checkpoint="pre-pr"):
        write_request(
            tmp_path, card, checkpoint,
            runner_name="code", correlation_id=f"{card}-{checkpoint}-abc12345",
        )

    def test_warns_once_with_the_cli_command(self, tmp_path):
        cfg = _config(tmp_path)
        self._legacy(tmp_path)
        adapter = _adapter(comments="Sorta.Fit-Approve: TEST-1-pre-pr-abc12345")
        with patch("sortafit.approval_gate.log_warn") as mock_warn:
            for _ in range(3):
                assert check_gate(
                    cfg, adapter,
                    runner_name="code", card_key="TEST-1", checkpoint="pre-pr",
                ) == PENDING
        warnings = [c.args[0] for c in mock_warn.call_args_list]
        assert len(warnings) == 1
        assert "sortafit approve TEST-1 pre-pr" in warnings[0]
        assert "sortafit reject TEST-1 pre-pr" in warnings[0]
        # Nothing is posted on the card for it.
        adapter.add_comment.assert_not_called()

    def test_each_card_and_checkpoint_warns_separately(self, tmp_path):
        cfg = _config(tmp_path)
        self._legacy(tmp_path, "TEST-1", "pre-pr")
        self._legacy(tmp_path, "TEST-2", "pre-merge")
        with patch("sortafit.approval_gate.log_warn") as mock_warn:
            check_gate(cfg, _adapter(), runner_name="code",
                       card_key="TEST-1", checkpoint="pre-pr")
            check_gate(cfg, _adapter(), runner_name="merge",
                       card_key="TEST-2", checkpoint="pre-merge")
            check_gate(cfg, _adapter(), runner_name="code",
                       card_key="TEST-1", checkpoint="pre-pr")
        warnings = [c.args[0] for c in mock_warn.call_args_list]
        assert len(warnings) == 2
        assert any("sortafit approve TEST-2 pre-merge" in w for w in warnings)

    def test_requests_with_a_code_do_not_warn(self, tmp_path):
        cfg = _config(tmp_path)
        write_request(
            tmp_path, "TEST-1", "pre-pr", runner_name="code",
            correlation_id="c", approval_code="s3cr3t-code",
        )
        with patch("sortafit.approval_gate.log_warn") as mock_warn:
            check_gate(cfg, _adapter(), runner_name="code",
                       card_key="TEST-1", checkpoint="pre-pr")
        mock_warn.assert_not_called()
