"""Unit tests for sortafit.notifications.approval -- HITL webhooks."""
from __future__ import annotations

import responses

from sortafit.config import Config
from sortafit.notifications.approval import (
    format_slack_payload,
    format_teams_payload,
    post_approval_request,
)


SLACK_URL = "https://hooks.slack.com/services/T0/B0/test"
TEAMS_URL = "https://outlook.office.com/webhook/abc/IncomingWebhook/x/y"


def _config(**overrides) -> Config:
    cfg = Config(
        board_adapter="jira",
        board_domain="test.atlassian.net",
        board_project_key="TEST",
        target_repo="/tmp/repo",
        sorta_root="/tmp/sorta",
    )
    for k, v in overrides.items():
        setattr(cfg, k, v)
    return cfg


class TestFormatSlackPayload:
    def test_includes_required_fields(self):
        payload = format_slack_payload(
            card_key="TEST-1", card_title="Make it shiny",
            runner_name="code", checkpoint="pre-pr",
            correlation_id="abc12345",
            context_url="https://github.com/org/repo/pull/1",
        )
        text = payload["text"]
        assert "TEST-1" in text
        assert "Make it shiny" in text
        assert "pre-pr" in text
        assert "abc12345" in text
        assert "https://github.com/org/repo/pull/1" in text
        assert "Sorta.Fit-Approve" in text
        assert "Sorta.Fit-Reject" in text
        assert "sortafit approve TEST-1 pre-pr" in text


class TestFormatTeamsPayload:
    def test_payload_shape(self):
        cfg = _config()
        payload = format_teams_payload(
            config=cfg,
            card_key="TEST-1", card_title="Make it shiny",
            runner_name="code", checkpoint="pre-pr",
            correlation_id="abc12345",
            context_url="https://github.com/org/repo/pull/1",
        )
        assert payload["type"] == "message"
        attachments = payload["attachments"]
        assert len(attachments) == 1
        card = attachments[0]["content"]
        assert card["type"] == "AdaptiveCard"
        # Reply-convention block must be present
        text_blocks = [
            b for b in card["body"] if b.get("type") == "TextBlock"
        ]
        assert any("Sorta.Fit-Approve" in b.get("text", "") for b in text_blocks)
        assert any("abc12345" in b.get("text", "") for b in text_blocks)


class TestPostApprovalRequestNoWebhook:
    def test_no_webhooks_returns_empty(self, capsys):
        cfg = _config()  # neither URL set
        notified = post_approval_request(
            cfg, runner_name="code", card_key="TEST-1",
            card_title="Title", checkpoint="pre-pr",
            correlation_id="abc",
        )
        assert notified == []
        err = capsys.readouterr().err
        assert "no chat webhook" in err.lower()


class TestPostApprovalRequestSlackOnly:
    @responses.activate
    def test_slack_only(self):
        responses.add(responses.POST, SLACK_URL, status=200)
        cfg = _config(slack_webhook_url=SLACK_URL)
        notified = post_approval_request(
            cfg, runner_name="code", card_key="TEST-1",
            card_title="Title", checkpoint="pre-pr",
            correlation_id="abc",
        )
        assert notified == ["slack"]
        # Verify payload was sent to the slack URL
        assert len(responses.calls) == 1
        body = responses.calls[0].request.body
        assert b"TEST-1" in body
        assert b"abc" in body

    @responses.activate
    def test_slack_5xx_does_not_raise(self, capsys):
        responses.add(responses.POST, SLACK_URL, status=500)
        cfg = _config(slack_webhook_url=SLACK_URL)
        notified = post_approval_request(
            cfg, runner_name="code", card_key="TEST-1",
            card_title="Title", checkpoint="pre-pr",
            correlation_id="abc",
        )
        assert notified == []
        err = capsys.readouterr().err
        assert "500" in err

    @responses.activate
    def test_slack_network_error_does_not_raise(self, capsys):
        import requests as _r
        responses.add(
            responses.POST, SLACK_URL,
            body=_r.exceptions.ConnectionError("boom"),
        )
        cfg = _config(slack_webhook_url=SLACK_URL)
        notified = post_approval_request(
            cfg, runner_name="code", card_key="TEST-1",
            card_title="Title", checkpoint="pre-pr",
            correlation_id="abc",
        )
        assert notified == []
        err = capsys.readouterr().err
        assert "approval webhook failed" in err.lower()


