"""Unit tests for sortafit.notifications.teams — Microsoft Teams webhook backend."""
from __future__ import annotations

import json
from pathlib import Path

import pytest
import requests
import responses

from sortafit.config import Config
from sortafit.notifications.teams import (
    ADAPTIVE_CARD_CONTENT_TYPE,
    ADAPTIVE_CARD_SCHEMA,
    ADAPTIVE_CARD_VERSION,
    ERROR_MAX,
    EVENT_LABELS,
    TIMEOUT_SECONDS,
    TITLE_MAX,
    _format_payload,
    build_teams_payload,
    notify_teams,
)


def _make_config(tmp_path, *, webhook_url="", dry_run=False, adapter="jira",
                  domain="company.atlassian.net"):
    cfg = Config(
        board_adapter=adapter,
        board_domain=domain,
        board_project_key="TEST",
        target_repo=str(tmp_path),
        sorta_root=str(tmp_path),
        teams_webhook_url=webhook_url,
        dry_run=dry_run,
    )
    (tmp_path / ".sorta").mkdir(exist_ok=True)
    return cfg


def _adaptive_card(payload: dict) -> dict:
    """Pull the inner AdaptiveCard content out of the message envelope."""
    assert payload["type"] == "message"
    assert "attachments" in payload and len(payload["attachments"]) == 1
    attachment = payload["attachments"][0]
    assert attachment["contentType"] == ADAPTIVE_CARD_CONTENT_TYPE
    return attachment["content"]


def _facts(card: dict) -> dict[str, str]:
    """Flatten the FactSet body element into a {title: value} dict."""
    for element in card.get("body", []):
        if element.get("type") == "FactSet":
            return {f["title"]: f["value"] for f in element.get("facts", [])}
    return {}


