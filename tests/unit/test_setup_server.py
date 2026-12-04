"""Unit tests for the setup wizard HTTP server — dashboard route (SF-20)."""
import http.client
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
from http.server import HTTPServer
from pathlib import Path

import pytest

import sortafit.setup.server as server_mod
from sortafit.config import parse_env_file
from sortafit.setup.server import (
    API_ROUTES,
    SetupHandler,
    _handle_load_config,
    _handle_save_config,
    _handle_test_repo_connectivity,
    _parse_target_repos,
    _serialize_target_repos,
    _validate_repo_label,
    _validate_repo_path,
)


DASHBOARD_HTML = """\
<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="session-token" content="{{SESSION_TOKEN}}">
<title>Sorta.Fit - Dashboard</title>
</head>
<body><h1>Dashboard</h1></body>
</html>
"""

INDEX_HTML = """\
<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="session-token" content="{{SESSION_TOKEN}}">
<title>Sorta.Fit - Setup Wizard</title>
</head>
<body><h1>Setup Wizard</h1></body>
</html>
"""

TEST_TOKEN = "test-session-token-do-not-use"


@pytest.fixture()
def setup_dir(tmp_path):
    """Create a temporary setup directory with both HTML files."""
    d = tmp_path / "setup"
    d.mkdir()
    (d / "dashboard.html").write_text(DASHBOARD_HTML, encoding="utf-8")
    (d / "index.html").write_text(INDEX_HTML, encoding="utf-8")
    return d


def _start_server(setup_dir, sorta_root, dashboard_only=False):
    """Start the real (threaded) setup server on an ephemeral port."""
    SetupHandler.setup_dir = setup_dir
    SetupHandler.sorta_root = sorta_root
    SetupHandler.session_token = TEST_TOKEN
    SetupHandler.dashboard_only = dashboard_only

    server = server_mod.create_server(("127.0.0.1", 0))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server


def _stop_server(server):
    server.shutdown()
    server.server_close()
    SetupHandler.dashboard_only = False


@pytest.fixture()
def server_address(setup_dir, tmp_path):
    """Start the setup server with SetupHandler in a background thread.

    Yields (host, port) and tears down after the test.
    """
    server = _start_server(setup_dir, tmp_path)
    host, port = server.server_address[:2]
    yield host, port
    _stop_server(server)


@pytest.fixture()
def dashboard_server_address(setup_dir, tmp_path):
    """Start the server in dashboard-only mode (``main(dashboard_only=True)``)."""
    server = _start_server(setup_dir, tmp_path, dashboard_only=True)
    host, port = server.server_address[:2]
    yield host, port
    _stop_server(server)


def _get(host, port, path, host_header=None):
    """Issue a GET request and return (status, headers, body)."""
    conn = http.client.HTTPConnection(host, port, timeout=5)
    headers = {"Host": host_header} if host_header is not None else {}
    conn.request("GET", path, headers=headers)
    resp = conn.getresponse()
    body = resp.read().decode("utf-8")
    headers = dict(resp.getheaders())
    conn.close()
    return resp.status, headers, body


def _post(host, port, path, payload=None, token=TEST_TOKEN, host_header=None):
    """Issue an authenticated POST request and return (status, body)."""
    conn = http.client.HTTPConnection(host, port, timeout=5)
    raw = json.dumps(payload or {})
    headers = {"Content-Type": "application/json", "X-Session-Token": token}
    if host_header is not None:
        headers["Host"] = host_header
    conn.request("POST", path, body=raw, headers=headers)
    resp = conn.getresponse()
    body = resp.read().decode("utf-8")
    conn.close()
    return resp.status, body


def _post_raw(host, port, path, raw_body, token=TEST_TOKEN):
    """POST raw bytes (no JSON encoding) and return (status, body)."""
    conn = http.client.HTTPConnection(host, port, timeout=10)
    headers = {"Content-Type": "application/json", "X-Session-Token": token}
    conn.request("POST", path, body=raw_body, headers=headers)
    resp = conn.getresponse()
    body = resp.read().decode("utf-8")
    conn.close()
    return resp.status, body


def _recv_all(sock):
    chunks = []
    while True:
        chunk = sock.recv(65536)
        if not chunk:
            break
        chunks.append(chunk)
    return b"".join(chunks)


class TestDashboardRoute:
    """Tests for GET /dashboard."""

    def test_returns_200_with_html_content_type(self, server_address):
        host, port = server_address
        status, headers, _ = _get(host, port, "/dashboard")
        assert status == 200
        assert headers["Content-Type"] == "text/html; charset=utf-8"

    def test_session_token_is_injected(self, server_address):
        host, port = server_address
        status, _, body = _get(host, port, "/dashboard")
        assert status == 200
        assert TEST_TOKEN in body
        assert "{{SESSION_TOKEN}}" not in body

    def test_dashboard_trailing_slash(self, server_address):
        host, port = server_address
        status, headers, body = _get(host, port, "/dashboard/")
        assert status == 200
        assert headers["Content-Type"] == "text/html; charset=utf-8"
        assert TEST_TOKEN in body


class TestDashboardSubRoutes:
    """Tests for GET /dashboard/* SPA sub-routes (SF-23)."""

    def test_dashboard_logs_serves_dashboard_html(self, server_address):
        host, port = server_address
        status, headers, body = _get(host, port, "/dashboard/logs")
        assert status == 200
        assert headers["Content-Type"] == "text/html; charset=utf-8"
        assert TEST_TOKEN in body
        assert "{{SESSION_TOKEN}}" not in body

    def test_dashboard_arbitrary_subpath(self, server_address):
        host, port = server_address
        status, headers, body = _get(host, port, "/dashboard/status")
        assert status == 200
        assert headers["Content-Type"] == "text/html; charset=utf-8"


class TestDashboardMissingFile:
    """Tests for GET /dashboard when dashboard.html is absent."""

    def test_missing_dashboard_returns_500(self, tmp_path):
        setup_dir = tmp_path / "setup"
        setup_dir.mkdir()
        (setup_dir / "index.html").write_text(INDEX_HTML, encoding="utf-8")
        # No dashboard.html

        SetupHandler.setup_dir = setup_dir
        SetupHandler.sorta_root = tmp_path
        SetupHandler.session_token = TEST_TOKEN

        server = HTTPServer(("127.0.0.1", 0), SetupHandler)
        host, port = server.server_address
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        try:
            status, _, body = _get(host, port, "/dashboard")
            assert status == 500
            data = json.loads(body)
            assert "error" in data
            assert "dashboard.html" in data["error"]
        finally:
            server.shutdown()
            server.server_close()


class TestExistingRoutesUnchanged:
    """Regression tests — existing routes still work after adding /dashboard."""

    def test_root_serves_index_html(self, server_address):
        host, port = server_address
        status, headers, body = _get(host, port, "/")
        assert status == 200
        assert headers["Content-Type"] == "text/html; charset=utf-8"
        assert "Setup Wizard" in body
        assert TEST_TOKEN in body
        assert "{{SESSION_TOKEN}}" not in body

    def test_api_runner_status_get_returns_405(self, server_address):
        host, port = server_address
        status, _, body = _get(host, port, "/api/runner-status")
        assert status == 405
        data = json.loads(body)
        assert "Method not allowed" in data["error"]


class TestSaveConfigByokSection:
    """Verify the generated .env contains the BYOK section."""

    def test_anthropic_api_key_included(self, tmp_path):
        from sortafit.setup.server import _handle_save_config

        body = {
            "adapter": "jira",
            "env": {
                "BOARD_ADAPTER": "jira",
                "BOARD_DOMAIN": "test.atlassian.net",
                "BOARD_API_TOKEN": "test-token-do-not-use",
                "BOARD_PROJECT_KEY": "TEST",
                "BOARD_EMAIL": "test@example.com",
                "ANTHROPIC_API_KEY": "sk-ant-byok-do-not-use",
            },
            "adapterConfig": {},
        }
        status, payload = _handle_save_config(body, tmp_path)
        assert status == 200
        assert payload["success"] is True

        env_text = (tmp_path / ".env").read_text(encoding="utf-8")
        assert "ANTHROPIC_API_KEY=sk-ant-byok-do-not-use" in env_text
        assert "BYOK" in env_text

    def test_anthropic_api_key_with_special_chars_quoted(self, tmp_path):
        from sortafit.setup.server import _handle_save_config

        body = {
            "adapter": "jira",
            "env": {
                "BOARD_ADAPTER": "jira",
                "BOARD_DOMAIN": "test.atlassian.net",
                "BOARD_API_TOKEN": "test-token",
                "BOARD_PROJECT_KEY": "TEST",
                "BOARD_EMAIL": "test@example.com",
                "ANTHROPIC_API_KEY": "key with spaces",
            },
            "adapterConfig": {},
        }
        _handle_save_config(body, tmp_path)
        env_text = (tmp_path / ".env").read_text(encoding="utf-8")
        assert 'ANTHROPIC_API_KEY="key with spaces"' in env_text

    def test_empty_anthropic_api_key(self, tmp_path):
        from sortafit.setup.server import _handle_save_config

        body = {
            "adapter": "jira",
            "env": {
                "BOARD_ADAPTER": "jira",
                "BOARD_DOMAIN": "test.atlassian.net",
                "BOARD_API_TOKEN": "test-token",
                "BOARD_PROJECT_KEY": "TEST",
                "BOARD_EMAIL": "test@example.com",
            },
            "adapterConfig": {},
        }
        _handle_save_config(body, tmp_path)
        env_text = (tmp_path / ".env").read_text(encoding="utf-8")
        assert "ANTHROPIC_API_KEY=" in env_text


class TestSaveConfigTemplateHasNoLicensing:
    """The generated .env must not reference license keys, tiers, or seats."""

    def test_template_has_no_license_or_tier_references(self, tmp_path):
        body = {
            "adapter": "jira",
            "env": {
                "BOARD_ADAPTER": "jira",
                "BOARD_DOMAIN": "test.atlassian.net",
                "BOARD_API_TOKEN": "test-token-do-not-use",
                "BOARD_PROJECT_KEY": "TEST",
                "BOARD_EMAIL": "test@example.com",
                "TARGET_REPOS": "web=/abs/web",
                "DEFAULT_REPO": "web",
                "MAX_CONCURRENT_CARDS": "3",
                "ANTHROPIC_API_KEY": "sk-ant-test-do-not-use",
            },
            "adapterConfig": {},
        }
        status, _payload = _handle_save_config(body, tmp_path)
        assert status == 200

        env_text = (tmp_path / ".env").read_text(encoding="utf-8")
        lowered = env_text.lower()
        for needle in (
            "sorta_license_key",
            "seat_stale_days",
            "priority_support",
            "license",
            "tier",
            "upgrade",
        ):
            assert needle not in lowered, f"{needle!r} leaked into .env template"


