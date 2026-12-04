"""End-to-end integration test for the team companion server.

Spins up the stdlib HTTPServer in a thread with two configured team access
tokens and exercises ingest, dashboard, team scoping, and healthz over real
sockets.
"""
import json
import threading
import urllib.error
import urllib.request

import pytest

from sortafit.team_server.db import open_store
from sortafit.team_server.server import build_server


CORE_TOKEN = "test-token-core-do-not-use"
MOBILE_TOKEN = "test-token-mobile-do-not-use"
TOKENS = {"core": CORE_TOKEN, "mobile": MOBILE_TOKEN}


@pytest.fixture
def server(tmp_path):
    store = open_store("", sorta_root=tmp_path)
    httpd = build_server("127.0.0.1", 0, store, tokens=TOKENS)
    host, port = httpd.server_address
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield host, port
    finally:
        httpd.shutdown()
        httpd.server_close()
        store.close()


def _auth(token):
    return {"Authorization": f"Bearer {token}"}


def _post(host, port, path, body, *, headers=None):
    url = f"http://{host}:{port}{path}"
    data = json.dumps(body).encode("utf-8") if not isinstance(body, bytes) else body
    req = urllib.request.Request(url, data=data, method="POST")
    req.add_header("Content-Type", "application/json")
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        try:
            payload = json.loads(exc.read().decode("utf-8"))
        except Exception:
            payload = {}
        return exc.code, payload


def _get(host, port, path, *, headers=None):
    url = f"http://{host}:{port}{path}"
    req = urllib.request.Request(url, method="GET")
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()


def _ev(machine_id, event, ts, **extra):
    base = {"event": event, "machine_id": machine_id, "timestamp": ts, "runner": "loop"}
    base.update(extra)
    return base


class TestE2E:
    def test_healthz_no_auth(self, server):
        host, port = server
        status, body = _get(host, port, "/healthz")
        assert status == 200
        assert json.loads(body)["status"] == "ok"

    def test_full_ingest_then_dashboard(self, server):
        host, port = server
        headers = _auth(CORE_TOKEN)

        events = [
            {"event": "cycle_started", "machine_id": "mA", "timestamp": "2026-01-01T00:00:00Z",
             "runner": "loop", "cycle_id": "c-1"},
            {"event": "runner_started", "machine_id": "mA", "timestamp": "2026-01-01T00:00:01Z",
             "runner": "refine", "cycle_id": "c-1"},
            {"event": "card_processed", "machine_id": "mA", "timestamp": "2026-01-01T00:00:02Z",
             "runner": "refine", "cycle_id": "c-1",
             "data": {"card_key": "X-1", "outcome": "success"}},
            {"event": "runner_completed", "machine_id": "mA", "timestamp": "2026-01-01T00:00:03Z",
             "runner": "refine", "cycle_id": "c-1",
             "data": {"cards_processed": "1"}},
            {"event": "cycle_completed", "machine_id": "mA", "timestamp": "2026-01-01T00:00:04Z",
             "runner": "loop", "cycle_id": "c-1"},
        ]
        status, body = _post(host, port, "/api/v1/events", events, headers=headers)
        assert status == 200
        assert body["written"] == 5

        status, payload = _post(host, port, "/api/v1/dashboard", {}, headers=headers)
        assert status == 200
        assert payload["team_id"] == "core"
        assert "tier" not in payload
        assert len(payload["machines"]) == 1
        view = payload["machines"][0]
        assert view["machine_id"] == "mA"
        assert view["last_cycle"]["outcome"] == "completed"

    def test_no_auth_rejected(self, server):
        host, port = server
        status, body = _post(host, port, "/api/v1/dashboard", {})
        assert status == 401
        status, body = _post(host, port, "/api/v1/events",
                             [_ev("mA", "cycle_started", "2026-01-01T00:00:00Z")])
        assert status == 401

    def test_wrong_token_rejected(self, server):
        host, port = server
        status, body = _post(
            host, port, "/api/v1/dashboard", {},
            headers=_auth("wrong-token-do-not-use"),
        )
        assert status == 401
        assert body == {"error": "Unauthorized"}

        status, body = _post(
            host, port, "/api/v1/events",
            [_ev("mA", "cycle_started", "2026-01-01T00:00:00Z")],
            headers=_auth("wrong-token-do-not-use"),
        )
        assert status == 401

    def test_two_teams_only_see_their_own_events(self, server):
        host, port = server

        status, _ = _post(
            host, port, "/api/v1/events",
            [_ev("core-laptop", "cycle_started", "2026-01-01T00:00:00Z")],
            headers=_auth(CORE_TOKEN),
        )
        assert status == 200
        status, _ = _post(
            host, port, "/api/v1/events",
            [_ev("mobile-laptop", "cycle_started", "2026-01-01T00:00:00Z")],
            headers=_auth(MOBILE_TOKEN),
        )
        assert status == 200

        status, core = _post(host, port, "/api/v1/dashboard", {},
                             headers=_auth(CORE_TOKEN))
        assert status == 200
        status, mobile = _post(host, port, "/api/v1/dashboard",
                               {"team_id": "core"}, headers=_auth(MOBILE_TOKEN))
        assert status == 200

        assert core["team_id"] == "core"
        assert [m["machine_id"] for m in core["machines"]] == ["core-laptop"]
        assert mobile["team_id"] == "mobile"
        assert [m["machine_id"] for m in mobile["machines"]] == ["mobile-laptop"]

    def test_dashboard_html_served(self, server):
        host, port = server
        status, body = _get(host, port, "/dashboard")
        assert status == 200
        # Stable token: the login section's id is referenced from the polling JS
        # and is unlikely to be renamed without a coordinated update.
        assert b'id="login"' in body
        assert b"Team access token" in body

    def test_dashboard_html_sets_csp_headers(self, server):
        """The bearer-token-in-browser-storage model puts the dashboard in the
        XSS line of fire if anything ever reflects user input. The CSP header
        is defense-in-depth against script exfiltration of the stored token.
        """
        host, port = server
        url = f"http://{host}:{port}/dashboard"
        with urllib.request.urlopen(urllib.request.Request(url), timeout=5) as resp:
            csp = resp.headers.get("Content-Security-Policy", "")
            xcto = resp.headers.get("X-Content-Type-Options", "")
            referrer = resp.headers.get("Referrer-Policy", "")
        assert "default-src 'self'" in csp
        assert "frame-ancestors 'none'" in csp
        assert xcto.lower() == "nosniff"
        assert referrer == "no-referrer"