class TestBuildTeamsPayload:
    def test_envelope_structure(self):
        payload = build_teams_payload("card_picked_up", card_key="P-1")
        assert payload["type"] == "message"
        assert isinstance(payload["attachments"], list)
        assert len(payload["attachments"]) == 1
        att = payload["attachments"][0]
        assert att["contentType"] == ADAPTIVE_CARD_CONTENT_TYPE
        card = att["content"]
        assert card["type"] == "AdaptiveCard"
        assert card["$schema"] == ADAPTIVE_CARD_SCHEMA
        assert card["version"] == ADAPTIVE_CARD_VERSION

    def test_card_picked_up_payload(self):
        payload = build_teams_payload(
            "card_picked_up",
            card_key="PROJ-123", card_title="Add login", runner_name="code",
        )
        card = _adaptive_card(payload)
        # Body should contain a TextBlock summary, a TextBlock title, and a FactSet.
        types = [b.get("type") for b in card["body"]]
        assert "TextBlock" in types
        assert "FactSet" in types
        facts = _facts(card)
        assert facts.get("Card") == "PROJ-123"
        assert facts.get("Title") == "Add login"
        assert facts.get("Runner") == "code"
        assert facts.get("Event") == EVENT_LABELS["card_picked_up"]

    def test_pr_opened_includes_open_url_action(self):
        pr = "https://github.com/acme/repo/pull/42"
        payload = build_teams_payload(
            "pr_opened", card_key="PROJ-1", card_title="Title",
            runner_name="code", url=pr,
        )
        card = _adaptive_card(payload)
        assert "actions" in card
        assert card["actions"][0]["type"] == "Action.OpenUrl"
        assert card["actions"][0]["url"] == pr

    def test_pr_opened_without_url_omits_action(self):
        payload = build_teams_payload(
            "pr_opened", card_key="PROJ-1", card_title="Title",
            runner_name="code", url="",
        )
        card = _adaptive_card(payload)
        # No actions key when no URL — the card is still valid and complete.
        assert "actions" not in card or card["actions"] == []
        facts = _facts(card)
        assert facts.get("Card") == "PROJ-1"
        assert facts.get("Title") == "Title"

    def test_review_posted_includes_verdict(self):
        payload = build_teams_payload(
            "review_posted",
            card_key="PROJ-2", runner_name="review",
            url="https://github.com/acme/repo/pull/2",
            extra={"verdict": "Approved"},
        )
        card = _adaptive_card(payload)
        facts = _facts(card)
        assert facts.get("Verdict") == "Approved"
        assert facts.get("Event") == EVENT_LABELS["review_posted"]

    def test_card_bounced_with_count_and_escalation(self):
        payload = build_teams_payload(
            "card_bounced",
            card_key="PROJ-3", card_title="Bug", runner_name="bounce",
            url="https://github.com/acme/repo/pull/3",
            extra={"bounce_count": 3, "escalated": True},
        )
        facts = _facts(_adaptive_card(payload))
        assert facts.get("Bounces") == "3"
        assert facts.get("Escalated") == "yes"

    def test_card_completed_includes_strategy(self):
        payload = build_teams_payload(
            "card_completed",
            card_key="PROJ-5", card_title="Feature", runner_name="merge",
            url="https://github.com/acme/repo/pull/5",
            extra={"merge_strategy": "squash"},
        )
        facts = _facts(_adaptive_card(payload))
        assert facts.get("Strategy") == "squash"

    def test_runner_error_includes_error(self):
        payload = build_teams_payload(
            "runner_error",
            card_key="PROJ-6", runner_name="code",
            extra={"error": "Boom!"},
        )
        facts = _facts(_adaptive_card(payload))
        assert facts.get("Error") == "Boom!"
        assert facts.get("Event") == EVENT_LABELS["runner_error"]

    def test_long_title_truncated(self):
        long_title = "x" * (TITLE_MAX + 50)
        payload = build_teams_payload(
            "card_picked_up", card_key="P-1", card_title=long_title,
            runner_name="code",
        )
        facts = _facts(_adaptive_card(payload))
        title = facts.get("Title", "")
        assert len(title) <= TITLE_MAX
        assert title.endswith("…")

    def test_long_error_truncated(self):
        long_err = "boom " * 1000
        payload = build_teams_payload(
            "runner_error", card_key="P-1", runner_name="code",
            extra={"error": long_err},
        )
        facts = _facts(_adaptive_card(payload))
        error = facts.get("Error", "")
        assert len(error) <= ERROR_MAX

    def test_unicode_title_round_trips_to_json(self):
        unicode_title = "テスト 🚀 — clé étoile"
        payload = build_teams_payload(
            "card_picked_up", card_key="P-1", card_title=unicode_title,
            runner_name="code",
        )
        # Must serialize without crashing.
        body = json.dumps(payload, ensure_ascii=False)
        assert unicode_title in body

    def test_timestamp_fact_present(self):
        payload = build_teams_payload(
            "card_picked_up", card_key="P-1", card_title="X", runner_name="code",
        )
        facts = _facts(_adaptive_card(payload))
        assert "Time" in facts
        assert facts["Time"].endswith("Z")

    def test_unknown_event_type_safe_fallback(self):
        payload = build_teams_payload(
            "totally_made_up", card_key="P-99", runner_name="code",
        )
        facts = _facts(_adaptive_card(payload))
        # Unknown event types echo the raw event_type into the Event fact.
        assert facts.get("Event") == "totally_made_up"

    def test_jira_board_url_added_when_no_pr_url(self, tmp_path):
        cfg = _make_config(tmp_path, webhook_url="https://outlook.office.com/x")
        payload = build_teams_payload(
            "card_picked_up", card_key="PROJ-7", card_title="Title",
            runner_name="code", url="", config=cfg,
        )
        facts = _facts(_adaptive_card(payload))
        assert facts.get("Board") == "https://company.atlassian.net/browse/PROJ-7"

    def test_non_jira_adapter_no_board_url(self, tmp_path):
        cfg = _make_config(tmp_path, webhook_url="https://outlook.office.com/x",
                            adapter="linear", domain="api.linear.app")
        payload = build_teams_payload(
            "card_picked_up", card_key="ENG-1", card_title="Title",
            runner_name="code", url="", config=cfg,
        )
        facts = _facts(_adaptive_card(payload))
        assert "Board" not in facts


class TestFormatPayloadSensitiveData:
    def test_unknown_extra_fields_dropped(self, tmp_path):
        cfg = _make_config(tmp_path, webhook_url="https://outlook.office.com/x")
        payload = _format_payload(cfg, "card_picked_up", {
            "card_key": "P-1", "card_title": "Title", "runner_name": "code",
            "description": "SECRET CONTENT THAT MUST NOT LEAK",
            "diff": "secret diff",
        })
        body = json.dumps(payload)
        assert "SECRET" not in body
        assert "secret diff" not in body