class TestTestAnthropicKeyEndpoint:
    """Verify /api/test-anthropic-key is wired to the validator."""

    def test_endpoint_registered(self):
        from sortafit.setup.server import API_ROUTES

        assert "/api/test-anthropic-key" in API_ROUTES

    def test_empty_key_returns_failure(self, tmp_path):
        from sortafit.setup.server import _handle_test_anthropic_key

        status, payload = _handle_test_anthropic_key({"apiKey": ""}, tmp_path)
        assert status == 200
        assert payload["success"] is False

    def test_whitespace_key_returns_failure(self, tmp_path):
        from sortafit.setup.server import _handle_test_anthropic_key

        status, payload = _handle_test_anthropic_key({"apiKey": "   "}, tmp_path)
        assert status == 200
        assert payload["success"] is False

    def test_calls_validator(self, tmp_path, mocker):
        from sortafit.setup.server import _handle_test_anthropic_key

        mock_validate = mocker.patch(
            "sortafit.byok.validate_anthropic_key",
            return_value=(True, "ok"),
        )
        status, payload = _handle_test_anthropic_key(
            {"apiKey": "sk-ant-test-do-not-use"}, tmp_path
        )
        assert status == 200
        assert payload["success"] is True
        assert payload["message"] == "ok"
        mock_validate.assert_called_once_with("sk-ant-test-do-not-use", model=None)

    def test_returns_validator_failure(self, tmp_path, mocker):
        from sortafit.setup.server import _handle_test_anthropic_key

        mocker.patch(
            "sortafit.byok.validate_anthropic_key",
            return_value=(False, "Invalid API key (HTTP 401)"),
        )
        status, payload = _handle_test_anthropic_key(
            {"apiKey": "sk-ant-test-do-not-use"}, tmp_path
        )
        assert payload["success"] is False
        assert "Invalid" in payload["message"]

    def test_validates_with_minimal_env(self, tmp_path, mocker):
        """BYOK validation is available to everyone — no gating on .env contents."""
        from sortafit.setup.server import _handle_test_anthropic_key

        _write_minimal_env(tmp_path)
        mock_validate = mocker.patch(
            "sortafit.byok.validate_anthropic_key",
            return_value=(True, "ok"),
        )
        status, payload = _handle_test_anthropic_key(
            {"apiKey": "sk-ant-test-do-not-use"}, tmp_path
        )
        assert status == 200
        assert payload["success"] is True
        mock_validate.assert_called_once_with("sk-ant-test-do-not-use", model=None)


class TestLoadConfigPayload:
    def test_load_config_does_not_expose_license_tier(self, tmp_path):
        (tmp_path / ".env").write_text(
            "BOARD_ADAPTER=jira\n"
            "BOARD_DOMAIN=test.atlassian.net\n",
            encoding="utf-8",
        )
        status, payload = _handle_load_config({}, tmp_path)
        assert status == 200
        assert payload["success"] is True
        assert payload["env"]["BOARD_DOMAIN"] == "test.atlassian.net"
        assert "license_tier" not in payload
        assert "licenseTier" not in payload
        assert not any("licen" in key.lower() for key in payload)
        assert not any("tier" in key.lower() for key in payload)


class TestLicenseInfoRouteRemoved:
    """The `/api/license-info` endpoint no longer exists."""

    def test_route_not_registered(self):
        assert "/api/license-info" not in API_ROUTES
        assert not any("licen" in route for route in API_ROUTES)

    def test_post_license_info_returns_404(self, server_address):
        host, port = server_address
        status, body = _post(host, port, "/api/license-info")
        assert status == 404
        assert "Unknown API endpoint" in json.loads(body)["error"]


class TestPathTraversal:
    """Path traversal protection remains intact."""

    def test_traversal_via_dashboard_path_rejected(self, server_address):
        """A ``..`` segment is refused outright — it must not be served by the
        /dashboard SPA route (or anything else)."""
        host, port = server_address
        status, _, body = _get(host, port, "/dashboard/../index.html")
        assert status == 403
        assert TEST_TOKEN not in body

    @pytest.mark.parametrize("path", [
        "/../../etc/passwd",
        "/%2e%2e/%2e%2e/etc/passwd",
        "/dashboard/..%2f..%2f.env",
        "/static/..\\..\\.env",
    ])
    def test_encoded_and_plain_traversal_rejected(self, server_address, path):
        host, port = server_address
        status, _, body = _get(host, port, path)
        assert status == 403
        assert TEST_TOKEN not in body


# ── SF-40: Multi-repo wizard support ───────────────────────────────────


def _write_minimal_env(sorta_root: Path, extras: str = "") -> None:
    """Write a minimal valid .env so load_config does not crash."""
    body = (
        "BOARD_ADAPTER=jira\n"
        "BOARD_DOMAIN=test.atlassian.net\n"
        "BOARD_API_TOKEN=test-token-do-not-use\n"
        "BOARD_PROJECT_KEY=TEST\n"
        "BOARD_EMAIL=test@example.com\n"
    )
    if extras:
        body += extras
    (sorta_root / ".env").write_text(body, encoding="utf-8")


class TestValidateRepoLabel:
    """Label validation matches the runtime: ``[A-Za-z0-9._-]+``."""

    @pytest.mark.parametrize(
        "label",
        ["frontend", "back-end", "web_api", "v2", "a", "abc-123_xyz",
         "Frontend", "Web", "web.app", "x.y", "ABC"],
    )
    def test_accepts_valid_labels(self, label):
        assert _validate_repo_label(label) is True

    @pytest.mark.parametrize(
        "label",
        ["", "back end", "web/api", "back$end", "a=b", "a,b", "web\n"],
    )
    def test_rejects_invalid_labels(self, label):
        assert _validate_repo_label(label) is False

    @pytest.mark.parametrize(
        "label",
        ["frontend", "Web", "web.app", "a-b_c", "", "back end", "web/api", "a=b"],
    )
    def test_same_rule_as_load_config(self, label):
        """One shared pattern: a label the runner accepts never fails a save."""
        from sortafit.config import TARGET_REPOS_LABEL_RE
        assert _validate_repo_label(label) is bool(TARGET_REPOS_LABEL_RE.fullmatch(label))


class TestValidateRepoPath:
    """Path safety rules — absolute path, no shell metacharacters, no traversal."""

    def test_accepts_absolute_posix_path(self):
        ok, _ = _validate_repo_path("/abs/path/to/repo")
        assert ok is True

    def test_accepts_absolute_windows_path(self):
        ok, _ = _validate_repo_path("C:/Repos/project")
        assert ok is True

    def test_rejects_empty_path(self):
        ok, msg = _validate_repo_path("")
        assert ok is False
        assert msg

    def test_rejects_relative_path(self):
        ok, msg = _validate_repo_path("relative/path")
        assert ok is False
        assert "absolute" in msg.lower()

    @pytest.mark.parametrize(
        "metachar",
        [";", "&", "|", "$", "`", "<", ">", "\n", "\r", "\x00"],
    )
    def test_rejects_shell_metacharacters(self, metachar):
        ok, _ = _validate_repo_path(f"/path/with{metachar}meta")
        assert ok is False

    def test_rejects_traversal(self):
        ok, msg = _validate_repo_path("/abs/../etc/passwd")
        assert ok is False
        assert ".." in msg or "traversal" in msg.lower()


class TestSerializeAndParseTargetRepos:
    """The `label1=/path1,label2=/path2` registry serializer round-trip."""

    def test_serialize_empty_list_returns_empty_string(self):
        assert _serialize_target_repos([]) == ""

    def test_serialize_preserves_order(self):
        repos = [
            {"label": "frontend", "path": "/abs/web"},
            {"label": "backend", "path": "/abs/api"},
        ]
        assert _serialize_target_repos(repos) == "frontend=/abs/web,backend=/abs/api"

    def test_parse_round_trips_serialize(self):
        repos = [
            {"label": "frontend", "path": "/abs/web", "default": True},
            {"label": "backend", "path": "/abs/api", "default": False},
        ]
        raw = _serialize_target_repos(repos)
        parsed = _parse_target_repos(raw)
        assert parsed == [
            {"label": "frontend", "path": "/abs/web"},
            {"label": "backend", "path": "/abs/api"},
        ]

    def test_parse_empty_string_returns_empty_list(self):
        assert _parse_target_repos("") == []

    def test_parse_malformed_entry_is_dropped(self):
        result = _parse_target_repos("frontend=/abs/web,bogus,backend=/abs/api")
        labels = [r["label"] for r in result]
        assert "frontend" in labels
        assert "backend" in labels
        assert "bogus" not in labels


class TestHandleTestRepoConnectivity:
    """Connectivity-test endpoint covers path-exists, has-remote, has-base-branch."""

    def test_valid_repo_with_remote_passes_all_checks(self, test_git_repo, tmp_path):
        subprocess.run(
            [
                "git", "-C", str(test_git_repo),
                "remote", "add", "origin", "https://example.invalid/repo.git",
            ],
            check=True,
        )
        body = {"path": str(test_git_repo), "base_branch": "main"}
        status, data = _handle_test_repo_connectivity(body, tmp_path)

        assert status == 200
        assert data["success"] is True
        check_results = {c["name"]: c["ok"] for c in data["checks"]}
        assert check_results["path_exists"] is True
        assert check_results["has_remote"] is True
        assert check_results["has_base_branch"] is True

    def test_missing_path_fails_path_exists(self, tmp_path):
        body = {"path": str(tmp_path / "nope"), "base_branch": "main"}
        status, data = _handle_test_repo_connectivity(body, tmp_path)
        assert status == 200
        check_results = {c["name"]: c["ok"] for c in data["checks"]}
        assert check_results["path_exists"] is False
        assert data["success"] is False

    def test_repo_without_remote_fails_remote_check(self, test_git_repo, tmp_path):
        body = {"path": str(test_git_repo), "base_branch": "main"}
        status, data = _handle_test_repo_connectivity(body, tmp_path)
        assert status == 200
        check_results = {c["name"]: c["ok"] for c in data["checks"]}
        assert check_results["path_exists"] is True
        assert check_results["has_remote"] is False
        assert data["success"] is False

    def test_repo_missing_base_branch_fails_branch_check(self, test_git_repo, tmp_path):
        body = {"path": str(test_git_repo), "base_branch": "release-9.9"}
        status, data = _handle_test_repo_connectivity(body, tmp_path)
        assert status == 200
        check_results = {c["name"]: c["ok"] for c in data["checks"]}
        assert check_results["has_base_branch"] is False

    def test_rejects_relative_path(self, tmp_path):
        body = {"path": "relative/path", "base_branch": "main"}
        status, data = _handle_test_repo_connectivity(body, tmp_path)
        assert status == 400
        assert data["success"] is False

    def test_rejects_metacharacters(self, tmp_path):
        body = {"path": "/abs/path;rm -rf /", "base_branch": "main"}
        status, data = _handle_test_repo_connectivity(body, tmp_path)
        assert status == 400
        assert data["success"] is False

    def test_rejects_traversal(self, tmp_path):
        body = {"path": "/abs/../etc/passwd", "base_branch": "main"}
        status, data = _handle_test_repo_connectivity(body, tmp_path)
        assert status == 400
        assert data["success"] is False

    def test_missing_path_field_returns_400(self, tmp_path):
        status, data = _handle_test_repo_connectivity(
            {"base_branch": "main"}, tmp_path
        )
        assert status == 400
        assert data["success"] is False


