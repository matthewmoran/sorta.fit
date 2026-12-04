"""Sorta.Fit GitHub Issues adapter — port of adapters/github-issues.sh"""
import json
import re
import subprocess
from urllib.parse import quote

import requests

from sortafit.adapters.base import BoardAdapter, is_bot_comment
from sortafit.config import Config
from sortafit.utils import find_gh, log_error


class GitHubIssuesAdapter(BoardAdapter):
    """GitHub Issues REST API adapter with gh CLI fallback."""

    def __init__(self, config: Config):
        self.config = config
        self.repo = config.board_project_key  # owner/repo format
        self.gh_cmd = find_gh()
        domain = config.board_domain or "github.com"
        if domain == "github.com":
            self.api_base = "https://api.github.com"
        else:
            self.api_base = f"https://{domain}/api/v3"

        # Check if gh CLI is authenticated
        self.use_cli = False
        try:
            result = subprocess.run(
                [self.gh_cmd, "auth", "status"],
                capture_output=True, text=True, encoding="utf-8"
            )
            self.use_cli = result.returncode == 0
        except FileNotFoundError:
            pass

        self.session = requests.Session()
        self.session.headers.update({
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        })
        if config.board_api_token:
            self.session.headers["Authorization"] = f"token {config.board_api_token}"

        # Per-card caches. Cleared by BaseRunner.process_card via
        # clear_cache(); invalidated by write methods on that card. The
        # comment cache stores the raw API list so both render paths
        # (full and for-prompt) share one fetch.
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
        data = self._api("GET", f"/repos/{self.repo}/issues/{num}/comments?per_page=100")
        comments = data if isinstance(data, list) else []
        self._comments_cache[num] = comments
        return comments

    def _api(self, method: str, endpoint: str, data: str = "") -> dict | list:
        """Make a GitHub API request. Port of github_api()."""
        # Try gh CLI first
        if self.use_cli:
            try:
                args = [self.gh_cmd, "api", endpoint, "--method", method]
                if data:
                    args.extend(["--input", "-"])
                result = subprocess.run(
                    args, input=data if data else None,
                    capture_output=True, text=True, encoding="utf-8"
                )
                if result.returncode == 0:
                    return json.loads(result.stdout) if result.stdout.strip() else {}
                else:
                    log_error(f"GitHub API error via gh CLI: {result.stderr[:200]}")
                    raise RuntimeError(f"gh CLI error: {result.stderr[:200]}")
            except FileNotFoundError:
                pass  # Fall through to requests

        # Fallback: requests with token
        url = f"{self.api_base}{endpoint}"
        try:
            resp = self.session.request(
                method, url,
                data=data if data else None,
                headers={"Content-Type": "application/json"} if data else {},
            )
        except requests.RequestException as e:
            log_error(f"GitHub API request failed (network error): {e}")
            raise

        body = resp.text
        if resp.status_code >= 400 or (body and body[0] == "<"):
            log_error(f"GitHub API error (HTTP {resp.status_code})")
            if body and body[0] == "<":
                log_error("Received HTML instead of JSON — check BOARD_API_TOKEN in .env")
            else:
                log_error(f"Response: {body[:200]}")
            raise requests.HTTPError(f"GitHub API error (HTTP {resp.status_code})", response=resp)

        return resp.json() if body.strip() else {}

    @staticmethod
    def _issue_number(key: str) -> str:
        """Strip GH- or # prefix to get raw issue number."""
        key = key.removeprefix("GH-")
        return key.lstrip("#")

    def get_cards_in_status(self, status: str, max_count: int = 10, start_at: int = 0) -> list[str]:
        if not status:
            log_error("No status ID configured for this runner. Check RUNNER_*_FROM in .env.")
            return []

        encoded = quote(status)
        fetch_count = start_at + max_count
        all_numbers: list[str] = []
        page = 1
        per_page = min(100, fetch_count)

        while True:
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
        # Warm the cache by issue number so subsequent getters reuse this fetch.
        data = self._api("GET", f"/repos/{self.repo}/issues/{issue_id}")
        if isinstance(data, dict) and data.get("number") is not None:
            self._issue_cache.setdefault(str(data["number"]), data)
        return f"GH-{data['number']}"

    def get_card_title(self, issue_key: str) -> str:
        return self._get_issue(issue_key).get("title", "")

    def get_card_type(self, issue_key: str) -> str:
        labels = self._get_issue(issue_key).get("labels", [])
        type_labels = ["bug", "feature", "task", "enhancement"]
        for label in labels:
            name = label["name"] if isinstance(label, dict) else label
            if name.lower() in type_labels:
                return name
        return "Issue"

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
        data = self._get_issue(issue_key)
        labels = data.get("labels") or []
        return [l["name"] if isinstance(l, dict) else l for l in labels]

    def get_card_priority(self, issue_key: str) -> str:
        # GitHub label names are case-insensitive in the UI but preserved
        # as typed in the API, so match the prefix case-insensitively.
        data = self._get_issue(issue_key)
        labels = data.get("labels") or []
        names = [l["name"] if isinstance(l, dict) else l for l in labels]
        prefix = "priority:"
        for name in names:
            if isinstance(name, str) and name.lower().startswith(prefix):
                return name[len(prefix):]
        return ""

    def get_card_created_at(self, issue_key: str) -> str:
        return str(self._get_issue(issue_key).get("created_at") or "")

    def get_card_summary(self, issue_key: str) -> str:
        data = self._get_issue(issue_key)
        labels = data.get("labels", [])
        label_names = [l["name"] if isinstance(l, dict) else l for l in labels]
        status_label = next((n for n in label_names if n.startswith("status:")), None)
        status_name = status_label.replace("status:", "") if status_label else "open"
        type_labels = ["bug", "feature", "task", "enhancement"]
        card_type = next((n for n in label_names if n.lower() in type_labels), "Issue")
        priority = next((n.replace("priority:", "") for n in label_names if n.startswith("priority:")), "None")
        return (
            f"Key: GH-{data['number']}\n"
            f"Summary: {data['title']}\n"
            f"Status: {status_name}\n"
            f"Type: {card_type}\n"
            f"Priority: {priority}"
        )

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

    def transition(self, issue_key: str, transition_id: str) -> None:
        num = self._issue_number(issue_key)
        data = self._get_issue(issue_key)
        labels = data.get("labels", [])
        label_names = [l["name"] if isinstance(l, dict) else l for l in labels]
        new_labels = [n for n in label_names if not n.startswith("status:")]
        new_labels.append(transition_id)
        self._api("PATCH", f"/repos/{self.repo}/issues/{num}",
                  json.dumps({"labels": new_labels}))
        self._issue_cache.pop(num, None)

    def discover(self) -> str:
        parts = ["=== Statuses (Labels) ==="]
        try:
            data = self._api("GET", f"/repos/{self.repo}/labels?per_page=100")
            if not isinstance(data, list):
                parts.append("Could not fetch labels. Check BOARD_PROJECT_KEY (should be owner/repo).")
            else:
                status_labels = [l for l in data if isinstance(l, dict) and l.get("name", "").startswith("status:")]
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
                        display = l.get("description") or l["name"].replace("status:", "")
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
