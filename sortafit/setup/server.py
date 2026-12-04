"""Sorta.Fit setup wizard HTTP server — port of setup/server.js

Zero-dependency Python HTTP server (stdlib only) that serves the setup wizard
SPA and provides JSON API endpoints for config management, board connection
testing, and board discovery.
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
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlparse, urlencode
from urllib.request import Request, urlopen
from urllib.error import URLError, HTTPError

from sortafit.dashboard_view import (
    derive_dashboard_state as _derive_dashboard_state,
    tail_jsonl as _tail_jsonl,
)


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


def _quote_env_value(v: str) -> str:
    """Quote a value if it contains whitespace, #, or =."""
    if re.search(r"[\s#=]", str(v)):
        return f'"{v}"'
    return str(v)


def _safe_int(val, default: int, lo: int = 0, hi: int = 500) -> int:
    """Parse a value as int, clamping to [lo, hi]. Returns default on failure."""
    try:
        return min(max(lo, int(val)), hi)
    except (TypeError, ValueError):
        return default


# ── .env parsing (standalone — avoids circular import risk) ─────────────

def _parse_env_file(path: Path) -> dict[str, str]:
    """Parse a .env file into a dict. Matches bash loader behavior."""
    env: dict[str, str] = {}
    if not path.exists():
        return env
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        key, sep, value = line.partition("=")
        if not sep:
            continue
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == '"' and value[-1] == '"':
            value = value[1:-1]
        elif len(value) >= 2 and value[0] == "'" and value[-1] == "'":
            value = value[1:-1]
        env[key] = value
    return env


def _parse_adapter_config(config_path: Path) -> tuple[list[dict], list[dict]]:
    """Parse adapter .config.sh for STATUS_* and TRANSITION_TO_* entries."""
    statuses: list[dict] = []
    transitions: list[dict] = []
    if not config_path.exists():
        return statuses, transitions
    for line in config_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        m = re.match(r'^STATUS_([^=]+)=["\']?(.+?)["\']?$', line)
        if m:
            statuses.append({"id": m.group(1), "name": m.group(2)})
            continue
        m = re.match(r"^TRANSITION_TO_([^=]+)=(.+)$", line)
        if m:
            transitions.append({"statusId": m.group(1), "transitionId": m.group(2)})
    return statuses, transitions


# ── Runner process management ───────────────────────────────────────────

_runner_process: subprocess.Popen | None = None
_runner_pid: int | None = None


def _is_process_running(pid: int | None) -> bool:
    """Check if a process with the given PID is still running."""
    if pid is None:
        return False
    try:
        if platform.system() == "Windows":
            result = subprocess.run(
                ["tasklist", "/FI", f"PID eq {pid}"],
                capture_output=True, text=True, encoding="utf-8",
            )
            return str(pid) in result.stdout
        else:
            os.kill(pid, 0)
            return True
    except (OSError, ProcessLookupError):
        return False


# ── Multi-repo helpers (SF-40) ─────────────────────────────────────────

# Labels are restricted to lowercase ASCII alphanumerics, hyphen, and
# underscore. Matches the convention documented in .env.example for
# TARGET_REPOS keys; the wizard normalizes user input to lowercase before
# it gets here.
_REPO_LABEL_RE = re.compile(r"^[a-z0-9_-]+$")

# Shell metacharacters that are unsafe to embed in a path even though the
# server uses ``subprocess.run([...])`` (no shell). We reject them so the
# path cannot be re-interpreted by anything downstream that does invoke a
# shell (e.g. operator-supplied scripts).
_REPO_PATH_FORBIDDEN_CHARS = (
    ";", "&", "|", "$", "`", "<", ">", "\n", "\r", "\x00", "*", "?",
)