class TestSaveConfigMultiRepo:
    """Save handler writes TARGET_REPOS / DEFAULT_REPO for every install."""

    def _adapter_dir(self, sorta_root: Path) -> None:
        (sorta_root / "adapters").mkdir(exist_ok=True)

    def test_writes_target_repos_and_default_repo_for_team(self, tmp_path):
        self._adapter_dir(tmp_path)
        env = {
            "BOARD_ADAPTER": "jira",
            "BOARD_DOMAIN": "test.atlassian.net",
            "BOARD_API_TOKEN": "test-token-do-not-use",
            "BOARD_PROJECT_KEY": "TEST",
            "BOARD_EMAIL": "test@example.com",
            "TARGET_REPO": "",
            "TARGET_REPOS": "frontend=/abs/web,backend=/abs/api",
            "DEFAULT_REPO": "frontend",
            "GIT_BASE_BRANCH": "main",
        }
        body = {"adapter": "jira", "env": env, "adapterConfig": {}}
        status, resp = _handle_save_config(body, tmp_path)
        assert status == 200
        assert resp["success"] is True
        env_after = parse_env_file(tmp_path / ".env")
        assert env_after["TARGET_REPOS"] == "frontend=/abs/web,backend=/abs/api"
        assert env_after["DEFAULT_REPO"] == "frontend"

    def test_omits_target_repos_when_payload_empty(self, tmp_path):
        self._adapter_dir(tmp_path)
        env = {
            "BOARD_ADAPTER": "jira",
            "BOARD_DOMAIN": "test.atlassian.net",
            "BOARD_API_TOKEN": "test-token-do-not-use",
            "BOARD_PROJECT_KEY": "TEST",
            "BOARD_EMAIL": "test@example.com",
            "TARGET_REPO": "",
            "TARGET_REPOS": "",
            "DEFAULT_REPO": "",
        }
        body = {"adapter": "jira", "env": env, "adapterConfig": {}}
        status, _resp = _handle_save_config(body, tmp_path)
        assert status == 200
        env_after = parse_env_file(tmp_path / ".env")
        assert env_after.get("TARGET_REPOS", "") == ""
        assert env_after.get("DEFAULT_REPO", "") == ""

    def test_drops_existing_target_repos_when_cleared(self, tmp_path):
        """A pre-existing TARGET_REPOS in .env must not leak through when the
        wizard payload clears it (user removed every repo)."""
        self._adapter_dir(tmp_path)
        (tmp_path / ".env").write_text(
            "BOARD_ADAPTER=jira\n"
            'TARGET_REPOS="frontend=/abs/web,backend=/abs/api"\n'
            "DEFAULT_REPO=frontend\n",
            encoding="utf-8",
        )
        env = {
            "BOARD_ADAPTER": "jira",
            "BOARD_DOMAIN": "test.atlassian.net",
            "BOARD_API_TOKEN": "test-token-do-not-use",
            "BOARD_PROJECT_KEY": "TEST",
            "BOARD_EMAIL": "test@example.com",
            "TARGET_REPOS": "",
            "DEFAULT_REPO": "",
        }
        body = {"adapter": "jira", "env": env, "adapterConfig": {}}
        status, _resp = _handle_save_config(body, tmp_path)
        assert status == 200
        env_after = parse_env_file(tmp_path / ".env")
        assert env_after.get("TARGET_REPOS", "") == ""
        assert env_after.get("DEFAULT_REPO", "") == ""

    def test_saves_target_repos_with_no_extra_env(self, tmp_path):
        """Multi-repo is available to everyone: a fresh install with only
        board settings keeps the registry and returns no warning."""
        self._adapter_dir(tmp_path)
        env = {
            "BOARD_ADAPTER": "jira",
            "BOARD_DOMAIN": "test.atlassian.net",
            "BOARD_API_TOKEN": "test-token-do-not-use",
            "BOARD_PROJECT_KEY": "TEST",
            "BOARD_EMAIL": "test@example.com",
            "TARGET_REPOS": "frontend=/abs/web",
            "DEFAULT_REPO": "frontend",
        }
        body = {"adapter": "jira", "env": env, "adapterConfig": {}}
        status, resp = _handle_save_config(body, tmp_path)
        assert status == 200
        assert resp["success"] is True
        assert "warning" not in resp
        env_after = parse_env_file(tmp_path / ".env")
        assert env_after["TARGET_REPOS"] == "frontend=/abs/web"
        assert env_after["DEFAULT_REPO"] == "frontend"

    def test_rejects_invalid_label(self, tmp_path):
        self._adapter_dir(tmp_path)
        env = {
            "BOARD_ADAPTER": "jira",
            "BOARD_DOMAIN": "test.atlassian.net",
            "BOARD_API_TOKEN": "test-token-do-not-use",
            "BOARD_PROJECT_KEY": "TEST",
            "BOARD_EMAIL": "test@example.com",
            "TARGET_REPOS": "Bad Label=/abs/web",
            "DEFAULT_REPO": "Bad Label",
        }
        body = {"adapter": "jira", "env": env, "adapterConfig": {}}
        status, resp = _handle_save_config(body, tmp_path)
        assert status == 400
        assert resp["success"] is False

    def test_accepts_labels_the_runtime_accepts(self, tmp_path, test_git_repo):
        """A hand-written ``Web`` / ``web.app`` label must not make every save 400."""
        from sortafit.config import load_config

        self._adapter_dir(tmp_path)
        (tmp_path / "adapters" / "jira.config.sh").write_text("", encoding="utf-8")
        registry = f"Web={test_git_repo},web.app={test_git_repo}"
        env = {
            "BOARD_ADAPTER": "jira",
            "BOARD_DOMAIN": "test.atlassian.net",
            "BOARD_API_TOKEN": "test-token-do-not-use",
            "BOARD_PROJECT_KEY": "TEST",
            "BOARD_EMAIL": "test@example.com",
            "TARGET_REPO": str(test_git_repo),
            "TARGET_REPOS": registry,
            "DEFAULT_REPO": "Web",
        }
        status, resp = _handle_save_config(
            {"adapter": "jira", "env": env, "adapterConfig": {}}, tmp_path,
        )
        assert status == 200, resp
        config = load_config(tmp_path / ".env", tmp_path)
        assert list(config.target_repos) == ["Web", "web.app"]
        assert config.default_repo == "Web"

    def test_rejects_duplicate_labels(self, tmp_path):
        self._adapter_dir(tmp_path)
        env = {
            "BOARD_ADAPTER": "jira",
            "BOARD_DOMAIN": "test.atlassian.net",
            "BOARD_API_TOKEN": "test-token-do-not-use",
            "BOARD_PROJECT_KEY": "TEST",
            "BOARD_EMAIL": "test@example.com",
            "TARGET_REPOS": "web=/abs/a,web=/abs/b",
            "DEFAULT_REPO": "web",
        }
        body = {"adapter": "jira", "env": env, "adapterConfig": {}}
        status, resp = _handle_save_config(body, tmp_path)
        assert status == 400
        assert resp["success"] is False

    def test_rejects_default_not_in_registry(self, tmp_path):
        self._adapter_dir(tmp_path)
        env = {
            "BOARD_ADAPTER": "jira",
            "BOARD_DOMAIN": "test.atlassian.net",
            "BOARD_API_TOKEN": "test-token-do-not-use",
            "BOARD_PROJECT_KEY": "TEST",
            "BOARD_EMAIL": "test@example.com",
            "TARGET_REPOS": "web=/abs/web",
            "DEFAULT_REPO": "missing",
        }
        body = {"adapter": "jira", "env": env, "adapterConfig": {}}
        status, resp = _handle_save_config(body, tmp_path)
        assert status == 400
        assert resp["success"] is False

    def test_rejects_relative_path_in_registry(self, tmp_path):
        self._adapter_dir(tmp_path)
        env = {
            "BOARD_ADAPTER": "jira",
            "BOARD_DOMAIN": "test.atlassian.net",
            "BOARD_API_TOKEN": "test-token-do-not-use",
            "BOARD_PROJECT_KEY": "TEST",
            "BOARD_EMAIL": "test@example.com",
            "TARGET_REPOS": "web=relative/path",
            "DEFAULT_REPO": "web",
        }
        body = {"adapter": "jira", "env": env, "adapterConfig": {}}
        status, resp = _handle_save_config(body, tmp_path)
        assert status == 400
        assert resp["success"] is False


class TestLoadConfigMultiRepo:
    """Load handler surfaces TARGET_REPOS / DEFAULT_REPO so the SPA can re-hydrate."""

    def test_load_returns_target_repos_and_default(self, tmp_path):
        (tmp_path / "adapters").mkdir()
        _write_minimal_env(
            tmp_path,
            extras='TARGET_REPOS="frontend=/abs/web,backend=/abs/api"\nDEFAULT_REPO=frontend\n',
        )
        status, data = _handle_load_config({}, tmp_path)
        assert status == 200
        assert data["env"]["TARGET_REPOS"] == "frontend=/abs/web,backend=/abs/api"
        assert data["env"]["DEFAULT_REPO"] == "frontend"

    def test_round_trip_save_then_load(self, tmp_path):
        (tmp_path / "adapters").mkdir()
        env = {
            "BOARD_ADAPTER": "jira",
            "BOARD_DOMAIN": "test.atlassian.net",
            "BOARD_API_TOKEN": "test-token-do-not-use",
            "BOARD_PROJECT_KEY": "TEST",
            "BOARD_EMAIL": "test@example.com",
            "TARGET_REPO": "",
            "TARGET_REPOS": "frontend=/abs/web,backend=/abs/api",
            "DEFAULT_REPO": "backend",
        }
        body = {"adapter": "jira", "env": env, "adapterConfig": {}}
        save_status, _resp = _handle_save_config(body, tmp_path)
        assert save_status == 200
        _load_status, load_data = _handle_load_config({}, tmp_path)
        assert load_data["env"]["TARGET_REPOS"] == "frontend=/abs/web,backend=/abs/api"
        assert load_data["env"]["DEFAULT_REPO"] == "backend"


class TestCheckDependencies:
    """Step 1 of the wizard: checks the tools the runner really needs."""

    @pytest.fixture(autouse=True)
    def _all_tools_found(self, monkeypatch):
        import sortafit.setup.server as server
        monkeypatch.setattr(server, "_which", lambda name: f"/usr/bin/{name}")
        monkeypatch.setattr(server, "_get_version", lambda path: "1.0.0")

    def _deps(self, tmp_path):
        from sortafit.setup.server import _handle_check_dependencies
        status, data = _handle_check_dependencies({}, tmp_path)
        assert status == 200
        return {d["name"]: d for d in data["dependencies"]}

    def test_node_is_not_checked(self, tmp_path):
        deps = self._deps(tmp_path)
        assert "node" not in deps
        for name in ("git", "claude", "gh", "python-packages"):
            assert name in deps

    def test_python_packages_found_in_test_environment(self, tmp_path):
        deps = self._deps(tmp_path)
        assert deps["python-packages"]["found"] is True
        assert deps["python-packages"]["path"] == sys.executable

    def test_missing_package_reported_by_pip_name(self, tmp_path, monkeypatch):
        import importlib.util
        import sortafit.setup.server as server

        real_find_spec = importlib.util.find_spec

        def fake_find_spec(name, *args, **kwargs):
            if name in ("jwt", "requests"):
                return None
            return real_find_spec(name, *args, **kwargs)

        monkeypatch.setattr(server.importlib.util, "find_spec", fake_find_spec)
        assert server._missing_python_packages() == ["requests", "PyJWT"]

        entry = self._deps(tmp_path)["python-packages"]
        assert entry["found"] is False
        assert "requests" in entry["version"] and "PyJWT" in entry["version"]
        assert entry["install_cmd"].endswith(" -m pip install -e .")
        assert entry["install_dir"] == str(tmp_path)

    def test_install_cmd_uses_the_wizard_interpreter(self, monkeypatch):
        import sortafit.setup.server as server
        monkeypatch.setattr(sys, "executable", "/opt/venv/bin/python")
        assert server._pip_install_cmd() == "/opt/venv/bin/python -m pip install -e ."

    def test_install_cmd_quotes_paths_with_spaces(self, monkeypatch):
        import sortafit.setup.server as server
        monkeypatch.setattr(sys, "executable", "/Users/Jane Doe/venv/bin/python")
        monkeypatch.setattr(server.platform, "system", lambda: "Darwin")
        assert server._pip_install_cmd() == (
            '"/Users/Jane Doe/venv/bin/python" -m pip install -e .'
        )

    def test_install_cmd_on_windows_is_powershell_safe(self, monkeypatch):
        import sortafit.setup.server as server
        monkeypatch.setattr(
            sys, "executable", r"C:\Program Files\Python313\python.exe",
        )
        monkeypatch.setattr(server.platform, "system", lambda: "Windows")
        assert server._pip_install_cmd() == (
            r'& "C:\Program Files\Python313\python.exe" -m pip install -e .'
        )


