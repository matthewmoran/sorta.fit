"""Integration tests for GitHub Issues adapter -- port of github-issues-adapter-validation.bats"""
import json
from unittest.mock import patch

import pytest
import responses

from sortafit.adapters.github_issues import GitHubIssuesAdapter
from sortafit.config import Config


@pytest.fixture
def gh_config(tmp_path):
    return Config(
        board_adapter="github-issues",
        board_domain="github.com",
        board_project_key="owner/repo",
        board_api_token="test-token",
        target_repo=str(tmp_path),
        sorta_root=str(tmp_path),
    )


@pytest.fixture
def gh_adapter(gh_config):
    # Force non-CLI mode for testing
    with patch("sortafit.adapters.github_issues.find_gh", return_value="gh"):
        adapter = GitHubIssuesAdapter(gh_config)
    adapter.use_cli = False
    return adapter


class TestGitHubIssuesErrorHandling:
    @responses.activate
    def test_200_success(self, gh_adapter):
        responses.add(responses.GET, "https://api.github.com/repos/owner/repo/issues/1",
            json={"number": 1, "title": "Test"}, status=200)
        assert gh_adapter.get_card_title("GH-1") == "Test"

    @responses.activate
    def test_401_unauthorized(self, gh_adapter):
        responses.add(responses.GET, "https://api.github.com/repos/owner/repo/issues/1",
            json={"message": "Unauthorized"}, status=401)
        with pytest.raises(Exception):
            gh_adapter.get_card_title("GH-1")

    @responses.activate
    def test_404_not_found(self, gh_adapter):
        responses.add(responses.GET, "https://api.github.com/repos/owner/repo/issues/1",
            json={"message": "Not Found"}, status=404)
        with pytest.raises(Exception):
            gh_adapter.get_card_title("GH-1")

    @responses.activate
    def test_500_server_error(self, gh_adapter):
        responses.add(responses.GET, "https://api.github.com/repos/owner/repo/issues/1",
            json={"message": "Server Error"}, status=500)
        with pytest.raises(Exception):
            gh_adapter.get_card_title("GH-1")

    @responses.activate
    def test_html_response(self, gh_adapter):
        responses.add(responses.GET, "https://api.github.com/repos/owner/repo/issues/1",
            body="<html>Login</html>", status=200, content_type="text/html")
        with pytest.raises(Exception):
            gh_adapter.get_card_title("GH-1")

    @responses.activate
    def test_network_error(self, gh_adapter):
        responses.add(responses.GET, "https://api.github.com/repos/owner/repo/issues/1",
            body=ConnectionError("Network error"))
        with pytest.raises(Exception):
            gh_adapter.get_card_title("GH-1")

    def test_empty_token_no_auth_header(self, tmp_path):
        config = Config(
            board_adapter="github-issues", board_domain="github.com",
            board_project_key="owner/repo", board_api_token="",
            target_repo=str(tmp_path), sorta_root=str(tmp_path),
        )
        with patch("sortafit.adapters.github_issues.find_gh", return_value="gh"):
            adapter = GitHubIssuesAdapter(config)
        adapter.use_cli = False
        assert "Authorization" not in adapter.session.headers

    def test_ghe_domain_api_base(self, tmp_path):
        config = Config(
            board_adapter="github-issues", board_domain="github.mycompany.com",
            board_project_key="owner/repo", board_api_token="test-token",
            target_repo=str(tmp_path), sorta_root=str(tmp_path),
        )
        with patch("sortafit.adapters.github_issues.find_gh", return_value="gh"):
            adapter = GitHubIssuesAdapter(config)
        assert adapter.api_base == "https://github.mycompany.com/api/v3"


