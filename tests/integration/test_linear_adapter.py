"""Integration tests for Linear adapter -- port of linear-adapter-validation.bats"""
import json
from unittest.mock import patch

import pytest
import requests
import responses

from sortafit.adapters import base
from sortafit.adapters.base import DEFAULT_TIMEOUT
from sortafit.adapters.linear import LinearAdapter
from sortafit.config import Config

URL = "https://api.linear.app/graphql"


@pytest.fixture
def linear_config(tmp_path):
    return Config(
        board_adapter="linear",
        board_domain="api.linear.app",
        board_project_key="TEAM",
        board_api_token="test-token-do-not-use",
        target_repo=str(tmp_path),
        sorta_root=str(tmp_path),
    )


@pytest.fixture
def linear(linear_config):
    return LinearAdapter(linear_config)


@pytest.fixture(autouse=True)
def no_retry_sleep():
    """Retry back-off must never slow the suite down."""
    with patch.object(base, "_sleep") as fake:
        yield fake


def _node(**overrides):
    node = {
        "id": "uuid-1", "identifier": "TEAM-1", "title": "T", "description": "D",
        "priorityLabel": "Medium", "createdAt": "2026-04-01T00:00:00.000Z",
        "state": {"id": "state-todo", "name": "Todo", "type": "unstarted"},
        "labels": {"nodes": [], "pageInfo": {"hasNextPage": False, "endCursor": None}},
        "comments": {"nodes": [], "pageInfo": {"hasNextPage": False, "endCursor": None}},
    }
    node.update(overrides)
    return node


def _issues(*nodes):
    return {"data": {"issues": {"nodes": list(nodes)}}}


def _bodies():
    return [json.loads(c.request.body) for c in responses.calls]


class TestLinearAuthHeader:
    """Linear takes a personal API key as-is and an OAuth token as Bearer."""

    @responses.activate
    def test_personal_api_key_is_sent_without_bearer(self, linear_config):
        linear_config.board_api_token = "lin_api_test-key-do-not-use"
        responses.add(responses.POST, URL, json={"data": {"issue": None}})
        LinearAdapter(linear_config).get_card_title("TEAM-1")
        assert responses.calls[0].request.headers["Authorization"] == "lin_api_test-key-do-not-use"

    def test_oauth_token_is_sent_as_bearer(self, linear_config):
        linear_config.board_api_token = "lin_oauth_test-token-do-not-use"
        adapter = LinearAdapter(linear_config)
        assert adapter.session.headers["Authorization"] == "Bearer lin_oauth_test-token-do-not-use"


