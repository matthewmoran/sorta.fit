"""Sorta.Fit Linear adapter — port of adapters/linear.sh"""
import re

import requests

from sortafit.adapters.linear_auth import linear_auth_header
from sortafit.adapters.base import (
    BoardAdapter,
    canonical_issue_type,
    is_bot_comment,
    request_with_retry,
)
from sortafit.config import Config
from sortafit.utils import log_error

# Page size for every connection we read (issues, comments, labels) and a cap
# on follow-up pages so a misbehaving cursor cannot loop forever.
_PAGE_SIZE = 100
_MAX_PAGES = 50
_PAGE_INFO = "pageInfo { hasNextPage endCursor }"
_COMMENT_FIELDS = "body user { displayName } createdAt"
_LABEL_FIELDS = "name parent { name }"

# Label groups whose children name the issue type (Linear's label groups).
_TYPE_GROUP_NAMES = {"type", "types", "issue type", "issue types", "kind"}
# ``repo:frontend``, ``priority:high``, ``status:x``, ``area/api`` — routing
# and metadata labels, never an issue type.
_PREFIXED_LABEL_RE = re.compile(r"^[^\s:/]+\s*[:/]")

_LINKS_QUERY = (
    "query($id: String!) { issue(id: $id) { "
    "parent { identifier state { id name } } "
    f"children(first: {_PAGE_SIZE}) {{ nodes {{ identifier state {{ id name }} }} }} "
    f"relations(first: {_PAGE_SIZE}) {{ nodes {{ type relatedIssue {{ identifier state {{ id name }} }} }} }} "
    f"inverseRelations(first: {_PAGE_SIZE}) {{ nodes {{ type issue {{ identifier state {{ id name }} }} }} }} "
    "} }"
)


def _is_ratelimited(resp: requests.Response) -> bool:
    """Linear reports throttling as a GraphQL error with code RATELIMITED."""
    try:
        data = resp.json()
    except ValueError:
        return False
    errors = data.get("errors") if isinstance(data, dict) else None
    return any(
        ((err or {}).get("extensions") or {}).get("code") == "RATELIMITED"
        for err in errors or []
        if isinstance(err, dict)
    )


def _link_line(kind: str, direction: str, issue: dict | None) -> str | None:
    issue = issue or {}
    identifier = issue.get("identifier")
    if not identifier:
        return None
    state = issue.get("state") or {}
    return f"{kind}|{direction}|{identifier}|{state.get('name', '')}|{state.get('id', '')}"


