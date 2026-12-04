"""Integration tests for the Jira adapter -- port of adapter-validation.bats"""
import json
from unittest.mock import patch

import pytest
import requests
import responses

from sortafit.adapters import base
from sortafit.adapters.base import DEFAULT_TIMEOUT, is_bot_comment
from sortafit.adapters.jira import JIRA_COMMENT_LIMIT, JiraAdapter
from sortafit.config import Config

BASE = "https://test.atlassian.net/rest/api/3"
SEARCH = f"{BASE}/search/jql"


@pytest.fixture
def jira_config(tmp_path):
    return Config(
        board_adapter="jira",
        board_domain="test.atlassian.net",
        board_project_key="TEST",
        board_api_token="test-token-do-not-use",
        board_email="test@example.com",
        target_repo=str(tmp_path),
        sorta_root=str(tmp_path),
    )


@pytest.fixture
def jira(jira_config):
    return JiraAdapter(jira_config)


@pytest.fixture(autouse=True)
def no_retry_sleep():
    """Retry back-off must never slow the suite down."""
    with patch.object(base, "_sleep") as fake:
        yield fake


def _issue(key="TEST-1", issue_id="10001", status=("To Do", "10000"), **fields):
    payload = {"summary": f"{key} summary", "issuetype": {"name": "Story"},
               "status": {"name": status[0], "id": status[1]}}
    payload.update(fields)
    return {"id": issue_id, "key": key, "fields": payload}


class TestIsBotComment:
    """Cover every Sorta.Fit-generated comment prefix produced by the runners."""

    @pytest.mark.parametrize("body", [
        "Sorta.Fit: blocked by unresolved deps",
        "Sorta.Fit: dependencies resolved. Card is no longer blocked.",
        "Sorta.Fit: branched off claude/SF-37-x — dependency chain active",
        "Sorta.Fit: PR too large — 90 files. Break this card into smaller pieces.",
        "Sorta.Fit: worktree creation failed on 2026-05-04 11:00.",
        "Sorta.Fit: implementation failed on 2026-05-04 11:00. Manual intervention needed.",
        "Sorta.Fit: no commits produced on 2026-05-04 11:00. Review needed.",
        "Sorta.Fit: push failed on 2026-05-04 11:00. Branch: claude/SF-1-x",
        "Sorta.Fit: branch pushed but PR creation failed on 2026-05-04 11:00. Branch: x",
        "Sorta.Fit: PR retargeted to dev after dependency merged.",
        "Sorta.Fit: documentation generation failed on 2026-05-04 11:00.",
        "Sorta.Fit: no documentation changes needed on 2026-05-04 11:00.",
        "Sorta.Fit: PR has merge conflicts — resolve conflicts.",
        "Sorta.Fit merge failed on 2026-05-04 11:00. PR: https://example.com/1.",
        "Card refined by Sorta.Fit on 2026-05-04 11:00. Review and move to Agent lane when ready.",
        "Card architected by Sorta.Fit on 2026-05-04 11:00. Ready for implementation.",
        "PR opened: https://example.com/pr/1 — Sorta.Fit 2026-05-04 11:00",
        "PR updated: https://example.com/pr/1 — Rework pushed by Sorta.Fit 2026-05-04 11:00",
        "Docs PR opened: https://example.com/pr/1 -- Sorta.Fit 2026-05-04 11:00",
        "Rework pushed to branch (PR body update failed): https://example.com/pr/1 — Sorta.Fit 2026-05-04 11:00",
        "Bounced by Sorta.Fit on 2026-05-04 11:00 (attempt 1/3). Failure type: Test Failure.",
        "Escalated by Sorta.Fit on 2026-05-04 11:00. This card has been bounced 3 times.",
        "Merged by Sorta.Fit on 2026-05-04 11:00. PR: https://example.com/pr/1 (merge)",
        "Bug triaged by Sorta.Fit on 2026-05-04 11:00.",
        "Code Review — APPROVED (https://example.com/pr/1)\n\nLooks good!",
        "Code Review -- REQUEST_CHANGES (https://example.com/pr/1)\n\nTweak this.",
    ])
    def test_recognises_bot_comment(self, body):
        assert is_bot_comment(body) is True

    @pytest.mark.parametrize("body", [
        "",
        "I think Sorta.Fit handles this wrong — let's add a fallback.",  # mention, not prefix
        "This is a regular human comment.",
        "Please review the latest commit.",
        "What about the edge case where the input is null?",
    ])
    def test_does_not_match_human_comment(self, body):
        assert is_bot_comment(body) is False


