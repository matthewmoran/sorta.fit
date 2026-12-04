"""Unit tests for sortafit.notifications.slack — webhook backend."""
from __future__ import annotations

import json
from pathlib import Path

import pytest
import requests
import responses

from sortafit.config import Config
from sortafit.notifications.slack import (
    ERROR_MAX,
    TIMEOUT_SECONDS,
    TITLE_MAX,
    _escape,
    _format_payload,
    _truncate,
    notify_slack,
)


def _make_config(tmp_path, *, webhook_url="", dry_run=False, adapter="jira",
                  domain="company.atlassian.net"):
    cfg = Config(
        board_adapter=adapter,
        board_domain=domain,
        board_project_key="TEST",
        target_repo=str(tmp_path),
        sorta_root=str(tmp_path),
        slack_webhook_url=webhook_url,
        dry_run=dry_run,
    )
    (tmp_path / ".sorta").mkdir(exist_ok=True)
    return cfg


class TestEscape:
    def test_escape_ampersand(self):
        assert _escape("A & B") == "A &amp; B"

    def test_escape_lt_gt(self):
        assert _escape("<tag>") == "&lt;tag&gt;"

    def test_escape_amp_first(self):
        # & must be escaped first so &lt;/&gt; entities don't get double-escaped
        assert _escape("<&>") == "&lt;&amp;&gt;"

    def test_escape_empty(self):
        assert _escape("") == ""

    def test_escape_no_special_chars(self):
        assert _escape("plain text") == "plain text"


class TestTruncate:
    def test_truncate_short(self):
        assert _truncate("hello", 10) == "hello"

    def test_truncate_exact(self):
        assert _truncate("12345", 5) == "12345"

    def test_truncate_long(self):
        assert _truncate("12345abcdef", 7).endswith("…")
        assert len(_truncate("12345abcdef", 7)) == 7

    def test_truncate_empty(self):
        assert _truncate("", 5) == ""


class TestFormatPayload:
    def test_card_picked_up_payload(self, tmp_path):
        cfg = _make_config(tmp_path, webhook_url="https://hooks.slack.com/x")
        payload = _format_payload(cfg, "card_picked_up", {
            "card_key": "PROJ-123", "card_title": "Add login", "runner_name": "code",
        })
        assert "text" in payload
        assert "PROJ-123" in payload["text"]
        assert "Add login" in payload["text"]
        assert "code" in payload["text"]
        # Jira card URL should be embedded
        assert "company.atlassian.net/browse/PROJ-123" in payload["text"]

    def test_pr_opened_includes_url(self, tmp_path):
        cfg = _make_config(tmp_path, webhook_url="https://hooks.slack.com/x")
        payload = _format_payload(cfg, "pr_opened", {
            "card_key": "PROJ-1", "card_title": "Title", "runner_name": "code",
            "pr_url": "https://github.com/acme/repo/pull/42",
        })
        assert "PROJ-1" in payload["text"]
        assert "Title" in payload["text"]
        assert "https://github.com/acme/repo/pull/42" in payload["text"]

    def test_review_posted_includes_verdict(self, tmp_path):
        cfg = _make_config(tmp_path, webhook_url="https://hooks.slack.com/x")
        payload = _format_payload(cfg, "review_posted", {
            "card_key": "PROJ-2", "runner_name": "review",
            "pr_url": "https://github.com/acme/repo/pull/2",
            "verdict": "Approved",
        })
        assert "Approved" in payload["text"]
        assert "PROJ-2" in payload["text"]

    def test_card_bounced_regular(self, tmp_path):
        cfg = _make_config(tmp_path, webhook_url="https://hooks.slack.com/x")
        payload = _format_payload(cfg, "card_bounced", {
            "card_key": "PROJ-3", "card_title": "Bug", "runner_name": "bounce",
            "pr_url": "https://github.com/acme/repo/pull/3",
            "bounce_count": 1, "escalated": False,
        })
        assert "Bounced" in payload["text"]
        assert "PROJ-3" in payload["text"]

    def test_card_bounced_escalated(self, tmp_path):
        cfg = _make_config(tmp_path, webhook_url="https://hooks.slack.com/x")
        payload = _format_payload(cfg, "card_bounced", {
            "card_key": "PROJ-4", "card_title": "Bug", "runner_name": "bounce",
            "pr_url": "https://github.com/acme/repo/pull/4",
            "bounce_count": 3, "escalated": True,
        })
        assert "Escalated" in payload["text"]

    def test_card_completed_includes_strategy(self, tmp_path):
        cfg = _make_config(tmp_path, webhook_url="https://hooks.slack.com/x")
        payload = _format_payload(cfg, "card_completed", {
            "card_key": "PROJ-5", "card_title": "Feature", "runner_name": "merge",
            "pr_url": "https://github.com/acme/repo/pull/5",
            "merge_strategy": "squash",
        })
        assert "Completed" in payload["text"]
        assert "PROJ-5" in payload["text"]
        assert "squash" in payload["text"]

    def test_runner_error_includes_error(self, tmp_path):
        cfg = _make_config(tmp_path, webhook_url="https://hooks.slack.com/x")
        payload = _format_payload(cfg, "runner_error", {
            "runner_name": "code", "card_key": "PROJ-6", "card_title": "",
            "error": "Boom!",
        })
        assert "Runner error" in payload["text"]
        assert "Boom!" in payload["text"]

    def test_long_title_truncated(self, tmp_path):
        cfg = _make_config(tmp_path, webhook_url="https://hooks.slack.com/x")
        long_title = "x" * (TITLE_MAX + 50)
        payload = _format_payload(cfg, "card_picked_up", {
            "card_key": "P-1", "card_title": long_title, "runner_name": "code",
        })
        # Original title length should not appear in full
        assert long_title not in payload["text"]
        assert "…" in payload["text"]

    def test_special_characters_escaped(self, tmp_path):
        cfg = _make_config(tmp_path, webhook_url="https://hooks.slack.com/x")
        payload = _format_payload(cfg, "card_picked_up", {
            "card_key": "P-2", "card_title": "<script>alert(1)</script> & more",
            "runner_name": "code",
        })
        text = payload["text"]
        assert "<script>" not in text
        assert "&lt;script&gt;" in text
        assert "&amp;" in text

    def test_unknown_event_type_safe_fallback(self, tmp_path):
        cfg = _make_config(tmp_path, webhook_url="https://hooks.slack.com/x")
        payload = _format_payload(cfg, "totally_made_up", {
            "card_key": "P-99", "runner_name": "code",
        })
        assert "totally_made_up" in payload["text"]
        assert "P-99" in payload["text"]

    def test_unknown_extra_fields_ignored(self, tmp_path):
        cfg = _make_config(tmp_path, webhook_url="https://hooks.slack.com/x")
        payload = _format_payload(cfg, "card_picked_up", {
            "card_key": "P-1", "card_title": "Title", "runner_name": "code",
            "description": "SECRET CONTENT THAT MUST NOT LEAK",
            "diff": "secret diff",
        })
        # Sensitive-data discipline: extras must be dropped
        assert "SECRET" not in payload["text"]
        assert "secret diff" not in payload["text"]

    def test_non_jira_adapter_no_card_url(self, tmp_path):
        cfg = _make_config(tmp_path, webhook_url="https://hooks.slack.com/x",
                            adapter="linear", domain="api.linear.app")
        payload = _format_payload(cfg, "card_picked_up", {
            "card_key": "ENG-1", "card_title": "Title", "runner_name": "code",
        })
        assert "browse/" not in payload["text"]