class LinearAdapter(BoardAdapter):
    """Linear GraphQL API adapter."""

    def __init__(self, config: Config):
        self.config = config
        domain = config.board_domain or "api.linear.app"
        self.api_url = f"https://{domain}/graphql"
        self.session = requests.Session()
        self.session.headers.update({
            "Authorization": linear_auth_header(config.board_api_token),
            "Content-Type": "application/json",
        })
        # Per-card caches keyed by issue identifier (e.g. TEAM-42). The node
        # cache stores Linear issue node dicts (with comments/labels fully
        # paginated) so different getters share one fetch. Cleared by the
        # runner via clear_cache(); invalidated by write methods on that card.
        self._node_cache: dict[str, dict] = {}
        self._id_cache: dict[str, str] = {}
        self._links_cache: dict[str, str] = {}

    def clear_cache(self, issue_key: str | None = None) -> None:
        """Drop cached data for one card, or everything when issue_key is None."""
        if issue_key is None:
            self._node_cache.clear()
            self._id_cache.clear()
            self._links_cache.clear()
            return
        self._node_cache.pop(issue_key, None)
        self._id_cache.pop(issue_key, None)
        self._links_cache.pop(issue_key, None)

    def _graphql(self, query: str, variables: dict | None = None) -> dict:
        """Execute a GraphQL query. Port of linear_graphql().

        Applies the default timeout and retries throttling (HTTP 429/503 or
        a RATELIMITED GraphQL error). Raises ``requests.HTTPError`` for HTTP
        errors / HTML responses and ``RuntimeError`` for GraphQL errors.
        """
        payload = {"query": query, "variables": variables or {}}
        try:
            resp = request_with_retry(self.session, "POST", self.api_url, label="Linear",
                                      retry_on=_is_ratelimited, json=payload)
        except requests.RequestException as e:
            log_error(f"Linear API request failed (network error): {e}")
            raise

        body = resp.text
        is_html = bool(body) and body.lstrip()[:1] == "<"
        if resp.status_code >= 400 or is_html:
            log_error(f"Linear API error (HTTP {resp.status_code})")
            if is_html:
                log_error("Received HTML instead of JSON — check BOARD_API_TOKEN in .env")
                raise requests.HTTPError(
                    f"Linear API returned HTML instead of JSON (HTTP {resp.status_code})",
                    response=resp,
                )
            log_error(f"Response: {body[:200]}")
            detail = ""
            try:
                errors = resp.json().get("errors") or []
                if errors:
                    detail = f": {errors[0].get('message', '')}"
            except (ValueError, AttributeError):
                pass
            raise requests.HTTPError(
                f"Linear API error (HTTP {resp.status_code}){detail}", response=resp)

        data = resp.json()
        errors = data.get("errors", [])
        if errors:
            log_error(f"Linear GraphQL error: {errors[0].get('message', 'Unknown error')}")
            raise RuntimeError(f"GraphQL error: {errors[0].get('message')}")

        return data

    # Superset of fields used by every read getter. We always fetch this set
    # and cache the response so distinct getters share a single network call.
    # ``createdAt`` is the issue-level created timestamp consumed by the
    # priority card queue's age signal — kept distinct from the per-comment
    # ``createdAt`` nested under ``comments.nodes``. Connections ask for an
    # explicit page size (Linear's default is 50) and are followed to the end
    # by _complete_connections().
    _ISSUE_FIELDS = (
        "id identifier title description priorityLabel createdAt "
        "state { id name type } "
        f"labels(first: {_PAGE_SIZE}) {{ nodes {{ {_LABEL_FIELDS} }} {_PAGE_INFO} }} "
        f"comments(first: {_PAGE_SIZE}) {{ nodes {{ {_COMMENT_FIELDS} }} {_PAGE_INFO} }}"
    )

    def _store_node(self, issue_key: str, node: dict) -> dict:
        """Complete paginated connections and (re)place the node in the cache."""
        self._complete_connections(node)
        self._node_cache[issue_key] = node
        if node.get("id"):
            self._id_cache[issue_key] = node["id"]
        return node

    def _complete_connections(self, node: dict) -> None:
        """Fetch the remaining pages of comments/labels; sort comments by time."""
        issue_id = node.get("id")
        for field, fields in (("comments", _COMMENT_FIELDS), ("labels", _LABEL_FIELDS)):
            conn = node.get(field)
            if not isinstance(conn, dict):
                continue
            items = list(conn.get("nodes") or [])
            info = conn.get("pageInfo") or {}
            pages = 0
            while (issue_id and info.get("hasNextPage") and info.get("endCursor")
                   and pages < _MAX_PAGES):
                data = self._graphql(
                    f"query($id: String!, $after: String) {{ issue(id: $id) {{ "
                    f"{field}(first: {_PAGE_SIZE}, after: $after) {{ nodes {{ {fields} }} {_PAGE_INFO} }} "
                    f"}} }}",
                    {"id": issue_id, "after": info["endCursor"]},
                )
                page = ((data.get("data") or {}).get("issue") or {}).get(field) or {}
                items.extend(page.get("nodes") or [])
                info = page.get("pageInfo") or {}
                pages += 1
            if field == "comments" and all(isinstance(c, dict) and c.get("createdAt") for c in items):
                # Chronological, like the other adapters: PR-URL lookups read
                # the newest (last) one.
                items.sort(key=lambda c: c["createdAt"])
            node[field] = {"nodes": items}

    def _query_issue(self, issue_key: str, fields: str | None = None) -> dict | None:
        """Query a Linear issue by identifier; results cached per card.

        ``fields`` is accepted for backward compatibility but is ignored — we
        always request the superset so different getters share one fetch.
        """
        cached = self._node_cache.get(issue_key)
        if cached is not None:
            return cached

        num = int(issue_key.rsplit("-", 1)[-1])
        data = self._graphql(
            f"query($teamKey: String!, $num: Float!) {{ issues(filter: {{ team: {{ key: {{ eq: $teamKey }} }}, number: {{ eq: $num }} }}, first: 1) {{ nodes {{ {self._ISSUE_FIELDS} }} }} }}",
            {"teamKey": self.config.board_project_key, "num": float(num)},
        )
        nodes = ((data.get("data") or {}).get("issues") or {}).get("nodes") or []
        node = nodes[0] if nodes else None
        if node is not None:
            self._store_node(issue_key, node)
        return node

    def _resolve_id(self, issue_key: str) -> str:
        """Resolve an issue identifier to its internal UUID; raise if unknown."""
        cached_id = self._id_cache.get(issue_key)
        if cached_id:
            return cached_id
        node = self._query_issue(issue_key)
        if not node or not node.get("id"):
            raise RuntimeError(
                f"Could not resolve Linear issue {issue_key} in team "
                f"{self.config.board_project_key} — check the key and BOARD_PROJECT_KEY."
            )
        return node["id"]

    def _mutate(self, query: str, variables: dict, field: str, issue_key: str) -> None:
        """Run a mutation and raise unless Linear reports ``success: true``."""
        data = self._graphql(query, variables)
        result = (data.get("data") or {}).get(field) or {}
        if result.get("success") is not True:
            log_error(f"Linear {field} did not succeed for {issue_key}")
            raise RuntimeError(f"Linear {field} failed for {issue_key} (success={result.get('success')!r})")

    def get_cards_in_status(self, status: str, max_count: int = 10, start_at: int = 0) -> list[str]:
        if not status:
            log_error("No status ID configured for this runner. Check RUNNER_*_FROM in .env.")
            return []
        needed = max(start_at, 0) + max(max_count, 0)
        ids: list[str] = []
        cursor = None
        for _ in range(_MAX_PAGES):
            if len(ids) >= needed:
                break
            data = self._graphql(
                "query($teamKey: String!, $stateId: ID!, $first: Int!, $after: String) { "
                "issues(filter: { team: { key: { eq: $teamKey } }, state: { id: { eq: $stateId } } }, "
                f"first: $first, after: $after, orderBy: createdAt) {{ nodes {{ id }} {_PAGE_INFO} }} }}",
                {"teamKey": self.config.board_project_key, "stateId": status,
                 "first": min(needed - len(ids), _PAGE_SIZE), "after": cursor},
            )
            conn = (data.get("data") or {}).get("issues") or {}
            ids.extend(n["id"] for n in conn.get("nodes") or [] if n.get("id"))
            info = conn.get("pageInfo") or {}
            cursor = info.get("endCursor")
            if not info.get("hasNextPage") or not cursor:
                break
        return ids[start_at:needed]

    def get_card_key(self, issue_id: str) -> str:
        # Fetch the full field set so the following getters are served from
        # cache; a fresh fetch replaces any older cached copy.
        data = self._graphql(
            f"query($id: String!) {{ issue(id: $id) {{ {self._ISSUE_FIELDS} }} }}",
            {"id": issue_id},
        )
        node = (data.get("data") or {}).get("issue")
        if not node or not node.get("identifier"):
            raise RuntimeError(f"Linear issue {issue_id} not found")
        key = node["identifier"]
        self._store_node(key, node)
        return key

    def get_card_title(self, issue_key: str) -> str:
        node = self._query_issue(issue_key, "title")
        return node["title"] if node else ""

    @staticmethod
    def _issue_type(node: dict | None) -> str:
        """Pick the card's type from its labels.

        Linear has no issue types, so labels stand in. Preference order:
        a label inside a "Type" label group, a known type label (``Bug``,
        ``feature``, ``Improvement`` ... canonicalized), then the first plain
        label that is not routing/metadata (``repo:``, ``priority:``,
        ``status:``) or in another group. Falls back to "Issue".
        """
        labels = ((node or {}).get("labels") or {}).get("nodes") or []
        named = [
            (lbl.get("name") or "", ((lbl.get("parent") or {}).get("name") or "").strip().lower())
            for lbl in labels if isinstance(lbl, dict)
        ]
        for name, group in named:
            if name and group in _TYPE_GROUP_NAMES:
                return canonical_issue_type(name) or name
        for name, _ in named:
            canonical = canonical_issue_type(name)
            if canonical:
                return canonical
        for name, group in named:
            if name and not group and not _PREFIXED_LABEL_RE.match(name) and name.lower() != "blocked":
                return name
        return "Issue"

    def get_card_type(self, issue_key: str) -> str:
        return self._issue_type(self._query_issue(issue_key, "labels { nodes { name } }"))

    def get_card_description(self, issue_key: str) -> str:
        node = self._query_issue(issue_key, "description")
        return (node.get("description") or "") if node else ""

    def get_card_comments(self, issue_key: str, for_prompt: bool = False) -> str:
        node = self._query_issue(issue_key)
        if not node:
            return "No comments"
        comments = (node.get("comments") or {}).get("nodes", [])
        if not comments:
            return "No comments"
        parts: list[str] = []
        for c in comments:
            body = c.get("body", "") or ""
            if for_prompt and is_bot_comment(body):
                continue
            parts.append("---")
            author = (c.get("user") or {}).get("displayName", "Unknown")
            parts.append(f"Author: {author}")
            if not for_prompt:
                parts.append(f"Date: {c.get('createdAt', '')}")
            parts.append(body)
        if not parts:
            return "No comments"
        return "\n".join(parts)

    def get_card_labels(self, issue_key: str) -> list[str]:
        node = self._query_issue(issue_key, "labels { nodes { name } }")
        if not node:
            return []
        nodes = (node.get("labels") or {}).get("nodes") or []
        return [n["name"] for n in nodes if n.get("name")]

    def get_card_priority(self, issue_key: str) -> str:
        node = self._query_issue(issue_key, "priorityLabel")
        if not node:
            return ""
        return str(node.get("priorityLabel") or "")

    def get_card_created_at(self, issue_key: str) -> str:
        node = self._query_issue(issue_key, "createdAt")
        if not node:
            return ""
        return str(node.get("createdAt") or "")

    def get_card_status(self, issue_key: str) -> str:
        """Return ``"<state name>|<state id>"`` (state ids are the lane ids)."""
        node = self._query_issue(issue_key)
        state = (node or {}).get("state") or {}
        if state.get("id"):
            return f"{state.get('name', '')}|{state['id']}"
        return ""

    def get_card_links(self, issue_key: str) -> str:
        """Dependency links from Linear issue relations.

        ``X blocks this`` (an inverse ``blocks`` relation) is reported as
        ``blocks|inward``; ``this blocks X`` as ``blocks|outward``; the parent
        issue as ``parent|inward`` and sub-issues as ``subtask|outward``.
        Status ids are workflow state ids, matching ``DEPS_DONE_STATUSES``.
        """
        cached = self._links_cache.get(issue_key)
        if cached is not None:
            return cached
        try:
            issue_id = self._resolve_id(issue_key)
        except RuntimeError:
            return ""
        data = self._graphql(_LINKS_QUERY, {"id": issue_id})
        issue = (data.get("data") or {}).get("issue") or {}
        lines: list[str | None] = []
        for rel in (issue.get("inverseRelations") or {}).get("nodes") or []:
            if rel.get("type") == "blocks":
                lines.append(_link_line("blocks", "inward", rel.get("issue")))
        for rel in (issue.get("relations") or {}).get("nodes") or []:
            if rel.get("type") == "blocks":
                lines.append(_link_line("blocks", "outward", rel.get("relatedIssue")))
        lines.append(_link_line("parent", "inward", issue.get("parent")))
        for child in (issue.get("children") or {}).get("nodes") or []:
            lines.append(_link_line("subtask", "outward", child))
        result = "\n".join(line for line in lines if line)
        self._links_cache[issue_key] = result
        return result

    def get_card_summary(self, issue_key: str) -> str:
        node = self._query_issue(issue_key, "identifier title state { name } priorityLabel labels { nodes { name } }")
        if not node:
            return "Issue not found"
        return (
            f"Key: {node['identifier']}\n"
            f"Summary: {node['title']}\n"
            f"Status: {node['state']['name']}\n"
            f"Type: {self._issue_type(node)}\n"
            f"Priority: {node.get('priorityLabel') or 'None'}"
        )

    def update_description(self, issue_key: str, markdown: str) -> None:
        issue_id = self._resolve_id(issue_key)
        self._mutate(
            "mutation($id: String!, $desc: String!) { issueUpdate(id: $id, input: { description: $desc }) { success } }",
            {"id": issue_id, "desc": markdown}, "issueUpdate", issue_key,
        )
        # Description changed — drop cached node.
        self._node_cache.pop(issue_key, None)

    def add_comment(self, issue_key: str, comment: str) -> None:
        issue_id = self._resolve_id(issue_key)
        self._mutate(
            "mutation($issueId: String!, $body: String!) { commentCreate(input: { issueId: $issueId, body: $body }) { success } }",
            {"issueId": issue_id, "body": comment}, "commentCreate", issue_key,
        )
        # Comments changed — drop cached node so next read re-fetches.
        self._node_cache.pop(issue_key, None)

    def transition(self, issue_key: str, transition_id: str,
                   target_status: str | None = None) -> None:
        """Move the issue to workflow state ``transition_id`` (a state UUID).

        Linear allows direct state changes, so ``target_status`` is ignored.
        """
        issue_id = self._resolve_id(issue_key)
        self._mutate(
            "mutation($id: String!, $stateId: String!) { issueUpdate(id: $id, input: { stateId: $stateId }) { success } }",
            {"id": issue_id, "stateId": transition_id}, "issueUpdate", issue_key,
        )
        # State changed — drop cached node.
        self._node_cache.pop(issue_key, None)

    def discover(self) -> str:
        parts = ["=== Statuses (Workflow States) ==="]
        try:
            data = self._graphql(
                "query($teamKey: String!) { teams(filter: { key: { eq: $teamKey } }) { nodes { states { nodes { id name type } } } } }",
                {"teamKey": self.config.board_project_key},
            )
            teams = data.get("data", {}).get("teams", {}).get("nodes", [])
            if not teams:
                parts.append("Team not found. Check BOARD_PROJECT_KEY.")
            else:
                for s in teams[0].get("states", {}).get("nodes", []):
                    safe = re.sub(r"[^a-zA-Z0-9_]", "_", s["id"])
                    parts.append(f"{s['id']} - {s['name']} ({s['type']})")
                    parts.append(f'  Config key: STATUS_{safe}="{s["name"]}"')
                    parts.append(f"  Transition: TRANSITION_TO_{safe}={s['id']}")
        except Exception as e:
            parts.append(f"Error: {e}")

        parts.extend(["", "=== Transitions ===",
            "Linear allows direct state-to-state transitions.",
            "Use the config keys above. The TRANSITION_TO value is the real UUID (with hyphens).",
            "RUNNER_*_FROM and RUNNER_*_TO in .env use the real UUID."])
        return "\n".join(parts)