class TestGitHubGetCardLabels:
    @responses.activate
    def test_zero_labels(self, gh_adapter):
        responses.add(
            responses.GET,
            "https://api.github.com/repos/owner/repo/issues/1",
            json={"number": 1, "labels": []},
            status=200,
        )
        assert gh_adapter.get_card_labels("GH-1") == []

    @responses.activate
    def test_single_dict_label(self, gh_adapter):
        responses.add(
            responses.GET,
            "https://api.github.com/repos/owner/repo/issues/1",
            json={"number": 1, "labels": [{"name": "repo:frontend"}]},
            status=200,
        )
        assert gh_adapter.get_card_labels("GH-1") == ["repo:frontend"]

    @responses.activate
    def test_multiple_dict_labels(self, gh_adapter):
        responses.add(
            responses.GET,
            "https://api.github.com/repos/owner/repo/issues/1",
            json={"number": 1, "labels": [
                {"name": "repo:frontend"},
                {"name": "team-2"},
                {"name": "bug"},
            ]},
            status=200,
        )
        assert gh_adapter.get_card_labels("GH-1") == [
            "repo:frontend", "team-2", "bug",
        ]

    @responses.activate
    def test_string_labels(self, gh_adapter):
        responses.add(
            responses.GET,
            "https://api.github.com/repos/owner/repo/issues/1",
            json={"number": 1, "labels": ["repo:backend", "bug"]},
            status=200,
        )
        assert gh_adapter.get_card_labels("GH-1") == ["repo:backend", "bug"]

    @responses.activate
    def test_mixed_string_and_dict_labels(self, gh_adapter):
        responses.add(
            responses.GET,
            "https://api.github.com/repos/owner/repo/issues/1",
            json={"number": 1, "labels": [
                {"name": "repo:frontend"},
                "bug",
                {"name": "team-2"},
            ]},
            status=200,
        )
        assert gh_adapter.get_card_labels("GH-1") == [
            "repo:frontend", "bug", "team-2",
        ]

    @responses.activate
    def test_missing_labels_field(self, gh_adapter):
        responses.add(
            responses.GET,
            "https://api.github.com/repos/owner/repo/issues/1",
            json={"number": 1},
            status=200,
        )
        assert gh_adapter.get_card_labels("GH-1") == []

    @responses.activate
    def test_null_labels(self, gh_adapter):
        responses.add(
            responses.GET,
            "https://api.github.com/repos/owner/repo/issues/1",
            json={"number": 1, "labels": None},
            status=200,
        )
        assert gh_adapter.get_card_labels("GH-1") == []


class TestGitHubGetCardPriority:
    @responses.activate
    def test_priority_present(self, gh_adapter):
        responses.add(
            responses.GET,
            "https://api.github.com/repos/owner/repo/issues/1",
            json={"number": 1, "labels": [
                {"name": "bug"}, {"name": "priority:high"},
            ]},
            status=200,
        )
        assert gh_adapter.get_card_priority("GH-1") == "high"

    @responses.activate
    def test_priority_missing(self, gh_adapter):
        responses.add(
            responses.GET,
            "https://api.github.com/repos/owner/repo/issues/1",
            json={"number": 1, "labels": [{"name": "bug"}]},
            status=200,
        )
        assert gh_adapter.get_card_priority("GH-1") == ""

    @responses.activate
    def test_priority_string_label(self, gh_adapter):
        responses.add(
            responses.GET,
            "https://api.github.com/repos/owner/repo/issues/1",
            json={"number": 1, "labels": ["priority:medium", "task"]},
            status=200,
        )
        assert gh_adapter.get_card_priority("GH-1") == "medium"

    @responses.activate
    def test_priority_prefix_case_insensitive(self, gh_adapter):
        # GitHub treats label names case-insensitively in the UI but
        # preserves them as typed in the API. Operators commonly capitalize
        # the prefix; the matcher must still find them.
        responses.add(
            responses.GET,
            "https://api.github.com/repos/owner/repo/issues/1",
            json={"number": 1, "labels": [
                {"name": "Bug"}, {"name": "Priority:High"},
            ]},
            status=200,
        )
        assert gh_adapter.get_card_priority("GH-1") == "High"

    @responses.activate
    def test_signal_getters_share_one_request(self, gh_adapter):
        # labels / priority / created_at all live on the default issues
        # endpoint — they should share one network call via the cache,
        # not fan out into three.
        responses.add(
            responses.GET,
            "https://api.github.com/repos/owner/repo/issues/1",
            json={
                "number": 1,
                "labels": [{"name": "priority:high"}, {"name": "bug"}],
                "created_at": "2026-04-01T12:00:00Z",
            },
            status=200,
        )
        assert gh_adapter.get_card_labels("GH-1") == ["priority:high", "bug"]
        assert gh_adapter.get_card_priority("GH-1") == "high"
        assert gh_adapter.get_card_created_at("GH-1") == "2026-04-01T12:00:00Z"
        assert len(responses.calls) == 1