class TestLinearErrorHandling:
    @responses.activate
    def test_200_success(self, linear):
        responses.add(responses.POST, "https://api.linear.app/graphql",
            json={"data": {"issues": {"nodes": [{"title": "Test"}]}}}, status=200)
        node = linear._query_issue("TEAM-1", "title")
        assert node["title"] == "Test"

    @pytest.mark.parametrize("status", [401, 500])
    @responses.activate
    def test_http_errors_raise_http_error(self, linear, status):
        responses.add(responses.POST, URL, json={"error": "nope"}, status=status)
        with pytest.raises(requests.HTTPError, match=f"HTTP {status}") as exc:
            linear._graphql("query { viewer { id } }")
        assert exc.value.response.status_code == status

    @responses.activate
    def test_html_response(self, linear):
        responses.add(responses.POST, "https://api.linear.app/graphql",
            body="<html>Error</html>", status=200, content_type="text/html")
        with pytest.raises(requests.HTTPError, match="HTML"):
            linear._graphql("query { viewer { id } }")

    @responses.activate
    def test_graphql_error(self, linear):
        responses.add(responses.POST, "https://api.linear.app/graphql",
            json={"errors": [{"message": "Query failed"}]}, status=200)
        with pytest.raises(RuntimeError, match="Query failed"):
            linear._graphql("query { viewer { id } }")

    @responses.activate
    def test_network_error(self, linear):
        responses.add(responses.POST, "https://api.linear.app/graphql",
            body=requests.ConnectionError("Network error"))
        with pytest.raises(requests.ConnectionError, match="Network error"):
            linear._graphql("query { viewer { id } }")

    @responses.activate
    def test_requests_have_a_timeout(self, linear):
        responses.add(responses.POST, URL, json={"data": {}}, status=200)
        linear._graphql("query { viewer { id } }")
        assert responses.calls[0].request.req_kwargs["timeout"] == DEFAULT_TIMEOUT

    @responses.activate
    def test_429_is_retried(self, linear, no_retry_sleep):
        responses.add(responses.POST, URL, status=429, headers={"Retry-After": "2"})
        responses.add(responses.POST, URL, json={"data": {"ok": True}}, status=200)
        assert linear._graphql("query { viewer { id } }") == {"data": {"ok": True}}
        no_retry_sleep.assert_called_once_with(2)

    @responses.activate
    def test_ratelimited_graphql_error_is_retried(self, linear, no_retry_sleep):
        responses.add(responses.POST, URL, status=400, json={"errors": [
            {"message": "Rate limit exceeded", "extensions": {"code": "RATELIMITED"}}]})
        responses.add(responses.POST, URL, json={"data": {"ok": True}}, status=200)
        assert linear._graphql("query { viewer { id } }") == {"data": {"ok": True}}
        assert no_retry_sleep.call_count == 1


class TestLinearGetCardLabels:
    @responses.activate
    def test_zero_labels(self, linear):
        responses.add(
            responses.POST,
            "https://api.linear.app/graphql",
            json={"data": {"issues": {"nodes": [{"labels": {"nodes": []}}]}}},
            status=200,
        )
        assert linear.get_card_labels("TEAM-1") == []

    @responses.activate
    def test_single_label(self, linear):
        responses.add(
            responses.POST,
            "https://api.linear.app/graphql",
            json={"data": {"issues": {"nodes": [
                {"labels": {"nodes": [{"name": "repo:frontend"}]}}
            ]}}},
            status=200,
        )
        assert linear.get_card_labels("TEAM-1") == ["repo:frontend"]

    @responses.activate
    def test_multiple_labels(self, linear):
        responses.add(
            responses.POST,
            "https://api.linear.app/graphql",
            json={"data": {"issues": {"nodes": [
                {"labels": {"nodes": [
                    {"name": "repo:frontend"},
                    {"name": "team-2"},
                    {"name": "bug"},
                ]}}
            ]}}},
            status=200,
        )
        assert linear.get_card_labels("TEAM-1") == [
            "repo:frontend", "team-2", "bug",
        ]

    @responses.activate
    def test_null_labels(self, linear):
        responses.add(
            responses.POST,
            "https://api.linear.app/graphql",
            json={"data": {"issues": {"nodes": [{"labels": None}]}}},
            status=200,
        )
        assert linear.get_card_labels("TEAM-1") == []

    @responses.activate
    def test_no_issue_found(self, linear):
        responses.add(
            responses.POST,
            "https://api.linear.app/graphql",
            json={"data": {"issues": {"nodes": []}}},
            status=200,
        )
        assert linear.get_card_labels("TEAM-1") == []


class TestLinearGetCardPriority:
    @responses.activate
    def test_priority_present(self, linear):
        responses.add(
            responses.POST,
            "https://api.linear.app/graphql",
            json={"data": {"issues": {"nodes": [{"priorityLabel": "High"}]}}},
            status=200,
        )
        assert linear.get_card_priority("TEAM-1") == "High"

    @responses.activate
    def test_priority_missing(self, linear):
        responses.add(
            responses.POST,
            "https://api.linear.app/graphql",
            json={"data": {"issues": {"nodes": [{"priorityLabel": None}]}}},
            status=200,
        )
        assert linear.get_card_priority("TEAM-1") == ""

    @responses.activate
    def test_no_issue_found(self, linear):
        responses.add(
            responses.POST,
            "https://api.linear.app/graphql",
            json={"data": {"issues": {"nodes": []}}},
            status=200,
        )
        assert linear.get_card_priority("TEAM-1") == ""


