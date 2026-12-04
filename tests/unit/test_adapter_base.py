"""Unit tests for the shared adapter helpers in sortafit.adapters.base.

Covers the HTTP retry/timeout helper used by every adapter and the
canonical issue-type mapping shared by the label-based adapters.
"""
from email.utils import format_datetime
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest
import requests
import responses

from sortafit.adapters import base
from sortafit.adapters.base import (
    DEFAULT_TIMEOUT,
    MAX_RETRIES,
    MAX_RETRY_WAIT,
    BoardAdapter,
    canonical_issue_type,
    request_with_retry,
    retry_wait_seconds,
)

URL = "https://board.test/api"


@pytest.fixture
def sleeps():
    with patch.object(base, "_sleep") as fake:
        yield fake


def _resp(status: int, headers: dict | None = None) -> requests.Response:
    r = requests.Response()
    r.status_code = status
    r.headers.update(headers or {})
    return r


class TestRetryWaitSeconds:
    def test_success_is_not_retried(self):
        assert retry_wait_seconds(_resp(200), 0) is None

    def test_client_errors_are_not_retried(self):
        assert retry_wait_seconds(_resp(400), 0) is None
        assert retry_wait_seconds(_resp(404), 0) is None

    def test_plain_403_is_not_retried(self):
        # A permissions error must fail fast, not be retried.
        assert retry_wait_seconds(_resp(403), 0) is None

    def test_429_honours_retry_after_seconds(self):
        assert retry_wait_seconds(_resp(429, {"Retry-After": "7"}), 0) == 7

    def test_retry_after_http_date(self):
        when = datetime.now(timezone.utc) + timedelta(seconds=30)
        wait = retry_wait_seconds(_resp(503, {"Retry-After": format_datetime(when, usegmt=True)}), 0)
        assert 25 <= wait <= 31

    def test_503_without_header_backs_off_exponentially(self):
        waits = [retry_wait_seconds(_resp(503), attempt) for attempt in range(3)]
        assert waits == sorted(waits)
        assert waits[0] >= 1
        assert all(w <= MAX_RETRY_WAIT for w in waits)

    def test_wait_is_capped(self):
        assert retry_wait_seconds(_resp(429, {"Retry-After": "90"}), 0) == MAX_RETRY_WAIT

    def test_wait_beyond_retry_budget_gives_up(self):
        # Waiting an hour cannot succeed within the retry budget; fail now.
        assert retry_wait_seconds(_resp(429, {"Retry-After": "3600"}), 0) is None

    def test_github_secondary_rate_limit_403_with_retry_after(self):
        assert retry_wait_seconds(_resp(403, {"Retry-After": "5"}), 0) == 5

    def test_github_primary_rate_limit_403_uses_reset(self):
        reset = int(datetime.now(timezone.utc).timestamp()) + 20
        wait = retry_wait_seconds(
            _resp(403, {"x-ratelimit-remaining": "0", "x-ratelimit-reset": str(reset)}), 0)
        assert 15 <= wait <= 21


class TestRequestWithRetry:
    @responses.activate
    def test_applies_default_timeout(self, sleeps):
        responses.add(responses.GET, URL, json={}, status=200)
        request_with_retry(requests.Session(), "GET", URL, label="Test")
        assert responses.calls[0].request.req_kwargs["timeout"] == DEFAULT_TIMEOUT

    @responses.activate
    def test_retries_429_then_succeeds(self, sleeps):
        responses.add(responses.GET, URL, status=429, headers={"Retry-After": "3"})
        responses.add(responses.GET, URL, json={"ok": True}, status=200)
        resp = request_with_retry(requests.Session(), "GET", URL, label="Test")
        assert resp.status_code == 200
        sleeps.assert_called_once_with(3)
        assert len(responses.calls) == 2

    @responses.activate
    def test_retries_503_then_succeeds(self, sleeps):
        responses.add(responses.GET, URL, status=503)
        responses.add(responses.GET, URL, status=503)
        responses.add(responses.GET, URL, json={}, status=200)
        resp = request_with_retry(requests.Session(), "GET", URL, label="Test")
        assert resp.status_code == 200
        assert sleeps.call_count == 2

    @responses.activate
    def test_gives_up_after_max_retries(self, sleeps):
        responses.add(responses.GET, URL, status=429, headers={"Retry-After": "1"})
        resp = request_with_retry(requests.Session(), "GET", URL, label="Test")
        assert resp.status_code == 429
        assert len(responses.calls) == MAX_RETRIES + 1
        assert sleeps.call_count == MAX_RETRIES

    @responses.activate
    def test_does_not_retry_500(self, sleeps):
        responses.add(responses.GET, URL, status=500)
        resp = request_with_retry(requests.Session(), "GET", URL, label="Test")
        assert resp.status_code == 500
        assert len(responses.calls) == 1
        sleeps.assert_not_called()

    @responses.activate
    def test_network_errors_propagate_unretried(self, sleeps):
        responses.add(responses.POST, URL, body=requests.ConnectionError("down"))
        with pytest.raises(requests.ConnectionError):
            request_with_retry(requests.Session(), "POST", URL, label="Test", json={})
        assert len(responses.calls) == 1


class TestCanonicalIssueType:
    @pytest.mark.parametrize("label,expected", [
        ("bug", "Bug"), ("Bug", "Bug"), ("BUG", "Bug"), ("type: bug", "Bug"),
        ("type:bug", "Bug"), ("kind/bug", "Bug"), ("defect", "Bug"),
        ("feature", "Feature"), ("enhancement", "Feature"), ("Feature Request", "Feature"),
        ("task", "Task"), ("chore", "Task"), ("story", "Story"), ("user story", "Story"),
        ("epic", "Epic"), ("improvement", "Improvement"), ("documentation", "Documentation"),
    ])
    def test_known_type_labels(self, label, expected):
        assert canonical_issue_type(label) == expected

    @pytest.mark.parametrize("label", [
        "repo:frontend", "priority:high", "status:todo", "good first issue", "help wanted", "",
    ])
    def test_non_type_labels(self, label):
        assert canonical_issue_type(label) is None


class TestBoardAdapterDefaults:
    def test_clear_cache_default_accepts_no_argument(self):
        class Minimal(BoardAdapter):
            def get_cards_in_status(self, status, max_count=10, start_at=0): return []
            def get_card_key(self, issue_id): return ""
            def get_card_title(self, issue_key): return ""
            def get_card_type(self, issue_key): return ""
            def get_card_description(self, issue_key): return ""
            def get_card_comments(self, issue_key, for_prompt=False): return ""
            def get_card_labels(self, issue_key): return []
            def update_description(self, issue_key, markdown): pass
            def add_comment(self, issue_key, comment): pass
            def transition(self, issue_key, transition_id, target_status=None): pass
            def discover(self): return ""

        adapter = Minimal()
        assert adapter.clear_cache() is None
        assert adapter.get_card_status("X-1") == ""
        assert adapter.get_card_links("X-1") == ""