class TestGitHubGetCardCreatedAt:
    @responses.activate
    def test_created_present(self, gh_adapter):
        responses.add(
            responses.GET,
            "https://api.github.com/repos/owner/repo/issues/1",
            json={"number": 1, "created_at": "2026-04-01T12:00:00Z"},
            status=200,
        )
        assert gh_adapter.get_card_created_at("GH-1") == "2026-04-01T12:00:00Z"

    @responses.activate
    def test_created_missing(self, gh_adapter):
        responses.add(
            responses.GET,
            "https://api.github.com/repos/owner/repo/issues/1",
            json={"number": 1},
            status=200,
        )
        assert gh_adapter.get_card_created_at("GH-1") == ""


class TestGitHubIssuesCache:
    @responses.activate
    def test_repeated_reads_hit_cache(self, gh_adapter):
        responses.add(
            responses.GET, "https://api.github.com/repos/owner/repo/issues/1",
            json={"number": 1, "title": "T", "body": "B", "labels": []},
            status=200,
        )
        assert gh_adapter.get_card_title("GH-1") == "T"
        assert gh_adapter.get_card_description("GH-1") == "B"
        assert gh_adapter.get_card_type("GH-1") == "Issue"
        assert len(responses.calls) == 1

    @responses.activate
    def test_add_comment_invalidates_comment_cache(self, gh_adapter):
        comments_url = "https://api.github.com/repos/owner/repo/issues/1/comments"
        responses.add(responses.GET, comments_url + "?per_page=100", json=[], status=200)
        responses.add(responses.POST, comments_url, json={"id": 1}, status=201)
        responses.add(
            responses.GET, comments_url + "?per_page=100",
            json=[{"user": {"login": "matt"}, "created_at": "2026-05-04",
                   "body": "hi"}],
            status=200,
        )

        assert gh_adapter.get_card_comments("GH-1") == "No comments"
        assert gh_adapter.get_card_comments("GH-1") == "No comments"
        get_calls = sum(1 for c in responses.calls if c.request.method == "GET")
        assert get_calls == 1

        gh_adapter.add_comment("GH-1", "hi")
        assert "hi" in gh_adapter.get_card_comments("GH-1")
        get_calls = sum(1 for c in responses.calls if c.request.method == "GET")
        assert get_calls == 2

    @responses.activate
    def test_clear_cache_specific_key(self, gh_adapter):
        url1 = "https://api.github.com/repos/owner/repo/issues/1"
        url2 = "https://api.github.com/repos/owner/repo/issues/2"
        responses.add(responses.GET, url1,
            json={"number": 1, "title": "A", "body": "", "labels": []}, status=200)
        responses.add(responses.GET, url2,
            json={"number": 2, "title": "B", "body": "", "labels": []}, status=200)
        responses.add(responses.GET, url1,
            json={"number": 1, "title": "A2", "body": "", "labels": []}, status=200)

        gh_adapter.get_card_title("GH-1")
        gh_adapter.get_card_title("GH-2")
        assert len(responses.calls) == 2

        gh_adapter.clear_cache("GH-1")
        assert gh_adapter.get_card_title("GH-1") == "A2"
        assert gh_adapter.get_card_title("GH-2") == "B"
        assert len(responses.calls) == 3