class TestPostApprovalRequestTeamsOnly:
    @responses.activate
    def test_teams_only(self):
        responses.add(responses.POST, TEAMS_URL, status=200)
        cfg = _config(teams_webhook_url=TEAMS_URL)
        notified = post_approval_request(
            cfg, runner_name="code", card_key="TEST-1",
            card_title="Title", checkpoint="pre-pr",
            correlation_id="abc",
        )
        assert notified == ["teams"]


class TestPostApprovalRequestBoth:
    @responses.activate
    def test_both_configured(self):
        responses.add(responses.POST, SLACK_URL, status=200)
        responses.add(responses.POST, TEAMS_URL, status=200)
        cfg = _config(
            slack_webhook_url=SLACK_URL,
            teams_webhook_url=TEAMS_URL,
        )
        notified = post_approval_request(
            cfg, runner_name="code", card_key="TEST-1",
            card_title="Title", checkpoint="pre-pr",
            correlation_id="abc",
        )
        assert "slack" in notified
        assert "teams" in notified

    @responses.activate
    def test_one_failure_does_not_block_other(self):
        responses.add(responses.POST, SLACK_URL, status=500)
        responses.add(responses.POST, TEAMS_URL, status=200)
        cfg = _config(
            slack_webhook_url=SLACK_URL,
            teams_webhook_url=TEAMS_URL,
        )
        notified = post_approval_request(
            cfg, runner_name="code", card_key="TEST-1",
            card_title="Title", checkpoint="pre-pr",
            correlation_id="abc",
        )
        assert notified == ["teams"]


class TestApprovalCodeInPayloads:
    def test_slack_reply_lines_quote_the_approval_code(self):
        payload = format_slack_payload(
            card_key="TEST-1", card_title="t",
            runner_name="code", checkpoint="pre-pr",
            correlation_id="TEST-1-pre-pr-abc", approval_code="f00dfeed12345678",
        )
        text = payload["text"]
        assert "Sorta.Fit-Approve: f00dfeed12345678" in text
        assert "Sorta.Fit-Reject: f00dfeed12345678" in text
        # The public correlation id is shown, but never as an approval line.
        assert "Sorta.Fit-Approve: TEST-1-pre-pr-abc" not in text

    def test_teams_reply_lines_quote_the_approval_code(self):
        payload = format_teams_payload(
            config=_config(),
            card_key="TEST-1", card_title="t",
            runner_name="code", checkpoint="pre-pr",
            correlation_id="TEST-1-pre-pr-abc", approval_code="f00dfeed12345678",
        )
        blocks = payload["attachments"][0]["content"]["body"]
        text = " ".join(b.get("text", "") for b in blocks if b.get("type") == "TextBlock")
        assert "Sorta.Fit-Approve: f00dfeed12345678" in text

    @responses.activate
    def test_post_passes_code_through(self):
        responses.add(responses.POST, SLACK_URL, status=200)
        cfg = _config(slack_webhook_url=SLACK_URL)
        post_approval_request(
            cfg, runner_name="code", card_key="TEST-1", card_title="t",
            checkpoint="pre-pr", correlation_id="corr",
            approval_code="f00dfeed12345678",
        )
        import json
        body = json.loads(responses.calls[0].request.body)
        assert "f00dfeed12345678" in body["text"]


class TestSlackEscaping:
    def test_card_title_is_escaped(self):
        payload = format_slack_payload(
            card_key="TEST-1",
            card_title="Ping <!channel> & see <https://evil.example|docs>",
            runner_name="code", checkpoint="pre-pr",
            correlation_id="corr", approval_code="code",
        )
        text = payload["text"]
        assert "<!channel>" not in text
        assert "<https://evil.example|docs>" not in text
        assert "&lt;!channel&gt;" in text
        assert "&amp;" in text

    def test_card_key_is_escaped(self):
        payload = format_slack_payload(
            card_key="<!here>", card_title="t",
            runner_name="code", checkpoint="pre-pr",
            correlation_id="corr", approval_code="code",
        )
        assert "<!here>" not in payload["text"]