class TestSaveConfigPollIntervals:
    """The wizard writes the adaptive busy/idle intervals, not the legacy one.

    ``POLL_INTERVAL`` overrides both adaptive intervals in ``load_config`` when
    they are unset, so writing it pinned every wizard-made config to a single
    interval regardless of whether the last cycle found work.
    """

    def _save(self, tmp_path, extra_env=None):
        env = {
            "BOARD_ADAPTER": "jira",
            "BOARD_DOMAIN": "test.atlassian.net",
            "BOARD_API_TOKEN": "test-token-do-not-use",
            "BOARD_PROJECT_KEY": "TEST",
        }
        env.update(extra_env or {})
        status, _payload = _handle_save_config(
            {"adapter": "jira", "env": env, "adapterConfig": {}}, tmp_path,
        )
        assert status == 200
        return parse_env_file(tmp_path / ".env")

    def test_writes_busy_and_idle_intervals(self, tmp_path):
        saved = self._save(tmp_path, {
            "POLL_INTERVAL_ACTIVE": "120",
            "POLL_INTERVAL_IDLE": "1800",
        })
        assert saved["POLL_INTERVAL_ACTIVE"] == "120"
        assert saved["POLL_INTERVAL_IDLE"] == "1800"
        assert "POLL_INTERVAL" not in saved

    def test_defaults_match_the_runner(self, tmp_path):
        saved = self._save(tmp_path)
        assert saved["POLL_INTERVAL_ACTIVE"] == "300"
        assert saved["POLL_INTERVAL_IDLE"] == "900"
        assert "POLL_INTERVAL" not in saved

    def test_legacy_poll_interval_is_dropped_on_resave(self, tmp_path):
        (tmp_path / ".env").write_text("POLL_INTERVAL=3600\n", encoding="utf-8")
        saved = self._save(tmp_path, {
            "POLL_INTERVAL_ACTIVE": "300",
            "POLL_INTERVAL_IDLE": "900",
        })
        assert "POLL_INTERVAL" not in saved


# ── Hardening: DNS rebinding, secrets, .env injection, request handling ──

REPO_ROOT = Path(__file__).resolve().parents[2]
WIZARD_HTML = REPO_ROOT / "setup" / "index.html"
DASHBOARD_PAGE_HTML = REPO_ROOT / "setup" / "dashboard.html"

NODE = shutil.which("node")
needs_node = pytest.mark.skipif(NODE is None, reason="node is not installed")

FAKE_SECRETS = {
    "BOARD_API_TOKEN": "test-token-do-not-use",
    "ANTHROPIC_API_KEY": "sk-ant-test-do-not-use",
    "SLACK_WEBHOOK_URL": "https://hooks.example.invalid/slack-do-not-use",
    "TEAMS_WEBHOOK_URL": "https://hooks.example.invalid/teams-do-not-use",
    "SORTA_TEAM_SERVER_TOKEN": "team-token-do-not-use",
    "CLOUD_COMPANION_TOKEN": "companion-token-do-not-use",
}


def _base_env(**extra):
    env = {
        "BOARD_ADAPTER": "jira",
        "BOARD_DOMAIN": "test.atlassian.net",
        "BOARD_API_TOKEN": "test-token-do-not-use",
        "BOARD_PROJECT_KEY": "TEST",
        "BOARD_EMAIL": "test@example.com",
    }
    env.update(extra)
    return env


def _write_env(sorta_root, values):
    lines = [f"{k}={v}" for k, v in values.items()]
    (sorta_root / ".env").write_text("\n".join(lines) + "\n", encoding="utf-8")


def _csp_directives(header):
    directives = {}
    for part in header.split(";"):
        bits = part.strip().split()
        if bits:
            directives[bits[0].lower()] = bits[1:]
    return directives


class TestHostHeaderValidation:
    """DNS-rebinding defence: only loopback Host headers are served."""

    @pytest.mark.parametrize("path", ["/", "/index.html", "/dashboard", "/dashboard/logs"])
    def test_foreign_host_cannot_fetch_token_pages(self, server_address, path):
        host, port = server_address
        status, _, body = _get(host, port, path, host_header=f"attacker.example:{port}")
        assert status == 403
        assert TEST_TOKEN not in body

    def test_foreign_host_cannot_call_api(self, server_address, tmp_path):
        _write_env(tmp_path, _base_env())
        host, port = server_address
        status, body = _post(host, port, "/api/load-config", host_header="attacker.example")
        assert status == 403
        assert "test-token-do-not-use" not in body

    @pytest.mark.parametrize("host_header", [
        "localhost:{port}", "127.0.0.1:{port}", "[::1]:{port}",
        "localhost", "127.0.0.1", "[::1]", "LocalHost:{port}",
    ])
    def test_loopback_hosts_allowed(self, server_address, host_header):
        host, port = server_address
        status, _, body = _get(host, port, "/", host_header=host_header.format(port=port))
        assert status == 200
        assert TEST_TOKEN in body

    @pytest.mark.parametrize("host_header", [
        "localhost:1", "localhost.attacker.example", "127.0.0.1.nip.io",
        "localhost:abc", "", "attacker.example@localhost",
    ])
    def test_lookalike_or_wrong_port_hosts_rejected(self, server_address, host_header):
        host, port = server_address
        status, _, body = _get(host, port, "/", host_header=host_header)
        assert status == 403
        assert TEST_TOKEN not in body

    def test_missing_host_rejected(self, server_address):
        host, port = server_address
        conn = http.client.HTTPConnection(host, port, timeout=5)
        conn.putrequest("GET", "/", skip_host=True)
        conn.endheaders()
        resp = conn.getresponse()
        body = resp.read().decode("utf-8")
        conn.close()
        assert resp.status == 403
        assert TEST_TOKEN not in body


class TestHtmlSecurityHeaders:
    """Pages carrying the session token cannot be framed, sniffed or cached."""

    @pytest.mark.parametrize("path", ["/", "/dashboard", "/dashboard/logs"])
    def test_framing_and_sniffing_blocked(self, server_address, path):
        host, port = server_address
        status, headers, _ = _get(host, port, path)
        assert status == 200
        csp = _csp_directives(headers.get("Content-Security-Policy", ""))
        assert csp.get("frame-ancestors") == ["'none'"]
        assert headers.get("X-Frame-Options") == "DENY"
        assert headers.get("X-Content-Type-Options") == "nosniff"
        assert "no-store" in headers.get("Cache-Control", "")

    def test_csp_keeps_inline_script_and_style_working(self, server_address):
        host, port = server_address
        _, headers, _ = _get(host, port, "/")
        csp = _csp_directives(headers["Content-Security-Policy"])
        script_src = csp.get("script-src", csp.get("default-src"))
        style_src = csp.get("style-src", csp.get("default-src"))
        connect_src = csp.get("connect-src", csp.get("default-src"))
        if script_src is not None:
            assert "'unsafe-inline'" in script_src
        if style_src is not None:
            assert "'unsafe-inline'" in style_src
        if connect_src is not None:
            assert "'self'" in connect_src

    def test_json_responses_are_not_sniffed(self, server_address):
        host, port = server_address
        conn = http.client.HTTPConnection(host, port, timeout=5)
        conn.request("POST", "/api/runner-status", body="{}", headers={
            "Content-Type": "application/json", "X-Session-Token": TEST_TOKEN,
        })
        resp = conn.getresponse()
        resp.read()
        conn.close()
        assert resp.status == 200
        assert resp.getheader("X-Content-Type-Options") == "nosniff"


DASHBOARD_ONLY_BLOCKED = [
    "/api/load-config",
    "/api/save-config",
    "/api/start-runner",
    "/api/stop-runner",
    "/api/test-anthropic-key",
    "/api/test-connection",
    "/api/discover-board",
    "/api/check-dependencies",
    "/api/test-repo-connectivity",
]


class TestDashboardOnlyMode:
    """``main(dashboard_only=True)`` exposes only what the dashboard page reads."""

    @pytest.mark.parametrize("route", DASHBOARD_ONLY_BLOCKED)
    def test_wizard_routes_not_registered(self, dashboard_server_address, tmp_path, route):
        host, port = dashboard_server_address
        status, _ = _post(host, port, route, {
            "adapter": "jira", "env": _base_env(), "adapterConfig": {},
        })
        assert status == 404
        assert not (tmp_path / ".env").exists()

    @pytest.mark.parametrize("route", [
        "/api/dashboard", "/api/events", "/api/logs", "/api/analytics",
        "/api/team-analytics", "/api/byok-usage",
    ])
    def test_dashboard_endpoints_still_served(self, dashboard_server_address, route):
        host, port = dashboard_server_address
        status, _ = _post(host, port, route, {})
        assert status == 200

    def test_every_endpoint_the_dashboard_page_calls_is_registered(self):
        html = DASHBOARD_PAGE_HTML.read_text(encoding="utf-8")
        called = set(re.findall(r"['\"](/api/[a-z0-9-]+)['\"]", html))
        assert "/api/dashboard" in called
        assert called <= set(server_mod.DASHBOARD_API_ROUTES)

    def test_dashboard_routes_are_a_read_only_subset(self):
        assert set(server_mod.DASHBOARD_API_ROUTES) <= set(API_ROUTES)
        for route in DASHBOARD_ONLY_BLOCKED:
            assert route not in server_mod.DASHBOARD_API_ROUTES

    def test_wizard_page_redirects_to_dashboard(self, dashboard_server_address):
        host, port = dashboard_server_address
        status, headers, _ = _get(host, port, "/")
        assert status == 302
        assert headers["Location"] == "/dashboard"