def _validate_repo_label(label: str) -> bool:
    """True iff ``label`` matches ``[a-z0-9_-]+``."""
    if not label:
        return False
    return bool(_REPO_LABEL_RE.match(label))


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
    """GET /api/load-config — read .env and adapter config."""
    env_path = sorta_root / ".env"
    env = _parse_env_file(env_path)

    adapter = env.get("BOARD_ADAPTER", "jira")
    config_path = sorta_root / "adapters" / f"{adapter}.config.sh"
    statuses, transitions = _parse_adapter_config(config_path)

    return 200, {
        "success": True,
        "env": env,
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
    """POST /api/test-connection — verify board credentials."""
    adapter = body.get("adapter", "")
    domain = body.get("domain", "")
    email = body.get("email", "")
    token = body.get("token", "")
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
                    "Authorization": f"Bearer {token}",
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
    polling loop share identical validation logic.  The key is never echoed
    back in the response or logged.
    """
    api_key = body.get("apiKey", "")
    if not isinstance(api_key, str) or not api_key.strip():
        return 200, {"success": False, "message": "API key is empty"}

    try:
        from sortafit.byok import validate_anthropic_key

        ok, message = validate_anthropic_key(api_key.strip())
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


def _handle_discover_board(body: dict, sorta_root: Path) -> tuple[int, dict]:
    """POST /api/discover-board — fetch statuses and transitions from the board."""
    adapter = body.get("adapter", "")
    domain = body.get("domain", "")
    email = body.get("email", "")
    token = body.get("token", "")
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
            from urllib.parse import quote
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

            # 2. Fetch transitions by finding issues in each status
            transition_map: dict[str, dict] = {}
            for status_entry in statuses[:10]:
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
                    if (
                        s_code == 200
                        and isinstance(s_data, dict)
                        and s_data.get("issues")
                        and len(s_data["issues"]) > 0
                    ):
                        issue_id = s_data["issues"][0]["id"]
                        # Get issue key
                        i_code, i_data = _https_request(
                            "GET", domain, f"/rest/api/3/issue/{issue_id}",
                            headers=jira_headers,
                        )
                        issue_key = i_data.get("key", issue_id) if i_code == 200 and isinstance(i_data, dict) else issue_id
                        # Get transitions
                        t_code, t_data = _https_request(
                            "GET", domain, f"/rest/api/3/issue/{issue_key}/transitions",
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
            return 200, {"success": True, "statuses": statuses, "transitions": transitions}

        except Exception as e:
            return 200, {"success": False, "message": f"Discovery failed: {e}"}

    elif adapter == "linear":
        linear_host = domain or "api.linear.app"
        try:
            team_query = (
                "query($teamKey: String!) { teams(filter: { key: { eq: $teamKey } }) "
                "{ nodes { id states { nodes { id name type } } } } }"
            )
            payload = json.dumps({
                "query": team_query,
                "variables": {"teamKey": project_key},
            }).encode()
            status_code, data = _https_request(
                "POST", linear_host, "/graphql",
                headers={
                    "Authorization": f"Bearer {token}",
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
            return 200, {"success": True, "statuses": statuses, "transitions": transitions}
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
            status_code, data = _https_request(
                "GET", gh_host,
                f"{gh_prefix}/repos/{project_key}/labels?per_page=100",
                headers=gh_headers,
            )
            if status_code != 200:
                msg = data.get("message", "") if isinstance(data, dict) else ""
                if not msg:
                    msg = f"HTTP {status_code}"
                return 200, {"success": False, "message": f"Discovery failed: {msg}"}

            labels = data if isinstance(data, list) else []
            status_labels = [l for l in labels if l.get("name", "").startswith("status:")]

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
            return 200, {"success": True, "statuses": statuses, "transitions": transitions}
        except Exception as e:
            return 200, {"success": False, "message": f"Discovery failed: {e}"}

    else:
        return 400, {"success": False, "message": f'Adapter "{adapter}" is not yet supported for discovery'}


def _handle_save_config(body: dict, sorta_root: Path) -> tuple[int, dict]:
    """POST /api/save-config — write .env and adapter config files."""
    env = body.get("env", {})
    adapter_config = body.get("adapterConfig", {})
    adapter = body.get("adapter", "")

    if not env or not adapter:
        return 400, {"success": False, "message": "Missing required fields: env, adapter"}

    # Validate adapter name to prevent path traversal
    if not re.match(r"^[a-z][a-z0-9-]*$", adapter):
        return 400, {"success": False, "message": "Invalid adapter name"}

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
                        "(allowed: lowercase letters, digits, hyphen, underscore)"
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

    try:
        e = env
        q = _quote_env_value
        today = date.today().isoformat()

        env_content = f"""# Sorta.Fit -- Environment Configuration
# Generated by setup wizard on {today}
# Do NOT commit .env to version control.

# =============================================================================
# Board Connection
# =============================================================================

BOARD_ADAPTER={q(e.get('BOARD_ADAPTER', ''))}
BOARD_DOMAIN={q(e.get('BOARD_DOMAIN', ''))}
BOARD_API_TOKEN={q(e.get('BOARD_API_TOKEN', ''))}
BOARD_PROJECT_KEY={q(e.get('BOARD_PROJECT_KEY', ''))}
BOARD_EMAIL={q(e.get('BOARD_EMAIL', ''))}

# =============================================================================
# Target Repository
# =============================================================================

# Absolute path to the repository sorta.fit operates on
{('TARGET_REPO=' + q(e['TARGET_REPO'])) if e.get('TARGET_REPO') else '# TARGET_REPO='}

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

GIT_BASE_BRANCH={q(e.get('GIT_BASE_BRANCH', 'main'))}
GIT_RELEASE_BRANCH={q(e.get('GIT_RELEASE_BRANCH', ''))}

# =============================================================================
# Runner Behavior
# =============================================================================

# Seconds between polling cycles
POLL_INTERVAL={e.get('POLL_INTERVAL', '3600')}

# Maximum cards per cycle for each runner
MAX_CARDS_REFINE={e.get('MAX_CARDS_REFINE', '5')}
MAX_CARDS_ARCHITECT={e.get('MAX_CARDS_ARCHITECT', '5')}
MAX_CARDS_CODE={e.get('MAX_CARDS_CODE', '2')}
MAX_CARDS_REVIEW={e.get('MAX_CARDS_REVIEW', '10')}
MAX_CARDS_TRIAGE={e.get('MAX_CARDS_TRIAGE', '5')}
MAX_CARDS_BOUNCE={e.get('MAX_CARDS_BOUNCE', '10')}
MAX_CARDS_MERGE={e.get('MAX_CARDS_MERGE', '10')}

# Parallel card processing (cards processed concurrently by worktree runners)
MAX_CONCURRENT_CARDS={e.get('MAX_CONCURRENT_CARDS', '1')}

# Merge strategy: merge, squash, or rebase
MERGE_STRATEGY={e.get('MERGE_STRATEGY', 'merge')}

# Comma-separated list of runners to run
RUNNERS_ENABLED={e.get('RUNNERS_ENABLED', 'refine,code')}

# =============================================================================
# Claude Agent Configuration
# =============================================================================

CLAUDE_AGENT={e.get('CLAUDE_AGENT', '')}

# =============================================================================
# BYOK -- Claude API Key (optional)
# =============================================================================

# When set, sorta.fit authenticates the Claude CLI using this API key
# instead of the user's Claude Code subscription. Never commit this value.
ANTHROPIC_API_KEY={q(e.get('ANTHROPIC_API_KEY', ''))}

# =============================================================================
# Runner Lane Routing (status IDs from your board)
# =============================================================================

RUNNER_REFINE_FROM={e.get('RUNNER_REFINE_FROM', '')}
RUNNER_REFINE_TO={e.get('RUNNER_REFINE_TO', '')}
RUNNER_REFINE_AGENT={e.get('RUNNER_REFINE_AGENT', '')}

RUNNER_ARCHITECT_FROM={e.get('RUNNER_ARCHITECT_FROM', '')}
RUNNER_ARCHITECT_TO={e.get('RUNNER_ARCHITECT_TO', '')}
RUNNER_ARCHITECT_AGENT={e.get('RUNNER_ARCHITECT_AGENT', '')}

RUNNER_CODE_FROM={e.get('RUNNER_CODE_FROM', '')}
RUNNER_CODE_TO={e.get('RUNNER_CODE_TO', '')}
RUNNER_CODE_AGENT={e.get('RUNNER_CODE_AGENT', '')}

RUNNER_REVIEW_FROM={e.get('RUNNER_REVIEW_FROM', '')}
RUNNER_REVIEW_TO={e.get('RUNNER_REVIEW_TO', '')}
RUNNER_REVIEW_AGENT={e.get('RUNNER_REVIEW_AGENT', '')}

RUNNER_TRIAGE_FROM={e.get('RUNNER_TRIAGE_FROM', '')}
RUNNER_TRIAGE_TO={e.get('RUNNER_TRIAGE_TO', '')}
RUNNER_TRIAGE_AGENT={e.get('RUNNER_TRIAGE_AGENT', '')}

RUNNER_BOUNCE_FROM={e.get('RUNNER_BOUNCE_FROM', '')}
RUNNER_BOUNCE_TO={e.get('RUNNER_BOUNCE_TO', '')}

RUNNER_MERGE_FROM={e.get('RUNNER_MERGE_FROM', '')}
RUNNER_MERGE_TO={e.get('RUNNER_MERGE_TO', '')}

RUNNER_DOCUMENTER_FROM={e.get('RUNNER_DOCUMENTER_FROM', '')}
RUNNER_DOCUMENTER_TO={e.get('RUNNER_DOCUMENTER_TO', '')}
RUNNER_DOCUMENTER_AGENT={e.get('RUNNER_DOCUMENTER_AGENT', '')}

MAX_BOUNCES={e.get('MAX_BOUNCES', '3')}

RUNNER_REVIEW_TO_REJECTED={e.get('RUNNER_REVIEW_TO_REJECTED', '')}

# =============================================================================
# Dependency Detection
# =============================================================================

DEPS_CHECK_ENABLED={e.get('DEPS_CHECK_ENABLED', 'false')}
DEPS_DONE_STATUSES={e.get('DEPS_DONE_STATUSES', '')}
DEPS_COMMENT_MODE={e.get('DEPS_COMMENT_MODE', 'first')}
DEPS_CHECK_PARENTS={e.get('DEPS_CHECK_PARENTS', 'false')}
"""

        # Preserve keys from existing .env that the wizard doesn't manage.
        # Both ``KEY=value`` and ``# KEY=`` placeholders count as managed
        # so that an empty wizard payload (e.g. an empty TARGET_REPOS)
        # truly drops the value instead of leaking it back through the
        # "preserved keys" pass at the bottom.
        env_path = sorta_root / ".env"
        managed_keys = set()
        for line in env_content.splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            if stripped.startswith("#"):
                placeholder = stripped.lstrip("#").strip()
                if "=" in placeholder:
                    key = placeholder.split("=", 1)[0].strip()
                    if key and re.match(r"^[A-Z][A-Z0-9_]*$", key):
                        managed_keys.add(key)
                continue
            key = stripped.split("=", 1)[0].strip()
            if key:
                managed_keys.add(key)

        preserved_lines = []
        if env_path.exists():
            from sortafit.config import parse_env_file
            existing = parse_env_file(env_path)
            for key, value in existing.items():
                if key not in managed_keys:
                    preserved_lines.append(f"{key}={_quote_env_value(value)}")

        if preserved_lines:
            env_content += "\n# =============================================================================\n"
            env_content += "# Additional Settings (preserved from previous config)\n"
            env_content += "# =============================================================================\n\n"
            env_content += "\n".join(preserved_lines) + "\n"

        env_path.write_text(env_content, encoding="utf-8")

        # Write adapter config if provided
        if adapter_config:
            status_entries = []
            trans_entries = []
            for key, value in adapter_config.items():
                formatted = f"{key}={_quote_env_value(str(value))}"
                if key.startswith("STATUS_"):
                    status_entries.append(formatted)
                elif key.startswith("TRANSITION_TO_"):
                    trans_entries.append(formatted)
                else:
                    status_entries.append(formatted)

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

        return 200, {"success": True, "message": "Configuration saved"}
    except Exception as e:
        return 500, {"success": False, "message": f"Failed to save config: {e}"}


def _handle_start_runner(body: dict, sorta_root: Path) -> tuple[int, dict]:
    """POST /api/start-runner — start the polling loop."""
    global _runner_process, _runner_pid

    if _runner_pid and _is_process_running(_runner_pid):
        return 200, {"success": True, "pid": _runner_pid, "message": "Runner is already active"}

    try:
        cwd = str(sorta_root)

        # Find Python executable
        python_cmd = sys.executable or "python"

        log_path = sorta_root / "runner.log"
        log_fd = open(log_path, "a")  # noqa: SIM115

        _runner_process = subprocess.Popen(
            [python_cmd, "-m", "sortafit"],
            cwd=cwd,
            stdout=log_fd,
            stderr=log_fd,
            stdin=subprocess.DEVNULL,
        )

        _runner_pid = _runner_process.pid
        return 200, {"success": True, "pid": _runner_pid}
    except Exception as e:
        return 500, {"success": False, "message": f"Failed to start runner: {e}"}


def _handle_stop_runner(body: dict, sorta_root: Path) -> tuple[int, dict]:
    """POST /api/stop-runner — stop the polling loop."""
    global _runner_process, _runner_pid

    if not _runner_pid or not _is_process_running(_runner_pid):
        _runner_process = None
        _runner_pid = None
        return 200, {"success": True, "message": "Runner is not active"}

    try:
        if _runner_process:
            _runner_process.terminate()
        _runner_process = None
        _runner_pid = None
        return 200, {"success": True, "message": "Runner stopped"}
    except Exception as e:
        return 500, {"success": False, "message": f"Failed to stop runner: {e}"}


def _handle_runner_status(body: dict, sorta_root: Path) -> tuple[int, dict]:
    """POST /api/runner-status — check if the runner is running."""
    global _runner_process, _runner_pid

    running = _is_process_running(_runner_pid)
    if not running:
        _runner_process = None
        _runner_pid = None
    return 200, {"running": running, "pid": _runner_pid}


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
    running = _is_process_running(_runner_pid)
    if not running:
        global _runner_process
        _runner_process = None

    # Enabled runners and lane routing from .env
    env_path = sorta_root / ".env"
    env = _parse_env_file(env_path)
    adapter = env.get("BOARD_ADAPTER", "jira")

    # Resolve status IDs to names via adapter config
    config_path = sorta_root / "adapters" / f"{adapter}.config.sh"
    statuses_list, _ = _parse_adapter_config(config_path)
    status_names: dict[str, str] = {s["id"]: s["name"] for s in statuses_list}

    runners_enabled_str = env.get("RUNNERS_ENABLED", "")
    runner_names = [r.strip() for r in runners_enabled_str.split(",") if r.strip()]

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
        "pid": _runner_pid if running else None,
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

    # Include runner order from .env so the frontend can sort by it
    env_path = sorta_root / ".env"
    runner_order: list[str] = []
    if env_path.exists():
        from sortafit.config import parse_env_file
        env = parse_env_file(env_path)
        runner_order = [r.strip() for r in env.get("RUNNERS_ENABLED", "").split(",") if r.strip()]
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
    (``BYOK_USAGE_TRACKING_ENABLED=false`` in .env).
    """
    try:
        from sortafit.config import load_config
        cfg = load_config(sorta_root=sorta_root)
    except Exception as exc:
        return 500, {"success": False, "error": f"Failed to load config: {exc}"}

    if not getattr(cfg, "byok_usage_tracking_enabled", False):
        return 403, {
            "success": False,
            "error": "BYOK usage tracking is disabled (BYOK_USAGE_TRACKING_ENABLED=false)",
        }

    events_path = sorta_root / ".sorta" / "events.jsonl"
    events = _tail_jsonl(events_path, max_lines=5000)
    state = _derive_byok_usage_state(events, cfg)
    return 200, {"success": True, **state}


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


# ── HTTP Handler ────────────────────────────────────────────────────────

class SetupHandler(http.server.BaseHTTPRequestHandler):
    """HTTP request handler for the setup wizard."""

    # Class-level configuration (set before server starts)
    sorta_root: Path = Path(".")
    setup_dir: Path = Path(".")
    session_token: str = ""
    dashboard_only: bool = False

    def log_message(self, format: str, *args: object) -> None:
        """Cleaner log output."""
        sys.stderr.write(f"[Setup] {args[0]}\n")

    def _send_json(self, data: dict, status: int = 200) -> None:
        body = json.dumps(data, indent=2).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_body(self) -> dict:
        length = int(self.headers.get("Content-Length", 0))
        raw = self.rfile.read(length).decode("utf-8") if length > 0 else ""
        return json.loads(raw) if raw else {}

    def _require_auth(self) -> bool:
        """Validate X-Session-Token header (constant-time comparison)."""
        token = self.headers.get("X-Session-Token", "")
        if not token:
            return False
        return secrets.compare_digest(token, self.session_token)

    def _serve_index_html(self) -> None:
        """Serve index.html with session token injected."""
        html_path = self.setup_dir / "index.html"
        if not html_path.exists():
            self._send_json({"error": "index.html not found"}, 500)
            return

        html = html_path.read_text(encoding="utf-8")
        injected = html.replace("{{SESSION_TOKEN}}", self.session_token)
        body = injected.encode("utf-8")

        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _serve_dashboard_html(self) -> None:
        """Serve dashboard.html with session token injected."""
        html_path = self.setup_dir / "dashboard.html"
        if not html_path.exists():
            self._send_json({"error": "dashboard.html not found"}, 500)
            return

        html = html_path.read_text(encoding="utf-8")
        injected = html.replace("{{SESSION_TOKEN}}", self.session_token)
        body = injected.encode("utf-8")

        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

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
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self) -> None:
        """Handle CORS preflight."""
        self.send_response(204)
        self.end_headers()

    def do_GET(self) -> None:
        """Handle GET requests — static files only."""
        parsed = urlparse(self.path)
        pathname = parsed.path

        if pathname.startswith("/api/"):
            self._send_json({"error": "Method not allowed — use POST"}, 405)
            return

        # Serve index.html for / and /index.html
        if pathname in ("/", "", "/index.html"):
            if self.dashboard_only:
                self.send_response(302)
                self.send_header("Location", "/dashboard")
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
        """Handle POST requests — API endpoints."""
        parsed = urlparse(self.path)
        pathname = parsed.path

        if not pathname.startswith("/api/"):
            self._send_json({"error": "Not found"}, 404)
            return

        # Require auth for all API endpoints
        if not self._require_auth():
            self._send_json({"error": "Unauthorized — provide X-Session-Token header"}, 401)
            return

        handler = API_ROUTES.get(pathname)
        if not handler:
            self._send_json({"error": f"Unknown API endpoint: {pathname}"}, 404)
            return

        try:
            body = self._read_body()
            status, data = handler(body, self.sorta_root)
            self._send_json(data, status)
        except Exception as e:
            sys.stderr.write(f"[Setup] Error in {pathname}: {e}\n")
            self._send_json({"error": str(e)}, 500)


# ── Server entry point ─────────────────────────────────────────────────

def main(dashboard_only: bool = False) -> None:
    """Start the setup wizard HTTP server.

    Args:
        dashboard_only: When True, serves only the dashboard and API routes
                        (no setup wizard). Used by ``sortafit --dashboard``.
    """
    port = int(os.environ.get("SETUP_PORT", "3456"))

    # Determine paths — sorta_root is the project root (parent of sortafit/)
    sorta_root = Path(__file__).resolve().parent.parent.parent

    # Honour the DASHBOARD_ENABLED opt-out. Read straight from .env (same
    # default and parsing as Config.dashboard_enabled) so an incomplete
    # config does not block the dashboard from starting.
    if dashboard_only:
        dashboard_env = _parse_env_file(sorta_root / ".env")
        if dashboard_env.get("DASHBOARD_ENABLED", "true").lower() != "true":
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
        server = http.server.HTTPServer(("127.0.0.1", port), SetupHandler)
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
        if _runner_pid and _is_process_running(_runner_pid):
            try:
                if _runner_process:
                    _runner_process.terminate()
            except Exception:
                pass
        sys.exit(0)


if __name__ == "__main__":
    main()