class TestJiraErrorHandling:
    @responses.activate
    def test_200_success(self, jira):
        responses.add(responses.GET, "https://test.atlassian.net/rest/api/3/issue/TEST-1",
            json={"key": "TEST-1", "fields": {"summary": "Test issue"}}, status=200)
        assert jira.get_card_title("TEST-1") == "Test issue"

    @pytest.mark.parametrize("status", [401, 404, 500])
    @responses.activate
    def test_http_errors_raise_http_error(self, jira, status):
        responses.add(responses.GET, "https://test.atlassian.net/rest/api/3/issue/TEST-1",
            json={"errorMessages": ["nope"]}, status=status)
        with pytest.raises(requests.HTTPError, match=f"HTTP {status}") as exc:
            jira.get_card_title("TEST-1")
        assert exc.value.response.status_code == status

    @responses.activate
    def test_html_response_detected(self, jira):
        responses.add(responses.GET, "https://test.atlassian.net/rest/api/3/issue/TEST-1",
            body="<html><body>Login</body></html>", status=200, content_type="text/html")
        with pytest.raises(requests.HTTPError, match="HTML"):
            jira.get_card_title("TEST-1")

    @responses.activate
    def test_network_error(self, jira):
        responses.add(responses.GET, "https://test.atlassian.net/rest/api/3/issue/TEST-1",
            body=requests.ConnectionError("Network error"))
        with pytest.raises(requests.ConnectionError, match="Network error"):
            jira.get_card_title("TEST-1")

    @responses.activate
    def test_every_request_has_a_timeout(self, jira):
        responses.add(responses.GET, f"{BASE}/issue/TEST-1", json=_issue(), status=200)
        jira.get_card_title("TEST-1")
        assert responses.calls[0].request.req_kwargs["timeout"] == DEFAULT_TIMEOUT

    @responses.activate
    def test_429_is_retried_honouring_retry_after(self, jira, no_retry_sleep):
        responses.add(responses.GET, f"{BASE}/issue/TEST-1", status=429,
                      headers={"Retry-After": "4"})
        responses.add(responses.GET, f"{BASE}/issue/TEST-1", json=_issue(), status=200)
        assert jira.get_card_title("TEST-1") == "TEST-1 summary"
        no_retry_sleep.assert_called_once_with(4)

    @responses.activate
    def test_503_retries_are_bounded(self, jira):
        responses.add(responses.GET, f"{BASE}/issue/TEST-1", status=503)
        with pytest.raises(requests.HTTPError, match="HTTP 503"):
            jira.get_card_title("TEST-1")
        assert len(responses.calls) == base.MAX_RETRIES + 1


class TestJiraGetCardLabels:
    @responses.activate
    def test_zero_labels(self, jira):
        responses.add(
            responses.GET,
            "https://test.atlassian.net/rest/api/3/issue/TEST-1",
            json={"fields": {"labels": []}},
            status=200,
        )
        assert jira.get_card_labels("TEST-1") == []

    @responses.activate
    def test_single_label(self, jira):
        responses.add(
            responses.GET,
            "https://test.atlassian.net/rest/api/3/issue/TEST-1",
            json={"fields": {"labels": ["repo:frontend"]}},
            status=200,
        )
        assert jira.get_card_labels("TEST-1") == ["repo:frontend"]

    @responses.activate
    def test_multiple_labels(self, jira):
        responses.add(
            responses.GET,
            "https://test.atlassian.net/rest/api/3/issue/TEST-1",
            json={"fields": {"labels": ["repo:frontend", "team-2", "blocked"]}},
            status=200,
        )
        assert jira.get_card_labels("TEST-1") == [
            "repo:frontend", "team-2", "blocked",
        ]

    @responses.activate
    def test_missing_labels_field(self, jira):
        responses.add(
            responses.GET,
            "https://test.atlassian.net/rest/api/3/issue/TEST-1",
            json={"fields": {}},
            status=200,
        )
        assert jira.get_card_labels("TEST-1") == []

    @responses.activate
    def test_missing_fields(self, jira):
        responses.add(
            responses.GET,
            "https://test.atlassian.net/rest/api/3/issue/TEST-1",
            json={},
            status=200,
        )
        assert jira.get_card_labels("TEST-1") == []

    @responses.activate
    def test_null_labels(self, jira):
        responses.add(
            responses.GET,
            "https://test.atlassian.net/rest/api/3/issue/TEST-1",
            json={"fields": {"labels": None}},
            status=200,
        )
        assert jira.get_card_labels("TEST-1") == []