class TestLinearGetCardCreatedAt:
    @responses.activate
    def test_created_present(self, linear):
        responses.add(
            responses.POST,
            "https://api.linear.app/graphql",
            json={"data": {"issues": {"nodes": [
                {"createdAt": "2026-04-01T12:00:00.000Z"}
            ]}}},
            status=200,
        )
        assert linear.get_card_created_at("TEAM-1") == "2026-04-01T12:00:00.000Z"

    @responses.activate
    def test_created_missing(self, linear):
        responses.add(
            responses.POST,
            "https://api.linear.app/graphql",
            json={"data": {"issues": {"nodes": [{"createdAt": None}]}}},
            status=200,
        )
        assert linear.get_card_created_at("TEAM-1") == ""

    @responses.activate
    def test_query_actually_requests_created_at(self, linear):
        # _query_issue ignores the per-call ``fields`` argument and always
        # asks for the _ISSUE_FIELDS superset. createdAt MUST be in that
        # superset; otherwise the API would never return the field and
        # age scoring would be silently dead on Linear in production.
        import json as _json

        responses.add(
            responses.POST,
            "https://api.linear.app/graphql",
            json={"data": {"issues": {"nodes": [
                {"createdAt": "2026-04-01T12:00:00.000Z"}
            ]}}},
            status=200,
        )
        linear.get_card_created_at("TEAM-1")
        assert len(responses.calls) == 1
        body = _json.loads(responses.calls[0].request.body)
        assert "createdAt" in body["query"]


class TestLinearIssueCache:
    @responses.activate
    def test_repeated_reads_hit_cache(self, linear):
        responses.add(
            responses.POST, "https://api.linear.app/graphql",
            json={"data": {"issues": {"nodes": [{
                "id": "uuid-1",
                "identifier": "TEAM-1",
                "title": "T",
                "description": "D",
                "labels": {"nodes": []},
                "comments": {"nodes": []},
                "state": {"id": "s", "name": "InProgress"},
                "priorityLabel": "Medium",
            }]}}},
            status=200,
        )

        assert linear.get_card_title("TEAM-1") == "T"
        assert linear.get_card_description("TEAM-1") == "D"
        assert linear.get_card_comments("TEAM-1") == "No comments"
        # Three getters share one network call.
        assert len(responses.calls) == 1

    @responses.activate
    def test_clear_cache_forces_refetch(self, linear):
        responses.add(
            responses.POST, "https://api.linear.app/graphql",
            json={"data": {"issues": {"nodes": [{
                "id": "uuid-1", "identifier": "TEAM-1", "title": "T1",
                "description": "", "labels": {"nodes": []},
                "comments": {"nodes": []},
                "state": {"id": "s", "name": "Open"}, "priorityLabel": "None",
            }]}}},
            status=200,
        )
        responses.add(
            responses.POST, "https://api.linear.app/graphql",
            json={"data": {"issues": {"nodes": [{
                "id": "uuid-1", "identifier": "TEAM-1", "title": "T2",
                "description": "", "labels": {"nodes": []},
                "comments": {"nodes": []},
                "state": {"id": "s", "name": "Open"}, "priorityLabel": "None",
            }]}}},
            status=200,
        )
        assert linear.get_card_title("TEAM-1") == "T1"
        linear.clear_cache("TEAM-1")
        assert linear.get_card_title("TEAM-1") == "T2"
        assert len(responses.calls) == 2

    @responses.activate
    def test_clear_cache_without_key_clears_everything(self, linear):
        responses.add(responses.POST, URL, json=_issues(_node(identifier="TEAM-1", title="A")))
        responses.add(responses.POST, URL, json=_issues(_node(id="uuid-2", identifier="TEAM-2", title="B")))
        responses.add(responses.POST, URL, json=_issues(_node(identifier="TEAM-1", title="A2")))
        responses.add(responses.POST, URL, json=_issues(_node(id="uuid-2", identifier="TEAM-2", title="B2")))
        assert linear.get_card_title("TEAM-1") == "A"
        assert linear.get_card_title("TEAM-2") == "B"
        linear.clear_cache()
        assert linear.get_card_title("TEAM-1") == "A2"
        assert linear.get_card_title("TEAM-2") == "B2"
        assert len(responses.calls) == 4

    @responses.activate
    def test_get_card_key_warms_and_replaces_cache(self, linear):
        responses.add(responses.POST, URL, json=_issues(_node(title="OLD")))
        responses.add(responses.POST, URL, json={"data": {"issue": _node(title="NEW")}})
        assert linear.get_card_title("TEAM-1") == "OLD"
        assert linear.get_card_key("uuid-1") == "TEAM-1"
        assert linear.get_card_title("TEAM-1") == "NEW"
        assert len(responses.calls) == 2