class TestSecretMasking:
    """load-config never returns secrets; save-config keeps them on the mask."""

    def test_load_config_masks_secret_values(self, tmp_path):
        _write_env(tmp_path, _base_env(
            **FAKE_SECRETS, GH_APP_PRIVATE_KEY_PATH="/keys/app-do-not-use.pem",
        ))
        status, payload = _handle_load_config({}, tmp_path)
        assert status == 200
        mask = payload["secretMask"]
        assert mask == server_mod.SECRET_MASK
        dumped = json.dumps(payload)
        for key, value in FAKE_SECRETS.items():
            assert payload["env"][key] == mask, key
            assert value not in dumped, key
        assert set(FAKE_SECRETS) <= set(payload["maskedKeys"])
        assert payload["env"]["GH_APP_PRIVATE_KEY_PATH"] == "/keys/app-do-not-use.pem"
        assert payload["env"]["BOARD_DOMAIN"] == "test.atlassian.net"

    def test_unset_secret_is_not_masked(self, tmp_path):
        _write_env(tmp_path, _base_env(ANTHROPIC_API_KEY=""))
        _status, payload = _handle_load_config({}, tmp_path)
        assert payload["env"]["ANTHROPIC_API_KEY"] == ""
        assert "ANTHROPIC_API_KEY" not in payload["maskedKeys"]

    def test_load_config_over_http_never_returns_secrets(self, server_address, tmp_path):
        _write_env(tmp_path, _base_env(**FAKE_SECRETS))
        host, port = server_address
        status, body = _post(host, port, "/api/load-config")
        assert status == 200
        for value in FAKE_SECRETS.values():
            assert value not in body

    def _save(self, tmp_path, **env_extra):
        status, resp = _handle_save_config(
            {"adapter": "jira", "env": _base_env(**env_extra), "adapterConfig": {}},
            tmp_path,
        )
        assert status == 200, resp
        return parse_env_file(tmp_path / ".env")

    def test_mask_keeps_the_saved_value(self, tmp_path):
        _write_env(tmp_path, _base_env(ANTHROPIC_API_KEY="sk-ant-test-do-not-use"))
        saved = self._save(
            tmp_path,
            BOARD_API_TOKEN=server_mod.SECRET_MASK,
            ANTHROPIC_API_KEY=server_mod.SECRET_MASK,
        )
        assert saved["BOARD_API_TOKEN"] == "test-token-do-not-use"
        assert saved["ANTHROPIC_API_KEY"] == "sk-ant-test-do-not-use"
        assert server_mod.SECRET_MASK not in (tmp_path / ".env").read_text(encoding="utf-8")

    def test_new_value_replaces_the_saved_secret(self, tmp_path):
        _write_env(tmp_path, _base_env())
        saved = self._save(tmp_path, BOARD_API_TOKEN="new-token-do-not-use")
        assert saved["BOARD_API_TOKEN"] == "new-token-do-not-use"

    def test_empty_value_clears_the_saved_secret(self, tmp_path):
        _write_env(tmp_path, _base_env(ANTHROPIC_API_KEY="sk-ant-test-do-not-use"))
        saved = self._save(tmp_path, ANTHROPIC_API_KEY="")
        assert saved.get("ANTHROPIC_API_KEY", "") == ""

    def test_mask_without_a_saved_value_writes_empty(self, tmp_path):
        saved = self._save(tmp_path, ANTHROPIC_API_KEY=server_mod.SECRET_MASK)
        assert saved.get("ANTHROPIC_API_KEY", "") == ""

    def test_test_connection_resolves_mask_to_saved_token(self, tmp_path, monkeypatch):
        import base64

        _write_env(tmp_path, _base_env())
        seen = {}

        def fake_request(method, hostname, path, headers=None, body=None, timeout=15):
            seen["auth"] = (headers or {}).get("Authorization", "")
            return 200, {"displayName": "Test User"}

        monkeypatch.setattr(server_mod, "_https_request", fake_request)
        _status, data = server_mod._handle_test_connection({
            "adapter": "jira", "domain": "test.atlassian.net",
            "email": "test@example.com", "token": server_mod.SECRET_MASK,
            "projectKey": "TEST",
        }, tmp_path)
        assert data["success"] is True
        expected = base64.b64encode(b"test@example.com:test-token-do-not-use").decode()
        assert seen["auth"] == f"Basic {expected}"

    def test_discover_board_resolves_mask_to_saved_token(self, tmp_path, monkeypatch):
        _write_env(tmp_path, _base_env(BOARD_ADAPTER="github-issues"))
        seen = []

        def fake_request(method, hostname, path, headers=None, body=None, timeout=15):
            seen.append((headers or {}).get("Authorization", ""))
            return 200, [{"name": "status:todo", "description": "Todo"}]

        monkeypatch.setattr(server_mod, "_https_request", fake_request)
        _status, data = server_mod._handle_discover_board({
            "adapter": "github-issues", "domain": "github.com",
            "token": server_mod.SECRET_MASK, "projectKey": "acme/widgets",
        }, tmp_path)
        assert data["success"] is True
        assert seen and all(h == "token test-token-do-not-use" for h in seen)

    def test_linear_test_connection_sends_personal_key_without_bearer(self, tmp_path, monkeypatch):
        seen = {}

        def fake_request(method, hostname, path, headers=None, body=None, timeout=15):
            seen["auth"] = (headers or {}).get("Authorization", "")
            return 200, {"data": {"viewer": {"id": "u1", "name": "Test User", "email": ""}}}

        monkeypatch.setattr(server_mod, "_https_request", fake_request)
        _status, data = server_mod._handle_test_connection({
            "adapter": "linear", "domain": "api.linear.app",
            "token": "lin_api_test-key-do-not-use", "projectKey": "TEAM",
        }, tmp_path)
        assert data["success"] is True
        assert seen["auth"] == "lin_api_test-key-do-not-use"

    def test_linear_discover_board_sends_personal_key_without_bearer(self, tmp_path, monkeypatch):
        seen = []

        def fake_request(method, hostname, path, headers=None, body=None, timeout=15):
            seen.append((headers or {}).get("Authorization", ""))
            return 200, {"data": {"teams": {"nodes": []}}}

        monkeypatch.setattr(server_mod, "_https_request", fake_request)
        server_mod._handle_discover_board({
            "adapter": "linear", "domain": "api.linear.app",
            "token": "lin_api_test-key-do-not-use", "projectKey": "TEAM",
        }, tmp_path)
        assert seen and all(h == "lin_api_test-key-do-not-use" for h in seen)

    def test_test_anthropic_key_resolves_mask_to_saved_key(self, tmp_path, mocker):
        _write_env(tmp_path, _base_env(ANTHROPIC_API_KEY="sk-ant-test-do-not-use"))
        mock_validate = mocker.patch(
            "sortafit.byok.validate_anthropic_key", return_value=(True, "ok"),
        )
        _status, payload = server_mod._handle_test_anthropic_key(
            {"apiKey": server_mod.SECRET_MASK}, tmp_path,
        )
        assert payload["success"] is True
        mock_validate.assert_called_once_with("sk-ant-test-do-not-use", model=None)

    def test_test_anthropic_key_uses_validation_model_from_env(self, tmp_path, mocker):
        """The wizard checks the key with the same model the runner would use."""
        _write_env(tmp_path, _base_env(ANTHROPIC_VALIDATION_MODEL="claude-test-model-do-not-use"))
        mock_validate = mocker.patch(
            "sortafit.byok.validate_anthropic_key", return_value=(True, "ok"),
        )
        server_mod._handle_test_anthropic_key({"apiKey": "sk-ant-test-do-not-use"}, tmp_path)
        mock_validate.assert_called_once_with(
            "sk-ant-test-do-not-use", model="claude-test-model-do-not-use",
        )

    def test_test_anthropic_key_without_env_file_uses_default_model(self, tmp_path, mocker):
        mock_validate = mocker.patch(
            "sortafit.byok.validate_anthropic_key", return_value=(True, "ok"),
        )
        server_mod._handle_test_anthropic_key({"apiKey": "sk-ant-test-do-not-use"}, tmp_path)
        mock_validate.assert_called_once_with("sk-ant-test-do-not-use", model=None)


class TestSaveConfigRejectsInjection:
    """No payload can smuggle an extra line (e.g. SETUP_CMD) into .env."""

    def _save(self, tmp_path, env_extra=None, adapter_config=None):
        (tmp_path / "adapters").mkdir(exist_ok=True)
        body = {
            "adapter": "jira",
            "env": _base_env(**(env_extra or {})),
            "adapterConfig": adapter_config or {},
        }
        return _handle_save_config(body, tmp_path)

    @pytest.mark.parametrize("key", [
        "RUNNERS_ENABLED", "BOARD_DOMAIN", "RUNNER_CODE_FROM", "CLAUDE_AGENT",
        "ANTHROPIC_API_KEY", "GIT_BASE_BRANCH", "DEPS_DONE_STATUSES",
    ])
    @pytest.mark.parametrize("bad", [
        "refine\nSETUP_CMD=calc.exe",
        "refine\rSETUP_CMD=calc.exe",
        "refine\x00SETUP_CMD=calc.exe",
    ])
    def test_line_break_or_nul_in_value_rejected(self, tmp_path, key, bad):
        status, resp = self._save(tmp_path, {key: bad})
        assert status == 400
        assert resp["success"] is False
        assert key in resp["message"]
        env_file = tmp_path / ".env"
        assert not env_file.exists() or "SETUP_CMD" not in env_file.read_text(encoding="utf-8")

    @pytest.mark.parametrize("key", [
        "lowercase", "BAD-KEY", "1ABC", "SETUP_CMD\nX", "A B", "",
    ])
    def test_invalid_env_key_rejected(self, tmp_path, key):
        status, resp = self._save(tmp_path, {key: "x"})
        assert status == 400
        assert resp["success"] is False

    @pytest.mark.parametrize("key", [
        "STATUS_1\nSETUP_CMD", "SETUP_CMD", "STATUS_a-b", "TRANSITION_TO_", "status_x",
    ])
    def test_invalid_adapter_config_key_rejected(self, tmp_path, key):
        status, resp = self._save(tmp_path, adapter_config={key: "x"})
        assert status == 400
        assert resp["success"] is False
        assert not (tmp_path / "adapters" / "jira.config.sh").exists()

    def test_adapter_config_value_with_newline_rejected(self, tmp_path):
        status, _resp = self._save(
            tmp_path, adapter_config={"STATUS_10001": "To Do\nSETUP_CMD=calc.exe"},
        )
        assert status == 400
        assert not (tmp_path / "adapters" / "jira.config.sh").exists()

    def test_sanitized_lowercase_status_ids_accepted(self, tmp_path):
        """GitHub labels and Linear UUIDs sanitize to lowercase config keys."""
        status, resp = self._save(tmp_path, adapter_config={
            "STATUS_status_todo": "Todo",
            "TRANSITION_TO_status_todo": "status:todo",
        })
        assert status == 200, resp

    @pytest.mark.parametrize("key,bad", [
        ("POLL_INTERVAL_ACTIVE", "300; calc"),
        ("POLL_INTERVAL_IDLE", "abc"),
        ("MAX_CARDS_CODE", "2.5"),
        ("MAX_CARDS_DOCUMENTER", "-1"),
        ("MAX_CONCURRENT_CARDS", "x"),
        ("BYOK_BUDGET_ALERT_PCT", "eighty"),
        ("BYOK_BUDGET_USD_MONTHLY", "ten dollars"),
    ])
    def test_numeric_fields_validated(self, tmp_path, key, bad):
        status, resp = self._save(tmp_path, {key: bad})
        assert status == 400
        assert key in resp["message"]

    def test_valid_numbers_accepted(self, tmp_path):
        status, resp = self._save(tmp_path, {
            "BYOK_BUDGET_USD_MONTHLY": "12.50",
            "MAX_CARDS_CODE": 3,
            "POLL_INTERVAL_ACTIVE": "600",
        })
        assert status == 200, resp
        saved = parse_env_file(tmp_path / ".env")
        assert saved["BYOK_BUDGET_USD_MONTHLY"] == "12.50"
        assert saved["MAX_CARDS_CODE"] == "3"
        assert saved["POLL_INTERVAL_ACTIVE"] == "600"

    @pytest.mark.parametrize("value", [
        'my "agent" #1', '"quoted"', "a=b", 'x"', "  padded  ",
        "C:\\Repos\\my project", "$HOME", "it's", "'single'",
    ])
    def test_awkward_values_round_trip_exactly(self, tmp_path, value):
        status, resp = self._save(tmp_path, {"CLAUDE_AGENT": value})
        assert status == 200, resp
        assert parse_env_file(tmp_path / ".env")["CLAUDE_AGENT"] == value
        assert server_mod._parse_env_file(tmp_path / ".env")["CLAUDE_AGENT"] == value

    def test_value_no_quoting_can_represent_is_rejected(self, tmp_path):
        # Both quote styles would be cut short by a `` #`` inline comment.
        status, resp = self._save(tmp_path, {"CLAUDE_AGENT": "a\" #b' #c"})
        assert status == 400
        assert "CLAUDE_AGENT" in resp["message"]

    def test_hand_written_inline_comment_matches_the_runtime_parser(self, tmp_path):
        """load-config reads .env exactly as the runner does."""
        (tmp_path / ".env").write_text(
            "BOARD_ADAPTER=jira\nBOARD_DOMAIN=test.atlassian.net  # my site\n",
            encoding="utf-8",
        )
        _status, data = _handle_load_config({}, tmp_path)
        expected = parse_env_file(tmp_path / ".env")["BOARD_DOMAIN"]
        assert data["env"]["BOARD_DOMAIN"] == expected

    @pytest.mark.parametrize("name", [
        "To Do", 'Say "hi" #1', "it's done", "status:x');alert(1);//", "#hash",
    ])
    def test_adapter_config_values_round_trip_through_the_runtime_loader(self, tmp_path, name):
        from sortafit.config import load_adapter_config

        status, resp = self._save(tmp_path, adapter_config={
            "STATUS_10001": name, "TRANSITION_TO_10001": name,
        })
        assert status == 200, resp
        statuses, transitions = load_adapter_config(tmp_path / "adapters" / "jira.config.sh")
        assert statuses["STATUS_10001"] == name
        assert transitions["TRANSITION_TO_10001"] == name

    def test_non_scalar_value_rejected(self, tmp_path):
        status, _resp = self._save(tmp_path, {"CLAUDE_AGENT": {"nested": "x"}})
        assert status == 400

    @pytest.mark.parametrize("body", [
        {"adapter": "jira", "env": ["BOARD_ADAPTER=jira"]},
        {"adapter": "jira", "env": {"BOARD_ADAPTER": "jira"}, "adapterConfig": ["x"]},
        {"adapter": ["jira"], "env": {"BOARD_ADAPTER": "jira"}},
    ])
    def test_malformed_payload_shapes_rejected(self, tmp_path, body):
        status, _resp = _handle_save_config(body, tmp_path)
        assert status == 400