class TestJiraGetCardPriority:
    @responses.activate
    def test_priority_present(self, jira):
        responses.add(
            responses.GET,
            "https://test.atlassian.net/rest/api/3/issue/TEST-1",
            json={"fields": {"priority": {"name": "High"}}},
            status=200,
        )
        assert jira.get_card_priority("TEST-1") == "High"

    @responses.activate
    def test_priority_missing(self, jira):
        responses.add(
            responses.GET,
            "https://test.atlassian.net/rest/api/3/issue/TEST-1",
            json={"fields": {}},
            status=200,
        )
        assert jira.get_card_priority("TEST-1") == ""

    @responses.activate
    def test_priority_null(self, jira):
        responses.add(
            responses.GET,
            "https://test.atlassian.net/rest/api/3/issue/TEST-1",
            json={"fields": {"priority": None}},
            status=200,
        )
        assert jira.get_card_priority("TEST-1") == ""


class TestJiraGetCardCreatedAt:
    @responses.activate
    def test_created_present(self, jira):
        responses.add(
            responses.GET,
            "https://test.atlassian.net/rest/api/3/issue/TEST-1",
            json={"fields": {"created": "2026-04-01T12:00:00.000+0000"}},
            status=200,
        )
        assert jira.get_card_created_at("TEST-1") == "2026-04-01T12:00:00.000+0000"

    @responses.activate
    def test_created_missing(self, jira):
        responses.add(
            responses.GET,
            "https://test.atlassian.net/rest/api/3/issue/TEST-1",
            json={"fields": {}},
            status=200,
        )
        assert jira.get_card_created_at("TEST-1") == ""

    @responses.activate
    def test_signal_getters_share_one_request(self, jira):
        # When the queue scores a card, labels / priority / created are
        # all read off the same cached issue payload — one network call,
        # not three.
        responses.add(
            responses.GET,
            "https://test.atlassian.net/rest/api/3/issue/TEST-1",
            json={"fields": {
                "labels": ["repo:frontend"],
                "priority": {"name": "High"},
                "created": "2026-04-01T12:00:00.000+0000",
            }},
            status=200,
        )
        assert jira.get_card_labels("TEST-1") == ["repo:frontend"]
        assert jira.get_card_priority("TEST-1") == "High"
        assert jira.get_card_created_at("TEST-1") == "2026-04-01T12:00:00.000+0000"
        assert len(responses.calls) == 1