class TestLinearGetCardsInStatus:
    @responses.activate
    def test_state_id_is_declared_as_id(self, linear):
        responses.add(responses.POST, URL, json={"data": {"issues": {
            "nodes": [{"id": "a"}], "pageInfo": {"hasNextPage": False, "endCursor": None}}}})
        assert linear.get_cards_in_status("state-uuid", 5, 0) == ["a"]
        body = _bodies()[0]
        assert "$stateId: ID!" in body["query"]
        assert body["variables"]["stateId"] == "state-uuid"
        assert body["variables"]["teamKey"] == "TEAM"

    @responses.activate
    def test_pages_with_cursor_until_start_at_plus_max(self, linear):
        responses.add(responses.POST, URL, json={"data": {"issues": {
            "nodes": [{"id": "a"}, {"id": "b"}],
            "pageInfo": {"hasNextPage": True, "endCursor": "c1"}}}})
        responses.add(responses.POST, URL, json={"data": {"issues": {
            "nodes": [{"id": "c"}, {"id": "d"}],
            "pageInfo": {"hasNextPage": True, "endCursor": "c2"}}}})
        assert linear.get_cards_in_status("s", max_count=2, start_at=2) == ["c", "d"]
        bodies = _bodies()
        assert len(bodies) == 2
        assert bodies[0]["variables"].get("after") is None
        assert bodies[1]["variables"]["after"] == "c1"

    @responses.activate
    def test_stops_when_no_more_pages(self, linear):
        responses.add(responses.POST, URL, json={"data": {"issues": {
            "nodes": [{"id": "a"}], "pageInfo": {"hasNextPage": False, "endCursor": "x"}}}})
        assert linear.get_cards_in_status("s", max_count=3, start_at=3) == []
        assert len(responses.calls) == 1

    def test_no_status_returns_empty(self, linear):
        assert linear.get_cards_in_status("", 3, 0) == []