class TestNotifyTeamsHttpBehavior:
    @responses.activate
    def test_no_request_when_url_empty(self, tmp_path):
        cfg = _make_config(tmp_path, webhook_url="")
        notify_teams(cfg, "card_picked_up", card_key="P-1", card_title="X",
                      runner_name="code")
        assert len(responses.calls) == 0

    @responses.activate
    def test_posts_when_url_set(self, tmp_path):
        url = "https://outlook.office.com/webhook/abc"
        responses.add(responses.POST, url, json={}, status=200)
        cfg = _make_config(tmp_path, webhook_url=url)
        notify_teams(cfg, "card_picked_up", card_key="P-1", card_title="X",
                      runner_name="code")
        assert len(responses.calls) == 1
        body = json.loads(responses.calls[0].request.body)
        assert body["type"] == "message"
        assert "attachments" in body
        # The card key must be in the rendered facts.
        rendered = json.dumps(body)
        assert "P-1" in rendered

    @responses.activate
    def test_request_uses_json_content_type(self, tmp_path):
        url = "https://outlook.office.com/webhook/abc"
        responses.add(responses.POST, url, json={}, status=200)
        cfg = _make_config(tmp_path, webhook_url=url)
        notify_teams(cfg, "card_picked_up", card_key="P-1", card_title="X",
                      runner_name="code")
        # requests.post(json=...) sets application/json automatically.
        ctype = responses.calls[0].request.headers.get("Content-Type", "")
        assert "application/json" in ctype

    @responses.activate
    def test_trailing_whitespace_url_tolerated(self, tmp_path):
        url = "https://outlook.office.com/webhook/abc"
        responses.add(responses.POST, url, json={}, status=200)
        cfg = _make_config(tmp_path, webhook_url=f"  {url}  ")
        notify_teams(cfg, "card_picked_up", card_key="P-1", card_title="X",
                      runner_name="code")
        assert len(responses.calls) == 1

    def test_request_exception_is_swallowed(self, tmp_path, mocker):
        url = "https://outlook.office.com/webhook/abc"
        cfg = _make_config(tmp_path, webhook_url=url)
        mocker.patch(
            "sortafit.notifications.teams.requests.post",
            side_effect=requests.ConnectionError("dns fail"),
        )
        log_warn = mocker.patch("sortafit.notifications.teams.log_warn")
        # Should not raise.
        notify_teams(cfg, "card_picked_up", card_key="P-1", card_title="X",
                      runner_name="code")
        assert log_warn.called

    def test_timeout_exception_is_swallowed(self, tmp_path, mocker):
        url = "https://outlook.office.com/webhook/abc"
        cfg = _make_config(tmp_path, webhook_url=url)
        mocker.patch(
            "sortafit.notifications.teams.requests.post",
            side_effect=requests.Timeout("slow"),
        )
        log_warn = mocker.patch("sortafit.notifications.teams.log_warn")
        notify_teams(cfg, "card_picked_up", card_key="P-1", card_title="X",
                      runner_name="code")
        assert log_warn.called

    @responses.activate
    def test_non_2xx_logs_warning_and_does_not_raise(self, tmp_path, mocker):
        url = "https://outlook.office.com/webhook/abc"
        responses.add(responses.POST, url, body="invalid_payload", status=500)
        cfg = _make_config(tmp_path, webhook_url=url)
        log_warn = mocker.patch("sortafit.notifications.teams.log_warn")
        notify_teams(cfg, "card_picked_up", card_key="P-1", card_title="X",
                      runner_name="code")
        assert log_warn.called

    def test_timeout_argument_is_5_seconds(self, tmp_path, mocker):
        url = "https://outlook.office.com/webhook/abc"
        cfg = _make_config(tmp_path, webhook_url=url)
        post = mocker.patch("sortafit.notifications.teams.requests.post")
        post.return_value.status_code = 200
        notify_teams(cfg, "card_picked_up", card_key="P-1", card_title="X",
                      runner_name="code")
        assert post.called
        kwargs = post.call_args.kwargs
        assert kwargs.get("timeout") == TIMEOUT_SECONDS
        assert kwargs["timeout"] == 5


