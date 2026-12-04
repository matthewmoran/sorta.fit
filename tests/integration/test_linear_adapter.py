"""Integration tests for Linear adapter -- port of linear-adapter-validation.bats"""
import pytest
import responses

from sortafit.adapters.linear import LinearAdapter
from sortafit.config import Config


@pytest.fixture
def linear_config(tmp_path):
    return Config(
        board_adapter="linear",
        board_domain="api.linear.app",
        board_project_key="TEAM",
        board_api_token="test-token",
        target_repo=str(tmp_path),
        sorta_root=str(tmp_path),
    )


@pytest.fixture
def linear(linear_config):
    return LinearAdapter(linear_config)


class TestLinearErrorHandling:
    @responses.activate
    def test_200_success(self, linear):
        responses.add(responses.POST, "https://api.linear.app/graphql",
            json={"data": {"issues": {"nodes": [{"title": "Test"}]}}}, status=200)
        node = linear._query_issue("TEAM-1", "title")
        assert node["title"] == "Test"

    @responses.activate
    def test_401_unauthorized(self, linear):
        responses.add(responses.POST, "https://api.linear.app/graphql",
            json={"error": "Unauthorized"}, status=401)
        with pytest.raises(Exception):
            linear._graphql("query { viewer { id } }")

    @responses.activate
    def test_500_server_error(self, linear):
        responses.add(responses.POST, "https://api.linear.app/graphql",
            json={"error": "Internal"}, status=500)
        with pytest.raises(Exception):
            linear._graphql("query { viewer { id } }")

    @responses.activate
    def test_html_response(self, linear):
        responses.add(responses.POST, "https://api.linear.app/graphql",
            body="<html>Error</html>", status=200, content_type="text/html")
        with pytest.raises(Exception):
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
            body=ConnectionError("Network error"))
        with pytest.raises(Exception):
            linear._graphql("query { viewer { id } }")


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