class TestLinearWrites:
    @responses.activate
    def test_update_description_sends_mutation(self, linear):
        responses.add(responses.POST, URL, json=_issues(_node()))
        responses.add(responses.POST, URL, json={"data": {"issueUpdate": {"success": True}}})
        linear.update_description("TEAM-1", "new body")
        mutation = _bodies()[1]
        assert "issueUpdate" in mutation["query"]
        assert mutation["variables"] == {"id": "uuid-1", "desc": "new body"}

    @responses.activate
    def test_add_comment_sends_mutation(self, linear):
        responses.add(responses.POST, URL, json=_issues(_node()))
        responses.add(responses.POST, URL, json={"data": {"commentCreate": {"success": True}}})
        linear.add_comment("TEAM-1", "hello")
        mutation = _bodies()[1]
        assert "commentCreate" in mutation["query"]
        assert mutation["variables"] == {"issueId": "uuid-1", "body": "hello"}

    @responses.activate
    def test_transition_sends_state_id(self, linear):
        responses.add(responses.POST, URL, json=_issues(_node()))
        responses.add(responses.POST, URL, json={"data": {"issueUpdate": {"success": True}}})
        linear.transition("TEAM-1", "state-done")
        mutation = _bodies()[1]
        assert mutation["variables"] == {"id": "uuid-1", "stateId": "state-done"}

    @responses.activate
    def test_transition_invalidates_cache(self, linear):
        responses.add(responses.POST, URL, json=_issues(_node()))
        responses.add(responses.POST, URL, json={"data": {"issueUpdate": {"success": True}}})
        responses.add(responses.POST, URL, json=_issues(_node(state={"id": "state-done", "name": "Done"})))
        assert linear.get_card_status("TEAM-1") == "Todo|state-todo"
        linear.transition("TEAM-1", "state-done")
        assert linear.get_card_status("TEAM-1") == "Done|state-done"

    @pytest.mark.parametrize("method,args", [
        ("update_description", ("TEAM-9", "x")),
        ("add_comment", ("TEAM-9", "x")),
        ("transition", ("TEAM-9", "state-done")),
    ])
    @responses.activate
    def test_unresolvable_issue_raises(self, linear, method, args):
        responses.add(responses.POST, URL, json=_issues())
        with pytest.raises(RuntimeError, match="TEAM-9"):
            getattr(linear, method)(*args)
        assert len(responses.calls) == 1  # no mutation attempted

    @pytest.mark.parametrize("method,args,field", [
        ("update_description", ("TEAM-1", "x"), "issueUpdate"),
        ("add_comment", ("TEAM-1", "x"), "commentCreate"),
        ("transition", ("TEAM-1", "state-done"), "issueUpdate"),
    ])
    @responses.activate
    def test_unsuccessful_mutation_raises(self, linear, method, args, field):
        responses.add(responses.POST, URL, json=_issues(_node()))
        responses.add(responses.POST, URL, json={"data": {field: {"success": False}}})
        with pytest.raises(RuntimeError, match=field):
            getattr(linear, method)(*args)


class TestLinearGetCardType:
    @staticmethod
    def _labels(*labels):
        nodes = [{"name": n, "parent": ({"name": p} if p else None)} for n, p in labels]
        return {"nodes": nodes, "pageInfo": {"hasNextPage": False, "endCursor": None}}

    @responses.activate
    def test_skips_routing_labels(self, linear):
        responses.add(responses.POST, URL, json=_issues(_node(
            labels=self._labels(("repo:frontend", None), ("priority:high", None), ("Bug", None)))))
        assert linear.get_card_type("TEAM-1") == "Bug"

    @responses.activate
    def test_canonicalizes_type_labels(self, linear):
        responses.add(responses.POST, URL, json=_issues(_node(
            labels=self._labels(("frontend", None), ("bug", None)))))
        assert linear.get_card_type("TEAM-1") == "Bug"

    @responses.activate
    def test_prefers_label_in_type_group(self, linear):
        responses.add(responses.POST, URL, json=_issues(_node(
            labels=self._labels(("Incident", "Type"), ("Feature", None)))))
        assert linear.get_card_type("TEAM-1") == "Incident"

    @responses.activate
    def test_falls_back_to_plain_label(self, linear):
        responses.add(responses.POST, URL, json=_issues(_node(
            labels=self._labels(("repo:api", None), ("Incident", None)))))
        assert linear.get_card_type("TEAM-1") == "Incident"

    @responses.activate
    def test_only_routing_labels_is_issue(self, linear):
        responses.add(responses.POST, URL, json=_issues(_node(
            labels=self._labels(("repo:api", None), ("status:x", None)))))
        assert linear.get_card_type("TEAM-1") == "Issue"

    @responses.activate
    def test_summary_uses_same_type(self, linear):
        responses.add(responses.POST, URL, json=_issues(_node(
            labels=self._labels(("repo:frontend", None), ("Bug", None)))))
        assert "Type: Bug" in linear.get_card_summary("TEAM-1")