class TestNotifySlackHttpBehavior:
    @responses.activate
    def test_no_request_when_url_empty(self, tmp_path):
        cfg = _make_config(tmp_path, webhook_url="")
        notify_slack(cfg, "card_picked_up", card_key="P-1", card_title="X",
                      runner_name="code")
        assert len(responses.calls) == 0

    @responses.activate
    def test_posts_when_url_set(self, tmp_path):
        url = "https://hooks.slack.com/services/T0/B0/xxx"
        responses.add(responses.POST, url, json={"ok": True}, status=200)
        cfg = _make_config(tmp_path, webhook_url=url)
        notify_slack(cfg, "card_picked_up", card_key="P-1", card_title="X",
                      runner_name="code")
        assert len(responses.calls) == 1
        body = json.loads(responses.calls[0].request.body)
        assert "text" in body
        assert "P-1" in body["text"]

    @responses.activate
    def test_trailing_whitespace_url_tolerated(self, tmp_path):
        url = "https://hooks.slack.com/services/T0/B0/xxx"
        responses.add(responses.POST, url, json={"ok": True}, status=200)
        cfg = _make_config(tmp_path, webhook_url=f"  {url}  ")
        notify_slack(cfg, "card_picked_up", card_key="P-1", card_title="X",
                      runner_name="code")
        assert len(responses.calls) == 1

    def test_request_exception_is_swallowed(self, tmp_path, mocker):
        url = "https://hooks.slack.com/services/T0/B0/xxx"
        cfg = _make_config(tmp_path, webhook_url=url)
        mocker.patch(
            "sortafit.notifications.slack.requests.post",
            side_effect=requests.ConnectionError("dns fail"),
        )
        log_warn = mocker.patch("sortafit.notifications.slack.log_warn")
        # Should not raise
        notify_slack(cfg, "card_picked_up", card_key="P-1", card_title="X",
                      runner_name="code")
        assert log_warn.called

    def test_timeout_exception_is_swallowed(self, tmp_path, mocker):
        url = "https://hooks.slack.com/services/T0/B0/xxx"
        cfg = _make_config(tmp_path, webhook_url=url)
        mocker.patch(
            "sortafit.notifications.slack.requests.post",
            side_effect=requests.Timeout("slow"),
        )
        log_warn = mocker.patch("sortafit.notifications.slack.log_warn")
        notify_slack(cfg, "card_picked_up", card_key="P-1", card_title="X",
                      runner_name="code")
        assert log_warn.called

    @responses.activate
    def test_non_2xx_logs_warning_and_does_not_raise(self, tmp_path, mocker):
        url = "https://hooks.slack.com/services/T0/B0/xxx"
        responses.add(responses.POST, url, body="invalid_payload", status=400)
        cfg = _make_config(tmp_path, webhook_url=url)
        log_warn = mocker.patch("sortafit.notifications.slack.log_warn")
        notify_slack(cfg, "card_picked_up", card_key="P-1", card_title="X",
                      runner_name="code")
        assert log_warn.called

    def test_timeout_argument_is_5_seconds(self, tmp_path, mocker):
        url = "https://hooks.slack.com/services/T0/B0/xxx"
        cfg = _make_config(tmp_path, webhook_url=url)
        post = mocker.patch("sortafit.notifications.slack.requests.post")
        post.return_value.status_code = 200
        notify_slack(cfg, "card_picked_up", card_key="P-1", card_title="X",
                      runner_name="code")
        assert post.called
        kwargs = post.call_args.kwargs
        assert kwargs.get("timeout") == TIMEOUT_SECONDS
        assert kwargs["timeout"] == 5