class TestJiraIssueCache:
    """Per-card cache: repeated reads share one network call; writes invalidate."""

    @responses.activate
    def test_repeated_reads_hit_cache(self, jira):
        responses.add(
            responses.GET, "https://test.atlassian.net/rest/api/3/issue/TEST-1",
            json={
                "key": "TEST-1",
                "fields": {
                    "summary": "Test issue",
                    "issuetype": {"name": "Story"},
                    "description": None,
                    "status": {"name": "In Progress", "id": "10001"},
                    "issuelinks": [],
                },
            },
            status=200,
        )

        assert jira.get_card_title("TEST-1") == "Test issue"
        assert jira.get_card_type("TEST-1") == "Story"
        assert jira.get_card_status("TEST-1") == "In Progress|10001"
        assert jira.get_card_links("TEST-1") == ""

        # All four getters share a single network call.
        assert len(responses.calls) == 1

    @responses.activate
    def test_update_description_invalidates_cache(self, jira):
        url = "https://test.atlassian.net/rest/api/3/issue/TEST-1"
        responses.add(
            responses.GET, url,
            json={"key": "TEST-1", "fields": {"summary": "Old summary",
                                              "issuetype": {"name": "Story"}}},
            status=200,
        )
        responses.add(responses.PUT, url, json={}, status=200)
        responses.add(
            responses.GET, url,
            json={"key": "TEST-1", "fields": {"summary": "New summary",
                                              "issuetype": {"name": "Story"}}},
            status=200,
        )

        assert jira.get_card_title("TEST-1") == "Old summary"
        jira.update_description("TEST-1", "new body")
        # Cache invalidated — next read goes back to the wire.
        assert jira.get_card_title("TEST-1") == "New summary"
        # Two GETs (before and after invalidation) plus the PUT.
        assert sum(1 for c in responses.calls if c.request.method == "GET") == 2

    @responses.activate
    def test_add_comment_invalidates_comment_cache(self, jira):
        comment_url = "https://test.atlassian.net/rest/api/3/issue/TEST-1/comment"
        responses.add(
            responses.GET, comment_url,
            json={"comments": []}, status=200,
        )
        responses.add(responses.POST, comment_url, json={}, status=201)
        responses.add(
            responses.GET, comment_url,
            json={"comments": [{
                "author": {"displayName": "Matt"},
                "created": "2026-05-04T11:33:00.000-0700",
                "body": {"type": "doc", "version": 1,
                         "content": [{"type": "paragraph",
                                      "content": [{"type": "text", "text": "hi"}]}]},
            }]},
            status=200,
        )

        # First read: empty thread, cached.
        assert jira.get_card_comments("TEST-1") == "No comments"
        # Repeated read served from cache (no second GET).
        assert jira.get_card_comments("TEST-1") == "No comments"
        get_calls = sum(1 for c in responses.calls if c.request.method == "GET")
        assert get_calls == 1

        # Posting a comment invalidates the cache.
        jira.add_comment("TEST-1", "hi")
        assert "hi" in jira.get_card_comments("TEST-1")
        get_calls = sum(1 for c in responses.calls if c.request.method == "GET")
        assert get_calls == 2

    @responses.activate
    def test_transition_invalidates_issue_cache(self, jira):
        issue_url = "https://test.atlassian.net/rest/api/3/issue/TEST-1"
        trans_url = "https://test.atlassian.net/rest/api/3/issue/TEST-1/transitions"
        responses.add(
            responses.GET, issue_url,
            json={"key": "TEST-1", "fields": {"summary": "S",
                                              "issuetype": {"name": "Story"},
                                              "status": {"name": "Todo", "id": "1"}}},
            status=200,
        )
        responses.add(responses.POST, trans_url, json={}, status=200)
        responses.add(
            responses.GET, issue_url,
            json={"key": "TEST-1", "fields": {"summary": "S",
                                              "issuetype": {"name": "Story"},
                                              "status": {"name": "Done", "id": "2"}}},
            status=200,
        )

        assert jira.get_card_status("TEST-1") == "Todo|1"
        jira.transition("TEST-1", "10")
        assert jira.get_card_status("TEST-1") == "Done|2"

    @responses.activate
    def test_for_prompt_strips_bot_comments_and_dates(self, jira):
        comment_url = "https://test.atlassian.net/rest/api/3/issue/TEST-1/comment"

        def adf_para(text: str) -> dict:
            return {"type": "doc", "version": 1, "content": [
                {"type": "paragraph", "content": [{"type": "text", "text": text}]}]}

        responses.add(
            responses.GET, comment_url,
            json={"comments": [
                {"author": {"displayName": "Matt"},
                 "created": "2026-05-04T10:00:00.000-0700",
                 "body": adf_para("Card refined by Sorta.Fit on 2026-05-04 10:00. Review and move to Agent lane when ready.")},
                {"author": {"displayName": "Matt"},
                 "created": "2026-05-04T11:00:00.000-0700",
                 "body": adf_para("PR opened: https://example.com/pr/1 — Sorta.Fit 2026-05-04 11:00")},
                {"author": {"displayName": "Reviewer"},
                 "created": "2026-05-04T12:00:00.000-0700",
                 "body": adf_para("This needs to handle null inputs.")},
            ]},
            status=200,
        )

        full = jira.get_card_comments("TEST-1")
        # Default keeps everything including timestamps and bot comments.
        assert "Card refined by Sorta.Fit" in full
        assert "PR opened:" in full
        assert "This needs to handle null inputs." in full
        assert "Date: 2026-05-04T10:00:00.000-0700" in full

        prompt = jira.get_card_comments("TEST-1", for_prompt=True)
        # Bot comments stripped; only the human reviewer comment survives.
        assert "Card refined by Sorta.Fit" not in prompt
        assert "PR opened:" not in prompt
        assert "This needs to handle null inputs." in prompt
        # Author kept; Date dropped.
        assert "Author: Reviewer" in prompt
        assert "Date:" not in prompt

    @responses.activate
    def test_for_prompt_returns_no_comments_when_only_bot_comments(self, jira):
        comment_url = "https://test.atlassian.net/rest/api/3/issue/TEST-1/comment"

        def adf_para(text: str) -> dict:
            return {"type": "doc", "version": 1, "content": [
                {"type": "paragraph", "content": [{"type": "text", "text": text}]}]}

        responses.add(
            responses.GET, comment_url,
            json={"comments": [
                {"author": {"displayName": "Matt"},
                 "created": "2026-05-04T10:00:00.000-0700",
                 "body": adf_para("Sorta.Fit: blocked by unresolved deps.")},
            ]},
            status=200,
        )

        assert jira.get_card_comments("TEST-1", for_prompt=True) == "No comments"

    @responses.activate
    def test_clear_cache_specific_key(self, jira):
        url1 = "https://test.atlassian.net/rest/api/3/issue/TEST-1"
        url2 = "https://test.atlassian.net/rest/api/3/issue/TEST-2"
        responses.add(responses.GET, url1,
            json={"key": "TEST-1", "fields": {"summary": "A", "issuetype": {"name": "S"}}},
            status=200)
        responses.add(responses.GET, url2,
            json={"key": "TEST-2", "fields": {"summary": "B", "issuetype": {"name": "S"}}},
            status=200)
        responses.add(responses.GET, url1,
            json={"key": "TEST-1", "fields": {"summary": "A2", "issuetype": {"name": "S"}}},
            status=200)

        jira.get_card_title("TEST-1")
        jira.get_card_title("TEST-2")
        assert len(responses.calls) == 2

        # Clear only TEST-1; TEST-2 stays cached.
        jira.clear_cache("TEST-1")
        assert jira.get_card_title("TEST-1") == "A2"  # re-fetched
        assert jira.get_card_title("TEST-2") == "B"   # still cached
        assert len(responses.calls) == 3

    @responses.activate
    def test_clear_cache_without_key_clears_everything(self, jira):
        responses.add(responses.GET, f"{BASE}/issue/TEST-1", json=_issue("TEST-1"), status=200)
        responses.add(responses.GET, f"{BASE}/issue/TEST-2", json=_issue("TEST-2"), status=200)
        responses.add(responses.GET, f"{BASE}/issue/TEST-1/comment", json={"comments": []}, status=200)
        jira.get_card_title("TEST-1")
        jira.get_card_title("TEST-2")
        jira.get_card_comments("TEST-1")
        assert len(responses.calls) == 3

        jira.clear_cache()
        jira.get_card_title("TEST-1")
        jira.get_card_title("TEST-2")
        jira.get_card_comments("TEST-1")
        assert len(responses.calls) == 6

    @responses.activate
    def test_get_card_key_replaces_stale_cached_issue(self, jira):
        old = _issue("TEST-2", "92")
        old["fields"]["summary"] = "OLD"
        new = _issue("TEST-2", "92")
        new["fields"]["summary"] = "NEW"
        responses.add(responses.GET, f"{BASE}/issue/TEST-2", json=old, status=200)
        responses.add(responses.GET, f"{BASE}/issue/92", json=new, status=200)

        jira.get_card_status("TEST-2")   # cached earlier, e.g. by a deps lookup
        assert jira.get_card_key("92") == "TEST-2"
        assert jira.get_card_title("TEST-2") == "NEW"


