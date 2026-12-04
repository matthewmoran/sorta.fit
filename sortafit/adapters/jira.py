"""Sorta.Fit Jira Cloud adapter — port of adapters/jira.sh"""
import base64
import json
import re

import requests

from sortafit.adapters.base import BoardAdapter, is_bot_comment, request_with_retry
from sortafit.adapters.jira_adf import adf_to_markdown, markdown_to_adf
from sortafit.config import Config
from sortafit.utils import log_error, log_info, log_warn

# Jira rejects comment bodies longer than 32,767 characters. The serialized
# ADF is always at least as long as the text it carries, so measuring the
# JSON keeps the check conservative whichever way Jira counts.
JIRA_COMMENT_LIMIT = 32_767

# /search/jql paging. Pages are fetched until start_at + max_count ids are
# collected; the page cap guards against a server that never says isLast.
_SEARCH_PAGE_SIZE = 100
_MAX_SEARCH_PAGES = 50

# discover() probes one issue per status; cap the number of probes.
_DISCOVER_MAX_STATUSES = 40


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
        # cleared by the runner via clear_cache(). The comment cache stores
        # the raw API list so both render paths (full and for-prompt) share
        # one fetch.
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
        """Make a Jira API request with validation. Port of jira_curl().

        Applies the default timeout and retries throttling (429/503) via
        ``request_with_retry``; raises ``requests.HTTPError`` for HTTP errors
        and HTML (login page) responses.
        """
        url = f"{self.base_url}/{endpoint.lstrip('/')}"
        try:
            resp = request_with_retry(self.session, method, url, label="Jira", **kwargs)
        except requests.RequestException as e:
            log_error(f"Jira API request failed (network error): {e}")
            raise

        body = resp.text
        is_html = bool(body) and body.lstrip()[:1] == "<"
        if resp.status_code >= 400 or is_html:
            log_error(f"Jira API error (HTTP {resp.status_code})")
            if is_html:
                log_error("Received HTML instead of JSON — check BOARD_DOMAIN, BOARD_EMAIL, and BOARD_API_TOKEN in .env")
                raise requests.HTTPError(
                    f"Jira API returned HTML instead of JSON (HTTP {resp.status_code})",
                    response=resp,
                )
            log_error(f"Response: {body[:200]}")
            raise requests.HTTPError(f"Jira API error (HTTP {resp.status_code})", response=resp)

        if not body:
            return {}
        return resp.json()

    def get_cards_in_status(self, status: str, max_count: int = 10, start_at: int = 0) -> list[str]:
        """Return issue ids ``start_at .. start_at + max_count`` in ``status``.

        ``POST /search/jql`` ignores ``startAt`` and pages only through
        ``nextPageToken``/``isLast``, so we follow tokens until enough ids
        are collected and slice locally.
        """
        if not status:
            log_error("No status ID configured for this runner. Check RUNNER_*_FROM in .env.")
            return []
        needed = max(start_at, 0) + max(max_count, 0)
        if needed <= 0:
            return []
        jql = f"project={self.config.board_project_key} AND status={status} ORDER BY rank ASC"
        page_size = min(needed, _SEARCH_PAGE_SIZE)
        ids: list[str] = []
        seen_ids: set[str] = set()
        seen_tokens: set[str] = set()
        token: str | None = None
        for _ in range(_MAX_SEARCH_PAGES):
            payload: dict = {"jql": jql, "maxResults": page_size}
            if token:
                payload["nextPageToken"] = token
            data = self._request("POST", "search/jql", json=payload)
            issues = data.get("issues") or []
            for issue in issues:
                issue_id = str(issue.get("id", ""))
                if issue_id and issue_id not in seen_ids:
                    seen_ids.add(issue_id)
                    ids.append(issue_id)
            token = data.get("nextPageToken")
            if (len(ids) >= needed or not issues or not token
                    or data.get("isLast") is True or token in seen_tokens):
                break
            seen_tokens.add(token)
        return ids[start_at:needed]

    def get_card_key(self, issue_id: str) -> str:
        # Issue IDs (numeric) and issue keys (PROJ-N) hit the same endpoint.
        # The fetch is fresh, so it replaces whatever is cached under the key
        # (an older copy may have been cached by a dependency lookup).
        data = self._request("GET", f"issue/{issue_id}")
        key = data["key"]
        self._issue_cache[key] = data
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
        """Post ``comment`` (markdown) as a rich ADF comment.

        Comments over Jira's size limit are truncated with a visible note
        rather than rejected.
        """
        self._request("POST", f"issue/{issue_key}/comment", json={
            "body": _comment_adf(comment or ""),
        })
        # New comment — invalidate cached comment thread.
        self._comments_cache.pop(issue_key, None)

    def transition(self, issue_key: str, transition_id: str,
                   target_status: str | None = None) -> None:
        """Move ``issue_key`` with ``transition_id`` toward ``target_status``.

        Jira transition IDs belong to a workflow and source status, so the
        configured ``TRANSITION_TO_<status>`` id can be invalid — or lead
        somewhere else — for a card in another workflow/status. When the
        target status is known (passed in, or reverse-mapped from the
        adapter config), the card's available transitions are listed and the
        one whose ``to.id`` is the target is used. Raises RuntimeError if no
        transition reaches the target; a card already in the target status
        is left alone.
        """
        target = str(target_status) if target_status else self._target_status_for(transition_id)
        chosen = str(transition_id)
        if target:
            try:
                available = self._request(
                    "GET", f"issue/{issue_key}/transitions").get("transitions") or []
            except requests.RequestException as e:
                log_warn(f"Could not list transitions for {issue_key} ({e}); "
                         f"trying configured transition {transition_id}.")
                available = None
            if available is not None:
                reaching = [str(t.get("id")) for t in available
                            if str((t.get("to") or {}).get("id", "")) == target]
                if reaching:
                    if chosen not in reaching:
                        log_info(f"Transition {transition_id} does not move {issue_key} to status "
                                 f"{target} from its current status; using transition {reaching[0]}.")
                        chosen = reaching[0]
                else:
                    if self._fresh_status_id(issue_key) == target:
                        log_info(f"{issue_key} is already in status {target}; no transition needed.")
                        return
                    options = ", ".join(
                        f"{t.get('id')} -> {(t.get('to') or {}).get('name', '?')} "
                        f"({(t.get('to') or {}).get('id', '?')})"
                        for t in available
                    ) or "none"
                    raise RuntimeError(
                        f"No Jira transition moves {issue_key} to status {target} from its current "
                        f"status (configured transition {transition_id}; available: {options}). "
                        f"Check TRANSITION_TO_{target} and the issue's workflow."
                    )
        try:
            self._request("POST", f"issue/{issue_key}/transitions", json={
                "transition": {"id": chosen}
            })
        finally:
            # Status (maybe) changed — invalidate cached issue payload.
            self._issue_cache.pop(issue_key, None)

    def _target_status_for(self, transition_id: str) -> str | None:
        """Reverse-map a transition id to the status id it is configured for."""
        prefix = "TRANSITION_TO_"
        targets = {
            key[len(prefix):]
            for key, value in (self.config.adapter_transitions or {}).items()
            if key.startswith(prefix) and str(value).strip() == str(transition_id).strip()
        }
        return targets.pop() if len(targets) == 1 else None

    def _fresh_status_id(self, issue_key: str) -> str:
        try:
            data = self._request("GET", f"issue/{issue_key}")
        except requests.RequestException:
            return ""
        self._issue_cache[issue_key] = data
        return str(((data.get("fields") or {}).get("status") or {}).get("id", ""))

    def get_card_status(self, issue_key: str) -> str:
        # The default issue payload includes status; serve from cache.
        status = self._get_issue(issue_key).get("fields", {}).get("status")
        if status:
            return f"{status['name']}|{status['id']}"
        return ""

    def get_card_links(self, issue_key: str) -> str:
        # The default issue payload includes issuelinks, parent, subtasks,
        # and labels — no need for a separate fields= call.
        fields = self._get_issue(issue_key).get("fields") or {}
        lines = []

        # Issue links
        for link in fields.get("issuelinks") or []:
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
        for sub in fields.get("subtasks") or []:
            s = (sub.get("fields") or {}).get("status") or {}
            lines.append(f"subtask|outward|{sub['key']}|{s.get('name', '')}|{s.get('id', '')}")

        # Labels
        for label in fields.get("labels") or []:
            if re.match(r"^depends-on:", label, re.IGNORECASE):
                dep_key = label.split(":")[1].strip()
                lines.append(f"label|inward|{dep_key}|Unknown|")
            elif re.match(r"^blocked$", label, re.IGNORECASE):
                lines.append("label|inward||Unknown|")

        return "\n".join(lines)

    def discover(self) -> str:
        """List statuses and the transitions available from each status.

        ``/search/jql`` returns issue ids only, so transitions are listed via
        ``/issue/{id}/transitions`` (which accepts ids). One issue is probed
        per status, because transitions depend on the source status.
        """
        project = self.config.board_project_key
        parts = ["=== Statuses ==="]
        statuses: list[tuple[str, str]] = []
        try:
            data = self._request("GET", f"project/{project}/statuses")
            seen = set()
            for issue_type in data or []:
                for s in issue_type.get("statuses", []):
                    sid = str(s["id"])
                    if sid not in seen:
                        seen.add(sid)
                        statuses.append((sid, s["name"]))
                        parts.append(f"{sid} - {s['name']}")
        except Exception as e:
            parts.append(f"Error fetching statuses: {e}")

        parts.append("")
        parts.append("=== Transitions (probed from one issue in each status) ===")
        # target status id -> transition ids that reach it (first one wins)
        reaching: dict[str, list[str]] = {}

        def record(transitions: list[dict]) -> None:
            for t in transitions:
                to = t.get("to") or {}
                parts.append(f"  {t['id']} - {t['name']} -> {to.get('name', '?')} "
                             f"(id: {to.get('id', '?')})")
                ids = reaching.setdefault(str(to.get("id", "")), [])
                if str(t["id"]) not in ids:
                    ids.append(str(t["id"]))

        if statuses:
            for sid, sname in statuses[:_DISCOVER_MAX_STATUSES]:
                try:
                    search = self._request("POST", "search/jql", json={
                        "jql": f"project={project} AND status={sid} ORDER BY rank ASC",
                        "maxResults": 1,
                    })
                    issues = search.get("issues") or []
                    if not issues:
                        parts.append(f"From {sname} ({sid}): No issues in {sname} to probe.")
                        continue
                    issue_id = issues[0]["id"]
                    trans = self._request("GET", f"issue/{issue_id}/transitions")
                    parts.append(f"From {sname} ({sid}), probed issue {issue_id}:")
                    record(trans.get("transitions") or [])
                except Exception as e:
                    parts.append(f"From {sname} ({sid}): Error fetching transitions: {e}")
            if len(statuses) > _DISCOVER_MAX_STATUSES:
                parts.append(f"(Only the first {_DISCOVER_MAX_STATUSES} statuses were probed.)")
        else:
            try:
                search = self._request("POST", "search/jql", json={
                    "jql": f"project={project} ORDER BY rank ASC",
                    "maxResults": 1,
                })
                issues = search.get("issues") or []
                if issues:
                    issue_id = issues[0]["id"]
                    trans = self._request("GET", f"issue/{issue_id}/transitions")
                    parts.append(f"Probed issue {issue_id}:")
                    record(trans.get("transitions") or [])
                else:
                    parts.append("No issues found. Create an issue first, then run discover again.")
            except Exception as e:
                parts.append(f"Error fetching transitions: {e}")

        parts.append("")
        parts.append("=== Suggested adapter config ===")
        for sid, sname in statuses:
            parts.append(f'STATUS_{_safe(sid)}="{sname}"')
        for to_id, ids in reaching.items():
            if to_id:
                parts.append(f"TRANSITION_TO_{_safe(to_id)}={ids[0]}")
        if any(len(ids) > 1 for ids in reaching.values()):
            parts.append("# Some statuses are reached by different transition IDs depending on the")
            parts.append("# source status; the adapter picks the right one at runtime by target status.")
        return "\n".join(parts)


