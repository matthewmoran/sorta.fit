"""End-to-end integration test for the team companion server.

Spins up the stdlib HTTPServer in a thread with two configured team access
tokens and exercises ingest, dashboard, team scoping, and healthz over real
sockets.
"""
import http.client
import json
import threading
import urllib.error
import urllib.request

import pytest

from sortafit.team_server.db import open_store
from sortafit.team_server.server import MAX_PAYLOAD_BYTES, build_server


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


def _raw_post(host, port, path, body: bytes, headers: dict) -> tuple[int, dict]:
    """POST with http.client so the test sees exactly what the socket does
    (a connection reset surfaces as an exception, not an HTTP status)."""
    conn = http.client.HTTPConnection(host, port, timeout=10)
    try:
        conn.request("POST", path, body=body, headers=headers)
        resp = conn.getresponse()
        raw = resp.read()
        try:
            payload = json.loads(raw.decode("utf-8"))
        except ValueError:
            payload = {}
        return resp.status, payload
    finally:
        conn.close()


class TestOversizedBodies:
    """The server must read (drain) an oversized body before answering.

    Regression: the 413 path replied without reading the body, so the kernel
    reset the connection while the client was still sending and the client
    (notably on Windows) saw ``ConnectionResetError``/``ConnectionAbortedError``
    instead of the 413 — the uploader treated that as a transient network
    error and retried the same oversized payload forever.
    """

    def test_oversized_authenticated_post_gets_413(self, server):
        host, port = server
        body = b"[" + b" " * (2 * MAX_PAYLOAD_BYTES) + b"]"
        status, payload = _raw_post(
            host, port, "/api/v1/events", body,
            {**_auth(CORE_TOKEN), "Content-Type": "application/json"},
        )
        assert status == 413
        assert payload == {"error": "Payload too large"}

    def test_oversized_unauthenticated_post_gets_401(self, server):
        host, port = server
        body = b" " * (2 * MAX_PAYLOAD_BYTES)
        status, payload = _raw_post(
            host, port, "/api/v1/events", body,
            {"Content-Type": "application/json"},
        )
        assert status == 401

    def test_server_still_healthy_after_413(self, server):
        host, port = server
        _raw_post(host, port, "/api/v1/events",
                  b" " * (MAX_PAYLOAD_BYTES + 1),
                  {**_auth(CORE_TOKEN), "Content-Type": "application/json"})
        status, body = _get(host, port, "/healthz")
        assert status == 200


class TestConcurrentIngest:
    def test_parallel_batches_over_http_are_all_stored(self, server):
        """Real threaded-server concurrency: every batch must be stored whole."""
        host, port = server
        threads_n, batches_n, per_batch = 4, 25, 5
        statuses: list[int] = []
        lock = threading.Lock()

        def client(tid: int) -> None:
            for b in range(batches_n):
                batch = [
                    _ev(f"m-{tid}", "card_processed",
                        f"2026-01-01T00:{b:02d}:{i:02d}Z",
                        event_uuid=f"{tid}-{b}-{i}")
                    for i in range(per_batch)
                ]
                status, _ = _post(host, port, "/api/v1/events", batch,
                                  headers=_auth(CORE_TOKEN))
                with lock:
                    statuses.append(status)

        workers = [threading.Thread(target=client, args=(t,))
                   for t in range(threads_n)]
        for t in workers:
            t.start()
        for t in workers:
            t.join(timeout=60)

        assert statuses.count(200) == threads_n * batches_n, statuses
        status, payload = _post(host, port, "/api/v1/dashboard",
                                {"limit": 5000}, headers=_auth(CORE_TOKEN))
        assert status == 200
        seen = sum(m["events_seen"] for m in payload["machines"])
        assert seen == threads_n * batches_n * per_batch

    def test_retried_batch_is_deduplicated(self, server):
        host, port = server
        batch = [_ev("mA", "cycle_started", "2026-01-01T00:00:00Z",
                     event_uuid="uuid-1")]
        status, body = _post(host, port, "/api/v1/events", batch,
                             headers=_auth(CORE_TOKEN))
        assert (status, body["written"]) == (200, 1)
        status, body = _post(host, port, "/api/v1/events", batch,
                             headers=_auth(CORE_TOKEN))
        assert (status, body["written"], body["duplicates"]) == (200, 0, 1)
