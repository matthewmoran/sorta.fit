"""Integration tests for GitHub Issues adapter -- port of github-issues-adapter-validation.bats"""
import json
import subprocess
from unittest.mock import patch

import pytest
import requests
import responses

from sortafit.adapters import base
from sortafit.adapters.base import DEFAULT_TIMEOUT
from sortafit.adapters.github_issues import GitHubIssuesAdapter
from sortafit.config import Config

API = "https://api.github.com/repos/owner/repo"
RUN = "sortafit.adapters.github_issues.subprocess.run"


def _completed(returncode=0, stdout="", stderr=""):
    return subprocess.CompletedProcess(["gh"], returncode, stdout, stderr)


def _make_adapter(config, gh_logged_in=False):
    """Build the adapter without touching the real ``gh`` CLI."""
    status = _completed(0 if gh_logged_in else 1, "", "" if gh_logged_in else "not logged in")
    with patch("sortafit.adapters.github_issues.find_gh", return_value="gh"), \
            patch(RUN, return_value=status) as run:
        adapter = GitHubIssuesAdapter(config)
    adapter._init_run_mock = run
    return adapter


def _config(tmp_path, **overrides):
    values = dict(
        board_adapter="github-issues",
        board_domain="github.com",
        board_project_key="owner/repo",
        board_api_token="test-token-do-not-use",
        target_repo=str(tmp_path),
        sorta_root=str(tmp_path),
    )
    values.update(overrides)
    return Config(**values)


@pytest.fixture
def gh_config(tmp_path):
    return _config(tmp_path)


@pytest.fixture
def gh_adapter(gh_config):
    # Force non-CLI mode for testing
    adapter = _make_adapter(gh_config)
    adapter.use_cli = False
    return adapter


@pytest.fixture(autouse=True)
def no_retry_sleep():
    """Retry back-off must never slow the suite down."""
    with patch.object(base, "_sleep") as fake:
        yield fake


def _methods():
    return [c.request.method for c in responses.calls]


class TestGitHubIssuesErrorHandling:
    @responses.activate
    def test_200_success(self, gh_adapter):
        responses.add(responses.GET, "https://api.github.com/repos/owner/repo/issues/1",
            json={"number": 1, "title": "Test"}, status=200)
        assert gh_adapter.get_card_title("GH-1") == "Test"

    @pytest.mark.parametrize("status", [401, 404, 500])
    @responses.activate
    def test_http_errors_raise_http_error(self, gh_adapter, status):
        responses.add(responses.GET, f"{API}/issues/1", json={"message": "nope"}, status=status)
        with pytest.raises(requests.HTTPError, match=f"HTTP {status}") as exc:
            gh_adapter.get_card_title("GH-1")
        assert exc.value.response.status_code == status

    @responses.activate
    def test_html_response(self, gh_adapter):
        responses.add(responses.GET, "https://api.github.com/repos/owner/repo/issues/1",
            body="<html>Login</html>", status=200, content_type="text/html")
        with pytest.raises(requests.HTTPError, match="HTML"):
            gh_adapter.get_card_title("GH-1")

    @responses.activate
    def test_network_error(self, gh_adapter):
        responses.add(responses.GET, "https://api.github.com/repos/owner/repo/issues/1",
            body=requests.ConnectionError("Network error"))
        with pytest.raises(requests.ConnectionError, match="Network error"):
            gh_adapter.get_card_title("GH-1")

    @responses.activate
    def test_requests_have_a_timeout(self, gh_adapter):
        responses.add(responses.GET, f"{API}/issues/1", json={"number": 1, "title": "T"})
        gh_adapter.get_card_title("GH-1")
        assert responses.calls[0].request.req_kwargs["timeout"] == DEFAULT_TIMEOUT

    @responses.activate
    def test_secondary_rate_limit_403_is_retried(self, gh_adapter, no_retry_sleep):
        responses.add(responses.GET, f"{API}/issues/1", status=403,
                      json={"message": "You have exceeded a secondary rate limit"},
                      headers={"Retry-After": "3"})
        responses.add(responses.GET, f"{API}/issues/1", json={"number": 1, "title": "T"})
        assert gh_adapter.get_card_title("GH-1") == "T"
        no_retry_sleep.assert_called_once_with(3)

    @responses.activate
    def test_permission_403_is_not_retried(self, gh_adapter, no_retry_sleep):
        responses.add(responses.GET, f"{API}/issues/1", status=403,
                      json={"message": "Resource not accessible by integration"})
        with pytest.raises(requests.HTTPError, match="HTTP 403"):
            gh_adapter.get_card_title("GH-1")
        assert len(responses.calls) == 1
        no_retry_sleep.assert_not_called()

    def test_empty_token_no_auth_header(self, tmp_path):
        adapter = _make_adapter(_config(tmp_path, board_api_token=""))
        adapter.use_cli = False
        assert "Authorization" not in adapter.session.headers

    def test_ghe_domain_api_base(self, tmp_path):
        adapter = _make_adapter(_config(tmp_path, board_domain="github.mycompany.com"))
        assert adapter.api_base == "https://github.mycompany.com/api/v3"