def _safe(value: str) -> str:
    return re.sub(r"[^a-zA-Z0-9_]", "_", value)


def _adf_size(adf: dict) -> int:
    return len(json.dumps(adf, ensure_ascii=False))


def _comment_adf(markdown: str) -> dict:
    """Convert a comment to ADF, truncating it to fit Jira's size limit."""
    adf = markdown_to_adf(markdown)
    size = _adf_size(adf)
    if size <= JIRA_COMMENT_LIMIT:
        return adf
    keep = len(markdown)
    for _ in range(10):
        keep = max(0, int(keep * (JIRA_COMMENT_LIMIT * 0.9) / size))
        kept = markdown[:keep].rstrip()
        if len(re.findall(r"^\s*(?:```|~~~)", kept, re.MULTILINE)) % 2:
            kept += "\n```"  # close a code fence cut in half
        omitted = len(markdown) - keep
        note = (f"\n\n*[Comment truncated by Sorta.Fit: {omitted:,} characters omitted to fit "
                f"Jira's {JIRA_COMMENT_LIMIT:,}-character comment limit.]*")
        adf = markdown_to_adf(kept + note)
        size = _adf_size(adf)
        if size <= JIRA_COMMENT_LIMIT:
            log_warn(f"Comment exceeded Jira's size limit; truncated ({omitted:,} characters omitted).")
            return adf
    text = markdown[: JIRA_COMMENT_LIMIT // 4] + " [truncated by Sorta.Fit]"
    return {"type": "doc", "version": 1,
            "content": [{"type": "paragraph", "content": [{"type": "text", "text": text}]}]}
