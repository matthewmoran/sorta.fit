"""Sorta.Fit setup wizard HTTP server — port of setup/server.js

Zero-dependency Python HTTP server (stdlib only) that serves the setup wizard
SPA and provides JSON API endpoints for config management, board connection
testing, and board discovery.

The server binds to loopback only and additionally rejects any request whose
``Host`` header is not a loopback name (DNS-rebinding defence). Pages that
carry the session token are sent with anti-framing / no-sniff / no-store
headers, secrets are never returned by ``/api/load-config``, and in
dashboard-only mode only the read-only dashboard endpoints are registered.
"""
import collections
import http.server
import importlib.util
import json
import os
import platform
import re
import secrets
import shutil
import ssl
import subprocess
import sys
import threading
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote, unquote, urlparse, urlencode
from urllib.request import Request, urlopen
from urllib.error import URLError, HTTPError

from sortafit.adapters.linear_auth import linear_auth_header
from sortafit.config import (
    DEFAULT_RUNNERS_ENABLED,
    TARGET_REPOS_LABEL_RE,
    env_bool,
    env_value,
    runners_enabled_from_env,
)
from sortafit.dashboard_view import (
    derive_dashboard_state as _derive_dashboard_state,
    tail_jsonl as _tail_jsonl,
)
from sortafit.utils import configure_utf8_stdio


# ── MIME types ──────────────────────────────────────────────────────────

MIME_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".svg": "image/svg+xml",
    ".ico": "image/x-icon",
    ".woff": "font/woff",
    ".woff2": "font/woff2",
    ".ttf": "font/ttf",
}


# ── Helpers ─────────────────────────────────────────────────────────────

def _which(name: str) -> str | None:
    """Find an executable on PATH (like `which`/`where`)."""
    return shutil.which(name)


def _get_version(cmd_path: str) -> str:
    """Get --version output from a command."""
    try:
        result = subprocess.run(
            [cmd_path, "--version"],
            capture_output=True, text=True, encoding="utf-8", timeout=5,
        )
        return result.stdout.strip().splitlines()[0] if result.stdout else "unknown"
    except Exception:
        return "unknown"


def _https_request(
    method: str,
    hostname: str,
    path: str,
    headers: dict | None = None,
    body: bytes | None = None,
    timeout: int = 15,
) -> tuple[int, dict | str]:
    """Make an HTTPS request and return (status_code, parsed_json_or_raw_text)."""
    url = f"https://{hostname}{path}"
    req = Request(url, data=body, method=method)
    if headers:
        for k, v in headers.items():
            req.add_header(k, v)

    ctx = ssl.create_default_context()
    try:
        with urlopen(req, timeout=timeout, context=ctx) as resp:
            raw = resp.read().decode("utf-8")
            try:
                return resp.status, json.loads(raw)
            except json.JSONDecodeError:
                return resp.status, raw
    except HTTPError as e:
        raw = e.read().decode("utf-8") if e.fp else ""
        try:
            return e.code, json.loads(raw)
        except (json.JSONDecodeError, Exception):
            return e.code, raw
    except URLError as e:
        raise ConnectionError(f"Connection failed: {e.reason}")
    except Exception as e:
        raise ConnectionError(f"Request failed: {e}")