class TestSaveConfigKeepsWizardSettings:
    """Every setting the wizard sends must land in .env (none silently dropped)."""

    def test_byok_budget_and_documenter_limit_survive(self, tmp_path):
        env = _base_env(
            ANTHROPIC_API_KEY="sk-ant-test-do-not-use",
            BYOK_BUDGET_USD_MONTHLY="50",
            BYOK_BUDGET_ALERT_PCT="90",
            MAX_CARDS_DOCUMENTER="3",
        )
        status, resp = _handle_save_config(
            {"adapter": "jira", "env": env, "adapterConfig": {}}, tmp_path,
        )
        assert status == 200, resp
        saved = parse_env_file(tmp_path / ".env")
        assert saved["BYOK_BUDGET_USD_MONTHLY"] == "50"
        assert saved["BYOK_BUDGET_ALERT_PCT"] == "90"
        assert saved["MAX_CARDS_DOCUMENTER"] == "3"

    def test_template_settings_absent_from_payload_keep_existing_values(self, tmp_path):
        _write_env(tmp_path, _base_env(
            MERGE_STRATEGY="squash", MAX_BOUNCES="5", GIT_RELEASE_BRANCH="release",
        ))
        status, resp = _handle_save_config(
            {"adapter": "jira", "env": _base_env(), "adapterConfig": {}}, tmp_path,
        )
        assert status == 200, resp
        saved = parse_env_file(tmp_path / ".env")
        assert saved["MERGE_STRATEGY"] == "squash"
        assert saved["MAX_BOUNCES"] == "5"
        assert saved["GIT_RELEASE_BRANCH"] == "release"


class TestSaveConfigDoesNotPinDefaults:
    """Settings the wizard has no field for are written only once they are set.

    Writing ``MERGE_STRATEGY=merge`` / ``MAX_BOUNCES=3`` into every wizard-made
    ``.env`` pinned the defaults as local overrides, so team config sync could
    never change them.
    """

    NO_UI_KEYS = {"MERGE_STRATEGY": "merge", "MAX_BOUNCES": "3"}

    def _save(self, tmp_path, **env_extra):
        status, resp = _handle_save_config(
            {"adapter": "jira", "env": _base_env(**env_extra), "adapterConfig": {}},
            tmp_path,
        )
        assert status == 200, resp
        return resp, parse_env_file(tmp_path / ".env")

    @pytest.mark.parametrize("key", sorted(NO_UI_KEYS))
    def test_fresh_save_leaves_the_default_unpinned(self, tmp_path, key):
        _resp, saved = self._save(tmp_path)
        assert key not in saved
        text = (tmp_path / ".env").read_text(encoding="utf-8")
        # Still documented as a commented placeholder showing the default.
        assert f"# {key}={self.NO_UI_KEYS[key]}" in text

    @pytest.mark.parametrize("key", sorted(NO_UI_KEYS))
    def test_value_already_in_env_is_kept_even_if_default(self, tmp_path, key):
        _write_env(tmp_path, _base_env(**{key: self.NO_UI_KEYS[key]}))
        _resp, saved = self._save(tmp_path)
        assert saved[key] == self.NO_UI_KEYS[key]

    def test_value_in_payload_is_written(self, tmp_path):
        resp, saved = self._save(tmp_path, MERGE_STRATEGY="rebase", MAX_BOUNCES="4")
        assert saved["MERGE_STRATEGY"] == "rebase"
        assert saved["MAX_BOUNCES"] == "4"
        assert "warning" not in resp

    def test_blank_existing_value_is_not_pinned(self, tmp_path):
        _write_env(tmp_path, _base_env(MERGE_STRATEGY=""))
        _resp, saved = self._save(tmp_path)
        assert "MERGE_STRATEGY" not in saved

    def test_unmanaged_keys_are_still_preserved(self, tmp_path):
        _write_env(tmp_path, _base_env(
            TEAM_CONFIG_ENABLED="true", DOCS_DIR="documentation",
        ))
        _resp, saved = self._save(tmp_path)
        assert saved["TEAM_CONFIG_ENABLED"] == "true"
        assert saved["DOCS_DIR"] == "documentation"
        assert "MERGE_STRATEGY" not in saved

    def test_fresh_wizard_env_loads_with_runtime_defaults(self, tmp_path, test_git_repo):
        from sortafit.config import Config, load_config

        (tmp_path / "adapters").mkdir()
        (tmp_path / "adapters" / "jira.config.sh").write_text("", encoding="utf-8")
        self._save(tmp_path, TARGET_REPO=str(test_git_repo))
        config = load_config(tmp_path / ".env", tmp_path)
        assert config.merge_strategy == Config().merge_strategy
        assert config.max_bounces == Config().max_bounces
        assert "MERGE_STRATEGY" not in config.explicit_env_keys
        assert "MAX_BOUNCES" not in config.explicit_env_keys


# ── Wizard JavaScript (exercised with node when available) ──────────────


def _wizard_script() -> str:
    html = WIZARD_HTML.read_text(encoding="utf-8")
    return "\n".join(re.findall(r"<script>(.*?)</script>", html, re.S))


def _wizard_function(name: str) -> str:
    match = re.search(
        r"^  function " + re.escape(name) + r"\(.*?^  \}$",
        _wizard_script(), re.M | re.S,
    )
    assert match, f"function {name} not found in setup/index.html"
    return match.group(0)