class TestJiraGetCardsInStatus:
    """POST /search/jql pages with nextPageToken; startAt is ignored by Jira."""

    @staticmethod
    def _bodies():
        return [json.loads(c.request.body) for c in responses.calls]

    @responses.activate
    def test_first_page(self, jira):
        responses.add(responses.POST, SEARCH, json={
            "issues": [{"id": "1"}, {"id": "2"}], "nextPageToken": "tok-1", "isLast": False,
        }, status=200)
        assert jira.get_cards_in_status("10000", max_count=2, start_at=0) == ["1", "2"]
        assert len(responses.calls) == 1
        body = self._bodies()[0]
        assert "nextPageToken" not in body
        assert "startAt" not in responses.calls[0].request.url
        assert "status=10000" in body["jql"]
        assert "project=TEST" in body["jql"]

    @responses.activate
    def test_start_at_follows_next_page_token(self, jira):
        responses.add(responses.POST, SEARCH, json={
            "issues": [{"id": "1"}, {"id": "2"}], "nextPageToken": "tok-1", "isLast": False,
        }, status=200)
        responses.add(responses.POST, SEARCH, json={
            "issues": [{"id": "3"}, {"id": "4"}], "nextPageToken": "tok-2", "isLast": False,
        }, status=200)
        assert jira.get_cards_in_status("10000", max_count=2, start_at=2) == ["3", "4"]
        bodies = self._bodies()
        assert len(bodies) == 2
        assert "nextPageToken" not in bodies[0]
        assert bodies[1]["nextPageToken"] == "tok-1"

    @responses.activate
    def test_distinct_batches_for_skip_retry(self, jira):
        pages = [
            {"issues": [{"id": "1"}, {"id": "2"}], "nextPageToken": "a", "isLast": False},
            {"issues": [{"id": "3"}], "isLast": True},
        ]
        responses.add(responses.POST, SEARCH, json=pages[0], status=200)
        responses.add(responses.POST, SEARCH, json=pages[0], status=200)
        responses.add(responses.POST, SEARCH, json=pages[1], status=200)
        first = jira.get_cards_in_status("10000", max_count=2, start_at=0)
        second = jira.get_cards_in_status("10000", max_count=2, start_at=2)
        assert first == ["1", "2"]
        assert second == ["3"]

    @responses.activate
    def test_stops_at_last_page(self, jira):
        responses.add(responses.POST, SEARCH, json={
            "issues": [{"id": "1"}], "isLast": True,
        }, status=200)
        assert jira.get_cards_in_status("10000", max_count=5, start_at=5) == []
        assert len(responses.calls) == 1

    @responses.activate
    def test_stops_when_token_missing_or_repeated(self, jira):
        responses.add(responses.POST, SEARCH, json={
            "issues": [{"id": "1"}], "nextPageToken": "same", "isLast": False,
        }, status=200)
        assert jira.get_cards_in_status("10000", max_count=5, start_at=0) == ["1"]
        assert len(responses.calls) == 2  # second call repeated the token -> stop

    def test_no_status_returns_empty(self, jira):
        assert jira.get_cards_in_status("", 5, 0) == []


