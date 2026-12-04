"""Sorta.Fit GitHub Issues adapter — port of adapters/github-issues.sh"""
import json
import re
import subprocess
from urllib.parse import quote

import requests

from sortafit.adapters import base as adapter_base
from sortafit.adapters.base import (
    MAX_RETRIES,
    MAX_RETRY_WAIT,
    BoardAdapter,
    canonical_issue_type,
    is_bot_comment,
    request_with_retry,
)
from sortafit.config import Config
from sortafit.utils import find_gh, log_error, log_warn

# Timeouts (seconds) for ``gh`` subprocesses. ``gh api`` has no timeout of
# its own, so a hung call would otherwise block the polling loop forever.
GH_API_TIMEOUT = 90
GH_AUTH_TIMEOUT = 15

_PER_PAGE = 100
_MAX_PAGES = 50
_PUBLIC_HOSTS = {"github.com", "api.github.com", "www.github.com"}
_STATUS_PREFIX = "status:"
_PRIORITY_PREFIX = "priority:"

# ``gh api`` failures that are throttling and worth retrying.
_GH_THROTTLE_RE = re.compile(r"HTTP (?:429|503)|rate limit", re.IGNORECASE)

# Dependency references in an issue body: "Depends on #12", "blocked by
# owner/repo#3, #4", "Blocked by https://github.com/owner/repo/issues/5".
_REF = r"https?://[^\s/]+/[\w.-]+/[\w.-]+/(?:issues|pull)/\d+|(?:[\w.-]+/[\w.-]+)?#\d+"
_DEP_RE = re.compile(
    rf"\b(?:depends\s+on|blocked\s+by)\b\s*:?\s*((?:{_REF})(?:\s*(?:,|&|\band\b)\s*(?:{_REF}))*)",
    re.IGNORECASE,
)
_REF_RE = re.compile(
    r"https?://(?P<host>[^\s/]+)/(?P<url_repo>[\w.-]+/[\w.-]+)/(?:issues|pull)/(?P<url_num>\d+)"
    r"|(?:(?P<repo>[\w.-]+/[\w.-]+))?#(?P<num>\d+)"
)


def _label_names(issue: dict) -> list[str]:
    return [lbl["name"] if isinstance(lbl, dict) else lbl
            for lbl in issue.get("labels") or []
            if (lbl.get("name") if isinstance(lbl, dict) else lbl)]


def _is_not_found(exc: Exception) -> bool:
    response = getattr(exc, "response", None)
    if response is not None and getattr(response, "status_code", None) == 404:
        return True
    return "HTTP 404" in str(exc)