def _run_wizard_js(tmp_path, functions, body):
    source = "\n".join(_wizard_function(name) for name in functions)
    script = (
        source
        + "\nconsole.log(JSON.stringify((function() {\n" + body + "\n})()));\n"
    )
    path = tmp_path / "wizard_under_test.js"
    path.write_text(script, encoding="utf-8")
    result = subprocess.run(
        [NODE, str(path)], capture_output=True, text=True, encoding="utf-8",
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


_ALL_RUNNERS = ["refine", "architect", "code", "review", "triage", "bounce", "merge", "documenter"]

FULL_WIZARD_CONFIG = {
    "adapter": "jira",
    "domain": "test.atlassian.net",
    "email": "test@example.com",
    "apiToken": "test-token-do-not-use",
    "apiTokenSaved": False,
    "projectKey": "TEST",
    "targetRepo": "/abs/target",
    "baseBranch": "develop",
    "pollActive": 7,
    "pollIdle": 21,
    "claudeAgent": "default-agent",
    "anthropicApiKey": "sk-ant-test-do-not-use",
    "anthropicApiKeySaved": False,
    "byokBudgetUsdMonthly": "50",
    "byokBudgetAlertPct": "90",
    "maxConcurrentCards": 3,
    "repos": [
        {"label": "web", "path": "/abs/web", "default": True},
        {"label": "api", "path": "/abs/api", "default": False},
    ],
    "runners": list(_ALL_RUNNERS),
    "depsEnabled": True,
    "depsDoneStatuses": "10003,10004",
    "depsCommentMode": "always",
    "depsCheckParents": True,
    "routing": {
        rid: {
            "fromId": f"1{i}01",
            "toId": f"1{i}02",
            "maxCards": i + 2,
            "agent": f"{rid}-agent",
            **({"toRejectedId": "19999"} if rid == "review" else {}),
        }
        for i, rid in enumerate(_ALL_RUNNERS)
    },
}


@needs_node
class TestWizardSavePayload:
    """The wizard's save payload (``buildSaveEnv``) against the real server."""

    def _build_env(self, tmp_path, config):
        return _run_wizard_js(
            tmp_path, ["secretValue", "buildSaveEnv"],
            f"return buildSaveEnv({json.dumps(config)}, {json.dumps(server_mod.SECRET_MASK)});",
        )

    def test_every_key_the_wizard_sends_survives_save_and_load(self, tmp_path):
        env = self._build_env(tmp_path, FULL_WIZARD_CONFIG)
        assert "BYOK_BUDGET_USD_MONTHLY" in env
        assert "MAX_CARDS_DOCUMENTER" in env

        root = tmp_path / "root"
        (root / "adapters").mkdir(parents=True)
        status, resp = _handle_save_config(
            {"adapter": "jira", "env": env, "adapterConfig": {}}, root,
        )
        assert status == 200, resp

        saved = parse_env_file(root / ".env")
        dropped = sorted(k for k, v in env.items() if saved.get(k, "") != v)
        assert dropped == []

        _status, loaded = _handle_load_config({}, root)
        for key, value in env.items():
            expected = server_mod.SECRET_MASK if key in loaded["maskedKeys"] else value
            assert loaded["env"].get(key, "") == expected, key

    def test_saved_secrets_are_sent_as_the_mask_and_kept(self, tmp_path):
        config = dict(
            FULL_WIZARD_CONFIG,
            apiToken="", apiTokenSaved=True,
            anthropicApiKey="", anthropicApiKeySaved=True,
        )
        env = self._build_env(tmp_path, config)
        assert env["BOARD_API_TOKEN"] == server_mod.SECRET_MASK
        assert env["ANTHROPIC_API_KEY"] == server_mod.SECRET_MASK

        root = tmp_path / "root"
        (root / "adapters").mkdir(parents=True)
        _write_env(root, _base_env(ANTHROPIC_API_KEY="sk-ant-test-do-not-use"))
        status, resp = _handle_save_config(
            {"adapter": "jira", "env": env, "adapterConfig": {}}, root,
        )
        assert status == 200, resp
        saved = parse_env_file(root / ".env")
        assert saved["BOARD_API_TOKEN"] == "test-token-do-not-use"
        assert saved["ANTHROPIC_API_KEY"] == "sk-ant-test-do-not-use"

    def test_typed_secret_replaces_the_saved_one(self, tmp_path):
        config = dict(FULL_WIZARD_CONFIG, apiToken="new-token-do-not-use", apiTokenSaved=True)
        env = self._build_env(tmp_path, config)
        assert env["BOARD_API_TOKEN"] == "new-token-do-not-use"

    def test_removed_secret_is_sent_empty(self, tmp_path):
        config = dict(FULL_WIZARD_CONFIG, anthropicApiKey="", anthropicApiKeySaved=False)
        env = self._build_env(tmp_path, config)
        assert env["ANTHROPIC_API_KEY"] == ""


@needs_node
class TestLanePresetMatching:
    """Preset lane matching tolerates adapter-specific status display names."""

    ROLES = ["TODO", "REFINED", "AGENT", "QA", "DONE"]

    def _match(self, tmp_path, statuses):
        return _run_wizard_js(
            tmp_path, ["normalizeStatusName", "findStatusIdInList"],
            "var s = " + json.dumps(statuses) + ";\n"
            "return " + json.dumps(self.ROLES)
            + ".map(function(r) { return findStatusIdInList(s, r); });",
        )

    def test_linear_type_suffixed_names_match(self, tmp_path):
        statuses = [
            {"id": "a-1", "name": "Todo (unstarted)"},
            {"id": "a-2", "name": "Refined (unstarted)"},
            {"id": "a-3", "name": "Agent (started)"},
            {"id": "a-4", "name": "In Review (started)"},
            {"id": "a-5", "name": "Done (completed)"},
        ]
        assert self._match(tmp_path, statuses) == ["a-1", "a-2", "a-3", "a-4", "a-5"]

    def test_jira_names_still_match(self, tmp_path):
        statuses = [
            {"id": "10001", "name": "To Do"},
            {"id": "10002", "name": "Refined"},
            {"id": "10003", "name": "Agent"},
            {"id": "10004", "name": "QA"},
            {"id": "10005", "name": "Done"},
        ]
        assert self._match(tmp_path, statuses) == ["10001", "10002", "10003", "10004", "10005"]

    def test_github_label_style_names_match(self, tmp_path):
        statuses = [
            {"id": "status:todo", "name": "todo"},
            {"id": "status:refined", "name": "refined"},
            {"id": "status:agent", "name": "agent"},
            {"id": "status:in-review", "name": "in-review"},
            {"id": "status:done", "name": "done"},
        ]
        assert self._match(tmp_path, statuses) == [
            "status:todo", "status:refined", "status:agent", "status:in-review", "status:done",
        ]

    def test_partial_words_do_not_match(self, tmp_path):
        statuses = [{"id": "1", "name": "Not Done Yet"}, {"id": "2", "name": "Ready to merge"}]
        assert self._match(tmp_path, statuses) == ["", "", "", "", ""]


_REPO_LABEL_CASES = [
    "frontend", "Web", "web.app", "a-b_c", "V2", "", "back end", "web/api",
    "a=b", "a,b", "back$end",
]


@needs_node
class TestWizardRepoLabelRule:
    """The wizard's label check is the runtime rule, so it never blocks a
    label ``load_config`` accepts (or lets through one it rejects)."""

    def test_js_rule_matches_load_config(self, tmp_path):
        from sortafit.config import TARGET_REPOS_LABEL_RE

        verdicts = _run_wizard_js(
            tmp_path, ["isValidRepoLabel"],
            "return " + json.dumps(_REPO_LABEL_CASES) + ".map(isValidRepoLabel);",
        )
        expected = [bool(TARGET_REPOS_LABEL_RE.fullmatch(l)) for l in _REPO_LABEL_CASES]
        assert verdicts == expected


class TestWizardRepoLabelSource:
    def test_js_pattern_is_the_python_pattern(self):
        from sortafit.config import TARGET_REPOS_LABEL_RE

        match = re.search(r"var REPO_LABEL_RE = /(.+?)/;", _wizard_script())
        assert match, "REPO_LABEL_RE not found in setup/index.html"
        assert match.group(1) == TARGET_REPOS_LABEL_RE.pattern

    def test_labels_are_not_lowercased(self):
        """Labels name branches and worktrees verbatim; the wizard keeps case."""
        match = re.search(
            r"^  window\._wizRepoSet = function\(.*?^  \};$", _wizard_script(), re.M | re.S,
        )
        assert match, "window._wizRepoSet not found in setup/index.html"
        assert "toLowerCase" not in match.group(0)


class TestWizardMarkup:
    """Static checks on the wizard and dashboard pages."""

    def test_board_data_never_interpolated_into_inline_handlers(self):
        """Inline handlers may only embed programmer-controlled values; board
        data (status ids are raw GitHub label names) must go through state."""
        allowed = {"r.id", "idx", "si", "onchangeAttr"}
        offenders = []
        for attr in re.finditer(r'\bon[a-z]+="([^"]*)"', _wizard_script()):
            for expr in re.findall(r"'\s*\+\s*(.+?)\s*\+\s*'", attr.group(1)):
                if expr not in allowed:
                    offenders.append(expr)
        assert offenders == []

    def test_dashboard_page_has_no_inline_handlers(self):
        html = DASHBOARD_PAGE_HTML.read_text(encoding="utf-8")
        assert not re.search(r"\bon[a-z]+\s*=\s*[\"']", html)

    def test_permissions_snippet_denies_git_push(self):
        src = _wizard_script()
        allow = re.search(r'"allow": \[(.*?)\]', src, re.S).group(1)
        deny = re.search(r'"deny": \[(.*?)\]', src, re.S).group(1)
        allow_rules = re.findall(r'"([A-Za-z]+\([^"]*\))"', allow)
        deny_rules = re.findall(r'"([A-Za-z]+\([^"]*\))"', deny)
        assert allow_rules
        assert not [r for r in allow_rules if r.startswith("Bash(git push")]
        assert "Bash(git push*)" in deny_rules

    def test_no_start_in_background_button(self):
        src = _wizard_script()
        assert "Start in Background" not in src
        assert not re.search(r"""apiPost\(["']/api/start-runner["']\s*,""", src)


@needs_node
@pytest.mark.parametrize("page", [WIZARD_HTML, DASHBOARD_PAGE_HTML], ids=["wizard", "dashboard"])
def test_inline_scripts_are_valid_javascript(tmp_path, page):
    scripts = re.findall(r"<script>(.*?)</script>", page.read_text(encoding="utf-8"), re.S)
    assert scripts
    path = tmp_path / "inline.js"
    path.write_text("\n;\n".join(scripts), encoding="utf-8")
    result = subprocess.run(
        [NODE, "--check", str(path)], capture_output=True, text=True,
        encoding="utf-8", timeout=30,
    )
    assert result.returncode == 0, result.stderr


def _http_head(host, port, path, token, length, extra=""):
    lines = [
        f"POST {path} HTTP/1.1",
        f"Host: {host}:{port}",
        "Content-Type: application/json",
    ]
    if token:
        lines.append(f"X-Session-Token: {token}")
    lines.append(f"Content-Length: {length}")
    lines.append("Connection: close")
    if extra:
        lines.append(extra)
    return ("\r\n".join(lines) + "\r\n\r\n").encode()


class TestRequestBodyHandling:
    """The body is read (bounded) before any reply, so replies always arrive."""

    @pytest.mark.parametrize("path,token,expected", [
        ("/api/license-info", TEST_TOKEN, 404),
        ("/api/load-config", "wrong-token", 401),
        ("/not-api", TEST_TOKEN, 404),
    ])
    def test_slow_body_is_read_before_the_reply(self, server_address, path, token, expected):
        host, port = server_address
        body = json.dumps({"padding": "x" * 4000}).encode()
        with socket.create_connection((host, port), timeout=5) as sock:
            sock.sendall(_http_head(host, port, path, token, len(body)) + body[:200])
            sock.settimeout(0.5)
            with pytest.raises((socket.timeout, TimeoutError)):
                sock.recv(1)  # no reply until the whole body has arrived
            sock.settimeout(5)
            sock.sendall(body[200:])
            response = _recv_all(sock)
        assert response.split(b"\r\n", 1)[0].split()[1] == str(expected).encode()

    @pytest.mark.parametrize("path,token,expected", [
        ("/api/license-info", TEST_TOKEN, 404),
        ("/api/load-config", "wrong-token", 401),
    ])
    def test_large_body_still_gets_the_reply(self, server_address, path, token, expected):
        host, port = server_address
        raw = b'{"padding": "' + b"x" * 700_000 + b'"}'
        status, _ = _post_raw(host, port, path, raw, token=token)
        assert status == expected

    def test_oversized_body_rejected_with_413(self, server_address):
        host, port = server_address
        raw = b'{"padding": "' + b"x" * (1024 * 1024 + 10) + b'"}'
        status, body = _post_raw(host, port, "/api/events", raw)
        assert status == 413
        assert "error" in json.loads(body)

    @pytest.mark.parametrize("raw", [b"{not json", b"[1, 2]", b'"text"', b"\xff\xfe"])
    def test_malformed_or_non_object_json_is_400(self, server_address, raw):
        host, port = server_address
        status, body = _post_raw(host, port, "/api/events", raw)
        assert status == 400
        assert "error" in json.loads(body)

    def test_invalid_content_length_is_400(self, server_address):
        host, port = server_address
        head = _http_head(host, port, "/api/events", TEST_TOKEN, "abc")
        with socket.create_connection((host, port), timeout=5) as sock:
            sock.sendall(head)
            response = _recv_all(sock)
        assert response.split(b"\r\n", 1)[0].split()[1] == b"400"


class TestMainEntryPoint:
    def test_main_configures_utf8_stdio_before_anything_else(self, monkeypatch):
        """``sortafit-setup`` goes straight to ``main()``, so it must set up
        UTF-8 stdio itself (Windows consoles/pipes default to cp1252)."""
        calls = []

        class _Stop(Exception):
            pass

        def fake_configure():
            calls.append("utf8")
            raise _Stop()

        def fail_create_server(*_args, **_kwargs):
            calls.append("server")
            raise AssertionError("server created before stdio was configured")

        monkeypatch.setattr(server_mod, "configure_utf8_stdio", fake_configure)
        monkeypatch.setattr(server_mod, "create_server", fail_create_server)
        with pytest.raises(_Stop):
            server_mod.main()
        assert calls == ["utf8"]


class TestDashboardEnabledFlag:
    """``sortafit --dashboard`` reads DASHBOARD_ENABLED like Config does."""

    @pytest.mark.parametrize("env,expected", [
        ({}, True),
        ({"DASHBOARD_ENABLED": ""}, True),
        ({"DASHBOARD_ENABLED": "TRUE"}, True),
        ({"DASHBOARD_ENABLED": "false"}, False),
    ])
    def test_blank_means_default_on(self, env, expected):
        assert server_mod._dashboard_enabled(env) is expected


class TestThreadedServer:
    """A slow request (e.g. board discovery) must not block the dashboard poll."""

    def test_create_server_is_threaded(self):
        import socketserver

        server = server_mod.create_server(("127.0.0.1", 0))
        try:
            assert isinstance(server, socketserver.ThreadingMixIn)
            assert server.daemon_threads is True
        finally:
            server.server_close()

    def test_slow_request_does_not_block_others(self, setup_dir, tmp_path, monkeypatch):
        release = threading.Event()
        entered = threading.Event()

        def slow_handler(body, sorta_root):
            entered.set()
            release.wait(10)
            return 200, {"slow": True}

        monkeypatch.setitem(server_mod.API_ROUTES, "/api/slow-for-test", slow_handler)
        server = _start_server(setup_dir, tmp_path)
        host, port = server.server_address[:2]
        results = []
        worker = threading.Thread(
            target=lambda: results.append(_post(host, port, "/api/slow-for-test")),
        )
        worker.start()
        try:
            assert entered.wait(5)
            started = time.monotonic()
            status, _ = _post(host, port, "/api/runner-status")
            assert status == 200
            assert time.monotonic() - started < 3
        finally:
            release.set()
            worker.join(10)
            _stop_server(server)
        assert results and results[0][0] == 200


class _FakeRunnerProc:
    """Stands in for the runner's ``Popen`` object."""

    def __init__(self, pid):
        self.pid = pid
        self.returncode = None
        self.terminated = False
        self.killed = False
        self.waited = False

    def poll(self):
        return self.returncode

    def terminate(self):
        self.terminated = True
        self.returncode = 1

    def kill(self):
        self.killed = True
        self.returncode = -9

    def wait(self, timeout=None):
        self.waited = True
        return self.returncode


@pytest.fixture()
def fake_runner(monkeypatch):
    """Intercept the runner launch; other subprocess calls run for real."""
    real_popen = subprocess.Popen
    launched = []

    def fake_popen(args, *a, **kw):
        if list(args[1:3]) == ["-m", "sortafit"]:
            # A PID the OS reports as alive, so PID-based checks can't pass by luck.
            proc = _FakeRunnerProc(pid=os.getpid())
            launched.append({"args": args, "kwargs": kw, "proc": proc})
            return proc
        return real_popen(args, *a, **kw)

    monkeypatch.setattr(server_mod.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(server_mod, "_runner_process", None)
    monkeypatch.setattr(server_mod, "_runner_pid", None, raising=False)
    yield launched


class TestRunnerProcessTracking:
    def test_runner_launched_with_utf8_stdio(self, fake_runner, tmp_path):
        status, data = server_mod._handle_start_runner({}, tmp_path)
        assert status == 200 and data["success"] is True
        env = fake_runner[0]["kwargs"]["env"]
        assert env["PYTHONIOENCODING"] == "utf-8"
        assert env.get("PATH") == os.environ.get("PATH")

    def test_log_handle_closed_after_launch(self, fake_runner, tmp_path):
        server_mod._handle_start_runner({}, tmp_path)
        assert fake_runner[0]["kwargs"]["stdout"].closed

    def test_live_runner_reported_running(self, fake_runner, tmp_path):
        _, started = server_mod._handle_start_runner({}, tmp_path)
        _, status = server_mod._handle_runner_status({}, tmp_path)
        assert status["running"] is True
        assert status["pid"] == started["pid"]

    def test_exited_runner_reported_stopped_even_if_pid_is_alive(self, fake_runner, tmp_path):
        server_mod._handle_start_runner({}, tmp_path)
        fake_runner[0]["proc"].returncode = 0
        _, status = server_mod._handle_runner_status({}, tmp_path)
        assert status["running"] is False
        assert status["pid"] is None

    def test_dashboard_poll_does_not_leave_a_stale_pid(self, fake_runner, tmp_path):
        server_mod._handle_start_runner({}, tmp_path)
        fake_runner[0]["proc"].returncode = 0
        _, dash = server_mod._handle_dashboard({}, tmp_path)
        assert dash["running"] is False and dash["pid"] is None
        _, status = server_mod._handle_runner_status({}, tmp_path)
        assert status["running"] is False and status["pid"] is None
        assert server_mod._runner_process is None

    def test_start_twice_launches_once(self, fake_runner, tmp_path):
        server_mod._handle_start_runner({}, tmp_path)
        _, data = server_mod._handle_start_runner({}, tmp_path)
        assert len(fake_runner) == 1
        assert "already" in data["message"]

    def test_concurrent_starts_launch_once(self, fake_runner, tmp_path, monkeypatch):
        inner = server_mod.subprocess.Popen

        def slow_popen(args, *a, **kw):
            if list(args[1:3]) == ["-m", "sortafit"]:
                time.sleep(0.2)
            return inner(args, *a, **kw)

        monkeypatch.setattr(server_mod.subprocess, "Popen", slow_popen)
        threads = [
            threading.Thread(target=server_mod._handle_start_runner, args=({}, tmp_path))
            for _ in range(4)
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(10)
        assert len(fake_runner) == 1

    def test_stop_terminates_and_reaps(self, fake_runner, tmp_path):
        server_mod._handle_start_runner({}, tmp_path)
        proc = fake_runner[0]["proc"]
        _, data = server_mod._handle_stop_runner({}, tmp_path)
        assert data["success"] is True
        assert proc.terminated and proc.waited
        _, status = server_mod._handle_runner_status({}, tmp_path)
        assert status["running"] is False


def _jira_fake(statuses, transitions_from, issues_in):
    """Fake ``_https_request`` for Jira discovery."""
    names = dict(statuses)

    def fake(method, hostname, path, headers=None, body=None, timeout=15):
        if path.endswith("/statuses"):
            return 200, [{
                "name": "Task",
                "statuses": [{"id": sid, "name": name} for sid, name in statuses],
            }]
        if path.startswith("/rest/api/3/search"):
            jql = json.loads(body.decode("utf-8"))["jql"]
            sid = re.search(r"status\s*=\s*\"?(\w+)\"?", jql).group(1)
            if sid in issues_in:
                return 200, {"issues": [{"id": f"9{sid}", "key": f"TEST-{sid}"}]}
            return 200, {"issues": []}
        match = re.match(r"/rest/api/3/issue/(?:TEST-|9)(\w+)(/transitions)?$", path)
        if match:
            sid = match.group(1)
            if match.group(2):
                return 200, {"transitions": [
                    {"id": f"t{to}", "name": f"Move to {to}", "to": {"id": to, "name": names[to]}}
                    for to in transitions_from.get(sid, [])
                ]}
            return 200, {"id": f"9{sid}", "key": f"TEST-{sid}"}
        return 404, {"errorMessages": [f"unexpected {path}"]}

    return fake


class TestDiscoverBoard:
    JIRA_BODY = {
        "adapter": "jira", "domain": "test.atlassian.net",
        "email": "test@example.com", "token": "test-token-do-not-use",
        "projectKey": "TEST",
    }

    def test_jira_transitions_found_beyond_the_first_ten_statuses(self, tmp_path, monkeypatch):
        ids = [str(100 + i) for i in range(12)]
        statuses = [(sid, f"Lane {sid}") for sid in ids]
        transitions_from = {ids[i]: [ids[(i + 1) % len(ids)]] for i in range(len(ids))}
        monkeypatch.setattr(
            server_mod, "_https_request", _jira_fake(statuses, transitions_from, set(ids)),
        )
        _status, data = server_mod._handle_discover_board(dict(self.JIRA_BODY), tmp_path)
        assert data["success"] is True
        assert sorted(t["toId"] for t in data["transitions"]) == sorted(ids)
        assert not data.get("warnings")

    def test_jira_undiscoverable_transition_surfaces_a_warning(self, tmp_path, monkeypatch):
        statuses = [("1", "To Do"), ("2", "In Progress"), ("3", "Archived")]
        transitions_from = {"1": ["2"], "2": ["1"]}
        monkeypatch.setattr(
            server_mod, "_https_request", _jira_fake(statuses, transitions_from, {"1", "2"}),
        )
        _status, data = server_mod._handle_discover_board(dict(self.JIRA_BODY), tmp_path)
        assert data["success"] is True
        assert {t["toId"] for t in data["transitions"]} == {"1", "2"}
        warnings = " ".join(data.get("warnings", []))
        assert "Archived" in warnings
        assert "To Do" not in warnings

    def test_github_labels_are_paginated(self, tmp_path, monkeypatch):
        page1 = [{"name": f"label-{i}"} for i in range(99)]
        page1.append({"name": "status:todo", "description": "Todo"})
        page2 = [{"name": "status:done", "description": "Done"}, {"name": "bug"}]

        def fake(method, hostname, path, headers=None, body=None, timeout=15):
            match = re.search(r"[?&]page=(\d+)", path)
            page = int(match.group(1)) if match else 1
            return 200, {1: page1, 2: page2}.get(page, [])

        monkeypatch.setattr(server_mod, "_https_request", fake)
        _status, data = server_mod._handle_discover_board({
            "adapter": "github-issues", "domain": "github.com",
            "token": "test-token-do-not-use", "projectKey": "acme/widgets",
        }, tmp_path)
        assert data["success"] is True
        assert {s["id"] for s in data["statuses"]} == {"status:todo", "status:done"}


class TestAdapterStatusIdRoundTrip:
    """Reopening the wizard must give back the real board ids, not sanitized keys."""

    def _save(self, root, adapter, env_extra, adapter_config):
        (root / "adapters").mkdir(exist_ok=True)
        env = _base_env(**{"BOARD_ADAPTER": adapter, **env_extra})
        status, resp = _handle_save_config(
            {"adapter": adapter, "env": env, "adapterConfig": adapter_config}, root,
        )
        assert status == 200, resp

    def test_github_label_ids_survive_reload(self, tmp_path):
        self._save(tmp_path, "github-issues", {
            "RUNNER_REFINE_FROM": "status:todo",
            "RUNNER_REFINE_TO": "status:in-review",
        }, {
            "STATUS_status_todo": "Todo",
            "STATUS_status_in_review": "In review",
            "TRANSITION_TO_status_todo": "status:todo",
            "TRANSITION_TO_status_in_review": "status:in-review",
        })
        _status, data = _handle_load_config({}, tmp_path)
        ids = {s["id"] for s in data["statuses"]}
        assert ids == {"status:todo", "status:in-review"}
        assert {t["statusId"] for t in data["transitions"]} == ids
        assert data["env"]["RUNNER_REFINE_FROM"] in ids
        assert data["env"]["RUNNER_REFINE_TO"] in ids

    def test_label_with_space_round_trips(self, tmp_path):
        self._save(tmp_path, "github-issues", {}, {
            "STATUS_status_in_progress": "In progress",
            "TRANSITION_TO_status_in_progress": "status:in progress",
        })
        _status, data = _handle_load_config({}, tmp_path)
        assert [s["id"] for s in data["statuses"]] == ["status:in progress"]
        assert data["transitions"] == [
            {"statusId": "status:in progress", "transitionId": "status:in progress"},
        ]

    def test_linear_uuid_ids_survive_reload(self, tmp_path):
        todo = "0b1c2d3e-aaaa-bbbb-cccc-000000000001"
        done = "0b1c2d3e-aaaa-bbbb-cccc-000000000002"
        safe = lambda value: value.replace("-", "_")  # noqa: E731
        self._save(tmp_path, "linear", {"RUNNER_CODE_FROM": todo}, {
            f"STATUS_{safe(todo)}": "Todo (unstarted)",
            f"STATUS_{safe(done)}": "Done (completed)",
            f"TRANSITION_TO_{safe(todo)}": todo,
            f"TRANSITION_TO_{safe(done)}": done,
        })
        _status, data = _handle_load_config({}, tmp_path)
        assert {s["id"] for s in data["statuses"]} == {todo, done}

    def test_jira_numeric_ids_unchanged(self, tmp_path):
        self._save(tmp_path, "jira", {"RUNNER_REFINE_FROM": "10001"}, {
            "STATUS_10001": "To Do",
            "TRANSITION_TO_10001": "11",
        })
        _status, data = _handle_load_config({}, tmp_path)
        assert data["statuses"] == [{"id": "10001", "name": "To Do"}]
        assert data["transitions"] == [{"statusId": "10001", "transitionId": "11"}]

    def test_dashboard_shows_lane_names_for_github(self, tmp_path):
        self._save(tmp_path, "github-issues", {
            "RUNNERS_ENABLED": "refine",
            "RUNNER_REFINE_FROM": "status:todo",
            "RUNNER_REFINE_TO": "status:in-review",
        }, {
            "STATUS_status_todo": "Todo",
            "STATUS_status_in_review": "In review",
            "TRANSITION_TO_status_todo": "status:todo",
            "TRANSITION_TO_status_in_review": "status:in-review",
        })
        _status, dash = server_mod._handle_dashboard({}, tmp_path)
        refine = next(r for r in dash["enabled_runners"] if r["name"] == "refine")
        assert refine["from_status"] == "Todo"
        assert refine["to_status"] == "In review"