class TestJiraDiscover:
    @responses.activate
    def test_probes_one_issue_per_status_by_id(self, jira):
        responses.add(responses.GET, f"{BASE}/project/TEST/statuses", json=[
            {"statuses": [{"id": "10000", "name": "To Do"}, {"id": "10001", "name": "In Progress"}]},
            {"statuses": [{"id": "10000", "name": "To Do"}, {"id": "10002", "name": "Done"}]},
        ], status=200)
        # /search/jql returns ids only — no "key".
        responses.add(responses.POST, SEARCH, json={"issues": [{"id": "501"}], "isLast": True})
        responses.add(responses.POST, SEARCH, json={"issues": [{"id": "502"}], "isLast": True})
        responses.add(responses.POST, SEARCH, json={"issues": [], "isLast": True})
        responses.add(responses.GET, f"{BASE}/issue/501/transitions", json={"transitions": [
            {"id": "11", "name": "Start", "to": {"id": "10001", "name": "In Progress"}},
        ]})
        responses.add(responses.GET, f"{BASE}/issue/502/transitions", json={"transitions": [
            {"id": "31", "name": "Finish", "to": {"id": "10002", "name": "Done"}},
            {"id": "41", "name": "Back", "to": {"id": "10000", "name": "To Do"}},
        ]})

        out = jira.discover()
        assert "Error" not in out
        assert "10000 - To Do" in out
        assert "10002 - Done" in out
        assert "11 - Start -> In Progress (id: 10001)" in out
        assert "31 - Finish -> Done (id: 10002)" in out
        assert "41 - Back -> To Do (id: 10000)" in out
        assert "TRANSITION_TO_10002=31" in out
        assert 'STATUS_10001="In Progress"' in out
        assert "No issues in Done" in out
        jqls = [json.loads(c.request.body)["jql"] for c in responses.calls
                if c.request.method == "POST"]
        assert any("status=10000" in q for q in jqls)
        assert any("status=10001" in q for q in jqls)

    @responses.activate
    def test_reports_status_error(self, jira):
        responses.add(responses.GET, f"{BASE}/project/TEST/statuses", status=404,
                      json={"errorMessages": ["No project"]})
        responses.add(responses.POST, SEARCH, json={"issues": [], "isLast": True})
        out = jira.discover()
        assert "Error fetching statuses" in out