class GitHubIssuesAdapter(BoardAdapter):
    """GitHub Issues REST API adapter with gh CLI fallback."""

    def __init__(self, config: Config):
        self.config = config
        self.repo = config.board_project_key  # owner/repo format
        self.gh_cmd = find_gh()
        domain = (config.board_domain or "github.com").strip().lower()
        if domain in _PUBLIC_HOSTS:
            self.api_base = "https://api.github.com"
            self.web_host = "github.com"
            self.hostname = ""  # gh's default host
        else:
            self.api_base = f"https://{domain}/api/v3"
            self.web_host = domain
            self.hostname = domain  # GitHub Enterprise: gh needs --hostname

        # Check if gh CLI is authenticated (for the configured host)
        self.use_cli = False
        auth_cmd = [self.gh_cmd, "auth", "status"]
        if self.hostname:
            auth_cmd += ["--hostname", self.hostname]
        try:
            result = subprocess.run(
                auth_cmd, capture_output=True, text=True, encoding="utf-8",
                timeout=GH_AUTH_TIMEOUT,
            )
            self.use_cli = result.returncode == 0
        except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
            pass

        self.session = requests.Session()
        self.session.headers.update({
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        })
        if config.board_api_token:
            self.session.headers["Authorization"] = f"token {config.board_api_token}"

        # Per-card caches keyed by issue number. Cleared by the runner via
        # clear_cache(); invalidated by write methods on that card. The
        # comment cache stores the raw API list so both render paths (full
        # and for-prompt) share one fetch.
        self._issue_cache: dict[str, dict] = {}
        self._comments_cache: dict[str, list[dict]] = {}

    def clear_cache(self, issue_key: str | None = None) -> None:
        if issue_key is None:
            self._issue_cache.clear()
            self._comments_cache.clear()
            return
        # Cache keys are stripped issue numbers; normalize before popping.
        num = self._issue_number(issue_key)
        self._issue_cache.pop(num, None)
        self._comments_cache.pop(num, None)

    def _get_issue(self, issue_key_or_num: str) -> dict:
        """Fetch the issue payload, served from cache when possible."""
        num = self._issue_number(issue_key_or_num)
        cached = self._issue_cache.get(num)
        if cached is not None:
            return cached
        data = self._api("GET", f"/repos/{self.repo}/issues/{num}")
        if isinstance(data, dict):
            self._issue_cache[num] = data
            return data
        return {}

    def _get_raw_comments(self, num: str) -> list[dict]:
        cached = self._comments_cache.get(num)
        if cached is not None:
            return cached
        comments = self._get_all_pages(f"/repos/{self.repo}/issues/{num}/comments")
        self._comments_cache[num] = comments
        return comments

    def _get_all_pages(self, endpoint: str) -> list:
        """GET every page of a list endpoint (``per_page=100``)."""
        sep = "&" if "?" in endpoint else "?"
        items: list = []
        for page in range(1, _MAX_PAGES + 1):
            data = self._api("GET", f"{endpoint}{sep}per_page={_PER_PAGE}&page={page}")
            if not isinstance(data, list):
                break
            items.extend(data)
            if len(data) < _PER_PAGE:
                break
        return items

    def _api(self, method: str, endpoint: str, data: str = "") -> dict | list:
        """Make a GitHub API request via ``gh`` (if authenticated) or HTTP.

        Port of github_api(). Both paths time out and retry throttling;
        failures raise (``RuntimeError`` from gh, ``requests.HTTPError``
        from HTTP).
        """
        if self.use_cli:
            try:
                return self._api_cli(method, endpoint, data)
            except FileNotFoundError:
                pass  # Fall through to requests
        return self._api_http(method, endpoint, data)

    def _api_cli(self, method: str, endpoint: str, data: str) -> dict | list:
        args = [self.gh_cmd, "api", endpoint, "--method", method]
        if self.hostname:
            args += ["--hostname", self.hostname]
        if data:
            args += ["--input", "-"]
        attempt = 0
        while True:
            try:
                result = subprocess.run(
                    args, input=data if data else None,
                    capture_output=True, text=True, encoding="utf-8",
                    timeout=GH_API_TIMEOUT,
                )
            except subprocess.TimeoutExpired:
                log_error(f"gh api {method} {endpoint} timed out after {GH_API_TIMEOUT}s")
                raise RuntimeError(f"gh CLI timed out after {GH_API_TIMEOUT}s: {method} {endpoint}")
            if result.returncode == 0:
                return json.loads(result.stdout) if result.stdout.strip() else {}
            stderr = (result.stderr or "").strip()
            if attempt < MAX_RETRIES and _GH_THROTTLE_RE.search(stderr):
                # gh hides Retry-After; GitHub's secondary limits want tens
                # of seconds, so back off 5s, 20s, 60s.
                wait = min(5.0 * 4 ** attempt, MAX_RETRY_WAIT)
                attempt += 1
                log_warn(f"GitHub API throttled via gh CLI; retrying in {wait:.0f}s "
                         f"(attempt {attempt}/{MAX_RETRIES})")
                adapter_base._sleep(wait)
                continue
            log_error(f"GitHub API error via gh CLI: {stderr[:200]}")
            raise RuntimeError(f"gh CLI error: {stderr[:200]}")

    def _api_http(self, method: str, endpoint: str, data: str) -> dict | list:
        url = f"{self.api_base}{endpoint}"
        try:
            resp = request_with_retry(
                self.session, method, url, label="GitHub",
                data=data if data else None,
                headers={"Content-Type": "application/json"} if data else {},
            )
        except requests.RequestException as e:
            log_error(f"GitHub API request failed (network error): {e}")
            raise

        body = resp.text
        is_html = bool(body) and body.lstrip()[:1] == "<"
        if resp.status_code >= 400 or is_html:
            log_error(f"GitHub API error (HTTP {resp.status_code})")
            if is_html:
                log_error("Received HTML instead of JSON — check BOARD_API_TOKEN in .env")
                raise requests.HTTPError(
                    f"GitHub API returned HTML instead of JSON (HTTP {resp.status_code})",
                    response=resp,
                )
            log_error(f"Response: {body[:200]}")
            raise requests.HTTPError(f"GitHub API error (HTTP {resp.status_code})", response=resp)

        return resp.json() if body.strip() else {}

    @staticmethod
    def _issue_number(key: str) -> str:
        """Strip GH- or # prefix to get raw issue number."""
        key = str(key).removeprefix("GH-")
        return key.lstrip("#")

    def get_cards_in_status(self, status: str, max_count: int = 10, start_at: int = 0) -> list[str]:
        if not status:
            log_error("No status ID configured for this runner. Check RUNNER_*_FROM in .env.")
            return []

        encoded = quote(status)
        fetch_count = start_at + max_count
        all_numbers: list[str] = []
        page = 1
        per_page = max(1, min(_PER_PAGE, fetch_count))

        while page <= _MAX_PAGES:
            data = self._api("GET",
                f"/repos/{self.repo}/issues?labels={encoded}&state=open&per_page={per_page}&page={page}&sort=created&direction=asc")
            if not isinstance(data, list):
                break
            # Filter out PRs
            issues = [i for i in data if "pull_request" not in i]
            all_numbers.extend(str(i["number"]) for i in issues)

            if len(all_numbers) >= fetch_count or len(data) < per_page:
                break
            page += 1

        return all_numbers[start_at:start_at + max_count]

    def get_card_key(self, issue_id: str) -> str:
        # Warm the cache by issue number so subsequent getters reuse this
        # fetch. The fetch is fresh, so it replaces any older cached copy.
        data = self._api("GET", f"/repos/{self.repo}/issues/{issue_id}")
        if isinstance(data, dict) and data.get("number") is not None:
            self._issue_cache[str(data["number"])] = data
        return f"GH-{data['number']}"

    def get_card_title(self, issue_key: str) -> str:
        return self._get_issue(issue_key).get("title", "")

    @staticmethod
    def _issue_type(issue: dict) -> str:
        """Canonical type: GitHub's native issue type, else a type label.

        Labels are matched case-insensitively (GitHub's default bug label is
        lowercase ``bug``) and canonicalized (``enhancement`` -> ``Feature``).
        """
        native = issue.get("type")
        if isinstance(native, dict) and native.get("name"):
            return canonical_issue_type(native["name"]) or native["name"]
        for name in _label_names(issue):
            canonical = canonical_issue_type(name)
            if canonical:
                return canonical
        return "Issue"

    def get_card_type(self, issue_key: str) -> str:
        return self._issue_type(self._get_issue(issue_key))

    def get_card_description(self, issue_key: str) -> str:
        return self._get_issue(issue_key).get("body") or ""

    def get_card_comments(self, issue_key: str, for_prompt: bool = False) -> str:
        num = self._issue_number(issue_key)
        comments = self._get_raw_comments(num)
        if not comments:
            return "No comments"
        parts: list[str] = []
        for c in comments:
            body = c.get("body", "") or ""
            if for_prompt and is_bot_comment(body):
                continue
            parts.append("---")
            author = (c.get("user") or {}).get("login", "Unknown")
            parts.append(f"Author: {author}")
            if not for_prompt:
                parts.append(f"Date: {c.get('created_at', '')}")
            parts.append(body)
        if not parts:
            return "No comments"
        return "\n".join(parts)

    def get_card_labels(self, issue_key: str) -> list[str]:
        # Use the cached issue payload — labels live on the default
        # ``/issues/{num}`` response, so the queue's three signal getters
        # (labels / priority / created_at) all share one network call.
        return _label_names(self._get_issue(issue_key))

    def get_card_priority(self, issue_key: str) -> str:
        # GitHub label names are case-insensitive in the UI but preserved
        # as typed in the API, so match the prefix case-insensitively.
        for name in _label_names(self._get_issue(issue_key)):
            if isinstance(name, str) and name.lower().startswith(_PRIORITY_PREFIX):
                return name[len(_PRIORITY_PREFIX):]
        return ""

    def get_card_created_at(self, issue_key: str) -> str:
        return str(self._get_issue(issue_key).get("created_at") or "")

    @staticmethod
    def _status_label(issue: dict) -> str | None:
        return next((n for n in _label_names(issue) if n.lower().startswith(_STATUS_PREFIX)), None)

    def get_card_summary(self, issue_key: str) -> str:
        data = self._get_issue(issue_key)
        status_label = self._status_label(data)
        status_name = status_label[len(_STATUS_PREFIX):] if status_label else "open"
        priority = self.get_card_priority(issue_key) or "None"
        return (
            f"Key: GH-{data['number']}\n"
            f"Summary: {data['title']}\n"
            f"Status: {status_name}\n"
            f"Type: {self._issue_type(data)}\n"
            f"Priority: {priority}"
        )

    def get_card_status(self, issue_key: str) -> str:
        """Return ``"<display name>|<status label>"``.

        The status id is the ``status:`` label (the lane id used by
        ``RUNNER_*_FROM`` / ``DEPS_DONE_STATUSES``); the display name comes
        from ``STATUS_<label>`` in the adapter config when present. Issues
        without a status label report their state: ``open|open`` or
        ``closed|closed``.
        """
        data = self._get_issue(issue_key)
        label = self._status_label(data)
        if label:
            safe_key = "STATUS_" + re.sub(r"[^a-zA-Z0-9_]", "_", label)
            statuses = self.config.adapter_statuses or {}
            display = statuses.get(safe_key) or next(
                (v for k, v in statuses.items() if k.lower() == safe_key.lower()), None)
            return f"{display or label[len(_STATUS_PREFIX):]}|{label}"
        state = str(data.get("state") or "open")
        return f"{state}|{state}"

    def get_card_links(self, issue_key: str) -> str:
        """Dependencies declared in the issue body.

        GitHub has no blocking-link type in the REST issues API, so lines
        such as ``Depends on #12``, ``Blocked by owner/repo#3, #4`` or
        ``Blocked by https://github.com/owner/repo/issues/5`` are parsed.
        Each same-repo reference becomes ``blocks|inward|GH-<n>|<status>``
        (status as in ``get_card_status``). Closed issues are resolved and
        omitted; references to other repositories are ignored; a reference
        that cannot be fetched is reported with an unknown status (blocking).
        """
        num = self._issue_number(issue_key)
        body = self._get_issue(issue_key).get("body") or ""
        numbers: list[str] = []
        for match in _DEP_RE.finditer(body):
            for ref in _REF_RE.finditer(match.group(1)):
                if ref.group("url_num"):
                    if ref.group("host").lower() != self.web_host:
                        continue
                    repo, ref_num = ref.group("url_repo"), ref.group("url_num")
                else:
                    repo, ref_num = ref.group("repo"), ref.group("num")
                if repo and repo.lower() != self.repo.lower():
                    continue
                if ref_num != num and ref_num not in numbers:
                    numbers.append(ref_num)

        lines = []
        for dep in numbers:
            try:
                issue = self._get_issue(dep)
            except Exception as e:
                log_warn(f"Could not fetch dependency GH-{dep} of {issue_key}: {e}")
                lines.append(f"blocks|inward|GH-{dep}|Unknown|")
                continue
            if str(issue.get("state", "")).lower() == "closed":
                continue
            name, _, status_id = self.get_card_status(dep).partition("|")
            lines.append(f"blocks|inward|GH-{dep}|{name}|{status_id}")
        return "\n".join(lines)

    def update_description(self, issue_key: str, markdown: str) -> None:
        num = self._issue_number(issue_key)
        self._api("PATCH", f"/repos/{self.repo}/issues/{num}",
                  json.dumps({"body": markdown}))
        self._issue_cache.pop(num, None)

    def add_comment(self, issue_key: str, comment: str) -> None:
        num = self._issue_number(issue_key)
        self._api("POST", f"/repos/{self.repo}/issues/{num}/comments",
                  json.dumps({"body": comment}))
        self._comments_cache.pop(num, None)

    def transition(self, issue_key: str, transition_id: str,
                   target_status: str | None = None) -> None:
        """Swap ``status:`` labels so ``transition_id`` is the only one.

        The issue's labels are re-read uncached right before the swap, the
        target label is added (``POST .../labels``) and every other
        ``status:`` label removed one by one (``DELETE .../labels/{name}``).
        Labels a human added mid-run are never touched (no full-set PATCH).
        Adding first means a failure leaves the card visible in a lane.
        ``target_status`` is ignored: the transition id is the target label.
        """
        num = self._issue_number(issue_key)
        target = str(transition_id)
        try:
            data = self._api("GET", f"/repos/{self.repo}/issues/{num}")
            current = _label_names(data if isinstance(data, dict) else {})

            if not any(n.lower() == target.lower() for n in current):
                self._api("POST", f"/repos/{self.repo}/issues/{num}/labels",
                          json.dumps({"labels": [target]}))

            for name in current:
                if name.lower().startswith(_STATUS_PREFIX) and name.lower() != target.lower():
                    try:
                        self._api("DELETE",
                                  f"/repos/{self.repo}/issues/{num}/labels/{quote(name, safe='')}")
                    except Exception as e:
                        if not _is_not_found(e):
                            raise
        finally:
            self._issue_cache.pop(num, None)

    def discover(self) -> str:
        parts = ["=== Statuses (Labels) ==="]
        try:
            data = self._get_all_pages(f"/repos/{self.repo}/labels")
            if not data:
                parts.append("Could not fetch labels. Check BOARD_PROJECT_KEY (should be owner/repo).")
            else:
                status_labels = [l for l in data if isinstance(l, dict)
                                 and l.get("name", "").lower().startswith(_STATUS_PREFIX)]
                if not status_labels:
                    parts.append('No status: labels found.')
                    parts.append('Create labels with a "status:" prefix (e.g., status:todo, status:refined).')
                    parts.append("")
                    parts.append("All labels in this repo:")
                    for l in data:
                        parts.append(f"  {l['name']} - {l.get('description') or '(no description)'}")
                else:
                    for l in status_labels:
                        safe = re.sub(r"[^a-zA-Z0-9_]", "_", l["name"])
                        display = l.get("description") or l["name"][len(_STATUS_PREFIX):]
                        parts.append(f"{l['name']} - {display}")
                        parts.append(f'  Config key: STATUS_{safe}="{display}"')
                        parts.append(f"  Transition: TRANSITION_TO_{safe}={l['name']}")
        except Exception as e:
            parts.append(f"Error: {e}")

        parts.extend(["", "=== Transitions ===",
            "GitHub Issues uses label swaps for transitions.",
            "Config keys use underscores (bash-safe). Config values use real label names.",
            'RUNNER_*_FROM and RUNNER_*_TO in .env use the real label names (e.g., status:todo).'])
        return "\n".join(parts)