class TestGitHubCli:
    def test_auth_check_has_timeout_and_no_hostname_on_github_com(self, gh_config):
        adapter = _make_adapter(gh_config, gh_logged_in=True)
        assert adapter.use_cli is True
        args, kwargs = adapter._init_run_mock.call_args
        assert args[0] == ["gh", "auth", "status"]
        assert kwargs["timeout"] > 0

    def test_auth_check_uses_ghe_hostname(self, tmp_path):
        adapter = _make_adapter(_config(tmp_path, board_domain="github.mycompany.com"),
                                gh_logged_in=True)
        args, _ = adapter._init_run_mock.call_args
        assert args[0] == ["gh", "auth", "status", "--hostname", "github.mycompany.com"]

    def test_auth_check_timeout_falls_back_to_token(self, gh_config):
        with patch("sortafit.adapters.github_issues.find_gh", return_value="gh"), \
                patch(RUN, side_effect=subprocess.TimeoutExpired(["gh"], 15)):
            adapter = GitHubIssuesAdapter(gh_config)
        assert adapter.use_cli is False

    def test_api_call_has_timeout_and_no_hostname(self, gh_config):
        adapter = _make_adapter(gh_config, gh_logged_in=True)
        with patch(RUN, return_value=_completed(0, json.dumps({"number": 1, "title": "T"}))) as run:
            assert adapter.get_card_title("GH-1") == "T"
        args, kwargs = run.call_args
        assert args[0][:2] == ["gh", "api"]
        assert "--hostname" not in args[0]
        assert kwargs["timeout"] > 0

    def test_ghe_api_call_passes_hostname(self, tmp_path):
        adapter = _make_adapter(_config(tmp_path, board_domain="github.mycompany.com"),
                                gh_logged_in=True)
        with patch(RUN, return_value=_completed(0, json.dumps({"number": 1, "title": "T"}))) as run:
            adapter.get_card_title("GH-1")
        cmd = run.call_args[0][0]
        assert cmd[cmd.index("--hostname") + 1] == "github.mycompany.com"

    def test_api_timeout_raises_clear_error(self, gh_config):
        adapter = _make_adapter(gh_config, gh_logged_in=True)
        with patch(RUN, side_effect=subprocess.TimeoutExpired(["gh"], 60)):
            with pytest.raises(RuntimeError, match="timed out"):
                adapter.get_card_title("GH-1")

    def test_rate_limited_cli_call_is_retried(self, gh_config, no_retry_sleep):
        adapter = _make_adapter(gh_config, gh_logged_in=True)
        outcomes = [
            _completed(1, "", "gh: API rate limit exceeded (HTTP 429)"),
            _completed(0, json.dumps({"number": 1, "title": "T"})),
        ]
        with patch(RUN, side_effect=outcomes):
            assert adapter.get_card_title("GH-1") == "T"
        assert no_retry_sleep.call_count == 1

    def test_cli_error_raises_with_stderr(self, gh_config):
        adapter = _make_adapter(gh_config, gh_logged_in=True)
        with patch(RUN, return_value=_completed(1, "", "gh: Not Found (HTTP 404)")):
            with pytest.raises(RuntimeError, match="HTTP 404"):
                adapter.get_card_title("GH-1")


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
        responses.add(responses.GET, comments_url, json=[], status=200)
        responses.add(responses.POST, comments_url, json={"id": 1}, status=201)
        responses.add(
            responses.GET, comments_url,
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

    @responses.activate
    def test_clear_cache_without_key_clears_everything(self, gh_adapter):
        responses.add(responses.GET, f"{API}/issues/1", json={"number": 1, "title": "A"})
        responses.add(responses.GET, f"{API}/issues/2", json={"number": 2, "title": "B"})
        responses.add(responses.GET, f"{API}/issues/1/comments", json=[])
        gh_adapter.get_card_title("GH-1")
        gh_adapter.get_card_title("GH-2")
        gh_adapter.get_card_comments("GH-1")
        gh_adapter.clear_cache()
        gh_adapter.get_card_title("GH-1")
        gh_adapter.get_card_title("GH-2")
        gh_adapter.get_card_comments("GH-1")
        assert len(responses.calls) == 6

    @responses.activate
    def test_get_card_key_replaces_stale_cached_issue(self, gh_adapter):
        responses.add(responses.GET, f"{API}/issues/7", json={"number": 7, "title": "OLD"})
        responses.add(responses.GET, f"{API}/issues/7", json={"number": 7, "title": "NEW"})
        assert gh_adapter.get_card_title("GH-7") == "OLD"
        assert gh_adapter.get_card_key("7") == "GH-7"
        assert gh_adapter.get_card_title("GH-7") == "NEW"


class TestGitHubGetCardsInStatus:
    @responses.activate
    def test_pages_and_skips_pull_requests(self, gh_adapter):
        responses.add(responses.GET, f"{API}/issues", json=[
            {"number": 1}, {"number": 2, "pull_request": {}}, {"number": 3}, {"number": 4},
        ])
        responses.add(responses.GET, f"{API}/issues", json=[{"number": 5}, {"number": 6}])
        assert gh_adapter.get_cards_in_status("status:todo", max_count=2, start_at=2) == ["4", "5"]
        urls = [c.request.url for c in responses.calls]
        assert len(urls) == 2
        assert "labels=status%3Atodo" in urls[0]
        assert "page=1" in urls[0] and "page=2" in urls[1]

    @responses.activate
    def test_start_at_beyond_results(self, gh_adapter):
        responses.add(responses.GET, f"{API}/issues", json=[{"number": 1}])
        assert gh_adapter.get_cards_in_status("status:todo", max_count=5, start_at=5) == []

    def test_no_status_returns_empty(self, gh_adapter):
        assert gh_adapter.get_cards_in_status("", 5, 0) == []


class TestGitHubComments:
    @responses.activate
    def test_comments_are_paginated(self, gh_adapter):
        page1 = [{"user": {"login": "u"}, "created_at": f"t{i}", "body": f"c{i}"} for i in range(100)]
        page2 = [{"user": {"login": "u"}, "created_at": "t100",
                  "body": "PR opened: https://github.com/owner/repo/pull/9"}]
        responses.add(responses.GET, f"{API}/issues/1/comments", json=page1)
        responses.add(responses.GET, f"{API}/issues/1/comments", json=page2)
        text = gh_adapter.get_card_comments("GH-1")
        assert text.rstrip().endswith("https://github.com/owner/repo/pull/9")
        assert text.count("Author: u") == 101
        urls = [c.request.url for c in responses.calls]
        assert "per_page=100" in urls[0] and "page=1" in urls[0]
        assert "page=2" in urls[1]


class TestGitHubTransition:
    @responses.activate
    def test_swaps_status_labels_without_touching_others(self, gh_adapter):
        responses.add(responses.GET, f"{API}/issues/7", json={
            "number": 7, "labels": [{"name": "status:agent"}]})
        # A human adds labels while Claude runs; the transition must re-read.
        responses.add(responses.GET, f"{API}/issues/7", json={
            "number": 7, "labels": [{"name": "status:agent"}, {"name": "priority:high"},
                                    {"name": "status:review"}]})
        responses.add(responses.POST, f"{API}/issues/7/labels", json=[])
        responses.add(responses.DELETE, f"{API}/issues/7/labels/status%3Aagent", json=[])
        responses.add(responses.DELETE, f"{API}/issues/7/labels/status%3Areview", json=[])

        gh_adapter.get_card_title("GH-7")
        gh_adapter.transition("GH-7", "status:qa")

        assert "PATCH" not in _methods()
        assert _methods() == ["GET", "GET", "POST", "DELETE", "DELETE"]
        post = [c for c in responses.calls if c.request.method == "POST"][0]
        assert json.loads(post.request.body) == {"labels": ["status:qa"]}

    @responses.activate
    def test_missing_old_label_is_tolerated(self, gh_adapter):
        responses.add(responses.GET, f"{API}/issues/7", json={
            "number": 7, "labels": [{"name": "status:agent"}]})
        responses.add(responses.POST, f"{API}/issues/7/labels", json=[])
        responses.add(responses.DELETE, f"{API}/issues/7/labels/status%3Aagent", status=404,
                      json={"message": "Label does not exist"})
        gh_adapter.transition("GH-7", "status:qa")

    @responses.activate
    def test_add_failure_raises(self, gh_adapter):
        responses.add(responses.GET, f"{API}/issues/7", json={
            "number": 7, "labels": [{"name": "status:agent"}]})
        responses.add(responses.POST, f"{API}/issues/7/labels", status=422,
                      json={"message": "Validation Failed"})
        with pytest.raises(requests.HTTPError, match="HTTP 422"):
            gh_adapter.transition("GH-7", "status:qa")
        assert "DELETE" not in _methods()

    @responses.activate
    def test_target_already_present(self, gh_adapter):
        responses.add(responses.GET, f"{API}/issues/7", json={
            "number": 7, "labels": [{"name": "Status:QA"}, {"name": "bug"}]})
        gh_adapter.transition("GH-7", "status:qa")
        assert _methods() == ["GET"]

    @responses.activate
    def test_status_prefix_is_case_insensitive(self, gh_adapter):
        responses.add(responses.GET, f"{API}/issues/7", json={
            "number": 7, "labels": [{"name": "Status:Agent"}]})
        responses.add(responses.POST, f"{API}/issues/7/labels", json=[])
        responses.add(responses.DELETE, f"{API}/issues/7/labels/Status%3AAgent", json=[])
        gh_adapter.transition("GH-7", "status:qa")
        assert _methods() == ["GET", "POST", "DELETE"]

    @responses.activate
    def test_transition_invalidates_cache(self, gh_adapter):
        responses.add(responses.GET, f"{API}/issues/7", json={
            "number": 7, "labels": [{"name": "status:agent"}]})
        responses.add(responses.POST, f"{API}/issues/7/labels", json=[])
        responses.add(responses.DELETE, f"{API}/issues/7/labels/status%3Aagent", json=[])
        responses.add(responses.GET, f"{API}/issues/7", json={
            "number": 7, "labels": [{"name": "status:qa"}]})
        gh_adapter.transition("GH-7", "status:qa")
        assert gh_adapter.get_card_status("GH-7") == "qa|status:qa"


class TestGitHubCardType:
    @pytest.mark.parametrize("labels,expected", [
        ([{"name": "bug"}], "Bug"),
        ([{"name": "repo:web"}, {"name": "enhancement"}], "Feature"),
        (["Feature"], "Feature"),
        ([{"name": "type: task"}], "Task"),
        ([{"name": "good first issue"}, {"name": "help wanted"}], "Issue"),
        ([], "Issue"),
    ])
    @responses.activate
    def test_canonical_type_from_labels(self, gh_adapter, labels, expected):
        responses.add(responses.GET, f"{API}/issues/1", json={"number": 1, "labels": labels})
        assert gh_adapter.get_card_type("GH-1") == expected

    @responses.activate
    def test_native_issue_type_wins(self, gh_adapter):
        responses.add(responses.GET, f"{API}/issues/1", json={
            "number": 1, "type": {"name": "Task"}, "labels": [{"name": "bug"}]})
        assert gh_adapter.get_card_type("GH-1") == "Task"

    @responses.activate
    def test_summary_uses_canonical_type(self, gh_adapter):
        responses.add(responses.GET, f"{API}/issues/1", json={
            "number": 1, "title": "T", "labels": [{"name": "Status:QA"}, {"name": "bug"},
                                                   {"name": "Priority:High"}]})
        summary = gh_adapter.get_card_summary("GH-1")
        assert "Type: Bug" in summary
        assert "Status: QA" in summary
        assert "Priority: High" in summary


class TestGitHubStatusAndLinks:
    @responses.activate
    def test_status_from_label_with_configured_display_name(self, gh_config):
        gh_config.adapter_statuses = {"STATUS_status_qa": "QA Review"}
        adapter = _make_adapter(gh_config)
        adapter.use_cli = False
        responses.add(responses.GET, f"{API}/issues/1", json={
            "number": 1, "state": "open", "labels": [{"name": "bug"}, {"name": "status:qa"}]})
        assert adapter.get_card_status("GH-1") == "QA Review|status:qa"

    @pytest.mark.parametrize("state", ["open", "closed"])
    @responses.activate
    def test_status_without_label_uses_issue_state(self, gh_adapter, state):
        responses.add(responses.GET, f"{API}/issues/1", json={
            "number": 1, "state": state, "labels": []})
        assert gh_adapter.get_card_status("GH-1") == f"{state}|{state}"

    @responses.activate
    def test_links_parsed_from_body(self, gh_adapter):
        body = (
            "Fix the login flow. See #1 for context.\n\n"
            "Depends on #12 and #13.\n"
            "Blocked by owner/repo#14, other/repo#99\n"
            "blocked by https://github.com/owner/repo/issues/15\n"
            "Related to #16"
        )
        responses.add(responses.GET, f"{API}/issues/1", json={"number": 1, "body": body, "labels": []})
        responses.add(responses.GET, f"{API}/issues/12", json={
            "number": 12, "state": "open", "labels": [{"name": "status:qa"}]})
        responses.add(responses.GET, f"{API}/issues/13", json={"number": 13, "state": "closed", "labels": []})
        responses.add(responses.GET, f"{API}/issues/14", json={"number": 14, "state": "open", "labels": []})
        responses.add(responses.GET, f"{API}/issues/15", status=404, json={"message": "Not Found"})
        lines = gh_adapter.get_card_links("GH-1").splitlines()
        assert lines == [
            "blocks|inward|GH-12|qa|status:qa",
            "blocks|inward|GH-14|open|open",
            "blocks|inward|GH-15|Unknown|",
        ]
        fetched = {c.request.url.rsplit("/", 1)[-1] for c in responses.calls}
        assert "16" not in fetched and "99" not in fetched

    @responses.activate
    def test_no_dependency_references(self, gh_adapter):
        responses.add(responses.GET, f"{API}/issues/1", json={"number": 1, "body": "Plain body #3"})
        assert gh_adapter.get_card_links("GH-1") == ""