class TestJiraTransition:
    @pytest.fixture
    def mapped(self, jira_config):
        jira_config.adapter_transitions = {"TRANSITION_TO_10036": "3"}
        return JiraAdapter(jira_config)

    @responses.activate
    def test_unmapped_transition_posts_configured_id(self, jira):
        responses.add(responses.POST, f"{BASE}/issue/TEST-1/transitions", status=204)
        jira.transition("TEST-1", "77")
        assert json.loads(responses.calls[0].request.body) == {"transition": {"id": "77"}}

    @responses.activate
    def test_uses_configured_id_when_it_reaches_target(self, mapped):
        responses.add(responses.GET, f"{BASE}/issue/TEST-1/transitions", json={"transitions": [
            {"id": "3", "name": "To QA", "to": {"id": "10036", "name": "QA"}},
        ]})
        responses.add(responses.POST, f"{BASE}/issue/TEST-1/transitions", status=204)
        mapped.transition("TEST-1", "3")
        post = [c for c in responses.calls if c.request.method == "POST"]
        assert json.loads(post[0].request.body) == {"transition": {"id": "3"}}

    @responses.activate
    def test_picks_transition_by_target_status_when_ids_differ(self, mapped):
        # This card's workflow reaches QA (10036) via transition 41, not 3.
        responses.add(responses.GET, f"{BASE}/issue/TEST-1/transitions", json={"transitions": [
            {"id": "3", "name": "Close", "to": {"id": "10002", "name": "Done"}},
            {"id": "41", "name": "Send to QA", "to": {"id": "10036", "name": "QA"}},
        ]})
        responses.add(responses.POST, f"{BASE}/issue/TEST-1/transitions", status=204)
        mapped.transition("TEST-1", "3")
        post = [c for c in responses.calls if c.request.method == "POST"]
        assert len(post) == 1
        assert json.loads(post[0].request.body) == {"transition": {"id": "41"}}

    @responses.activate
    def test_explicit_target_status(self, jira):
        responses.add(responses.GET, f"{BASE}/issue/TEST-1/transitions", json={"transitions": [
            {"id": "51", "name": "Go", "to": {"id": "10070", "name": "Refined"}},
        ]})
        responses.add(responses.POST, f"{BASE}/issue/TEST-1/transitions", status=204)
        jira.transition("TEST-1", "5", target_status="10070")
        post = [c for c in responses.calls if c.request.method == "POST"]
        assert json.loads(post[0].request.body) == {"transition": {"id": "51"}}

    @responses.activate
    def test_raises_when_no_transition_reaches_target(self, mapped):
        responses.add(responses.GET, f"{BASE}/issue/TEST-1/transitions", json={"transitions": [
            {"id": "3", "name": "Close", "to": {"id": "10002", "name": "Done"}},
        ]})
        responses.add(responses.GET, f"{BASE}/issue/TEST-1",
                      json=_issue(status=("In Progress", "10001")))
        with pytest.raises(RuntimeError, match="No Jira transition.*TEST-1.*10036"):
            mapped.transition("TEST-1", "3")
        assert not [c for c in responses.calls if c.request.method == "POST"]

    @responses.activate
    def test_already_in_target_status_is_a_no_op(self, mapped):
        responses.add(responses.GET, f"{BASE}/issue/TEST-1/transitions", json={"transitions": []})
        responses.add(responses.GET, f"{BASE}/issue/TEST-1", json=_issue(status=("QA", "10036")))
        mapped.transition("TEST-1", "3")
        assert not [c for c in responses.calls if c.request.method == "POST"]

    @responses.activate
    def test_failed_transition_raises(self, jira):
        responses.add(responses.POST, f"{BASE}/issue/TEST-1/transitions", status=400,
                      json={"errorMessages": ["Transition id '9' is not valid for this issue."]})
        with pytest.raises(requests.HTTPError, match="HTTP 400"):
            jira.transition("TEST-1", "9")