def _open_browser(url: str) -> None:
    """Open a URL in the default browser."""
    try:
        plat = platform.system()
        if plat == "Windows":
            subprocess.Popen(
                ["cmd", "/c", "start", "", url],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
        elif plat == "Darwin":
            subprocess.Popen(
                ["open", url],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
        else:
            subprocess.Popen(
                ["xdg-open", url],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
    except Exception:
        pass  # User can open manually


# Characters a single-line ``KEY=value`` entry cannot hold. A line break would
# start a new assignment (e.g. ``SETUP_CMD``, which the runner executes).
_FORBIDDEN_VALUE_CHARS = ("\r", "\n", "\x00")

# Values containing any of these are written quoted.
_ENV_VALUE_NEEDS_QUOTES = re.compile(r"""[\s#="'`$\\]""")


def _has_forbidden_chars(text: str) -> bool:
    """True if ``text`` contains a line break or NUL character."""
    return any(ch in text for ch in _FORBIDDEN_VALUE_CHARS)


def _quote_env_value(v) -> str:
    """Render ``v`` for a ``KEY=value`` line so it parses back unchanged.

    The runtime parser (``sortafit.config.parse_env_file``) removes one pair
    of outer quotes and treats `` # ...`` after a closing quote as a comment,
    so a quoted value is only safe if it has no inner ``<quote><space>#``.
    Double quotes are preferred, single quotes are the fallback.

    Raises ``ValueError`` for values containing CR, LF or NUL (they would
    inject extra assignments) or that no quoting can represent.
    """
    text = str(v)
    if _has_forbidden_chars(text):
        raise ValueError("contains a line break or NUL character")
    if not text or not _ENV_VALUE_NEEDS_QUOTES.search(text):
        return text
    for quote_char in ('"', "'"):
        if not re.search(re.escape(quote_char) + r"\s+#", text):
            return f"{quote_char}{text}{quote_char}"
    raise ValueError("cannot be stored: it contains both '\" #' and \"' #\"")


def _safe_int(val, default: int, lo: int = 0, hi: int = 500) -> int:
    """Parse a value as int, clamping to [lo, hi]. Returns default on failure."""
    try:
        return min(max(lo, int(val)), hi)
    except (TypeError, ValueError):
        return default


# ── .env parsing (standalone — avoids circular import risk) ─────────────

def _parse_env_file(path: Path) -> dict[str, str]:
    """Parse a .env file into a dict ({} if it doesn't exist).

    Uses the runtime parser so the wizard reads exactly what the runner
    reads (quotes, inline comments, BOM, CRLF).
    """
    if not path.exists():
        return {}
    from sortafit.config import parse_env_file
    return parse_env_file(path)


def _parse_adapter_config(config_path: Path) -> tuple[list[dict], list[dict]]:
    """Parse adapter .config.sh for STATUS_* and TRANSITION_TO_* entries.

    Same assignment syntax as .env, parsed by the same runtime parser.
    Returns ids exactly as written (sanitized); see ``_load_board_statuses``
    for the real board ids.
    """
    statuses: list[dict] = []
    transitions: list[dict] = []
    for key, value in _parse_env_file(config_path).items():
        if not value:
            continue
        if key.startswith("STATUS_") and len(key) > len("STATUS_"):
            statuses.append({"id": key[len("STATUS_"):], "name": value})
        elif key.startswith("TRANSITION_TO_") and len(key) > len("TRANSITION_TO_"):
            transitions.append({
                "statusId": key[len("TRANSITION_TO_"):],
                "transitionId": value,
            })
    return statuses, transitions


# Adapter names become part of a file path (adapters/<name>.config.sh).
_ADAPTER_NAME_RE = re.compile(r"[a-z][a-z0-9-]*")


def _sanitize_status_id(status_id: str) -> str:
    """Map a board status id to its adapter-config key suffix.

    Mirrors the wizard JS and ``runner_lib`` (``TRANSITION_TO_<safe id>``):
    every character outside ``[A-Za-z0-9_]`` becomes ``_``.
    """
    return re.sub(r"[^a-zA-Z0-9_]", "_", status_id)


def _load_board_statuses(
    sorta_root: Path, env: dict[str, str],
) -> tuple[list[dict], list[dict]]:
    """Read the adapter config and restore the real board status ids.

    The adapter config is keyed by *sanitized* ids (``STATUS_status_todo``),
    while lane routing in ``.env`` holds the real ids (``status:todo`` for a
    GitHub label, a hyphenated UUID for Linear). The real id is recovered
    from transition values (GitHub/Linear store the real id there) and from
    the lane-routing values themselves, so a reload hands the wizard the same
    ids it saved. Jira's numeric ids are unaffected.
    """
    adapter = env.get("BOARD_ADAPTER", "jira") or "jira"
    if not _ADAPTER_NAME_RE.fullmatch(adapter):
        return [], []
    statuses, transitions = _parse_adapter_config(
        sorta_root / "adapters" / f"{adapter}.config.sh",
    )

    known = {s["id"] for s in statuses} | {t["statusId"] for t in transitions}
    real_ids: dict[str, str] = {}

    def consider(candidate: str) -> None:
        candidate = candidate.strip()
        if not candidate:
            return
        key = _sanitize_status_id(candidate)
        if key != candidate and key in known:
            real_ids.setdefault(key, candidate)

    for t in transitions:
        consider(t["transitionId"])
    for key, value in env.items():
        if key.startswith("RUNNER_") and not key.endswith(("_AGENT", "_FILTER_TYPE")):
            consider(value)
    for part in env.get("DEPS_DONE_STATUSES", "").split(","):
        consider(part)

    statuses = [
        {"id": real_ids.get(s["id"], s["id"]), "name": s["name"]} for s in statuses
    ]
    transitions = [
        {
            "statusId": real_ids.get(t["statusId"], t["statusId"]),
            "transitionId": t["transitionId"],
        }
        for t in transitions
    ]
    return statuses, transitions


# ── Secrets ─────────────────────────────────────────────────────────────

# Stand-in returned by /api/load-config for every saved secret. Sending it
# back (to save-config, test-connection, discover-board or
# test-anthropic-key) means "use the value already saved in .env".
SECRET_MASK = "__SORTAFIT_SAVED_SECRET__"

SECRET_ENV_KEYS = frozenset({
    "BOARD_API_TOKEN",
    "ANTHROPIC_API_KEY",
    "SLACK_WEBHOOK_URL",
    "TEAMS_WEBHOOK_URL",
    "SORTA_TEAM_SERVER_TOKEN",
    "CLOUD_COMPANION_TOKEN",
})

# Catch-all for secrets added later (e.g. TEAM_SERVER_TOKENS). Paths such as
# GH_APP_PRIVATE_KEY_PATH are not secrets and stay visible.
_SECRET_KEY_PATTERN = re.compile(r"TOKEN|SECRET|PASSWORD|PASSWD|API_KEY|WEBHOOK")


def _is_secret_key(key: str) -> bool:
    """True if the .env value for ``key`` must never leave the server."""
    return key in SECRET_ENV_KEYS or bool(_SECRET_KEY_PATTERN.search(key))


def _mask_secrets(env: dict[str, str]) -> tuple[dict[str, str], list[str]]:
    """Replace every non-empty secret value with :data:`SECRET_MASK`."""
    masked: dict[str, str] = {}
    masked_keys: list[str] = []
    for key, value in env.items():
        if value and _is_secret_key(key):
            masked[key] = SECRET_MASK
            masked_keys.append(key)
        else:
            masked[key] = value
    return masked, sorted(masked_keys)


def _resolve_secret(value, env_key: str, sorta_root: Path) -> str:
    """Return ``value``, or the saved ``env_key`` from .env if it is the mask."""
    text = "" if value is None else str(value)
    if text == SECRET_MASK:
        return _parse_env_file(sorta_root / ".env").get(env_key, "")
    return text


# ── Runner process management ───────────────────────────────────────────

# The runner launched by "Start Runner". Liveness comes from the Popen
# handle (``poll()``), never from the PID: a PID can be reused on Windows and
# an exited child still has one on POSIX. Guarded by ``_runner_lock`` because
# the server handles requests on multiple threads.
_runner_process: subprocess.Popen | None = None
_runner_lock = threading.Lock()


def _runner_alive_locked() -> bool:
    """True if the tracked runner is still running. Caller holds the lock.

    Forgets (and thereby reaps) a runner that has exited.
    """
    global _runner_process
    proc = _runner_process
    if proc is None:
        return False
    if proc.poll() is None:
        return True
    _runner_process = None
    return False


def _runner_status() -> tuple[bool, int | None]:
    """Return ``(running, pid)`` for the tracked runner."""
    with _runner_lock:
        if _runner_alive_locked():
            return True, _runner_process.pid
        return False, None


def _stop_runner_process(timeout: float = 10.0) -> bool:
    """Terminate the tracked runner and wait for it to exit.

    Returns True if a running runner was stopped, False if none was running.
    """
    global _runner_process
    with _runner_lock:
        if not _runner_alive_locked():
            return False
        proc = _runner_process
        proc.terminate()
        try:
            proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
        _runner_process = None
        return True


# ── Multi-repo helpers (SF-40) ─────────────────────────────────────────

# Labels use the runtime rule (``sortafit.config.TARGET_REPOS_LABEL_RE``:
# letters, digits, dot, underscore, hyphen) so a label the runner accepts --
# e.g. a hand-written ``Web`` or ``web.app`` -- never makes a save fail.
_REPO_LABEL_RE = TARGET_REPOS_LABEL_RE

# Shell metacharacters that are unsafe to embed in a path even though the
# server uses ``subprocess.run([...])`` (no shell). We reject them so the
# path cannot be re-interpreted by anything downstream that does invoke a
# shell (e.g. operator-supplied scripts).
_REPO_PATH_FORBIDDEN_CHARS = (
    ";", "&", "|", "$", "`", "<", ">", "\n", "\r", "\x00", "*", "?",
)


def _validate_repo_label(label: str) -> bool:
    """True iff ``label`` is a valid TARGET_REPOS label (``[A-Za-z0-9._-]+``)."""
    if not label:
        return False
    return bool(_REPO_LABEL_RE.fullmatch(label))


def _is_absolute_repo_path(path: str) -> bool:
    """True iff ``path`` is absolute on either POSIX or Windows.

    ``Path(...).is_absolute()`` is platform-specific — on Windows
    ``/abs/path`` is treated as a drive-relative path (False), and on
    POSIX ``C:\\Repos`` is treated as a single relative segment.  The
    setup wizard accepts both because the same registry may be edited
    from either platform before being copied across, and the runtime
    config loader normalises Git-Bash-style paths separately.
    """
    if not path:
        return False
    # POSIX absolute (also covers Git-Bash style /c/Repos/...)
    if path.startswith("/"):
        return True
    # Windows drive-letter absolute (C:\foo or C:/foo)
    if (
        len(path) >= 3
        and path[0].isalpha()
        and path[1] == ":"
        and path[2] in ("\\", "/")
    ):
        return True
    # UNC paths (\\server\share)
    if path.startswith("\\\\"):
        return True
    return False


def _validate_repo_path(path: str) -> tuple[bool, str]:
    """Validate a multi-repo registry path.

    Rejects empty strings, relative paths, paths containing shell
    metacharacters, and ``..`` traversal segments. Returns
    ``(ok, error_message)``.
    """
    if not path:
        return False, "Path is empty"
    for ch in _REPO_PATH_FORBIDDEN_CHARS:
        if ch in path:
            return False, f"Path contains forbidden character: {ch!r}"
    if ".." in path.replace("\\", "/").split("/"):
        return False, "Path contains '..' traversal segment"
    if not _is_absolute_repo_path(path):
        return False, "Path must be absolute"
    return True, ""


def _serialize_target_repos(registry: list[dict]) -> str:
    """Serialize a registry list into the ``label1=/path1,label2=/path2`` form."""
    if not registry:
        return ""
    return ",".join(f"{r['label']}={r['path']}" for r in registry)


def _parse_target_repos(raw: str) -> list[dict]:
    """Parse a TARGET_REPOS string into a list of ``{label, path}`` dicts.

    Tolerant of malformed entries (skips them) so the wizard can still
    boot when ``.env`` contains a stale or partially edited value.
    """
    result: list[dict] = []
    if not raw or not raw.strip():
        return result
    for entry in raw.split(","):
        entry = entry.strip()
        if not entry or "=" not in entry:
            continue
        label, _, path = entry.partition("=")
        label = label.strip()
        path = path.strip()
        if not label or not path:
            continue
        result.append({"label": label, "path": path})
    return result


# ── API Handlers ────────────────────────────────────────────────────────

def _handle_load_config(body: dict, sorta_root: Path) -> tuple[int, dict]:
    """POST /api/load-config — read .env and adapter config.

    Secret values are replaced with :data:`SECRET_MASK` (listed in
    ``maskedKeys``); the wizard sends the mask back to mean "keep the saved
    value". Status ids are returned as the real board ids.
    """
    env = _parse_env_file(sorta_root / ".env")
    statuses, transitions = _load_board_statuses(sorta_root, env)
    masked_env, masked_keys = _mask_secrets(env)

    return 200, {
        "success": True,
        "env": masked_env,
        "secretMask": SECRET_MASK,
        "maskedKeys": masked_keys,
        "statuses": statuses,
        "transitions": transitions,
    }


def _handle_test_repo_connectivity(body: dict, sorta_root: Path) -> tuple[int, dict]:
    """POST /api/test-repo-connectivity — verify a candidate repo path.

    Runs three checks via ``git -C <path>``: path exists and is a
    directory, has an ``origin`` remote, and the configured base branch
    exists locally or as ``origin/<branch>``. The path is rejected up
    front if it is not absolute, contains shell metacharacters, or has
    ``..`` traversal segments.
    """
    path = body.get("path", "")
    base_branch = body.get("base_branch", "main") or "main"

    if not path:
        return 400, {"success": False, "message": "Missing required field: path"}

    ok, err = _validate_repo_path(path)
    if not ok:
        return 400, {"success": False, "message": f"Invalid path: {err}"}

    checks: list[dict] = []
    success = True

    repo_path = Path(path)
    path_ok = repo_path.is_dir()
    checks.append({
        "name": "path_exists",
        "ok": path_ok,
        "message": "Directory exists" if path_ok
        else "Directory does not exist or is not accessible",
    })
    if not path_ok:
        # Skip remaining git checks — they would all fail with the same
        # cause and the operator can't act on the duplicates.
        return 200, {"success": False, "checks": checks}

    remote_proc = subprocess.run(
        ["git", "-C", path, "remote", "get-url", "origin"],
        capture_output=True, text=True, encoding="utf-8", timeout=10,
    )
    remote_ok = remote_proc.returncode == 0
    checks.append({
        "name": "has_remote",
        "ok": remote_ok,
        "message": (
            f"origin -> {remote_proc.stdout.strip()}"
            if remote_ok
            else "No 'origin' remote configured"
        ),
    })
    if not remote_ok:
        success = False

    local_proc = subprocess.run(
        ["git", "-C", path, "rev-parse", "--verify", base_branch],
        capture_output=True, text=True, encoding="utf-8", timeout=10,
    )
    branch_ok = local_proc.returncode == 0
    if not branch_ok:
        remote_branch_proc = subprocess.run(
            ["git", "-C", path, "rev-parse", "--verify", f"origin/{base_branch}"],
            capture_output=True, text=True, encoding="utf-8", timeout=10,
        )
        branch_ok = remote_branch_proc.returncode == 0
    checks.append({
        "name": "has_base_branch",
        "ok": branch_ok,
        "message": (
            f"Base branch '{base_branch}' is reachable"
            if branch_ok
            else f"Base branch '{base_branch}' not found locally or as origin/{base_branch}"
        ),
    })
    if not branch_ok:
        success = False

    return 200, {"success": success, "checks": checks}


# Third-party packages the runner imports, as import name -> pip name.
# Checked in the wizard's own interpreter because "Start Runner" launches
# the runner with that same interpreter (``sys.executable``).
RUNNER_PYTHON_PACKAGES: dict[str, str] = {
    "requests": "requests",
    "jwt": "PyJWT",
    "cryptography": "cryptography",
    "tzdata": "tzdata",
}


def _missing_python_packages() -> list[str]:
    """Return the pip names of runner dependencies this interpreter can't import."""
    # Packages installed after the wizard started are only visible once the
    # import system's directory caches are cleared, so Re-check works
    # without restarting the wizard.
    importlib.invalidate_caches()
    missing = []
    for module_name, dist_name in RUNNER_PYTHON_PACKAGES.items():
        try:
            found = importlib.util.find_spec(module_name) is not None
        except (ImportError, ValueError):
            found = False
        if not found:
            missing.append(dist_name)
    return missing


def _pip_install_cmd() -> str:
    """Return the command that installs Sorta.Fit into the wizard's interpreter.

    Uses ``sys.executable`` so packages land in the same Python that runs the
    wizard and, through it, the runner. Paths containing whitespace are
    quoted; on Windows the call operator (``&``) is added so the command also
    works when pasted into PowerShell. Run it from the sorta.fit folder.
    """
    python_cmd = sys.executable or "python"
    if re.search(r"\s", python_cmd):
        python_cmd = f'"{python_cmd}"'
        if platform.system() == "Windows":
            python_cmd = f"& {python_cmd}"
    return f"{python_cmd} -m pip install -e ."


def _handle_check_dependencies(body: dict, sorta_root: Path) -> tuple[int, dict]:
    """POST /api/check-dependencies — check the tools and packages the runner needs.

    Mirrors the runner's own preflight (``git``, ``claude``, ``gh``) and adds
    the Python packages, which the runner needs but the wizard itself
    (stdlib only) does not.
    """
    deps_to_check = ["git", "claude", "gh"]
    results = []

    for name in deps_to_check:
        cmd_path = _which(name)

        # Special case: gh on Windows may not be on PATH
        if not cmd_path and name == "gh" and platform.system() == "Windows":
            for gh_path in [
                r"C:\Program Files\GitHub CLI\gh.exe",
                r"C:\Program Files (x86)\GitHub CLI\gh.exe",
            ]:
                if Path(gh_path).exists():
                    cmd_path = gh_path
                    break

        if cmd_path:
            results.append({
                "name": name,
                "found": True,
                "version": _get_version(cmd_path),
                "path": cmd_path,
            })
        else:
            results.append({
                "name": name,
                "found": False,
                "version": "",
                "path": "",
            })

    # Windows: Claude Code needs Git for Windows' bash (git-bash.exe)
    if platform.system() == "Windows":
        git_bash_found = False
        git_bash_path = ""
        for p in [
            r"C:\Program Files\Git\git-bash.exe",
            r"C:\Program Files (x86)\Git\git-bash.exe",
        ]:
            if Path(p).exists():
                git_bash_found = True
                git_bash_path = p
                break
        results.append({
            "name": "git-bash",
            "found": git_bash_found,
            "version": "found" if git_bash_found else "not found",
            "path": git_bash_path,
        })

    missing = _missing_python_packages()
    results.append({
        "name": "python-packages",
        "found": not missing,
        "version": "installed" if not missing else "missing: " + ", ".join(missing),
        "path": sys.executable,
        "install_cmd": _pip_install_cmd(),
        "install_dir": str(sorta_root),
    })

    return 200, {"dependencies": results}


def _handle_test_connection(body: dict, sorta_root: Path) -> tuple[int, dict]:
    """POST /api/test-connection — verify board credentials.

    A ``token`` equal to :data:`SECRET_MASK` means "the token saved in .env".
    """
    adapter = body.get("adapter", "")
    domain = body.get("domain", "")
    email = body.get("email", "")
    token = _resolve_secret(body.get("token", ""), "BOARD_API_TOKEN", sorta_root)
    project_key = body.get("projectKey", "")

    if not adapter or not domain or (not token and adapter != "github-issues"):
        return 400, {"success": False, "message": "Missing required fields: adapter, domain, token"}

    if adapter == "jira":
        if not email:
            return 400, {"success": False, "message": "Jira adapter requires email field"}
        try:
            import base64
            auth = base64.b64encode(f"{email}:{token}".encode()).decode()
            status, data = _https_request(
                "GET", domain, "/rest/api/3/myself",
                headers={
                    "Authorization": f"Basic {auth}",
                    "Accept": "application/json",
                },
            )
            if status == 200 and isinstance(data, dict) and data.get("displayName"):
                return 200, {
                    "success": True,
                    "message": f"Connected as {data['displayName']}",
                    "user": {
                        "displayName": data.get("displayName", ""),
                        "emailAddress": data.get("emailAddress", ""),
                        "accountId": data.get("accountId", ""),
                    },
                }
            else:
                msg = data.get("message", "") if isinstance(data, dict) else ""
                if not msg:
                    msg = f"HTTP {status} — check credentials and domain"
                return 200, {"success": False, "message": msg}
        except Exception as e:
            return 200, {"success": False, "message": f"Connection failed: {e}"}

    elif adapter == "linear":
        try:
            linear_host = domain or "api.linear.app"
            payload = json.dumps({"query": "{ viewer { id name email } }"}).encode()
            status, data = _https_request(
                "POST", linear_host, "/graphql",
                headers={
                    "Authorization": linear_auth_header(token),
                    "Content-Type": "application/json",
                },
                body=payload,
            )
            if (
                status == 200
                and isinstance(data, dict)
                and data.get("data", {}).get("viewer", {}).get("name")
            ):
                viewer = data["data"]["viewer"]
                return 200, {
                    "success": True,
                    "message": f"Connected as {viewer['name']} ({viewer.get('email', '')})",
                    "user": {
                        "displayName": viewer["name"],
                        "emailAddress": viewer.get("email", ""),
                    },
                }
            else:
                errors = data.get("errors", []) if isinstance(data, dict) else []
                msg = errors[0]["message"] if errors else f"HTTP {status} — check API token"
                return 200, {"success": False, "message": msg}
        except Exception as e:
            return 200, {"success": False, "message": f"Connection failed: {e}"}

    elif adapter == "github-issues":
        try:
            repo_path = project_key or ""
            is_ghe = domain and domain != "github.com"
            gh_host = domain if is_ghe else "api.github.com"
            gh_prefix = "/api/v3" if is_ghe else ""
            headers = {
                "Accept": "application/vnd.github+json",
                "User-Agent": "SortaFit-Setup",
                "X-GitHub-Api-Version": "2022-11-28",
            }
            if token:
                headers["Authorization"] = f"token {token}"

            status, data = _https_request(
                "GET", gh_host, f"{gh_prefix}/repos/{repo_path}",
                headers=headers,
            )
            if status == 200 and isinstance(data, dict) and data.get("full_name"):
                return 200, {
                    "success": True,
                    "message": f"Connected to {data['full_name']} ({data.get('open_issues_count', 0)} open issues)",
                }
            else:
                msg = data.get("message", "") if isinstance(data, dict) else ""
                if not msg:
                    msg = f"HTTP {status} — check token and project key (owner/repo)"
                return 200, {"success": False, "message": msg}
        except Exception as e:
            return 200, {"success": False, "message": f"Connection failed: {e}"}

    else:
        return 400, {"success": False, "message": f'Adapter "{adapter}" is not yet supported in the setup wizard'}


def _handle_test_anthropic_key(body: dict, sorta_root: Path) -> tuple[int, dict]:
    """POST /api/test-anthropic-key — validate an Anthropic API key.

    Delegates to sortafit.byok.validate_anthropic_key so the wizard and the
    polling loop share identical validation logic, including the
    ``ANTHROPIC_VALIDATION_MODEL`` saved in .env.  The key is never echoed
    back in the response or logged. :data:`SECRET_MASK` means "the key saved
    in .env".
    """
    api_key = body.get("apiKey", "")
    if isinstance(api_key, str):
        api_key = _resolve_secret(api_key, "ANTHROPIC_API_KEY", sorta_root)
    if not isinstance(api_key, str) or not api_key.strip():
        return 200, {"success": False, "message": "API key is empty"}

    env = _parse_env_file(sorta_root / ".env")
    model = env_value(env, "ANTHROPIC_VALIDATION_MODEL") or None

    try:
        from sortafit.byok import validate_anthropic_key

        ok, message = validate_anthropic_key(api_key.strip(), model=model)
        return 200, {"success": bool(ok), "message": message}
    except Exception as exc:
        # Log only the exception type to avoid any chance of leaking key
        # bytes embedded in third-party error messages.
        try:
            from sortafit.utils import log_error
            log_error(f"BYOK validation request failed: {type(exc).__name__}")
        except Exception:
            pass
        return 200, {"success": False, "message": "Validation request failed"}


# Safety caps for discovery loops (far above any real board).
_JIRA_MAX_STATUS_PROBES = 200
_GITHUB_LABELS_PER_PAGE = 100
_GITHUB_MAX_LABEL_PAGES = 50


def _handle_discover_board(body: dict, sorta_root: Path) -> tuple[int, dict]:
    """POST /api/discover-board — fetch statuses and transitions from the board.

    Successful responses carry a ``warnings`` list (possibly empty) for
    anything discovery could not find, e.g. a Jira status no issue can
    currently transition into. A ``token`` equal to :data:`SECRET_MASK`
    means "the token saved in .env".
    """
    adapter = body.get("adapter", "")
    domain = body.get("domain", "")
    email = body.get("email", "")
    token = _resolve_secret(body.get("token", ""), "BOARD_API_TOKEN", sorta_root)
    project_key = body.get("projectKey", "")

    if not adapter or not domain or not project_key or (not token and adapter != "github-issues"):
        return 400, {"success": False, "message": "Missing required fields"}

    if adapter == "jira":
        if not email:
            return 400, {"success": False, "message": "Jira adapter requires email field"}

        import base64
        auth = base64.b64encode(f"{email}:{token}".encode()).decode()
        jira_headers = {
            "Authorization": f"Basic {auth}",
            "Accept": "application/json",
        }

        try:
            # 1. Fetch project statuses
            status_code, status_data = _https_request(
                "GET", domain,
                f"/rest/api/3/project/{quote(project_key, safe='')}/statuses",
                headers=jira_headers,
            )

            if status_code != 200:
                if isinstance(status_data, dict) and status_data.get("errorMessages"):
                    msg = ", ".join(status_data["errorMessages"])
                else:
                    msg = f"HTTP {status_code}"
                return 200, {"success": False, "message": f"Failed to fetch statuses: {msg}"}

            # Statuses come grouped by issue type; deduplicate
            status_map: dict[str, dict] = {}
            if isinstance(status_data, list):
                for issue_type in status_data:
                    for s in issue_type.get("statuses", []):
                        status_map[s["id"]] = {"id": s["id"], "name": s["name"]}
            statuses = list(status_map.values())

            # 2. Discover transitions. Jira only lists the transitions available
            # to a specific issue, so probe one issue in every status (not just
            # the first few) and record each target status it can move to.
            # Stop early once every status has a known way in.
            transition_map: dict[str, dict] = {}
            for status_entry in statuses[:_JIRA_MAX_STATUS_PROBES]:
                if all(s["id"] in transition_map for s in statuses):
                    break
                try:
                    search_payload = json.dumps({
                        "jql": f"project={project_key} AND status={status_entry['id']} ORDER BY rank ASC",
                        "maxResults": 1,
                    }).encode()
                    s_code, s_data = _https_request(
                        "POST", domain, "/rest/api/3/search/jql",
                        headers={
                            **jira_headers,
                            "Content-Type": "application/json",
                        },
                        body=search_payload,
                    )
                    issues = s_data.get("issues") if s_code == 200 and isinstance(s_data, dict) else None
                    if not issues:
                        continue  # No issue sits in this status
                    issue_ref = issues[0].get("key") or issues[0].get("id")
                    if not issue_ref:
                        continue
                    # The transitions endpoint accepts an issue id or key.
                    t_code, t_data = _https_request(
                        "GET", domain,
                        f"/rest/api/3/issue/{quote(str(issue_ref), safe='')}/transitions",
                        headers=jira_headers,
                    )
                    if t_code == 200 and isinstance(t_data, dict):
                        for t in t_data.get("transitions", []):
                            to_id = t.get("to", {}).get("id") if t.get("to") else None
                            if to_id and to_id not in transition_map:
                                transition_map[to_id] = {
                                    "id": t["id"],
                                    "name": t["name"],
                                    "toName": t.get("to", {}).get("name", "unknown"),
                                    "toId": to_id,
                                }
                except Exception:
                    continue  # Next status

            transitions = list(transition_map.values())
            warnings: list[str] = []
            unreachable = [s["name"] for s in statuses if s["id"] not in transition_map]
            if unreachable:
                warnings.append(
                    "Couldn't discover how to move cards into: "
                    + ", ".join(unreachable)
                    + ". Jira only reports transitions from an existing issue, so a "
                    "status that no current issue can move into is missed. Runners "
                    "can't move cards into these lanes until it is discovered: put an "
                    "issue in a status that leads there and run Discover Board again."
                )
            return 200, {
                "success": True,
                "statuses": statuses,
                "transitions": transitions,
                "warnings": warnings,
            }

        except Exception as e:
            return 200, {"success": False, "message": f"Discovery failed: {e}"}

    elif adapter == "linear":
        linear_host = domain or "api.linear.app"
        try:
            # Connections default to 50 nodes; ask for more so large
            # workflows are not truncated.
            team_query = (
                "query($teamKey: String!) { teams(filter: { key: { eq: $teamKey } }) "
                "{ nodes { id states(first: 250) { nodes { id name type } } } } }"
            )
            payload = json.dumps({
                "query": team_query,
                "variables": {"teamKey": project_key},
            }).encode()
            status_code, data = _https_request(
                "POST", linear_host, "/graphql",
                headers={
                    "Authorization": linear_auth_header(token),
                    "Content-Type": "application/json",
                },
                body=payload,
            )
            if status_code != 200 or not isinstance(data, dict) or not data.get("data"):
                errors = data.get("errors", []) if isinstance(data, dict) else []
                msg = errors[0]["message"] if errors else f"HTTP {status_code}"
                return 200, {"success": False, "message": f"Discovery failed: {msg}"}

            teams = data.get("data", {}).get("teams", {}).get("nodes", [])
            if not teams:
                return 200, {"success": False, "message": f'Team "{project_key}" not found. Check BOARD_PROJECT_KEY.'}

            states = teams[0].get("states", {}).get("nodes", [])
            statuses = [{"id": s["id"], "name": f"{s['name']} ({s['type']})"} for s in states]
            # Linear: every state is a valid transition target
            transitions = [
                {"id": s["id"], "name": s["name"], "toName": s["name"], "toId": s["id"]}
                for s in states
            ]
            return 200, {
                "success": True,
                "statuses": statuses,
                "transitions": transitions,
                "warnings": [],
            }
        except Exception as e:
            return 200, {"success": False, "message": f"Discovery failed: {e}"}

    elif adapter == "github-issues":
        is_ghe = domain and domain != "github.com"
        gh_host = domain if is_ghe else "api.github.com"
        gh_prefix = "/api/v3" if is_ghe else ""
        gh_headers = {
            "Accept": "application/vnd.github+json",
            "User-Agent": "SortaFit-Setup",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        if token:
            gh_headers["Authorization"] = f"token {token}"

        try:
            # Labels are paginated; read every page so status labels beyond
            # the first 100 are not silently dropped.
            labels: list = []
            warnings: list[str] = []
            for page in range(1, _GITHUB_MAX_LABEL_PAGES + 1):
                status_code, data = _https_request(
                    "GET", gh_host,
                    f"{gh_prefix}/repos/{project_key}/labels"
                    f"?per_page={_GITHUB_LABELS_PER_PAGE}&page={page}",
                    headers=gh_headers,
                )
                if status_code != 200:
                    if page == 1:
                        msg = data.get("message", "") if isinstance(data, dict) else ""
                        if not msg:
                            msg = f"HTTP {status_code}"
                        return 200, {"success": False, "message": f"Discovery failed: {msg}"}
                    warnings.append(
                        f"Stopped reading labels at page {page} (HTTP {status_code}); "
                        "some status labels may be missing."
                    )
                    break
                batch = data if isinstance(data, list) else []
                labels.extend(batch)
                if len(batch) < _GITHUB_LABELS_PER_PAGE:
                    break

            status_labels = [
                l for l in labels
                if isinstance(l, dict) and l.get("name", "").startswith("status:")
            ]

            if not status_labels:
                return 200, {
                    "success": False,
                    "message": (
                        'No "status:" labels found. Create labels with a "status:" prefix '
                        "(e.g., status:todo, status:refined, status:in-progress, status:done) "
                        "and run discovery again."
                    ),
                }

            statuses = [
                {"id": l["name"], "name": l.get("description") or l["name"].replace("status:", "")}
                for l in status_labels
            ]
            transitions = [
                {
                    "id": l["name"],
                    "name": l["name"],
                    "toName": l.get("description") or l["name"].replace("status:", ""),
                    "toId": l["name"],
                }
                for l in status_labels
            ]
            return 200, {
                "success": True,
                "statuses": statuses,
                "transitions": transitions,
                "warnings": warnings,
            }
        except Exception as e:
            return 200, {"success": False, "message": f"Discovery failed: {e}"}

    else:
        return 400, {"success": False, "message": f'Adapter "{adapter}" is not yet supported for discovery'}


# .env keys: UPPERCASE letters, digits, underscores (matched with fullmatch so
# a trailing newline cannot slip through ``$``).
_ENV_KEY_RE = re.compile(r"[A-Z][A-Z0-9_]*")

# Adapter config keys: STATUS_<id> / TRANSITION_TO_<id>, where <id> is the
# sanitized board id (lowercase is common: GitHub labels, Linear UUIDs).
_ADAPTER_CONFIG_KEY_RE = re.compile(r"(?:STATUS|TRANSITION_TO)_[A-Za-z0-9_]+")

# Settings that must be whole numbers / non-negative decimals.
_INT_ENV_KEYS = frozenset({
    "POLL_INTERVAL_ACTIVE",
    "POLL_INTERVAL_IDLE",
    "MAX_CONCURRENT_CARDS",
    "MAX_BOUNCES",
    "BYOK_BUDGET_ALERT_PCT",
})
_DECIMAL_ENV_KEYS = frozenset({"BYOK_BUDGET_USD_MONTHLY"})


def _is_int_env_key(key: str) -> bool:
    """True for settings that must hold a whole number."""
    return key in _INT_ENV_KEYS or key.startswith("MAX_CARDS_")


def _coerce_payload_value(key: str, value) -> tuple[str | None, str]:
    """Turn a JSON scalar into the string written to disk."""
    if value is None:
        return "", ""
    if isinstance(value, bool):
        return ("true" if value else "false"), ""
    if isinstance(value, (int, float, str)):
        return str(value), ""
    return None, f"Value for {key} must be a string"


def _validate_env_payload(
    raw_env: dict, existing: dict[str, str],
) -> tuple[dict[str, str] | None, str]:
    """Validate the wizard's env payload. Returns ``(cleaned, error)``.

    Rejects malformed keys, values with line breaks/NUL and non-numeric
    numeric settings. A value equal to :data:`SECRET_MASK` is replaced with
    the value already saved in .env (or empty if there is none).
    """
    cleaned: dict[str, str] = {}
    for key, value in raw_env.items():
        if not isinstance(key, str) or not _ENV_KEY_RE.fullmatch(key):
            return None, (
                f"Invalid setting name {key!r}: use UPPERCASE letters, digits "
                "and underscores"
            )
        text, error = _coerce_payload_value(key, value)
        if error:
            return None, error
        if text == SECRET_MASK:
            text = existing.get(key, "")
        if _has_forbidden_chars(text):
            return None, (
                f"Value for {key} contains a line break or NUL character, "
                "which a .env file cannot hold"
            )
        stripped = text.strip()
        if stripped and _is_int_env_key(key):
            if not re.fullmatch(r"[0-9]+", stripped):
                return None, f"{key} must be a whole number (got {text!r})"
            text = stripped
        elif stripped and key in _DECIMAL_ENV_KEYS:
            if not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", stripped):
                return None, f"{key} must be a non-negative number (got {text!r})"
            text = stripped
        try:
            _quote_env_value(text)
        except ValueError as exc:
            return None, f"Value for {key} {exc}"
        cleaned[key] = text
    return cleaned, ""


def _validate_adapter_config(raw: dict) -> tuple[list[tuple[str, str]] | None, str]:
    """Validate ``adapterConfig`` entries. Returns ``(entries, error)``."""
    entries: list[tuple[str, str]] = []
    for key, value in raw.items():
        if not isinstance(key, str) or not _ADAPTER_CONFIG_KEY_RE.fullmatch(key):
            return None, (
                f"Invalid adapter config key {key!r}: expected STATUS_<id> or "
                "TRANSITION_TO_<id> using letters, digits and underscores"
            )
        text, error = _coerce_payload_value(key, value)
        if error:
            return None, error
        try:
            _quote_env_value(text)
        except ValueError as exc:
            return None, f"Value for {key} {exc}"
        entries.append((key, text))
    return entries, ""


def _handle_save_config(body: dict, sorta_root: Path) -> tuple[int, dict]:
    """POST /api/save-config — write .env and adapter config files.

    Everything is validated before anything is written: keys must be
    ``UPPERCASE_WITH_UNDERSCORES`` (adapter config: ``STATUS_*`` /
    ``TRANSITION_TO_*``), values may not contain line breaks or NUL, and
    numeric settings must be numbers — so a payload cannot smuggle an extra
    assignment (such as ``SETUP_CMD``) into either file. Values are quoted
    so they read back unchanged. :data:`SECRET_MASK` keeps the saved secret,
    and template settings the payload leaves out keep their current value.
    """
    raw_env = body.get("env", {})
    raw_adapter_config = body.get("adapterConfig") or {}
    adapter = body.get("adapter", "")

    if not raw_env or not adapter:
        return 400, {"success": False, "message": "Missing required fields: env, adapter"}
    if not isinstance(raw_env, dict) or not isinstance(raw_adapter_config, dict):
        return 400, {
            "success": False,
            "message": "env and adapterConfig must be JSON objects",
        }

    # Validate adapter name to prevent path traversal
    if not isinstance(adapter, str) or not _ADAPTER_NAME_RE.fullmatch(adapter):
        return 400, {"success": False, "message": "Invalid adapter name"}

    from sortafit.config import parse_env_file

    env_path = sorta_root / ".env"
    existing = parse_env_file(env_path) if env_path.exists() else {}

    env, error = _validate_env_payload(raw_env, existing)
    if error:
        return 400, {"success": False, "message": error}
    adapter_entries, error = _validate_adapter_config(raw_adapter_config)
    if error:
        return 400, {"success": False, "message": error}

    # ── Multi-repo registry validation ─────────────────────────────────
    # Validate the registry up front so a malformed payload never lands
    # in .env.
    target_repos_raw = (env.get("TARGET_REPOS") or "").strip()
    default_repo = (env.get("DEFAULT_REPO") or "").strip()

    if target_repos_raw:
        seen_labels: set[str] = set()
        for entry in target_repos_raw.split(","):
            entry = entry.strip()
            if not entry:
                continue
            if "=" not in entry:
                return 400, {
                    "success": False,
                    "message": (
                        f"TARGET_REPOS entry malformed (expected label=path, got: {entry!r})"
                    ),
                }
            label, _, path_raw = entry.partition("=")
            label = label.strip()
            path_raw = path_raw.strip()
            if not _validate_repo_label(label):
                return 400, {
                    "success": False,
                    "message": (
                        f"Invalid repo label '{label}' "
                        "(allowed: letters, digits, dot, hyphen, underscore)"
                    ),
                }
            if label in seen_labels:
                return 400, {
                    "success": False,
                    "message": f"Duplicate repo label: '{label}'",
                }
            seen_labels.add(label)
            ok, err = _validate_repo_path(path_raw)
            if not ok:
                return 400, {
                    "success": False,
                    "message": f"Invalid path for '{label}': {err}",
                }
        if default_repo and default_repo not in seen_labels:
            return 400, {
                "success": False,
                "message": (
                    f"DEFAULT_REPO '{default_repo}' is not in TARGET_REPOS"
                ),
            }
    elif default_repo:
        return 400, {
            "success": False,
            "message": "DEFAULT_REPO is set but TARGET_REPOS is empty",
        }

    def v(key: str, default: str = "") -> str:
        """Payload value, else the value already in .env, else ``default``."""
        if key in env:
            return env[key]
        return existing.get(key, default)

    def only_if_set(key: str, default: str) -> str:
        """``KEY=value`` for a setting the wizard has no field for, written
        only once it has a value (payload or .env). Otherwise a commented
        ``# KEY=default`` placeholder, so the wizard never pins the default
        as a local override that team config sync could not change."""
        value = v(key).strip()
        if value:
            return f"{key}={_quote_env_value(value)}"
        return f"# {key}={default}"

    try:
        q = _quote_env_value
        today = date.today().isoformat()

        env_content = f"""# Sorta.Fit -- Environment Configuration
# Generated by setup wizard on {today}
# Do NOT commit .env to version control.

# =============================================================================
# Board Connection
# =============================================================================

BOARD_ADAPTER={q(v('BOARD_ADAPTER'))}
BOARD_DOMAIN={q(v('BOARD_DOMAIN'))}
BOARD_API_TOKEN={q(v('BOARD_API_TOKEN'))}
BOARD_PROJECT_KEY={q(v('BOARD_PROJECT_KEY'))}
BOARD_EMAIL={q(v('BOARD_EMAIL'))}

# =============================================================================
# Target Repository
# =============================================================================

# Absolute path to the repository sorta.fit operates on
{('TARGET_REPO=' + q(v('TARGET_REPO'))) if v('TARGET_REPO') else '# TARGET_REPO='}

# =============================================================================
# Multi-Repo Registry
# =============================================================================

# Map of label -> absolute repo path. Cards are routed to the repo whose
# label matches a board label; DEFAULT_REPO is used when none match.
{('TARGET_REPOS=' + q(target_repos_raw)) if target_repos_raw else '# TARGET_REPOS='}
{('DEFAULT_REPO=' + q(default_repo)) if default_repo else '# DEFAULT_REPO='}

# =============================================================================
# Git
# =============================================================================

GIT_BASE_BRANCH={q(v('GIT_BASE_BRANCH', 'main'))}
GIT_RELEASE_BRANCH={q(v('GIT_RELEASE_BRANCH'))}

# =============================================================================
# Runner Behavior
# =============================================================================

# Seconds to wait after a cycle that found work / found nothing
POLL_INTERVAL_ACTIVE={q(v('POLL_INTERVAL_ACTIVE', '300'))}
POLL_INTERVAL_IDLE={q(v('POLL_INTERVAL_IDLE', '900'))}
# POLL_INTERVAL=  (legacy single interval, superseded by the two settings above)

# Maximum cards per cycle for each runner
MAX_CARDS_REFINE={q(v('MAX_CARDS_REFINE', '5'))}
MAX_CARDS_ARCHITECT={q(v('MAX_CARDS_ARCHITECT', '5'))}
MAX_CARDS_CODE={q(v('MAX_CARDS_CODE', '2'))}
MAX_CARDS_REVIEW={q(v('MAX_CARDS_REVIEW', '10'))}
MAX_CARDS_TRIAGE={q(v('MAX_CARDS_TRIAGE', '5'))}
MAX_CARDS_BOUNCE={q(v('MAX_CARDS_BOUNCE', '10'))}
MAX_CARDS_MERGE={q(v('MAX_CARDS_MERGE', '10'))}
MAX_CARDS_DOCUMENTER={q(v('MAX_CARDS_DOCUMENTER', '5'))}

# Parallel card processing (cards processed concurrently by worktree runners)
MAX_CONCURRENT_CARDS={q(v('MAX_CONCURRENT_CARDS', '1'))}

# Merge strategy: merge, squash, or rebase (default: merge)
{only_if_set('MERGE_STRATEGY', 'merge')}

# Comma-separated list of runners to run
RUNNERS_ENABLED={q(v('RUNNERS_ENABLED', DEFAULT_RUNNERS_ENABLED))}

# =============================================================================
# Claude Agent Configuration
# =============================================================================

CLAUDE_AGENT={q(v('CLAUDE_AGENT'))}

# =============================================================================
# BYOK -- Claude API Key (optional)
# =============================================================================

# When set, sorta.fit authenticates the Claude CLI using this API key
# instead of the user's Claude Code subscription. Never commit this value.
ANTHROPIC_API_KEY={q(v('ANTHROPIC_API_KEY'))}

# Monthly spend budget in USD for API-key usage (0 disables budget alerts)
BYOK_BUDGET_USD_MONTHLY={q(v('BYOK_BUDGET_USD_MONTHLY', '0'))}
# Alert once this percentage of the monthly budget has been spent
BYOK_BUDGET_ALERT_PCT={q(v('BYOK_BUDGET_ALERT_PCT', '80'))}

# =============================================================================
# Runner Lane Routing (status IDs from your board)
# =============================================================================

RUNNER_REFINE_FROM={q(v('RUNNER_REFINE_FROM'))}
RUNNER_REFINE_TO={q(v('RUNNER_REFINE_TO'))}
RUNNER_REFINE_AGENT={q(v('RUNNER_REFINE_AGENT'))}

RUNNER_ARCHITECT_FROM={q(v('RUNNER_ARCHITECT_FROM'))}
RUNNER_ARCHITECT_TO={q(v('RUNNER_ARCHITECT_TO'))}
RUNNER_ARCHITECT_AGENT={q(v('RUNNER_ARCHITECT_AGENT'))}

RUNNER_CODE_FROM={q(v('RUNNER_CODE_FROM'))}
RUNNER_CODE_TO={q(v('RUNNER_CODE_TO'))}
RUNNER_CODE_AGENT={q(v('RUNNER_CODE_AGENT'))}

RUNNER_REVIEW_FROM={q(v('RUNNER_REVIEW_FROM'))}
RUNNER_REVIEW_TO={q(v('RUNNER_REVIEW_TO'))}
RUNNER_REVIEW_AGENT={q(v('RUNNER_REVIEW_AGENT'))}

RUNNER_TRIAGE_FROM={q(v('RUNNER_TRIAGE_FROM'))}
RUNNER_TRIAGE_TO={q(v('RUNNER_TRIAGE_TO'))}
RUNNER_TRIAGE_AGENT={q(v('RUNNER_TRIAGE_AGENT'))}

RUNNER_BOUNCE_FROM={q(v('RUNNER_BOUNCE_FROM'))}
RUNNER_BOUNCE_TO={q(v('RUNNER_BOUNCE_TO'))}

RUNNER_MERGE_FROM={q(v('RUNNER_MERGE_FROM'))}
RUNNER_MERGE_TO={q(v('RUNNER_MERGE_TO'))}

RUNNER_DOCUMENTER_FROM={q(v('RUNNER_DOCUMENTER_FROM'))}
RUNNER_DOCUMENTER_TO={q(v('RUNNER_DOCUMENTER_TO'))}
RUNNER_DOCUMENTER_AGENT={q(v('RUNNER_DOCUMENTER_AGENT'))}

# Bounces before a card is escalated to a human (default: 3)
{only_if_set('MAX_BOUNCES', '3')}

RUNNER_REVIEW_TO_REJECTED={q(v('RUNNER_REVIEW_TO_REJECTED'))}

# =============================================================================
# Dependency Detection
# =============================================================================

DEPS_CHECK_ENABLED={q(v('DEPS_CHECK_ENABLED', 'false'))}
DEPS_DONE_STATUSES={q(v('DEPS_DONE_STATUSES'))}
DEPS_COMMENT_MODE={q(v('DEPS_COMMENT_MODE', 'first'))}
DEPS_CHECK_PARENTS={q(v('DEPS_CHECK_PARENTS', 'false'))}
"""

        # Preserve keys from existing .env that the wizard doesn't manage.
        # Both ``KEY=value`` and ``# KEY=`` placeholders count as managed
        # so that an empty wizard payload (e.g. an empty TARGET_REPOS)
        # truly drops the value instead of leaking it back through the
        # "preserved keys" pass at the bottom.
        managed_keys = set()
        for line in env_content.splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            if stripped.startswith("#"):
                placeholder = stripped.lstrip("#").strip()
                if "=" in placeholder:
                    key = placeholder.split("=", 1)[0].strip()
                    if key and _ENV_KEY_RE.fullmatch(key):
                        managed_keys.add(key)
                continue
            key = stripped.split("=", 1)[0].strip()
            if key:
                managed_keys.add(key)

        preserved_lines = [
            f"{key}={_quote_env_value(value)}"
            for key, value in existing.items()
            if key not in managed_keys
        ]

        if preserved_lines:
            env_content += "\n# =============================================================================\n"
            env_content += "# Additional Settings (preserved from previous config)\n"
            env_content += "# =============================================================================\n\n"
            env_content += "\n".join(preserved_lines) + "\n"

        env_path.write_text(env_content, encoding="utf-8")

        # Write adapter config if provided
        if adapter_entries:
            status_entries = []
            trans_entries = []
            for key, value in adapter_entries:
                formatted = f"{key}={_quote_env_value(value)}"
                if key.startswith("STATUS_"):
                    status_entries.append(formatted)
                else:
                    trans_entries.append(formatted)

            config_lines = [
                "#!/usr/bin/env bash",
                f"# {adapter} adapter configuration",
                f"# Generated by setup wizard on {today}",
                "",
                "# Status ID -> display name",
                *status_entries,
                "",
                "# How to transition a card TO each status (transition IDs)",
                *trans_entries,
                "",
            ]

            config_path = sorta_root / "adapters" / f"{adapter}.config.sh"
            config_path.write_text("\n".join(config_lines), encoding="utf-8")

        response: dict = {"success": True, "message": "Configuration saved"}
        ignored = sorted(k for k in env if k not in managed_keys)
        if ignored:
            response["warning"] = (
                "These settings are not managed by the wizard and were not saved: "
                + ", ".join(ignored)
            )
        return 200, response
    except Exception as e:
        return 500, {"success": False, "message": f"Failed to save config: {e}"}


def _handle_start_runner(body: dict, sorta_root: Path) -> tuple[int, dict]:
    """POST /api/start-runner — start the polling loop.

    The runner's stdout/stderr go to ``runner.log``; the server's own handle
    on that file is closed as soon as the child has inherited it. The child
    runs with ``PYTHONIOENCODING=utf-8`` because Claude output (emoji,
    arrows) would otherwise crash logging when stdout is a file on Windows.
    """
    global _runner_process

    with _runner_lock:
        if _runner_alive_locked():
            return 200, {
                "success": True,
                "pid": _runner_process.pid,
                "message": "Runner is already active",
            }

        try:
            python_cmd = sys.executable or "python"
            child_env = dict(os.environ)
            child_env["PYTHONIOENCODING"] = "utf-8"

            log_path = sorta_root / "runner.log"
            with open(log_path, "ab") as log_fd:
                proc = subprocess.Popen(
                    [python_cmd, "-m", "sortafit"],
                    cwd=str(sorta_root),
                    stdout=log_fd,
                    stderr=log_fd,
                    stdin=subprocess.DEVNULL,
                    env=child_env,
                )
            _runner_process = proc
            return 200, {"success": True, "pid": proc.pid}
        except Exception as e:
            return 500, {"success": False, "message": f"Failed to start runner: {e}"}


def _handle_stop_runner(body: dict, sorta_root: Path) -> tuple[int, dict]:
    """POST /api/stop-runner — stop the polling loop."""
    try:
        if not _stop_runner_process():
            return 200, {"success": True, "message": "Runner is not active"}
        return 200, {"success": True, "message": "Runner stopped"}
    except Exception as e:
        return 500, {"success": False, "message": f"Failed to stop runner: {e}"}


def _handle_runner_status(body: dict, sorta_root: Path) -> tuple[int, dict]:
    """POST /api/runner-status — check if the runner is running."""
    running, pid = _runner_status()
    return 200, {"running": running, "pid": pid}


def _handle_logs(body: dict, sorta_root: Path) -> tuple[int, dict]:
    """POST /api/logs — return tail of runner.log with optional filtering."""
    log_path = sorta_root / "runner.log"
    if not log_path.exists():
        return 200, {"success": True, "logs": "", "empty": True, "total_lines": 0}

    max_lines = _safe_int(body.get("lines", 200), default=200, lo=1, hi=5000)
    text_filter = body.get("filter", "")

    try:
        total_lines = 0
        with open(log_path, encoding="utf-8", errors="replace") as f:
            if text_filter:
                filter_lower = text_filter.lower()
                all_lines: list[str] = []
                for raw_line in f:
                    total_lines += 1
                    if filter_lower in raw_line.lower():
                        all_lines.append(raw_line.rstrip("\n"))
                tail = all_lines[-max_lines:]
            else:
                buf: collections.deque[str] = collections.deque(maxlen=max_lines)
                for raw_line in f:
                    total_lines += 1
                    buf.append(raw_line.rstrip("\n"))
                tail = list(buf)

        joined = "\n".join(tail)
        stripped = re.sub(r"\x1b\[[0-9;]*m", "", joined)
        return 200, {
            "success": True,
            "logs": stripped,
            "empty": False,
            "total_lines": total_lines,
        }
    except Exception as e:
        return 500, {"success": False, "message": f"Failed to read logs: {e}"}


# ── Dashboard helpers ──────────────────────────────────────────────────


# Dashboard view-model derivation lives in ``sortafit.dashboard_view`` so the
# team companion server can share the implementation. The underscore-prefixed
# aliases at the top of this module preserve the existing call sites and
# tests that import the private names from ``sortafit.setup.server``.


def _handle_dashboard(body: dict, sorta_root: Path) -> tuple[int, dict]:
    """POST /api/dashboard — return combined dashboard state."""
    events_path = sorta_root / ".sorta" / "events.jsonl"
    events = _tail_jsonl(events_path, max_lines=500)

    dashboard = _derive_dashboard_state(events, sorta_root)

    # Runner process status
    running, pid = _runner_status()

    # Enabled runners and lane routing from .env
    env_path = sorta_root / ".env"
    env = _parse_env_file(env_path)

    # Resolve status IDs to names via adapter config (real board ids, so
    # GitHub labels / Linear UUIDs in RUNNER_*_FROM resolve too)
    statuses_list, _ = _load_board_statuses(sorta_root, env)
    status_names: dict[str, str] = {s["id"]: s["name"] for s in statuses_list}

    # Same default as the runner (Config.runners_enabled); nothing is
    # enabled before Sorta.Fit has been configured at all.
    runner_names = runners_enabled_from_env(env) if env_path.exists() else []

    enabled_runners: list[dict] = []
    for name in runner_names:
        upper = name.upper()
        from_id = env.get(f"RUNNER_{upper}_FROM", "")
        to_id = env.get(f"RUNNER_{upper}_TO", "")
        enabled_runners.append({
            "name": name,
            "from_status": status_names.get(from_id, from_id),
            "to_status": status_names.get(to_id, to_id),
        })

    # Recent events (last 50 for the detail view)
    recent_events = events[-50:] if events else []

    return 200, {
        "running": running,
        "pid": pid,
        "rate_limited": dashboard["rate_limited"],
        "last_poll_time": dashboard["last_poll_time"],
        "active_runner": dashboard["active_runner"],
        "cards_in_progress": dashboard["cards_in_progress"],
        "last_cycle": dashboard["last_cycle"],
        "enabled_runners": enabled_runners,
        "recent_events": recent_events,
    }


def _parse_iso_timestamp(ts: str) -> datetime | None:
    """Parse an ISO 8601 timestamp string to a datetime object, or None on failure."""
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except (ValueError, TypeError, AttributeError):
        return None


def _read_events(
    events_path: Path,
    runner: str = "",
    card_key: str = "",
    outcome: str = "",
    since: str = "",
    offset: int = 0,
    limit: int = 100,
    max_scan: int = 10000,
) -> tuple[list[dict], int, bool]:
    """Read and filter events from a JSONL file, returning reverse-chronological results.

    Uses ``collections.deque`` to keep only the last ``max_scan`` lines in
    memory, avoiding full file reads on large event logs.  Returns
    (events_slice, total_matching_count, truncated) after applying all
    filters, reversing for newest-first, then slicing with offset/limit.
    ``truncated`` is True when the file had more lines than ``max_scan``.
    """
    if not events_path.exists():
        return [], 0, False

    since_dt = _parse_iso_timestamp(since) if since else None

    matching: list[dict] = []
    truncated = False
    try:
        with open(events_path, encoding="utf-8", errors="replace") as f:
            scan_lines = collections.deque(f, maxlen=max_scan)
        truncated = len(scan_lines) >= max_scan
        for raw in scan_lines:
            line = raw.strip()
            if not line:
                continue
            try:
                ev = json.loads(line)
            except (json.JSONDecodeError, ValueError):
                continue

            if runner and ev.get("runner", "") != runner:
                continue
            if card_key:
                ev_card = ev.get("data", {}).get("card_key", "")
                if ev_card != card_key:
                    continue
            if outcome:
                ev_outcome = ev.get("data", {}).get("outcome", "")
                if ev_outcome != outcome:
                    continue
            if since_dt:
                ev_dt = _parse_iso_timestamp(ev.get("timestamp", ""))
                if ev_dt and ev_dt < since_dt:
                    continue

            matching.append(ev)
    except Exception as exc:
        sys.stderr.write(f"[Dashboard] Failed to read events: {exc}\n")
        return [], 0, False

    matching.sort(key=lambda e: e.get("timestamp", ""), reverse=True)
    total = len(matching)
    sliced = matching[offset:offset + limit]
    return sliced, total, truncated


def _handle_events(body: dict, sorta_root: Path) -> tuple[int, dict]:
    """POST /api/events — return filtered, paginated event log entries."""
    runner = body.get("runner", "")
    card_key = body.get("card_key", "")
    outcome = body.get("outcome", "")
    since = body.get("since", "")
    offset = _safe_int(body.get("offset", 0), default=0, lo=0, hi=100000)
    limit = _safe_int(body.get("limit", 100), default=100, lo=1, hi=500)

    events_path = sorta_root / ".sorta" / "events.jsonl"
    events, total, truncated = _read_events(
        events_path,
        runner=runner,
        card_key=card_key,
        outcome=outcome,
        since=since,
        offset=offset,
        limit=limit,
    )

    return 200, {
        "success": True,
        "events": events,
        "total": total,
        "offset": offset,
        "limit": limit,
        "truncated": truncated,
    }


# ── Prompt versioning handlers ─────────────────────────────────────────


def _handle_prompt_history(body: dict, sorta_root: Path) -> tuple[int, dict]:
    """POST /api/prompt-history — list prompt versions for a runner."""
    from sortafit.prompt_versioning import list_versions

    runner = body.get("runner", "")
    if not runner:
        return 400, {"success": False, "message": "Missing 'runner' parameter"}

    if not re.match(r"^[a-zA-Z0-9_-]+$", runner):
        return 400, {"success": False, "message": "Invalid runner name"}

    versions = list_versions(str(sorta_root), runner)
    return 200, {"success": True, "versions": versions}


def _handle_prompt_version(body: dict, sorta_root: Path) -> tuple[int, dict]:
    """POST /api/prompt-version — get content of a specific prompt version."""
    from sortafit.prompt_versioning import get_version_content

    runner = body.get("runner", "")
    version = body.get("version", "")
    if not runner or not version:
        return 400, {"success": False, "message": "Missing 'runner' or 'version' parameter"}

    if not re.match(r"^[a-zA-Z0-9_-]+$", runner):
        return 400, {"success": False, "message": "Invalid runner name"}
    if not re.match(r"^[a-zA-Z0-9_-]+$", version):
        return 400, {"success": False, "message": "Invalid version identifier"}

    try:
        content = get_version_content(str(sorta_root), runner, version)
        return 200, {"success": True, "content": content}
    except ValueError as exc:
        return 404, {"success": False, "message": str(exc)}


# ── Analytics helpers ──────────────────────────────────────────────────


def _compute_analytics(
    events: list[dict],
    card_key: str = "",
    cycle_limit: int = 100,
) -> dict:
    """Compute analytics views from parsed event log entries.

    Pure function — no file I/O. Returns a dict with five analytics views:
    cycle_efficiency, card_journey, runner_health, bottleneck_detection,
    and rate_limit_impact.
    """
    result: dict = {
        "cycle_efficiency": {
            "total_cycles": 0,
            "active_cycles": 0,
            "idle_cycles": 0,
            "rate_limited_cycles": 0,
            "active_percentage": 0.0,
            "idle_percentage": 0.0,
            "rate_limited_percentage": 0.0,
        },
        "card_journey": {
            "card_key": card_key,
            "total_events": 0,
            "total_wall_clock_seconds": 0,
            "events": [],
        },
        "runner_health": {},
        "bottleneck_detection": [],
        "rate_limit_impact": {
            "total_time_lost_seconds": 0.0,
            "total_cycles_affected": 0,
            "percentage_of_cycles": 0.0,
            "daily_breakdown": [],
        },
    }

    if not events:
        return result

    # ── Group events into cycles by position ────────────────────────────
    # Only cycle_started and cycle_completed carry cycle_id.  All other
    # events (runner_completed, card_processed, etc.) fall between these
    # boundaries and are associated by position, not by cycle_id.
    completed_cycles: list[tuple[str, list[dict]]] = []
    current_cid: str = ""
    current_events: list[dict] = []

    for ev in events:
        if ev.get("event") == "cycle_started":
            current_cid = ev.get("cycle_id", "")
            current_events = [ev]
        elif ev.get("event") == "cycle_completed":
            cid = ev.get("cycle_id", current_cid)
            current_events.append(ev)
            if current_cid:
                completed_cycles.append((cid, current_events))
            current_cid = ""
            current_events = []
        elif current_cid:
            current_events.append(ev)

    # Apply cycle_limit — take the last N completed cycles
    limited_cycles = completed_cycles[-cycle_limit:]

    # ── Cycle Efficiency ──────────────────────────────────────────────
    total_completed = len(limited_cycles)
    active_count = 0
    idle_count = 0
    rate_limited_count = 0

    for cid, cycle_events in limited_cycles:
        # Check outcome from cycle_completed event
        outcome = "completed"
        for ev in cycle_events:
            if ev.get("event") == "cycle_completed":
                outcome = ev.get("data", {}).get("outcome", "completed")
                break

        if outcome == "rate_limited":
            rate_limited_count += 1
            continue

        # Check if any runner processed cards
        found_work = False
        for ev in cycle_events:
            if ev.get("event") == "runner_completed":
                try:
                    cards = int(ev.get("data", {}).get("cards_processed", "0"))
                except (ValueError, TypeError):
                    cards = 0
                if cards > 0:
                    found_work = True
                    break

        if found_work:
            active_count += 1
        else:
            idle_count += 1

    result["cycle_efficiency"] = {
        "total_cycles": total_completed,
        "active_cycles": active_count,
        "idle_cycles": idle_count,
        "rate_limited_cycles": rate_limited_count,
        "active_percentage": round(active_count / total_completed * 100, 2) if total_completed else 0.0,
        "idle_percentage": round(idle_count / total_completed * 100, 2) if total_completed else 0.0,
        "rate_limited_percentage": round(rate_limited_count / total_completed * 100, 2) if total_completed else 0.0,
    }

    # ── Card Journey ──────────────────────────────────────────────────
    if card_key:
        card_events: list[dict] = []
        for ev in events:
            if ev.get("event") == "card_processed":
                ev_card = ev.get("data", {}).get("card_key", "")
                if ev_card == card_key:
                    card_events.append(ev)

        card_events.sort(key=lambda e: e.get("timestamp", ""))

        journey_events: list[dict] = []
        prev_dt = None
        for ev in card_events:
            ts = ev.get("timestamp", "")
            cur_dt = _parse_iso_timestamp(ts)
            seconds_since = None
            if prev_dt and cur_dt:
                delta = (cur_dt - prev_dt).total_seconds()
                seconds_since = delta
            journey_events.append({
                "timestamp": ts,
                "runner": ev.get("runner", ""),
                "outcome": ev.get("data", {}).get("outcome", ""),
                "cycle_id": ev.get("cycle_id", ""),
                "seconds_since_previous": seconds_since,
            })
            if cur_dt:
                prev_dt = cur_dt

        total_wall = 0.0
        if len(card_events) >= 2:
            first_dt = _parse_iso_timestamp(card_events[0].get("timestamp", ""))
            last_dt = _parse_iso_timestamp(card_events[-1].get("timestamp", ""))
            if first_dt and last_dt:
                total_wall = (last_dt - first_dt).total_seconds()

        result["card_journey"] = {
            "card_key": card_key,
            "total_events": len(card_events),
            "total_wall_clock_seconds": total_wall,
            "events": journey_events,
        }

    # ── Time-window filtering for consistent data ranges ────────────
    # Runner health and bottleneck detection use the same time window as
    # cycle efficiency and rate limit impact so all panels shown side-by-side
    # in the UI cover the same data range.  When no completed cycles exist
    # (e.g. standalone event streams without cycle boundaries), fall back
    # to using all events.
    _window_start = None
    _window_end = None
    if limited_cycles:
        for _, cycle_events in limited_cycles:
            for ev in cycle_events:
                ts_dt = _parse_iso_timestamp(ev.get("timestamp", ""))
                if ts_dt:
                    if _window_start is None or ts_dt < _window_start:
                        _window_start = ts_dt
                    if _window_end is None or ts_dt > _window_end:
                        _window_end = ts_dt

    if _window_start and _window_end:
        windowed_events = []
        for ev in events:
            ts_dt = _parse_iso_timestamp(ev.get("timestamp", ""))
            if ts_dt and _window_start <= ts_dt <= _window_end:
                windowed_events.append(ev)
        health_events = windowed_events
    else:
        health_events = events

    # ── Runner Health ─────────────────────────────────────────────────
    runner_outcomes: dict[str, dict[str, int]] = {}
    for ev in health_events:
        if ev.get("event") == "card_processed":
            runner = ev.get("runner", "")
            if not runner:
                continue
            if runner not in runner_outcomes:
                runner_outcomes[runner] = {"success": 0, "failed": 0, "skipped": 0}
            outcome = ev.get("data", {}).get("outcome", "")
            if outcome in runner_outcomes[runner]:
                runner_outcomes[runner][outcome] += 1

    # Claude execution times per runner
    claude_durations: dict[str, list[float]] = {}
    for ev in health_events:
        if ev.get("event") == "claude_completed":
            runner = ev.get("runner", "")
            if not runner:
                continue
            try:
                dur = float(ev.get("data", {}).get("duration_s", "0"))
            except (ValueError, TypeError):
                continue
            if runner not in claude_durations:
                claude_durations[runner] = []
            claude_durations[runner].append(dur)

    # Trend: compare success rate in last 10 cycles vs previous 10
    # Build per-runner outcomes bucketed by cycle position within
    # limited_cycles (not completed_cycles) so trend covers the same
    # time window as health stats shown alongside it in the UI.
    runner_cycle_outcomes: dict[str, list[tuple[int, str]]] = {}
    for idx, (cid, cycle_events) in enumerate(limited_cycles):
        for ev in cycle_events:
            if ev.get("event") == "card_processed":
                runner = ev.get("runner", "")
                outcome = ev.get("data", {}).get("outcome", "")
                if runner:
                    if runner not in runner_cycle_outcomes:
                        runner_cycle_outcomes[runner] = []
                    runner_cycle_outcomes[runner].append((idx, outcome))

    all_runners = set(runner_outcomes.keys()) | set(claude_durations.keys())
    health: dict[str, dict] = {}
    for runner in all_runners:
        outcomes = runner_outcomes.get(runner, {"success": 0, "failed": 0, "skipped": 0})
        total = outcomes["success"] + outcomes["failed"] + outcomes["skipped"]
        success_rate = round(outcomes["success"] / total * 100, 2) if total else 0.0

        durations = claude_durations.get(runner, [])
        avg_claude = round(sum(durations) / len(durations), 2) if durations else 0.0

        # Trend calculation
        trend = "stable"
        cycle_outcomes = runner_cycle_outcomes.get(runner, [])
        if len(limited_cycles) >= 20 and cycle_outcomes:
            boundary = len(limited_cycles) - 10
            recent_success = sum(1 for idx, o in cycle_outcomes if idx >= boundary and o == "success")
            recent_total = sum(1 for idx, _ in cycle_outcomes if idx >= boundary)
            prev_success = sum(1 for idx, o in cycle_outcomes if idx < boundary and idx >= boundary - 10 and o == "success")
            prev_total = sum(1 for idx, _ in cycle_outcomes if idx < boundary and idx >= boundary - 10)
            if recent_total and prev_total:
                recent_rate = recent_success / recent_total
                prev_rate = prev_success / prev_total
                if recent_rate > prev_rate + 0.1:
                    trend = "improving"
                elif recent_rate < prev_rate - 0.1:
                    trend = "degrading"

        health[runner] = {
            "success": outcomes["success"],
            "failed": outcomes["failed"],
            "skipped": outcomes["skipped"],
            "total": total,
            "success_rate": success_rate,
            "avg_claude_seconds": avg_claude,
            "trend": trend,
        }

    result["runner_health"] = health

    # ── Bottleneck Detection ──────────────────────────────────────────
    # Pair runner_started/runner_completed events by runner name to compute
    # durations.  Not scoped by cycle_id because runners execute sequentially
    # within a cycle — a runner cannot start in cycle B before completing in
    # cycle A, so keying by runner name alone is correct.
    runner_durations: dict[str, list[float]] = {}
    runner_starts: dict[str, str] = {}

    for ev in health_events:
        runner = ev.get("runner", "")
        if not runner:
            continue
        if ev.get("event") == "runner_started":
            runner_starts[runner] = ev.get("timestamp", "")
        elif ev.get("event") == "runner_completed":
            start_ts = runner_starts.pop(runner, "")
            if start_ts:
                start_dt = _parse_iso_timestamp(start_ts)
                end_dt = _parse_iso_timestamp(ev.get("timestamp", ""))
                if start_dt and end_dt:
                    delta = (end_dt - start_dt).total_seconds()
                    if delta >= 0:
                        if runner not in runner_durations:
                            runner_durations[runner] = []
                        runner_durations[runner].append(delta)

    # Failure rates per runner from card_processed
    runner_card_counts: dict[str, dict[str, int]] = {}
    for ev in health_events:
        if ev.get("event") == "card_processed":
            runner = ev.get("runner", "")
            if not runner:
                continue
            if runner not in runner_card_counts:
                runner_card_counts[runner] = {"total": 0, "failed": 0}
            runner_card_counts[runner]["total"] += 1
            if ev.get("data", {}).get("outcome", "") == "failed":
                runner_card_counts[runner]["failed"] += 1

    bottleneck: list[dict] = []
    all_bottleneck_runners = set(runner_durations.keys()) | set(runner_card_counts.keys())
    for runner in all_bottleneck_runners:
        durations = runner_durations.get(runner, [])
        avg_dur = round(sum(durations) / len(durations), 2) if durations else 0.0
        cards = runner_card_counts.get(runner, {"total": 0, "failed": 0})
        failure_rate = round(cards["failed"] / cards["total"] * 100, 2) if cards["total"] else 0.0
        bottleneck.append({
            "runner": runner,
            "avg_duration_seconds": avg_dur,
            "failure_rate": failure_rate,
            "total_cards": cards["total"],
        })

    bottleneck.sort(key=lambda x: x["avg_duration_seconds"], reverse=True)
    result["bottleneck_detection"] = bottleneck

    # ── Rate Limit Impact ─────────────────────────────────────────────
    rl_cycles_affected = 0
    rl_time_lost = 0.0
    daily_rl: dict[str, dict] = {}
    total_all_cycles = len(limited_cycles)

    for cid, cycle_events in limited_cycles:
        outcome = "completed"
        cycle_start_ts = ""
        cycle_end_ts = ""
        for ev in cycle_events:
            if ev.get("event") == "cycle_started":
                cycle_start_ts = ev.get("timestamp", "")
            elif ev.get("event") == "cycle_completed":
                outcome = ev.get("data", {}).get("outcome", "completed")
                cycle_end_ts = ev.get("timestamp", "")

        if outcome == "rate_limited":
            rl_cycles_affected += 1
            start_dt = _parse_iso_timestamp(cycle_start_ts)
            end_dt = _parse_iso_timestamp(cycle_end_ts)
            cycle_duration = 0.0
            day_key = ""
            if start_dt and end_dt:
                cycle_duration = (end_dt - start_dt).total_seconds()
                day_key = start_dt.strftime("%Y-%m-%d")
            elif start_dt:
                day_key = start_dt.strftime("%Y-%m-%d")
            elif end_dt:
                day_key = end_dt.strftime("%Y-%m-%d")

            rl_time_lost += cycle_duration
            if day_key:
                if day_key not in daily_rl:
                    daily_rl[day_key] = {"date": day_key, "cycles": 0, "time_lost_seconds": 0.0}
                daily_rl[day_key]["cycles"] += 1
                daily_rl[day_key]["time_lost_seconds"] += cycle_duration

    pct = round(rl_cycles_affected / total_all_cycles * 100, 2) if total_all_cycles else 0.0
    result["rate_limit_impact"] = {
        "total_time_lost_seconds": round(rl_time_lost, 2),
        "total_cycles_affected": rl_cycles_affected,
        "percentage_of_cycles": pct,
        "daily_breakdown": sorted(daily_rl.values(), key=lambda d: d["date"]),
    }

    return result


def _handle_analytics(body: dict, sorta_root: Path) -> tuple[int, dict]:
    """POST /api/analytics — return computed analytics from event log."""
    events_path = sorta_root / ".sorta" / "events.jsonl"
    events = _tail_jsonl(events_path, max_lines=2000)

    card_key = body.get("card_key", "")
    cycle_limit = _safe_int(body.get("cycle_limit", 100), default=100, lo=1, hi=1000)

    analytics = _compute_analytics(events, card_key=card_key, cycle_limit=cycle_limit)

    # Include runner order from .env so the frontend can sort by it (same
    # default as the runner when RUNNERS_ENABLED is missing or blank).
    env_path = sorta_root / ".env"
    runner_order: list[str] = []
    if env_path.exists():
        runner_order = runners_enabled_from_env(_parse_env_file(env_path))
    analytics["runner_order"] = runner_order

    return 200, {"success": True, "analytics": analytics}


# ── Team Analytics ─────────────────────────────────────────────────────


# Display labels for the canonical FailureCategory enum values. Unknown
# values surface verbatim with a title-case fallback so the API does not
# silently drop categories the bounce runner adds in the future.
_FAILURE_CATEGORY_LABELS: dict[str, str] = {
    "syntax_error": "Syntax error",
    "test_failure": "Test failure",
    "review_rejection_style": "Review rejection — style",
    "review_rejection_logic": "Review rejection — logic",
    "timeout": "Timeout",
    "merge_conflict": "Merge conflict",
    "unknown": "Unknown",
}


def _failure_label(category: str) -> str:
    """Map a ``failure_category`` value to a human-friendly label."""
    if category in _FAILURE_CATEGORY_LABELS:
        return _FAILURE_CATEGORY_LABELS[category]
    return category.replace("_", " ").strip().title() or category


def _empty_team_analytics(sprint_length_days: int) -> dict:
    """Return the zeroed team-analytics structure used for no-data paths.

    Every key in the documented response shape is present so the dashboard
    can render an empty state without optional-key checks. ``meta`` carries
    the flags that distinguish "no events" from "no cost data".
    """
    return {
        "cards_per_sprint": [],
        "avg_cycle_time_seconds": {
            "overall": 0.0,
            "per_sprint": [],
        },
        "bounce_rate_by_runner": {
            "per_runner": {},
            "totals": {
                "bounces": 0,
                "card_attempts": 0,
                "rate": 0.0,
            },
        },
        "top_failure_types": [],
        "cost_per_sprint": [],
        "trend_series": [],
        "meta": {
            "sprint_length_days": sprint_length_days,
            "anchor": None,
            "sprints": [],
            "insufficient_data": True,
            "no_cost_data": True,
            "truncated": False,
        },
    }


def _compute_team_analytics(
    events: list[dict],
    sprint_length_days: int = 14,
    truncated: bool = False,
) -> dict:
    """Aggregate the event log into team-level KPIs.

    Pure function — no I/O. Returns the documented six views plus a
    ``meta`` block describing sprint windowing and degenerate-state flags.

    Sprint windowing
    ----------------
    Sprints are rolling fixed-length windows of ``sprint_length_days`` days
    anchored at the most recent ``pr_merged`` timestamp. Sprint 0 covers
    ``(anchor - window, anchor]``; sprint N covers
    ``(anchor - (N+1)*window, anchor - N*window]``. Buckets are returned
    oldest → newest.

    Bounce-rate denominator
    -----------------------
    ``bounce_triggered`` events are emitted by the bounce runner with
    ``runner_name="bounce"``. To produce a useful per-originating-runner
    breakdown the function joins each bounce to the most recent
    ``card_processed`` event for the same ``card_key`` whose outcome was
    ``"failed"``, using the originating runner from that event. The
    denominator is ``success + failed`` per runner (skips excluded), so the
    rate reflects "of the cards a runner attempted to finish, how many got
    bounced." A "bounce" pseudo-runner row is also returned with the raw
    bounce totals.

    Cost
    ----
    Costs roll up the ``duration_s`` field from ``claude_completed``
    events as a wall-clock proxy. When no event in the window carries a
    parseable ``duration_s`` the per-sprint values are zero and
    ``meta.no_cost_data`` is set so the UI can render a clear "no cost
    data" indicator.
    """
    result = _empty_team_analytics(sprint_length_days)
    result["meta"]["truncated"] = bool(truncated)

    if not events:
        return result

    # ── First pass: collect per-card timestamps, merges, bounces, costs ──
    card_first_seen: dict[str, datetime] = {}
    card_merged_at: dict[str, datetime] = {}
    bounce_events: list[dict] = []
    claude_durations: list[tuple[datetime, float]] = []
    failure_counts: dict[str, int] = {}
    card_processed_by_card: dict[str, list[tuple[datetime, str, str]]] = {}
    runner_outcomes: dict[str, dict[str, int]] = {}

    for ev in events:
        ts_dt = _parse_iso_timestamp(ev.get("timestamp", ""))
        data = ev.get("data") if isinstance(ev.get("data"), dict) else {}
        card_key = data.get("card_key", "")
        event_type = ev.get("event", "")

        if ts_dt and card_key:
            existing = card_first_seen.get(card_key)
            if existing is None or ts_dt < existing:
                card_first_seen[card_key] = ts_dt

        if event_type == "pr_merged" and card_key and ts_dt:
            existing = card_merged_at.get(card_key)
            if existing is None or ts_dt > existing:
                card_merged_at[card_key] = ts_dt

        if event_type in ("bounce_triggered", "bounce_escalated"):
            cat = data.get("failure_category", "unknown") or "unknown"
            failure_counts[cat] = failure_counts.get(cat, 0) + 1
            if event_type == "bounce_triggered" and ts_dt:
                bounce_events.append({
                    "timestamp": ts_dt,
                    "card_key": card_key,
                })

        if event_type == "claude_completed" and ts_dt:
            raw = data.get("duration_s", "")
            try:
                duration = float(raw) if raw != "" else None
            except (TypeError, ValueError):
                duration = None
            if duration is not None and duration >= 0:
                claude_durations.append((ts_dt, duration))

        if event_type == "card_processed" and card_key and ts_dt:
            outcome = data.get("outcome", "")
            runner = ev.get("runner", "") or "unknown"
            card_processed_by_card.setdefault(card_key, []).append(
                (ts_dt, runner, outcome),
            )
            bucket = runner_outcomes.setdefault(
                runner, {"success": 0, "failed": 0, "skipped": 0},
            )
            if outcome in bucket:
                bucket[outcome] += 1

    # ── Anchor sprints at the most recent merge ─────────────────────────
    if not card_merged_at:
        # No completed cards yet — return zeroed structure but with the
        # claude-duration / failure data populated so the UI can still
        # render bounce-rate and top-failures panels.
        result["meta"]["insufficient_data"] = True
        result["meta"]["no_cost_data"] = len(claude_durations) == 0

        # Bounce-rate by runner can still be computed without merges.
        per_runner: dict[str, dict] = {}
        for runner, outcomes in runner_outcomes.items():
            attempts = outcomes["success"] + outcomes["failed"]
            per_runner[runner] = {
                "card_attempts": attempts,
                "bounces": 0,
                "rate": 0.0,
            }
        # Attribute bounces to the originating runner via card_processed.
        total_bounces = 0
        for bev in bounce_events:
            total_bounces += 1
            origin = _origin_runner_for_bounce(
                bev["card_key"], bev["timestamp"], card_processed_by_card,
            )
            if origin:
                bucket = per_runner.setdefault(origin, {
                    "card_attempts": 0, "bounces": 0, "rate": 0.0,
                })
                bucket["bounces"] += 1
        for runner, bucket in per_runner.items():
            attempts = bucket["card_attempts"]
            bucket["rate"] = round(bucket["bounces"] / attempts * 100, 2) if attempts else 0.0
        total_attempts = sum(b["card_attempts"] for b in per_runner.values())
        result["bounce_rate_by_runner"] = {
            "per_runner": per_runner,
            "totals": {
                "bounces": total_bounces,
                "card_attempts": total_attempts,
                "rate": round(total_bounces / total_attempts * 100, 2) if total_attempts else 0.0,
            },
        }
        result["top_failure_types"] = _rank_failure_types(failure_counts)
        return result

    anchor = max(card_merged_at.values())
    window_seconds = max(1, sprint_length_days) * 86400

    # Determine the earliest timestamp in the dataset to size sprint count.
    earliest_ts = anchor
    for ts in card_first_seen.values():
        if ts < earliest_ts:
            earliest_ts = ts
    for ts, _ in claude_durations:
        if ts < earliest_ts:
            earliest_ts = ts
    for bev in bounce_events:
        if bev["timestamp"] < earliest_ts:
            earliest_ts = bev["timestamp"]

    span_seconds = max(0.0, (anchor - earliest_ts).total_seconds())
    sprint_count = max(1, int(span_seconds // window_seconds) + 1)

    sprints: list[dict] = []
    for idx in range(sprint_count):
        end = anchor - timedelta(seconds=idx * window_seconds)
        start = end - timedelta(seconds=window_seconds)
        sprints.append({
            "index": idx,
            "start": start.isoformat().replace("+00:00", "Z"),
            "end": end.isoformat().replace("+00:00", "Z"),
            "_start_dt": start,
            "_end_dt": end,
        })

    def _bucket_for(ts_dt: datetime) -> int | None:
        """Return the sprint index containing ``ts_dt`` (or None if out of range)."""
        for sp in sprints:
            if sp["_start_dt"] < ts_dt <= sp["_end_dt"]:
                return sp["index"]
        return None

    # ── cards_per_sprint ────────────────────────────────────────────────
    cards_per_sprint_counts: dict[int, int] = {sp["index"]: 0 for sp in sprints}
    cycle_per_sprint: dict[int, list[float]] = {sp["index"]: [] for sp in sprints}
    cost_per_sprint_seconds: dict[int, float] = {sp["index"]: 0.0 for sp in sprints}
    bounce_count_per_sprint: dict[int, int] = {sp["index"]: 0 for sp in sprints}

    overall_cycle_times: list[float] = []
    for card_key, merged_ts in card_merged_at.items():
        idx = _bucket_for(merged_ts)
        if idx is None:
            continue
        cards_per_sprint_counts[idx] += 1
        first_seen = card_first_seen.get(card_key)
        if first_seen and merged_ts >= first_seen:
            cycle_seconds = (merged_ts - first_seen).total_seconds()
            cycle_per_sprint[idx].append(cycle_seconds)
            overall_cycle_times.append(cycle_seconds)

    has_cost_data = False
    for ts_dt, duration in claude_durations:
        idx = _bucket_for(ts_dt)
        if idx is None:
            continue
        cost_per_sprint_seconds[idx] += duration
        if duration > 0:
            has_cost_data = True

    for bev in bounce_events:
        idx = _bucket_for(bev["timestamp"])
        if idx is None:
            continue
        bounce_count_per_sprint[idx] += 1

    # Order oldest → newest in the public arrays.
    ordered_sprints = sorted(sprints, key=lambda s: s["index"], reverse=True)

    cards_per_sprint_list = [
        {
            "sprint_index": sp["index"],
            "start": sp["start"],
            "end": sp["end"],
            "count": cards_per_sprint_counts[sp["index"]],
        }
        for sp in ordered_sprints
    ]

    per_sprint_cycle: list[dict] = []
    for sp in ordered_sprints:
        durations = cycle_per_sprint[sp["index"]]
        avg = round(sum(durations) / len(durations), 2) if durations else 0.0
        per_sprint_cycle.append({
            "sprint_index": sp["index"],
            "start": sp["start"],
            "end": sp["end"],
            "avg_cycle_time_seconds": avg,
            "cards_completed": len(durations),
        })

    overall_cycle = (
        round(sum(overall_cycle_times) / len(overall_cycle_times), 2)
        if overall_cycle_times else 0.0
    )

    # ── bounce_rate_by_runner ──────────────────────────────────────────
    per_runner: dict[str, dict] = {}
    for runner, outcomes in runner_outcomes.items():
        attempts = outcomes["success"] + outcomes["failed"]
        per_runner[runner] = {
            "card_attempts": attempts,
            "bounces": 0,
            "rate": 0.0,
        }
    total_bounces = 0
    for bev in bounce_events:
        total_bounces += 1
        origin = _origin_runner_for_bounce(
            bev["card_key"], bev["timestamp"], card_processed_by_card,
        )
        if origin:
            bucket = per_runner.setdefault(origin, {
                "card_attempts": 0, "bounces": 0, "rate": 0.0,
            })
            bucket["bounces"] += 1
    for runner, bucket in per_runner.items():
        attempts = bucket["card_attempts"]
        bucket["rate"] = round(bucket["bounces"] / attempts * 100, 2) if attempts else 0.0
    total_attempts = sum(b["card_attempts"] for b in per_runner.values())
    bounce_rate = {
        "per_runner": per_runner,
        "totals": {
            "bounces": total_bounces,
            "card_attempts": total_attempts,
            "rate": round(total_bounces / total_attempts * 100, 2) if total_attempts else 0.0,
        },
    }

    # ── cost_per_sprint ────────────────────────────────────────────────
    cost_per_sprint_list = [
        {
            "sprint_index": sp["index"],
            "start": sp["start"],
            "end": sp["end"],
            "total_seconds": round(cost_per_sprint_seconds[sp["index"]], 2),
            "total_minutes": round(cost_per_sprint_seconds[sp["index"]] / 60.0, 2),
        }
        for sp in ordered_sprints
    ]

    # ── trend_series (oldest → newest) ─────────────────────────────────
    trend_series: list[dict] = []
    for sp in ordered_sprints:
        durations = cycle_per_sprint[sp["index"]]
        avg = round(sum(durations) / len(durations), 2) if durations else 0.0
        trend_series.append({
            "sprint_index": sp["index"],
            "start": sp["start"],
            "end": sp["end"],
            "cards_processed": cards_per_sprint_counts[sp["index"]],
            "avg_cycle_time_seconds": avg,
            "bounce_count": bounce_count_per_sprint[sp["index"]],
            "cost_seconds": round(cost_per_sprint_seconds[sp["index"]], 2),
        })

    # ── Public sprints list (without the private datetimes) ────────────
    public_sprints = [
        {
            "index": sp["index"],
            "start": sp["start"],
            "end": sp["end"],
        }
        for sp in ordered_sprints
    ]

    result["cards_per_sprint"] = cards_per_sprint_list
    result["avg_cycle_time_seconds"] = {
        "overall": overall_cycle,
        "per_sprint": per_sprint_cycle,
    }
    result["bounce_rate_by_runner"] = bounce_rate
    result["top_failure_types"] = _rank_failure_types(failure_counts)
    result["cost_per_sprint"] = cost_per_sprint_list
    result["trend_series"] = trend_series
    result["meta"] = {
        "sprint_length_days": sprint_length_days,
        "anchor": anchor.isoformat().replace("+00:00", "Z"),
        "sprints": public_sprints,
        "insufficient_data": False,
        "no_cost_data": not has_cost_data,
        "truncated": bool(truncated),
    }
    return result


def _origin_runner_for_bounce(
    card_key: str,
    bounce_ts: datetime,
    card_processed_by_card: dict[str, list[tuple[datetime, str, str]]],
) -> str:
    """Return the originating runner for a bounce event.

    Looks up the most recent ``card_processed`` event for ``card_key``
    that occurred at or before ``bounce_ts`` and had outcome ``failed``;
    returns its runner. Falls back to the most recent card_processed of
    any outcome before the bounce, then to an empty string.
    """
    history = card_processed_by_card.get(card_key, [])
    if not history:
        return ""
    candidates = [(ts, runner, outcome) for ts, runner, outcome in history if ts <= bounce_ts]
    if not candidates:
        return ""
    candidates.sort(key=lambda t: t[0])
    failed = [c for c in candidates if c[2] == "failed"]
    if failed:
        return failed[-1][1]
    return candidates[-1][1]


def _rank_failure_types(failure_counts: dict[str, int]) -> list[dict]:
    """Sort failure category counts descending and attach display labels."""
    ranked = sorted(failure_counts.items(), key=lambda kv: kv[1], reverse=True)
    return [
        {
            "category": cat,
            "label": _failure_label(cat),
            "count": count,
        }
        for cat, count in ranked
    ]


def _handle_team_analytics(body: dict, sorta_root: Path) -> tuple[int, dict]:
    """POST /api/team-analytics — team-level analytics rollups.

    Loads config per request (mirrors ``_handle_byok_usage``). Returns 403
    when ``team_analytics_enabled`` is False (``TEAM_ANALYTICS_ENABLED=false``
    in .env). Returns 200 with a zeroed payload when the events file is
    empty so the UI can render an empty state.
    """
    try:
        from sortafit.config import load_config
        cfg = load_config(sorta_root=sorta_root)
    except Exception:
        # Surface a graceful empty state instead of erroring the dashboard
        # when .env is missing/incomplete (matches _handle_dashboard).
        return 200, {
            "success": True,
            "analytics": _empty_team_analytics(14),
        }

    if not getattr(cfg, "team_analytics_enabled", False):
        return 403, {
            "success": False,
            "error": "Team analytics is disabled (TEAM_ANALYTICS_ENABLED=false)",
        }

    events_path = sorta_root / ".sorta" / "events.jsonl"
    max_lines = 5000
    events = _tail_jsonl(events_path, max_lines=max_lines)
    truncated = len(events) >= max_lines
    analytics = _compute_team_analytics(
        events,
        sprint_length_days=cfg.sprint_length_days,
        truncated=truncated,
    )
    return 200, {"success": True, "analytics": analytics}


# ── BYOK usage / cost rollups ──────────────────────────────────────────


def _iso_year_week(dt: datetime) -> str:
    """Return an ISO ``YYYY-Www`` label for the given datetime."""
    iso_year, iso_week, _ = dt.isocalendar()
    return f"{iso_year}-W{iso_week:02d}"


def _derive_byok_usage_state(events: list[dict], config) -> dict:
    """Aggregate ``claude_usage`` events into the BYOK dashboard view model.

    Pure function — no I/O. Walks each ``claude_usage`` entry once,
    parsing ``cost_usd`` back to a float, then groups the totals into:

    * ``total_spend_usd`` — sum across the whole event log,
    * ``cost_per_card`` — list of ``{card_key, cost_usd}`` sorted descending,
    * ``cost_per_runner`` — ``{runner_name: cost_usd}``,
    * ``daily_totals`` — last 30 days bucketed by ``YYYY-MM-DD``,
    * ``weekly_totals`` — last 12 ISO weeks bucketed by ``YYYY-Www``,
    * ``budget`` — limit / spent / pct_used / alert state for the current
      calendar month.

    Malformed cost values count as zero rather than raising. Events
    without a ``card_key`` are still attributed to the runner total but
    excluded from ``cost_per_card``.
    """
    now = datetime.now(timezone.utc)
    today = now.date()

    total_spend = 0.0
    by_card: dict[str, float] = {}
    by_runner: dict[str, float] = {}
    by_day: dict[str, float] = {}
    by_week: dict[str, float] = {}
    current_month_spend = 0.0
    current_period = now.strftime("%Y-%m")

    for ev in events:
        if ev.get("event") != "claude_usage":
            continue
        data = ev.get("data") if isinstance(ev.get("data"), dict) else {}
        try:
            cost = float(data.get("cost_usd", 0) or 0)
        except (TypeError, ValueError):
            cost = 0.0
        total_spend += cost

        runner = ev.get("runner", "") or "unknown"
        by_runner[runner] = by_runner.get(runner, 0.0) + cost

        card_key = data.get("card_key", "")
        if card_key:
            by_card[card_key] = by_card.get(card_key, 0.0) + cost

        ts_dt = _parse_iso_timestamp(ev.get("timestamp", ""))
        if ts_dt is None:
            continue

        ts_dt_utc = ts_dt.astimezone(timezone.utc)
        if ts_dt_utc.strftime("%Y-%m") == current_period:
            current_month_spend += cost

        delta_days = (today - ts_dt_utc.date()).days
        if 0 <= delta_days < 30:
            day_key = ts_dt_utc.strftime("%Y-%m-%d")
            by_day[day_key] = by_day.get(day_key, 0.0) + cost

        week_key = _iso_year_week(ts_dt_utc)
        by_week[week_key] = by_week.get(week_key, 0.0) + cost

    cost_per_card = sorted(
        ({"card_key": k, "cost_usd": round(v, 4)} for k, v in by_card.items()),
        key=lambda d: d["cost_usd"], reverse=True,
    )

    daily_totals = []
    for offset in range(29, -1, -1):
        from datetime import timedelta as _td
        day = today - _td(days=offset)
        key = day.strftime("%Y-%m-%d")
        daily_totals.append({"date": key, "cost_usd": round(by_day.get(key, 0.0), 4)})

    weekly_keys = sorted(by_week.keys())
    weekly_totals = [
        {"week": k, "cost_usd": round(by_week[k], 4)} for k in weekly_keys[-12:]
    ]

    limit = float(getattr(config, "byok_budget_usd_monthly", 0.0) or 0.0)
    alert_pct = int(getattr(config, "byok_budget_alert_pct", 0) or 0)
    if limit > 0:
        pct_used = round((current_month_spend / limit) * 100.0, 2)
    else:
        pct_used = 0.0
    if limit <= 0:
        alert_state = "disabled"
    elif pct_used >= 100.0:
        alert_state = "over_budget"
    elif alert_pct > 0 and pct_used >= alert_pct:
        alert_state = "approaching"
    else:
        alert_state = "ok"

    budget = {
        "limit_usd": round(limit, 4),
        "period": "monthly",
        "spent_usd": round(current_month_spend, 4),
        "pct_used": pct_used,
        "alert_threshold_pct": alert_pct,
        "alert_state": alert_state,
    }

    return {
        "total_spend_usd": round(total_spend, 4),
        "cost_per_card": cost_per_card,
        "cost_per_runner": {k: round(v, 4) for k, v in by_runner.items()},
        "daily_totals": daily_totals,
        "weekly_totals": weekly_totals,
        "budget": budget,
    }


def _handle_byok_usage(body: dict, sorta_root: Path) -> tuple[int, dict]:
    """POST /api/byok-usage — BYOK cost rollups for the dashboard.

    Loads config per request. Returns 403 when
    ``byok_usage_tracking_enabled`` is False
    (``BYOK_USAGE_TRACKING_ENABLED=false`` in .env). Before Sorta.Fit is
    configured (no or incomplete .env) it returns 200 with
    ``configured: false`` and empty rollups, so a fresh install's dashboard
    makes no failing request; the dashboard keeps the tab hidden.
    """
    try:
        from sortafit.config import load_config
        cfg = load_config(sorta_root=sorta_root)
    except Exception:
        return 200, {
            "success": True,
            "configured": False,
            "message": "Sorta.Fit is not configured yet — run the setup wizard.",
            **_derive_byok_usage_state([], None),
        }

    if not getattr(cfg, "byok_usage_tracking_enabled", False):
        return 403, {
            "success": False,
            "error": "BYOK usage tracking is disabled (BYOK_USAGE_TRACKING_ENABLED=false)",
        }

    events_path = sorta_root / ".sorta" / "events.jsonl"
    events = _tail_jsonl(events_path, max_lines=5000)
    state = _derive_byok_usage_state(events, cfg)
    return 200, {"success": True, "configured": True, **state}


# ── Route table ─────────────────────────────────────────────────────────

API_ROUTES = {
    "/api/load-config": _handle_load_config,
    "/api/check-dependencies": _handle_check_dependencies,
    "/api/test-connection": _handle_test_connection,
    "/api/test-anthropic-key": _handle_test_anthropic_key,
    "/api/test-repo-connectivity": _handle_test_repo_connectivity,
    "/api/discover-board": _handle_discover_board,
    "/api/save-config": _handle_save_config,
    "/api/start-runner": _handle_start_runner,
    "/api/stop-runner": _handle_stop_runner,
    "/api/runner-status": _handle_runner_status,
    "/api/logs": _handle_logs,
    "/api/dashboard": _handle_dashboard,
    "/api/events": _handle_events,
    "/api/prompt-history": _handle_prompt_history,
    "/api/prompt-version": _handle_prompt_version,
    "/api/analytics": _handle_analytics,
    "/api/team-analytics": _handle_team_analytics,
    "/api/byok-usage": _handle_byok_usage,
}

# Dashboard-only mode (``sortafit --dashboard``) serves just the read-only
# endpoints setup/dashboard.html calls — no config reads/writes, no runner
# control, no outbound validation calls.
DASHBOARD_API_ROUTES = {
    route: API_ROUTES[route]
    for route in (
        "/api/dashboard",
        "/api/events",
        "/api/logs",
        "/api/analytics",
        "/api/team-analytics",
        "/api/byok-usage",
        "/api/prompt-history",
        "/api/prompt-version",
    )
}


# ── HTTP Handler ────────────────────────────────────────────────────────

# Host names a browser uses for this loopback-only server. Anything else is
# a DNS-rebinding attempt (attacker domain resolving to 127.0.0.1).
_ALLOWED_HOSTNAMES = frozenset({"localhost", "127.0.0.1", "[::1]"})

# Request bodies above this are refused with 413.
MAX_REQUEST_BODY_BYTES = 1024 * 1024
# How much of an oversized body is read and discarded so the 413 reply can
# be delivered (closing a socket with unread data resets it on Windows).
_MAX_DISCARD_BYTES = 8 * 1024 * 1024

# Sent with the pages that carry the session token. Inline <script>/<style>
# and inline handlers stay allowed (the pages are self-contained); framing,
# plugins, <base> and cross-origin fetches are not.
_CONTENT_SECURITY_POLICY = "; ".join([
    "default-src 'self'",
    "script-src 'self' 'unsafe-inline'",
    "style-src 'self' 'unsafe-inline'",
    "img-src 'self' data:",
    "connect-src 'self'",
    "object-src 'none'",
    "base-uri 'none'",
    "form-action 'self'",
    "frame-ancestors 'none'",
])


def _host_header_allowed(host_header: str | None, server_port: int) -> bool:
    """True if ``host_header`` names this loopback server.

    Accepts ``localhost``, ``127.0.0.1`` and ``[::1]``, with no port or with
    the server's own port.
    """
    if not host_header:
        return False
    host = host_header.strip().lower()
    if host.startswith("["):
        end = host.find("]")
        if end == -1:
            return False
        name, rest = host[: end + 1], host[end + 1:]
    else:
        name, sep, port = host.partition(":")
        rest = sep + port
    if name not in _ALLOWED_HOSTNAMES:
        return False
    if not rest:
        return True
    if not rest.startswith(":") or not re.fullmatch(r"[0-9]{1,5}", rest[1:]):
        return False
    return int(rest[1:]) == server_port


def _parse_json_object(raw: bytes) -> tuple[dict | None, str]:
    """Parse a request body as a JSON object. Empty body -> ``{}``."""
    if not raw.strip():
        return {}, ""
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None, "Request body is not valid JSON"
    if not isinstance(data, dict):
        return None, "Request body must be a JSON object"
    return data, ""


class _RequestAborted(Exception):
    """The client stalled or disconnected while sending the request body."""


class SetupHandler(http.server.BaseHTTPRequestHandler):
    """HTTP request handler for the setup wizard."""

    # Class-level configuration (set before server starts)
    sorta_root: Path = Path(".")
    setup_dir: Path = Path(".")
    session_token: str = ""
    dashboard_only: bool = False

    # Socket timeout so a stalled client can't pin a worker thread forever.
    timeout = 60

    def log_message(self, format: str, *args: object) -> None:
        """Cleaner log output."""
        sys.stderr.write(f"[Setup] {args[0]}\n")

    def _api_routes(self) -> dict:
        return DASHBOARD_API_ROUTES if self.dashboard_only else API_ROUTES

    def _host_ok(self) -> bool:
        """DNS-rebinding guard: exactly one Host header, naming loopback."""
        hosts = self.headers.get_all("Host") or []
        return len(hosts) == 1 and _host_header_allowed(
            hosts[0], self.server.server_address[1],
        )

    def _send_common_headers(self) -> None:
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cache-Control", "no-store")

    def _send_page_security_headers(self) -> None:
        self.send_header("Content-Security-Policy", _CONTENT_SECURITY_POLICY)
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")

    def _write_body(self, body: bytes) -> None:
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass  # Client went away

    def _send_json(self, data: dict, status: int = 200) -> None:
        body = json.dumps(data, indent=2).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self._send_common_headers()
        self.end_headers()
        self._write_body(body)

    def _read_request_body(self) -> tuple[bytes, tuple[int, str] | None]:
        """Read the whole request body before any reply is sent.

        Replying without consuming the body makes Windows reset the
        connection, so the client may never see the response. Returns
        ``(raw, None)`` or ``(b"", (status, message))`` for a body that must
        be refused; raises :class:`_RequestAborted` if the client stalls or
        disconnects mid-body.
        """
        if "chunked" in self.headers.get("Transfer-Encoding", "").lower():
            self.close_connection = True
            return b"", (411, "Chunked request bodies are not supported; send Content-Length")

        raw_length = (self.headers.get("Content-Length") or "").strip()
        if not raw_length:
            return b"", None
        if not re.fullmatch(r"[0-9]+", raw_length):
            self.close_connection = True
            return b"", (400, "Invalid Content-Length header")
        length = int(raw_length)

        try:
            if length > MAX_REQUEST_BODY_BYTES:
                remaining = length
                discarded = 0
                while remaining > 0 and discarded < _MAX_DISCARD_BYTES:
                    chunk = self.rfile.read(min(65536, remaining))
                    if not chunk:
                        break
                    remaining -= len(chunk)
                    discarded += len(chunk)
                if remaining > 0:
                    self.close_connection = True
                return b"", (
                    413,
                    f"Request body too large (limit {MAX_REQUEST_BODY_BYTES} bytes)",
                )
            raw = self.rfile.read(length) if length else b""
        except (TimeoutError, OSError) as exc:
            raise _RequestAborted() from exc
        if len(raw) < length:
            raise _RequestAborted()
        return raw, None

    def _require_auth(self) -> bool:
        """Validate X-Session-Token header (constant-time comparison)."""
        token = self.headers.get("X-Session-Token", "")
        if not token:
            return False
        return secrets.compare_digest(token, self.session_token)

    def _serve_token_page(self, filename: str) -> None:
        """Serve an HTML page with the session token injected.

        The token makes these pages sensitive: they may not be framed
        (clickjacking), sniffed, cached or leak a Referer.
        """
        html_path = self.setup_dir / filename
        if not html_path.exists():
            self._send_json({"error": f"{filename} not found"}, 500)
            return

        html = html_path.read_text(encoding="utf-8")
        injected = html.replace("{{SESSION_TOKEN}}", self.session_token)
        body = injected.encode("utf-8")

        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self._send_common_headers()
        self._send_page_security_headers()
        self.end_headers()
        self._write_body(body)

    def _serve_index_html(self) -> None:
        """Serve index.html with session token injected."""
        self._serve_token_page("index.html")

    def _serve_dashboard_html(self) -> None:
        """Serve dashboard.html with session token injected."""
        self._serve_token_page("dashboard.html")

    def _serve_static(self, file_path: Path) -> None:
        """Serve a static file with appropriate content type."""
        if not file_path.exists() or not file_path.is_file():
            self._send_json({"error": "Not found"}, 404)
            return

        ext = file_path.suffix.lower()
        content_type = MIME_TYPES.get(ext, "application/octet-stream")
        body = file_path.read_bytes()

        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self._send_common_headers()
        if content_type.startswith("text/html"):
            self._send_page_security_headers()
        self.end_headers()
        self._write_body(body)

    def _reject_host(self) -> None:
        self._send_json({"error": "Forbidden: unexpected Host header"}, 403)

    def do_OPTIONS(self) -> None:
        """Handle CORS preflight (no CORS headers: cross-origin calls stay blocked)."""
        if not self._host_ok():
            self._reject_host()
            return
        self.send_response(204)
        self._send_common_headers()
        self.end_headers()

    def do_GET(self) -> None:
        """Handle GET requests — static files only."""
        if not self._host_ok():
            self._reject_host()
            return

        parsed = urlparse(self.path)
        pathname = parsed.path

        # Refuse any ``..`` segment (plain or percent-encoded, / or \) before
        # routing, so no route ever sees a traversal path.
        segments = unquote(pathname).replace("\\", "/").split("/")
        if ".." in segments:
            self._send_json({"error": "Forbidden"}, 403)
            return

        if pathname.startswith("/api/"):
            self._send_json({"error": "Method not allowed — use POST"}, 405)
            return

        # Serve index.html for / and /index.html
        if pathname in ("/", "", "/index.html"):
            if self.dashboard_only:
                self.send_response(302)
                self.send_header("Location", "/dashboard")
                self._send_common_headers()
                self.end_headers()
                return
            self._serve_index_html()
            return

        # Serve dashboard — SPA handles client-side routing for all sub-paths
        if pathname == "/dashboard" or pathname.startswith("/dashboard/"):
            self._serve_dashboard_html()
            return

        # Prevent directory traversal
        safe_path = os.path.normpath(pathname.lstrip("/"))
        if safe_path.startswith(".."):
            self._send_json({"error": "Forbidden"}, 403)
            return

        file_path = (self.setup_dir / safe_path).resolve()
        if not str(file_path).startswith(str(self.setup_dir.resolve())):
            self._send_json({"error": "Forbidden"}, 403)
            return

        self._serve_static(file_path)

    def do_POST(self) -> None:
        """Handle POST requests — API endpoints.

        The body is read (bounded) before any reply so every response —
        including 401/403/404 — reaches the client.
        """
        try:
            raw, body_error = self._read_request_body()
        except _RequestAborted:
            self.close_connection = True
            return

        if not self._host_ok():
            self._reject_host()
            return

        if body_error:
            status, message = body_error
            self._send_json({"error": message}, status)
            return

        parsed = urlparse(self.path)
        pathname = parsed.path

        if not pathname.startswith("/api/"):
            self._send_json({"error": "Not found"}, 404)
            return

        # Require auth for all API endpoints
        if not self._require_auth():
            self._send_json({"error": "Unauthorized — provide X-Session-Token header"}, 401)
            return

        handler = self._api_routes().get(pathname)
        if not handler:
            self._send_json({"error": f"Unknown API endpoint: {pathname}"}, 404)
            return

        body, parse_error = _parse_json_object(raw)
        if parse_error:
            self._send_json({"error": parse_error}, 400)
            return

        try:
            status, data = handler(body, self.sorta_root)
            self._send_json(data, status)
        except Exception as e:
            sys.stderr.write(f"[Setup] Error in {pathname}: {e}\n")
            self._send_json({"error": str(e)}, 500)


class _SetupHTTPServer(http.server.ThreadingHTTPServer):
    """Threaded server: a slow board-discovery call must not block the
    dashboard poll or Stop Runner. Worker threads are daemons so Ctrl+C
    never hangs on an in-flight request."""

    daemon_threads = True


def create_server(address: tuple[str, int]) -> http.server.ThreadingHTTPServer:
    """Create the (threaded) setup/dashboard server bound to ``address``."""
    return _SetupHTTPServer(address, SetupHandler)


# ── Server entry point ─────────────────────────────────────────────────

def _dashboard_enabled(env: dict[str, str]) -> bool:
    """``DASHBOARD_ENABLED`` parsed exactly like ``Config.dashboard_enabled``
    (default on; a blank value means the default)."""
    return env_bool(env, "DASHBOARD_ENABLED", True)


def main(dashboard_only: bool = False) -> None:
    """Start the setup wizard HTTP server.

    Args:
        dashboard_only: When True, serves only the dashboard page and its
                        read-only API routes (no setup wizard, no config or
                        runner-control endpoints). Used by ``sortafit --dashboard``.
    """
    # The ``sortafit-setup`` entry point lands here directly; make stdout and
    # stderr UTF-8 before anything prints (Windows defaults to cp1252).
    configure_utf8_stdio()

    port = int(os.environ.get("SETUP_PORT", "3456"))

    # Determine paths — sorta_root is the project root (parent of sortafit/)
    sorta_root = Path(__file__).resolve().parent.parent.parent

    # Honour the DASHBOARD_ENABLED opt-out. Read straight from .env (same
    # default and parsing as Config.dashboard_enabled) so an incomplete
    # config does not block the dashboard from starting.
    if dashboard_only:
        if not _dashboard_enabled(_parse_env_file(sorta_root / ".env")):
            print(
                "The local dashboard is disabled (DASHBOARD_ENABLED=false in .env).",
                file=sys.stderr,
            )
            sys.exit(1)
    setup_dir = sorta_root / "setup"

    if not setup_dir.exists():
        print(f"ERROR: setup/ directory not found at {setup_dir}", file=sys.stderr)
        sys.exit(1)

    if not dashboard_only and not (setup_dir / "index.html").exists():
        print(f"ERROR: setup/index.html not found at {setup_dir / 'index.html'}", file=sys.stderr)
        sys.exit(1)

    # Generate session token
    session_token = secrets.token_hex(32)

    # Configure handler class
    SetupHandler.sorta_root = sorta_root
    SetupHandler.setup_dir = setup_dir
    SetupHandler.session_token = session_token
    SetupHandler.dashboard_only = dashboard_only

    try:
        server = create_server(("127.0.0.1", port))
    except OSError as e:
        if e.errno == 10048 or "Address already in use" in str(e):  # EADDRINUSE
            print(f"\nERROR: Port {port} is already in use.", file=sys.stderr)
            print("Another instance of the setup wizard may still be running.", file=sys.stderr)
            print("", file=sys.stderr)
            if platform.system() == "Windows":
                print("To fix this, run:", file=sys.stderr)
                print(f"  netstat -ano | findstr :{port}", file=sys.stderr)
                print("  taskkill /PID <pid> /F", file=sys.stderr)
            else:
                print(f"To fix this, run: lsof -ti:{port} | xargs kill", file=sys.stderr)
            print("", file=sys.stderr)
            print("Then try again.", file=sys.stderr)
            sys.exit(1)
        raise

    if dashboard_only:
        dashboard_url = f"http://localhost:{port}/dashboard"
        print(f"Sorta.Fit dashboard running at {dashboard_url}")
        print("Press Ctrl+C to stop.\n")
        _open_browser(dashboard_url)
    else:
        wizard_url = f"http://localhost:{port}"
        print(f"Sorta.Fit setup wizard running at {wizard_url}")
        print(f"Session token: {session_token}")
        print("(Token is injected into the page automatically — no copy-paste needed)")
        print("Press Ctrl+C to stop.\n")
        _open_browser(wizard_url)

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down...")
        server.server_close()
        # Stop runner if running
        try:
            _stop_runner_process()
        except Exception:
            pass
        sys.exit(0)


if __name__ == "__main__":
    main()
