"""Integration tests for Jira adapter error handling -- port of adapter-validation.bats"""
import pytest
import responses

from sortafit.adapters.base import is_bot_comment
from sortafit.adapters.jira import JiraAdapter
from sortafit.config import Config


@pytest.fixture
def jira_config(tmp_path):
    return Config(
        board_adapter="jira",
        board_domain="test.atlassian.net",
        board_project_key="TEST",
        board_api_token="test-token",
        board_email="test@example.com",
        target_repo=str(tmp_path),
        sorta_root=str(tmp_path),
    )


@pytest.fixture
def jira(jira_config):
    return JiraAdapter(jira_config)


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

    @responses.activate
    def test_401_unauthorized(self, jira):
        responses.add(responses.GET, "https://test.atlassian.net/rest/api/3/issue/TEST-1",
            json={"errorMessages": ["Unauthorized"]}, status=401)
        with pytest.raises(Exception):
            jira.get_card_title("TEST-1")

    @responses.activate
    def test_404_not_found(self, jira):
        responses.add(responses.GET, "https://test.atlassian.net/rest/api/3/issue/TEST-1",
            json={"errorMessages": ["Not found"]}, status=404)
        with pytest.raises(Exception):
            jira.get_card_title("TEST-1")

    @responses.activate
    def test_500_server_error(self, jira):
        responses.add(responses.GET, "https://test.atlassian.net/rest/api/3/issue/TEST-1",
            json={"errorMessages": ["Server error"]}, status=500)
        with pytest.raises(Exception):
            jira.get_card_title("TEST-1")

    @responses.activate
    def test_html_response_detected(self, jira):
        responses.add(responses.GET, "https://test.atlassian.net/rest/api/3/issue/TEST-1",
            body="<html><body>Login</body></html>", status=200, content_type="text/html")
        with pytest.raises(Exception):
            jira.get_card_title("TEST-1")

    @responses.activate
    def test_network_error(self, jira):
        responses.add(responses.GET, "https://test.atlassian.net/rest/api/3/issue/TEST-1",
            body=ConnectionError("Network error"))
        with pytest.raises(Exception):
            jira.get_card_title("TEST-1")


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