class TestNotifyTeamsDryRun:
    def test_dry_run_suppresses_http(self, tmp_path, mocker):
        url = "https://outlook.office.com/webhook/abc"
        cfg = _make_config(tmp_path, webhook_url=url, dry_run=True)
        post = mocker.patch("sortafit.notifications.teams.requests.post")
        notify_teams(cfg, "card_picked_up", card_key="P-1", card_title="X",
                      runner_name="code")
        assert not post.called

    def test_dry_run_writes_dry_run_report(self, tmp_path):
        url = "https://outlook.office.com/webhook/abc"
        cfg = _make_config(tmp_path, webhook_url=url, dry_run=True)
        notify_teams(cfg, "card_picked_up", card_key="P-9", card_title="Title",
                      runner_name="code")
        report = Path(tmp_path) / ".sorta" / "dry-run-report.jsonl"
        assert report.exists()
        lines = [l for l in report.read_text().splitlines() if l.strip()]
        assert len(lines) >= 1
        entry = json.loads(lines[-1])
        assert entry["runner"] == "teams"
        assert entry["card_key"] == "P-9"
        assert entry["action"] == "notify_teams"
        assert entry["details"]["event_type"] == "card_picked_up"
        assert "P-9" in entry["details"]["payload"]


class TestSensitiveData:
    @responses.activate
    def test_payload_does_not_include_env_or_secrets(self, tmp_path):
        url = "https://outlook.office.com/webhook/abc"
        responses.add(responses.POST, url, json={}, status=200)
        cfg = _make_config(tmp_path, webhook_url=url)
        cfg.board_api_token = "SUPER_SECRET_TOKEN"
        cfg.team_server_token = "TEAM-TOKEN-DO-NOT-LEAK"
        notify_teams(cfg, "card_picked_up", card_key="P-1", card_title="X",
                      runner_name="code")
        body = responses.calls[0].request.body
        if isinstance(body, bytes):
            body = body.decode("utf-8")
        assert "SUPER_SECRET_TOKEN" not in (body or "")
        assert "TEAM-TOKEN-DO-NOT-LEAK" not in (body or "")


class TestDispatcherRoutesToTeams:
    """Verify the package-level notify() dispatcher fans out to Teams."""

    @responses.activate
    def test_notify_calls_teams_backend(self, tmp_path):
        url = "https://outlook.office.com/webhook/abc"
        responses.add(responses.POST, url, json={}, status=200)
        from sortafit.notifications import notify

        cfg = _make_config(tmp_path, webhook_url=url)
        notify(cfg, "card_picked_up", card_key="P-1", card_title="X",
                runner_name="code")
        assert len(responses.calls) == 1

    def test_notify_failure_in_teams_does_not_propagate(self, tmp_path, mocker):
        from sortafit.notifications import notify

        url = "https://outlook.office.com/webhook/abc"
        cfg = _make_config(tmp_path, webhook_url=url)
        mocker.patch(
            "sortafit.notifications.notify_teams",
            side_effect=RuntimeError("backend broken"),
        )
        # Must not raise — defense-in-depth at the dispatcher level.
        notify(cfg, "card_picked_up", card_key="P-1", card_title="X",
                runner_name="code")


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

    def test_budget_alert_has_label_and_facts(self, tmp_path):
        cfg = _make_config(tmp_path, webhook_url="https://outlook.office.com/webhook/abc")
        card = _adaptive_card(_format_payload(cfg, "byok_budget_alert", dict(self._FIELDS)))
        assert EVENT_LABELS["byok_budget_alert"] == "BYOK budget alert"
        facts = _facts(card)
        assert facts["Event"] == "BYOK budget alert"
        assert facts["Period"] == "2026-05"
        assert facts["Spent"] == "$85.12"
        assert facts["Budget"] == "$100.00"
        assert facts["Used"] == "85.12%"
        assert facts["Threshold"] == "80%"

    def test_budget_alert_fields_are_sanitized(self, tmp_path):
        cfg = _make_config(tmp_path, webhook_url="https://outlook.office.com/webhook/abc")
        fields = dict(self._FIELDS)
        fields["period"] = "[click](https://evil.example)"
        fields["spent_usd"] = "**pwned**"
        payload = _format_payload(cfg, "byok_budget_alert", fields)
        dumped = json.dumps(payload)
        assert "evil.example" not in dumped
        assert "pwned" not in dumped
        facts = _facts(_adaptive_card(payload))
        assert "Period" not in facts
        assert "Spent" not in facts
        assert facts["Budget"] == "$100.00"

    def test_budget_fields_not_shown_for_other_events(self, tmp_path):
        cfg = _make_config(tmp_path, webhook_url="https://outlook.office.com/webhook/abc")
        fields = dict(self._FIELDS, card_key="P-1")
        facts = _facts(_adaptive_card(_format_payload(cfg, "card_picked_up", fields)))
        assert "Spent" not in facts and "Budget" not in facts