class TestJiraAddComment:
    @responses.activate
    def test_comment_markdown_is_converted_to_adf(self, jira):
        responses.add(responses.POST, f"{BASE}/issue/TEST-1/comment", json={}, status=201)
        jira.add_comment("TEST-1", "## Code Review\n\n- **one**\n- `two`\n\nPR: https://github.com/o/r/pull/1")
        body = json.loads(responses.calls[0].request.body)["body"]
        assert body["type"] == "doc"
        types = [n["type"] for n in body["content"]]
        assert types == ["heading", "bulletList", "paragraph"]
        assert "https://github.com/o/r/pull/1" in json.dumps(body)

    @responses.activate
    def test_empty_comment_has_no_empty_text_node(self, jira):
        responses.add(responses.POST, f"{BASE}/issue/TEST-1/comment", json={}, status=201)
        jira.add_comment("TEST-1", "")
        body = json.loads(responses.calls[0].request.body)["body"]
        texts = [n.get("text") for p in body["content"] for n in p.get("content", [])
                 if n.get("type") == "text"]
        assert all(texts)

    @responses.activate
    def test_oversized_comment_is_truncated_with_note(self, jira):
        responses.add(responses.POST, f"{BASE}/issue/TEST-1/comment", json={}, status=201)
        huge = "\n\n".join(f"Paragraph {i} " + "x" * 200 for i in range(400))
        jira.add_comment("TEST-1", huge)
        raw = responses.calls[0].request.body
        raw = raw.decode() if isinstance(raw, bytes) else raw
        body = json.loads(raw)["body"]
        assert len(json.dumps(body, ensure_ascii=False)) <= JIRA_COMMENT_LIMIT
        assert "truncated" in json.dumps(body).lower()
        assert "Paragraph 0 " in json.dumps(body)

    @responses.activate
    def test_bot_comment_round_trips_for_detection(self, jira):
        comment_url = f"{BASE}/issue/TEST-1/comment"
        responses.add(responses.POST, comment_url, json={}, status=201)
        text = "PR opened: https://github.com/o/r/pull/9 — Sorta.Fit 2026-05-04 11:00"
        jira.add_comment("TEST-1", text)
        posted = json.loads(responses.calls[0].request.body)["body"]
        responses.add(responses.GET, comment_url, json={"comments": [
            {"author": {"displayName": "Bot"}, "created": "x", "body": posted}]})
        assert text in jira.get_card_comments("TEST-1")
        assert jira.get_card_comments("TEST-1", for_prompt=True) == "No comments"


class TestJiraGetCardLinks:
    @responses.activate
    def test_links_parent_subtasks_and_labels(self, jira):
        responses.add(responses.GET, f"{BASE}/issue/TEST-1", json=_issue(
            issuelinks=[
                {"type": {"name": "Blocks"},
                 "inwardIssue": {"key": "TEST-2", "fields": {"status": {"name": "In Progress", "id": "3"}}}},
                {"type": {"name": "Blocks"},
                 "outwardIssue": {"key": "TEST-3", "fields": {"status": {"name": "To Do", "id": "1"}}}},
                {"type": {"name": "Relates"},
                 "inwardIssue": {"key": "TEST-4", "fields": {"status": {"name": "To Do", "id": "1"}}}},
            ],
            parent={"key": "TEST-9", "fields": {"status": {"name": "Epic Open", "id": "7"}}},
            subtasks=[{"key": "TEST-5", "fields": {"status": {"name": "Done", "id": "10002"}}}],
            labels=["depends-on:TEST-6", "blocked", "repo:api"],
        ))
        lines = jira.get_card_links("TEST-1").splitlines()
        assert lines == [
            "blocks|inward|TEST-2|In Progress|3",
            "blocks|outward|TEST-3|To Do|1",
            "parent|inward|TEST-9|Epic Open|7",
            "subtask|outward|TEST-5|Done|10002",
            "label|inward|TEST-6|Unknown|",
            "label|inward||Unknown|",
        ]

    @responses.activate
    def test_no_links(self, jira):
        responses.add(responses.GET, f"{BASE}/issue/TEST-1", json=_issue(issuelinks=[]))
        assert jira.get_card_links("TEST-1") == ""
