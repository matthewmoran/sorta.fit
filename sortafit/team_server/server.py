"""Team companion server — stdlib HTTP server wiring + entry point.

Layout mirrors ``sortafit.setup.server``: a ``BaseHTTPRequestHandler`` subclass,
a route dispatch table, and a ``main()`` entry point. Bind address defaults to
``127.0.0.1`` so a casual ``python -m sortafit.team_server`` invocation does
not expose the server to the network without TLS. Docker / Fly / docker-compose
all set ``TEAM_SERVER_HOST=0.0.0.0`` explicitly so containerised deployments
remain reachable; operators are expected to front production with TLS.

Authentication uses shared team access tokens (``TEAM_SERVER_TOKENS`` /
``TEAM_SERVER_TOKEN`` / ``--tokens`` — see ``sortafit.team_server.auth``). The
server fails closed: ``main()`` refuses to start when no token is configured,
and ``build_server()`` rejects an empty token map.
"""
from __future__ import annotations

import argparse
import http.server
import importlib.resources
import json
import os
import socketserver
import sys
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import urlparse

from sortafit.team_server.auth import (
    SINGLE_TOKEN_ENV_VAR,
    TOKENS_ENV_VAR,
    authenticate,
    load_tokens,
)
from sortafit.team_server.db import EventStore, open_store
from sortafit.team_server.handlers import (
    handle_dashboard,
    handle_healthz,
    handle_ingest,
    parse_body_json,
)
from sortafit.utils import configure_utf8_stdio, log_error, log_info


MAX_PAYLOAD_BYTES = 1_048_576  # 1 MB — protects against runaway clients
# Upper bound on how much of a rejected request body (413, 401, 404, ...) the
# server reads and discards before replying. Replying without reading the
# body makes the kernel reset the connection while the client is still
# sending, so the client sees ConnectionReset/Aborted instead of the status
# code. Bodies beyond this cap are not drained: the reply is still sent and
# the connection closed, and the client may observe a reset.
MAX_DRAIN_BYTES = 8 * MAX_PAYLOAD_BYTES

DASHBOARD_HTML_FILENAME = "team-dashboard.html"


def _load_dashboard_html(override_dir: Path | None = None) -> str | None:
    """Load the team dashboard HTML, preferring an explicit override directory.

    Lookup order:
      1. ``override_dir / "team-dashboard.html"`` if supplied (used by tests
         that want to render a fixture page).
      2. ``importlib.resources`` against ``sortafit.team_server`` — works in
         both editable installs and ``pip install``-into-site-packages, so the
         Docker deployment finds the bundled file even though
         ``Path(__file__).parent.parent.parent / "setup"`` would not exist.
      3. ``$SETUP_DIR / "team-dashboard.html"`` — last-resort escape hatch
         for operators who put the file outside the package.
    Returns ``None`` if nothing is found.
    """
    if override_dir is not None:
        candidate = override_dir / DASHBOARD_HTML_FILENAME
        if candidate.exists():
            try:
                return candidate.read_text(encoding="utf-8")
            except OSError:
                pass

    try:
        resource = importlib.resources.files("sortafit.team_server").joinpath(
            DASHBOARD_HTML_FILENAME
        )
        if resource.is_file():
            return resource.read_text(encoding="utf-8")
    except (ModuleNotFoundError, FileNotFoundError, OSError):
        pass

    setup_env = os.environ.get("SETUP_DIR", "").strip()
    if setup_env:
        candidate = Path(setup_env) / DASHBOARD_HTML_FILENAME
        if candidate.exists():
            try:
                return candidate.read_text(encoding="utf-8")
            except OSError:
                pass

    return None


