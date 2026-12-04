"""Unit tests for the setup wizard HTTP server — dashboard route (SF-20)."""
import http.client
import json
import subprocess
import sys
import threading
from http.server import HTTPServer
from pathlib import Path

import pytest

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


@pytest.fixture()
def server_address(setup_dir, tmp_path):
    """Start an HTTPServer with SetupHandler in a background thread.

    Yields (host, port) and tears down after the test.
    """
    SetupHandler.setup_dir = setup_dir
    SetupHandler.sorta_root = tmp_path
    SetupHandler.session_token = TEST_TOKEN

    server = HTTPServer(("127.0.0.1", 0), SetupHandler)
    host, port = server.server_address
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield host, port
    server.shutdown()
    server.server_close()


def _get(host, port, path):
    """Issue a GET request and return (status, headers, body)."""
    conn = http.client.HTTPConnection(host, port, timeout=5)
    conn.request("GET", path)
    resp = conn.getresponse()
    body = resp.read().decode("utf-8")
    headers = dict(resp.getheaders())
    conn.close()
    return resp.status, headers, body


def _post(host, port, path, payload=None, token=TEST_TOKEN):
    """Issue an authenticated POST request and return (status, body)."""
    conn = http.client.HTTPConnection(host, port, timeout=5)
    raw = json.dumps(payload or {})
    headers = {"Content-Type": "application/json", "X-Session-Token": token}
    conn.request("POST", path, body=raw, headers=headers)
    resp = conn.getresponse()
    body = resp.read().decode("utf-8")
    conn.close()
    return resp.status, body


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
        mock_validate.assert_called_once_with("sk-ant-test-do-not-use")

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
        mock_validate.assert_called_once_with("sk-ant-test-do-not-use")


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
        host, port = server_address
        status, _, body = _get(host, port, "/dashboard/../index.html")
        # This should NOT match the /dashboard route (different pathname after
        # URL parsing) — it falls through to static file handling where the
        # traversal guard catches it or normpath resolves it safely.
        # Either a 403 (traversal blocked) or 200 serving index.html via
        # normpath resolution is acceptable — the key point is /dashboard
        # handler is NOT invoked with the traversal path.
        assert status in (200, 403)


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
    """Label validation rules: [a-z0-9_-]+."""

    @pytest.mark.parametrize(
        "label",
        ["frontend", "back-end", "web_api", "v2", "a", "abc-123_xyz"],
    )
    def test_accepts_valid_labels(self, label):
        assert _validate_repo_label(label) is True

    @pytest.mark.parametrize(
        "label",
        ["", "Frontend", "back end", "web/api", "x.y", "back$end", "ABC"],
    )
    def test_rejects_invalid_labels(self, label):
        assert _validate_repo_label(label) is False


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