class TestLinearComments:
    @responses.activate
    def test_comments_are_paginated_and_chronological(self, linear):
        page1 = [{"body": f"c{i}", "user": {"displayName": "u"},
                  "createdAt": f"2026-01-01T00:00:{i:02d}.000Z"} for i in range(3, 5)]
        page2 = [{"body": f"c{i}", "user": {"displayName": "u"},
                  "createdAt": f"2026-01-01T00:00:{i:02d}.000Z"} for i in range(0, 3)]
        responses.add(responses.POST, URL, json=_issues(_node(comments={
            "nodes": page1, "pageInfo": {"hasNextPage": True, "endCursor": "k1"}})))
        responses.add(responses.POST, URL, json={"data": {"issue": {"comments": {
            "nodes": page2, "pageInfo": {"hasNextPage": False, "endCursor": None}}}}})
        text = linear.get_card_comments("TEAM-1")
        bodies = [line for line in text.splitlines() if line.startswith("c")]
        assert bodies == ["c0", "c1", "c2", "c3", "c4"]
        second = _bodies()[1]
        assert second["variables"]["after"] == "k1"
        assert second["variables"]["id"] == "uuid-1"

    @responses.activate
    def test_issue_query_requests_explicit_page_sizes(self, linear):
        responses.add(responses.POST, URL, json=_issues(_node()))
        linear.get_card_title("TEAM-1")
        query = _bodies()[0]["query"]
        assert "comments(first:" in query
        assert "labels(first:" in query


class TestLinearStatusAndLinks:
    @responses.activate
    def test_get_card_status(self, linear):
        responses.add(responses.POST, URL, json=_issues(_node()))
        assert linear.get_card_status("TEAM-1") == "Todo|state-todo"

    @responses.activate
    def test_get_card_status_missing_issue(self, linear):
        responses.add(responses.POST, URL, json=_issues())
        assert linear.get_card_status("TEAM-1") == ""

    @responses.activate
    def test_get_card_links_from_relations(self, linear):
        responses.add(responses.POST, URL, json=_issues(_node()))
        responses.add(responses.POST, URL, json={"data": {"issue": {
            "parent": {"identifier": "TEAM-9", "state": {"id": "s-prog", "name": "In Progress"}},
            "children": {"nodes": [
                {"identifier": "TEAM-5", "state": {"id": "s-todo", "name": "Todo"}}]},
            "relations": {"nodes": [
                {"type": "blocks", "relatedIssue": {"identifier": "TEAM-3", "state": {"id": "s-todo", "name": "Todo"}}},
                {"type": "related", "relatedIssue": {"identifier": "TEAM-4", "state": {"id": "s-todo", "name": "Todo"}}},
            ]},
            "inverseRelations": {"nodes": [
                {"type": "blocks", "issue": {"identifier": "TEAM-2", "state": {"id": "s-prog", "name": "In Progress"}}},
                {"type": "duplicate", "issue": {"identifier": "TEAM-6", "state": {"id": "s-todo", "name": "Todo"}}},
            ]},
        }}})
        lines = linear.get_card_links("TEAM-1").splitlines()
        assert lines == [
            "blocks|inward|TEAM-2|In Progress|s-prog",
            "blocks|outward|TEAM-3|Todo|s-todo",
            "parent|inward|TEAM-9|In Progress|s-prog",
            "subtask|outward|TEAM-5|Todo|s-todo",
        ]

    @responses.activate
    def test_get_card_links_unknown_issue(self, linear):
        responses.add(responses.POST, URL, json=_issues())
        assert linear.get_card_links("TEAM-1") == ""