class TestNotifySlackDryRun:
    def test_dry_run_suppresses_http(self, tmp_path, mocker):
        url = "https://hooks.slack.com/services/T0/B0/xxx"
        cfg = _make_config(tmp_path, webhook_url=url, dry_run=True)
        post = mocker.patch("sortafit.notifications.slack.requests.post")
        notify_slack(cfg, "card_picked_up", card_key="P-1", card_title="X",
                      runner_name="code")
        assert not post.called

    def test_dry_run_writes_dry_run_report(self, tmp_path):
        url = "https://hooks.slack.com/services/T0/B0/xxx"
        cfg = _make_config(tmp_path, webhook_url=url, dry_run=True)
        notify_slack(cfg, "card_picked_up", card_key="P-9", card_title="Title",
                      runner_name="code")
        report = Path(tmp_path) / ".sorta" / "dry-run-report.jsonl"
        assert report.exists()
        lines = [l for l in report.read_text().splitlines() if l.strip()]
        assert len(lines) >= 1
        entry = json.loads(lines[-1])
        assert entry["runner"] == "slack"
        assert entry["card_key"] == "P-9"
        assert entry["action"] == "notify_slack"
        assert entry["details"]["event_type"] == "card_picked_up"
        assert "P-9" in entry["details"]["payload"]


class TestSensitiveData:
    @responses.activate
    def test_payload_does_not_include_env_or_secrets(self, tmp_path):
        url = "https://hooks.slack.com/services/T0/B0/xxx"
        responses.add(responses.POST, url, json={"ok": True}, status=200)
        cfg = _make_config(tmp_path, webhook_url=url)
        cfg.board_api_token = "SUPER_SECRET_TOKEN"
        notify_slack(cfg, "card_picked_up", card_key="P-1", card_title="X",
                      runner_name="code")
        body = responses.calls[0].request.body
        if isinstance(body, bytes):
            body = body.decode("utf-8")
        assert "SUPER_SECRET_TOKEN" not in (body or "")


class TestByokBudgetAlert:
    """``byok_budget_alert`` is routed through notify() by byok_budget."""

    _FIELDS = {
        "runner_name": "loop",
        "period": "2026-05",
        "spent_usd": "85.1234",
        "limit_usd": "100.0000",
        "pct_used": "85.12",
        "alert_threshold_pct": "80",
    }

    def test_budget_alert_text(self, tmp_path):
        cfg = _make_config(tmp_path, webhook_url="https://hooks.slack.com/x")
        text = _format_payload(cfg, "byok_budget_alert", dict(self._FIELDS))["text"]
        assert "BYOK budget" in text
        assert "$85.12" in text
        assert "$100.00" in text
        assert "85.12%" in text
        assert "80%" in text
        assert "2026-05" in text
        # Not the generic fallback ("[loop] byok_budget_alert").
        assert "byok_budget_alert" not in text

    def test_budget_alert_fields_are_sanitized(self, tmp_path):
        cfg = _make_config(tmp_path, webhook_url="https://hooks.slack.com/x")
        fields = dict(self._FIELDS)
        fields["period"] = "<!channel> & <https://evil.example|click>"
        fields["spent_usd"] = "<!here>"
        fields["pct_used"] = "<@U123>"
        text = _format_payload(cfg, "byok_budget_alert", fields)["text"]
        assert "<" not in text and ">" not in text
        assert "!channel" not in text
        assert "!here" not in text
        assert "evil.example" not in text

    @responses.activate
    def test_budget_alert_posts_via_dispatcher(self, tmp_path):
        from sortafit.notifications import notify

        url = "https://hooks.slack.com/services/T/B/X"
        responses.add(responses.POST, url, json={}, status=200)
        cfg = _make_config(tmp_path, webhook_url=url)
        notify(cfg, "byok_budget_alert", **self._FIELDS)
        assert len(responses.calls) == 1
        body = json.loads(responses.calls[0].request.body)
        assert "BYOK budget" in body["text"]