class TeamServerHandler(http.server.BaseHTTPRequestHandler):
    """HTTP request handler for the team companion server."""

    store: EventStore | None = None
    setup_dir: Path | None = None
    # team_id -> token map loaded at startup. ``None`` / empty rejects every
    # authenticated request (fail closed).
    tokens: Mapping[str, str] | None = None

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        """Cleaner log output via stderr.

        ``BaseHTTPRequestHandler`` calls this with a printf-style format
        string and N arguments (e.g. ``("code %d, message %s", 404, "Not
        Found")``); for socket errors it can also be called with no args.
        Use ``format % args`` so we never index past the args tuple.
        """
        try:
            message = format % args if args else format
        except (TypeError, ValueError):
            message = format
        sys.stderr.write(f"[TeamServer] {message}\n")

    # ── helpers ────────────────────────────────────────────────────────

    def _send_json(self, data: dict, status: int = 200) -> None:
        body = json.dumps(data).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_html(self, html: str, status: int = 200) -> None:
        body = html.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        # Defense-in-depth for the bearer-token-in-browser-storage model: if a
        # future feature accidentally reflects user input into the page, a
        # strict CSP keeps an injected script from reaching attacker-controlled
        # origins to exfiltrate the token. ``unsafe-inline`` is required for the
        # current dashboard's inline ``<script>`` and ``<style>`` blocks.
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; "
            "script-src 'self' 'unsafe-inline'; "
            "style-src 'self' 'unsafe-inline'; "
            "connect-src 'self'; "
            "img-src 'self' data:; "
            "frame-ancestors 'none'; "
            "base-uri 'self'",
        )
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()
        self.wfile.write(body)

    def _read_body_raw(self) -> tuple[bool, bytes, str]:
        """Read up to MAX_PAYLOAD_BYTES of body. Returns (ok, raw, error).

        An oversized body is drained (up to ``MAX_DRAIN_BYTES``) before the
        error is returned so the caller's 413 actually reaches the client.
        """
        length_str = self.headers.get("Content-Length", "")
        try:
            length = int(length_str) if length_str else 0
        except ValueError:
            self.close_connection = True
            return False, b"", "Invalid Content-Length"
        if length < 0:
            self.close_connection = True
            return False, b"", "Invalid Content-Length"
        if length > MAX_PAYLOAD_BYTES:
            self._drain_request_body()
            return False, b"", "Payload too large"
        raw = self.rfile.read(length) if length > 0 else b""
        return True, raw, ""

    def _drain_request_body(self) -> None:
        """Discard the request body before sending an early-rejection response.

        Without this the client observes a connection reset (on Windows in
        particular) instead of the response. Reads at most
        ``MAX_DRAIN_BYTES`` so a misbehaving client can't make us read an
        unbounded body; if the body is larger (or unreadable) the connection
        is marked for closing after the response.
        """
        length_str = self.headers.get("Content-Length", "")
        try:
            length = int(length_str) if length_str else 0
        except ValueError:
            self.close_connection = True
            return
        if length <= 0:
            return
        if length > MAX_DRAIN_BYTES:
            self.close_connection = True
        remaining = min(length, MAX_DRAIN_BYTES)
        try:
            while remaining > 0:
                chunk = self.rfile.read(min(remaining, 65536))
                if not chunk:
                    self.close_connection = True
                    break
                remaining -= len(chunk)
        except OSError:
            self.close_connection = True

    # ── routing ────────────────────────────────────────────────────────

    def do_OPTIONS(self) -> None:  # noqa: N802 — http.server convention
        self.send_response(204)
        self.end_headers()

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        pathname = parsed.path

        # Drain any request body before responding. Some misconfigured probes
        # and middleware send a Content-Length on GET requests; replying
        # without reading would surface as ConnectionAbortedError on the
        # client side on Windows. Mirrors the do_POST early-rejection drain.
        self._drain_request_body()

        if pathname == "/healthz":
            status, payload = handle_healthz()
            self._send_json(payload, status)
            return

        if pathname in ("/", "/dashboard"):
            self._serve_dashboard_html()
            return

        if pathname.startswith("/static/"):
            self._serve_static(pathname[len("/static/") :])
            return

        self._send_json({"error": "Not found"}, 404)

    def do_POST(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        pathname = parsed.path

        if pathname not in ("/api/v1/events", "/api/v1/dashboard"):
            self._drain_request_body()
            self._send_json({"error": "Not found"}, 404)
            return

        # Auth gate. Drain the request body before replying — on Windows the
        # client occasionally hits ConnectionAbortedError if the server closes
        # while the request body is still in flight.
        status, team_id = authenticate(self.headers, self.tokens)
        if status != 200 or not team_id:
            self._drain_request_body()
            self._send_json({"error": "Unauthorized"}, 401)
            return

        # Body
        ok, raw, err = self._read_body_raw()
        if not ok:
            self._send_json({"error": err}, 413 if "large" in err else 400)
            return

        parse_ok, parsed_body = parse_body_json(raw)
        if not parse_ok:
            self._send_json({"error": "Malformed JSON"}, 400)
            return

        if self.store is None:
            self._send_json({"error": "Server misconfigured: no event store"}, 500)
            return

        try:
            if pathname == "/api/v1/events":
                resp_status, payload = handle_ingest(parsed_body, self.store, team_id)
            else:
                if not isinstance(parsed_body, dict):
                    parsed_body = {}
                resp_status, payload = handle_dashboard(parsed_body, self.store, team_id)
            self._send_json(payload, resp_status)
        except Exception as exc:  # noqa: BLE001 — keep server alive
            sys.stderr.write(f"[TeamServer] Error in {pathname}: {exc}\n")
            self._send_json({"error": "Internal server error"}, 500)

    # ── static dashboard ───────────────────────────────────────────────

    def _serve_dashboard_html(self) -> None:
        html = _load_dashboard_html(self.setup_dir)
        if html is None:
            self._send_json({"error": "team-dashboard.html not found"}, 500)
            return
        self._send_html(html)

    def _serve_static(self, rel_path: str) -> None:
        if self.setup_dir is None:
            self._send_json({"error": "Not found"}, 404)
            return
        safe = os.path.normpath(rel_path)
        if safe.startswith("..") or os.path.isabs(safe):
            self._send_json({"error": "Forbidden"}, 403)
            return
        root = self.setup_dir.resolve()
        target = (self.setup_dir / safe).resolve()
        if not target.is_relative_to(root):
            self._send_json({"error": "Forbidden"}, 403)
            return
        if not target.exists() or not target.is_file():
            self._send_json({"error": "Not found"}, 404)
            return
        body = target.read_bytes()
        self.send_response(200)
        ext = target.suffix.lower()
        ctype = {
            ".html": "text/html; charset=utf-8",
            ".js": "application/javascript; charset=utf-8",
            ".css": "text/css; charset=utf-8",
            ".svg": "image/svg+xml",
        }.get(ext, "application/octet-stream")
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class _ThreadingServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def build_server(
    bind_host: str,
    port: int,
    store: EventStore,
    *,
    tokens: Mapping[str, str],
    setup_dir: Path | None = None,
) -> _ThreadingServer:
    """Build (but don't start) a configured HTTP server. Used by tests too.

    ``tokens`` maps team id -> team access token and must be non-empty — the
    server never runs unauthenticated. Raises ``ValueError`` otherwise.

    ``setup_dir`` is optional — when omitted, the dashboard HTML is loaded
    from the installed ``sortafit.team_server`` package via
    ``importlib.resources``. Tests that want to override the page (or
    operators with a custom build) may pass a directory containing
    ``team-dashboard.html`` to take precedence over the bundled file.
    """
    if not tokens:
        raise ValueError("at least one team access token is required")
    TeamServerHandler.store = store
    TeamServerHandler.setup_dir = setup_dir
    TeamServerHandler.tokens = dict(tokens)
    return _ThreadingServer((bind_host, port), TeamServerHandler)


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse the small CLI surface for the team server.

    The server intentionally takes most of its configuration from the
    environment (``TEAM_SERVER_HOST``, ``TEAM_SERVER_PORT``, ``DATABASE_URL``,
    ``TEAM_SERVER_TOKENS`` / ``TEAM_SERVER_TOKEN``) so the docker / fly /
    systemd flows stay simple. ``--data-dir`` exists
    because the SQLite default path is relative to the working directory:
    operators starting the server ad-hoc ("just `sortafit-team-server`")
    benefit from being able to pin the DB location explicitly without having
    to ``cd`` to a particular folder first.
    """
    parser = argparse.ArgumentParser(
        prog="sortafit-team-server",
        description="Sorta.Fit team companion server.",
    )
    parser.add_argument(
        "--data-dir",
        dest="data_dir",
        type=Path,
        default=None,
        help=(
            "Directory used to resolve the default SQLite path "
            "(<data-dir>/.sorta/team-server.db). Defaults to the current "
            "working directory."
        ),
    )
    parser.add_argument(
        "--host",
        dest="host",
        default=None,
        help="Bind host. Overrides TEAM_SERVER_HOST. Default: 127.0.0.1.",
    )
    parser.add_argument(
        "--port",
        dest="port",
        type=int,
        default=None,
        help="Bind port. Overrides TEAM_SERVER_PORT. Default: 8787.",
    )
    parser.add_argument(
        "--database-url",
        dest="database_url",
        default=None,
        help="SQLAlchemy-style URL. Overrides DATABASE_URL.",
    )
    parser.add_argument(
        "--tokens",
        dest="tokens",
        default=None,
        metavar="TEAM_ID:TOKEN[,...]",
        help=(
            "Comma-separated team_id:token pairs. Overrides TEAM_SERVER_TOKENS "
            "and TEAM_SERVER_TOKEN. Prefer the environment variables: "
            "command-line arguments are visible to other local users."
        ),
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> None:
    """Entry point — ``python -m sortafit.team_server`` / ``sortafit-team-server``.

    Exits with status 1 (after a ``log_error``) when no team access token is
    configured or the token configuration is malformed — the server never
    starts without authentication.
    """
    # The ``sortafit-team-server`` console script lands here directly, so
    # force UTF-8 stdio before anything is printed (redirected output on
    # Windows otherwise defaults to cp1252).
    configure_utf8_stdio()
    args = _parse_args(argv)

    try:
        tokens = load_tokens(args.tokens, os.environ)
    except ValueError as exc:
        source = (
            "--tokens" if args.tokens is not None
            else f"{TOKENS_ENV_VAR} / {SINGLE_TOKEN_ENV_VAR}"
        )
        log_error(f"Invalid team access token configuration in {source}: {exc}")
        sys.exit(1)
    if not tokens:
        log_error(
            "No team access tokens configured; refusing to start an "
            "unauthenticated team server. Set "
            f"{TOKENS_ENV_VAR}=team_id:token[,team_id:token...] or "
            f"{SINGLE_TOKEN_ENV_VAR}=<token> (team 'default'). Generate a "
            "token with: python -c \"import secrets; "
            "print(secrets.token_urlsafe(32))\""
        )
        sys.exit(1)

    sorta_root = (args.data_dir or Path.cwd()).resolve()

    bind_host = args.host or os.environ.get("TEAM_SERVER_HOST", "127.0.0.1")
    if args.port is not None:
        port = args.port
    else:
        try:
            port = int(os.environ.get("TEAM_SERVER_PORT", "8787"))
        except ValueError:
            port = 8787

    database_url = args.database_url if args.database_url is not None \
        else os.environ.get("DATABASE_URL", "")

    # TEAM_SERVER_DATA_DIR names the directory that holds the SQLite database
    # (the deploy entrypoint chowns the same directory). An explicit
    # DATABASE_URL / --database-url or --data-dir takes precedence.
    data_dir_env = os.environ.get("TEAM_SERVER_DATA_DIR", "").strip()
    if not database_url and args.data_dir is None and data_dir_env:
        database_url = "sqlite://" + (Path(data_dir_env) / "team-server.db").resolve().as_posix()

    try:
        store = open_store(database_url, sorta_root=sorta_root)
    except Exception as exc:  # noqa: BLE001
        log_error(f"Failed to open team-server event store: {exc}")
        sys.exit(1)

    try:
        server = build_server(bind_host, port, store, tokens=tokens)
    except OSError as exc:
        log_error(f"Failed to bind {bind_host}:{port} — {exc}")
        store.close()
        sys.exit(1)

    log_info(f"Sorta.Fit team companion server listening on {bind_host}:{port}")
    log_info(f"Driver: {store.driver}")
    log_info(
        f"Teams: {', '.join(sorted(tokens))} "
        f"({len(tokens)} access token(s) configured)"
    )

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        log_info("Shutting down team server...")
    finally:
        try:
            server.server_close()
        finally:
            store.close()


if __name__ == "__main__":
    main()
