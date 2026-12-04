"""Sorta.Fit Jira Cloud adapter — port of adapters/jira.sh"""
import base64
import json
import re

import requests

from sortafit.adapters.base import BoardAdapter, is_bot_comment
from sortafit.adapters.jira_adf import adf_to_markdown, markdown_to_adf
from sortafit.config import Config
from sortafit.utils import log_error


class JiraAdapter(BoardAdapter):
    """Jira Cloud REST API v3 adapter."""

    def __init__(self, config: Config):
        self.config = config
        self.base_url = f"https://{config.board_domain}/rest/api/3"
        credentials = f"{config.board_email}:{config.board_api_token}"
        auth_b64 = base64.b64encode(credentials.encode()).decode()
        self.session = requests.Session()
        self.session.headers.update({
            "Authorization": f"Basic {auth_b64}",
            "Content-Type": "application/json",
        })
        # Per-card caches: each key is the issue key. Populated lazily by
        # _get_issue/_get_raw_comments. Invalidated by write methods and
        # cleared by BaseRunner.process_card via clear_cache() once a card
        # is done. The comment cache stores the raw API list so both render
        # paths (full and for-prompt) share one fetch.
        self._issue_cache: dict[str, dict] = {}
        self._comments_cache: dict[str, list[dict]] = {}

    def _get_issue(self, issue_key: str) -> dict:
        """Fetch the full issue payload, served from cache when possible."""
        cached = self._issue_cache.get(issue_key)
        if cached is not None:
            return cached
        data = self._request("GET", f"issue/{issue_key}")
        self._issue_cache[issue_key] = data
        return data

    def _get_raw_comments(self, issue_key: str) -> list[dict]:
        """Fetch the raw comment list, served from cache when possible."""
        cached = self._comments_cache.get(issue_key)
        if cached is not None:
            return cached
        data = self._request("GET", f"issue/{issue_key}/comment")
        comments = data.get("comments", []) or []
        self._comments_cache[issue_key] = comments
        return comments

    def clear_cache(self, issue_key: str | None = None) -> None:
        """Clear cached issue/comments data.

        Pass an issue_key to clear just that entry; pass None to clear all.
        """
        if issue_key is None:
            self._issue_cache.clear()
            self._comments_cache.clear()
            return
        self._issue_cache.pop(issue_key, None)
        self._comments_cache.pop(issue_key, None)

    def _request(self, method: str, endpoint: str, **kwargs) -> dict:
        """Make a Jira API request with validation. Port of jira_curl()."""
        url = f"{self.base_url}/{endpoint.lstrip('/')}"
        try:
            resp = self.session.request(method, url, **kwargs)
        except requests.RequestException as e:
            log_error(f"Jira API request failed (network error): {e}")
            raise

        body = resp.text
        if resp.status_code >= 400 or (body and body[0] == "<"):
            log_error(f"Jira API error (HTTP {resp.status_code})")
            if body and body[0] == "<":
                log_error("Received HTML instead of JSON — check BOARD_DOMAIN, BOARD_EMAIL, and BOARD_API_TOKEN in .env")
            else:
                log_error(f"Response: {body[:200]}")
            raise requests.HTTPError(f"Jira API error (HTTP {resp.status_code})", response=resp)

        if not body:
            return {}
        return resp.json()

    def get_cards_in_status(self, status: str, max_count: int = 10, start_at: int = 0) -> list[str]:
        if not status:
            log_error("No status ID configured for this runner. Check RUNNER_*_FROM in .env.")
            return []
        data = self._request("POST", f"search/jql?startAt={start_at}", json={
            "jql": f"project={self.config.board_project_key} AND status={status} ORDER BY rank ASC",
            "maxResults": max_count,
        })
        return [str(issue["id"]) for issue in data.get("issues", [])]

    def get_card_key(self, issue_id: str) -> str:
        # Issue IDs (numeric) and issue keys (PROJ-N) hit the same endpoint.
        # We don't cache by id since the canonical cache key is the issue key
        # which we don't know yet — but warm the cache by key once we resolve it.
        data = self._request("GET", f"issue/{issue_id}")
        key = data["key"]
        self._issue_cache.setdefault(key, data)
        return key

    def get_card_title(self, issue_key: str) -> str:
        return self._get_issue(issue_key)["fields"]["summary"]

    def get_card_type(self, issue_key: str) -> str:
        return self._get_issue(issue_key)["fields"]["issuetype"]["name"]

    def get_card_description(self, issue_key: str) -> str:
        desc = self._get_issue(issue_key)["fields"].get("description")
        if not desc:
            return ""
        return adf_to_markdown(desc)

    def get_card_comments(self, issue_key: str, for_prompt: bool = False) -> str:
        comments = self._get_raw_comments(issue_key)
        if not comments:
            return "No comments"
        parts: list[str] = []
        for c in comments:
            body_text = adf_to_markdown(c.get("body"))
            if for_prompt and is_bot_comment(body_text):
                continue
            parts.append("---")
            author = c.get("author", {}).get("displayName", "Unknown")
            parts.append(f"Author: {author}")
            if not for_prompt:
                parts.append(f"Date: {c.get('created', '')}")
            parts.append(body_text)
        if not parts:
            return "No comments"
        return "\n".join(parts)

    def get_card_labels(self, issue_key: str) -> list[str]:
        # The default issue payload already contains ``fields.labels`` —
        # serve from the per-card cache so labels / priority / created
        # share a single network call when called as scoring signals.
        fields = self._get_issue(issue_key).get("fields") or {}
        labels = fields.get("labels") or []
        return [str(label) for label in labels]

    def get_card_priority(self, issue_key: str) -> str:
        fields = self._get_issue(issue_key).get("fields") or {}
        priority = fields.get("priority") or {}
        return str(priority.get("name", ""))

    def get_card_created_at(self, issue_key: str) -> str:
        fields = self._get_issue(issue_key).get("fields") or {}
        return str(fields.get("created", ""))

    def get_card_summary(self, issue_key: str) -> str:
        data = self._get_issue(issue_key)
        fields = data["fields"]
        return (
            f"Key: {data['key']}\n"
            f"Summary: {fields['summary']}\n"
            f"Status: {fields['status']['name']}\n"
            f"Type: {fields['issuetype']['name']}\n"
            f"Priority: {(fields.get('priority') or {}).get('name', 'None')}"
        )

    def update_description(self, issue_key: str, markdown: str) -> None:
        adf_doc = markdown_to_adf(markdown)
        self._request("PUT", f"issue/{issue_key}", json={
            "fields": {"description": adf_doc}
        })
        # Description changed — invalidate cached issue payload.
        self._issue_cache.pop(issue_key, None)

    def add_comment(self, issue_key: str, comment: str) -> None:
        self._request("POST", f"issue/{issue_key}/comment", json={
            "body": {
                "type": "doc", "version": 1,
                "content": [{"type": "paragraph", "content": [{"type": "text", "text": comment}]}]
            }
        })
        # New comment — invalidate cached comment thread.
        self._comments_cache.pop(issue_key, None)

    def transition(self, issue_key: str, transition_id: str) -> None:
        self._request("POST", f"issue/{issue_key}/transitions", json={
            "transition": {"id": transition_id}
        })
        # Status changed — invalidate cached issue payload.
        self._issue_cache.pop(issue_key, None)

    def get_card_status(self, issue_key: str) -> str:
        # The default issue payload includes status; serve from cache.
        status = self._get_issue(issue_key).get("fields", {}).get("status")
        if status:
            return f"{status['name']}|{status['id']}"
        return ""

    def get_card_links(self, issue_key: str) -> str:
        # The default issue payload includes issuelinks, parent, subtasks,
        # and labels — no need for a separate fields= call.
        fields = self._get_issue(issue_key).get("fields", {})
        lines = []

        # Issue links
        for link in fields.get("issuelinks", []):
            type_name = (link.get("type") or {}).get("name", "")
            if not re.search(r"block|depend", type_name, re.IGNORECASE):
                continue
            if link.get("inwardIssue"):
                i = link["inwardIssue"]
                s = (i.get("fields") or {}).get("status") or {}
                lines.append(f"blocks|inward|{i['key']}|{s.get('name', '')}|{s.get('id', '')}")
            if link.get("outwardIssue"):
                o = link["outwardIssue"]
                s = (o.get("fields") or {}).get("status") or {}
                lines.append(f"blocks|outward|{o['key']}|{s.get('name', '')}|{s.get('id', '')}")

        # Parent
        parent = fields.get("parent")
        if parent:
            s = (parent.get("fields") or {}).get("status") or {}
            lines.append(f"parent|inward|{parent['key']}|{s.get('name', '')}|{s.get('id', '')}")

        # Subtasks
        for sub in fields.get("subtasks", []):
            s = (sub.get("fields") or {}).get("status") or {}
            lines.append(f"subtask|outward|{sub['key']}|{s.get('name', '')}|{s.get('id', '')}")

        # Labels
        for label in fields.get("labels", []):
            if re.match(r"^depends-on:", label, re.IGNORECASE):
                dep_key = label.split(":")[1].strip()
                lines.append(f"label|inward|{dep_key}|Unknown|")
            elif re.match(r"^blocked$", label, re.IGNORECASE):
                lines.append("label|inward||Unknown|")

        return "\n".join(lines)

    def discover(self) -> str:
        parts = ["=== Statuses ==="]
        try:
            data = self._request("GET", f"project/{self.config.board_project_key}/statuses")
            seen = set()
            for issue_type in data:
                for s in issue_type.get("statuses", []):
                    if s["id"] not in seen:
                        seen.add(s["id"])
                        parts.append(f"{s['id']} - {s['name']}")
        except Exception as e:
            parts.append(f"Error fetching statuses: {e}")

        parts.append("")
        parts.append("=== Transitions (from first issue) ===")
        try:
            search = self._request("POST", "search/jql", json={
                "jql": f"project={self.config.board_project_key} ORDER BY rank ASC",
                "maxResults": 1,
            })
            issues = search.get("issues", [])
            if issues:
                first_key = issues[0]["key"]
                trans_data = self._request("GET", f"issue/{first_key}/transitions")
                for t in trans_data.get("transitions", []):
                    parts.append(f"{t['id']} - {t['name']} -> {t['to']['name']} (id: {t['to']['id']})")
            else:
                parts.append("No issues found. Create an issue first, then run discover again.")
        except Exception as e:
            parts.append(f"Error fetching transitions: {e}")

        return "\n".join(parts)
