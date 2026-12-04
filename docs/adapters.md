# Sorta.Fit -- Adapters

An adapter connects Sorta.Fit to an issue board. It is a Python class that implements the `BoardAdapter` abstract base class in `sortafit/adapters/base.py`. Runners never call a board API themselves: they call adapter methods such as `get_cards_in_status()`, `get_card_comments()` and `transition()`, so every runner works the same on every board.

This page is for developers: the interface, its return formats, how adapters are loaded and configured, and how to write a new one. For setting up a board as a user, see [Board Adapters](features/board-adapters.md).

| `BOARD_ADAPTER` | Class | Module | Board API |
|---|---|---|---|
| `jira` | `JiraAdapter` | `sortafit/adapters/jira.py` (ADF conversion in `jira_adf.py`) | Jira Cloud REST API v3 |
| `linear` | `LinearAdapter` | `sortafit/adapters/linear.py` | Linear GraphQL API |
| `github-issues` | `GitHubIssuesAdapter` | `sortafit/adapters/github_issues.py` | GitHub REST API, through `gh api` or plain HTTPS |

The `adapters/` directory at the repo root holds the per-board config files (`<board>.config.sh` and their `.example` templates). The `adapters/jira.sh`, `linear.sh` and `github-issues.sh` scripts there are left over from the bash implementation; the Python runtime does not load them.

---

## How an adapter is loaded

1. `load_config()` (`sortafit/config.py`) reads `BOARD_ADAPTER` from `.env` and rejects anything other than `jira`, `linear` or `github-issues`.
2. It parses `adapters/<BOARD_ADAPTER>.config.sh` with `load_adapter_config()` (`sortafit/adapters/config_loader.py`) into two dicts on the config: `config.adapter_statuses` (`{"STATUS_10000": "To Do", ...}`) and `config.adapter_transitions` (`{"TRANSITION_TO_10070": "5", ...}`). A missing file gives two empty dicts.
3. `create_adapter(config)` (`sortafit/loop.py`) looks the name up in `ADAPTER_REGISTRY` (`sortafit/adapters/__init__.py`), which maps it to a `(module path, class name)` pair, imports the module, and calls `cls(config)`.

The loop creates the adapter once, before the first cycle. The same instance serves every runner and every cycle until the process exits, which is why adapters need [`clear_cache()`](#caching-and-clear_cache).

---

## Identifiers

Four kinds of ID pass through the interface:

| | Issue ID | Issue key | Status ID (lanes) | Transition ID |
|---|---|---|---|---|
| Returned by / used in | `get_cards_in_status()` | everything else | `RUNNER_*_FROM`, `RUNNER_*_TO`, `DEPS_DONE_STATUSES` | value of `TRANSITION_TO_<status id>` |
| Jira | numeric issue id (`10234`) | `PROJ-42` | numeric status id (`10070`) | numeric workflow transition id (`5`) |
| Linear | issue UUID | `ENG-42` | workflow state UUID | the target state UUID |
| GitHub Issues | issue number (`42`) | `GH-42` | status label (`status:refined`) | the target status label |

Runners pass issue IDs only to `get_card_key()`; every other method takes the key.

---

## The BoardAdapter interface

Signatures are exact. Abstract methods must be implemented; the others have defaults in `BoardAdapter`.

| Method | Abstract | Returns |
|---|---|---|
| `get_cards_in_status(self, status: str, max_count: int = 10, start_at: int = 0) -> list[str]` | yes | Issue IDs in the lane, in board order |
| `get_card_key(self, issue_id: str) -> str` | yes | The issue key |
| `get_card_title(self, issue_key: str) -> str` | yes | Title / summary |
| `get_card_type(self, issue_key: str) -> str` | yes | Issue type, e.g. `Bug`, `Story`, `Feature`; `Issue` when there is none |
| `get_card_description(self, issue_key: str) -> str` | yes | Description as markdown; `""` when empty |
| `get_card_comments(self, issue_key: str, for_prompt: bool = False) -> str` | yes | The comment thread, framed as below |
| `get_card_labels(self, issue_key: str) -> list[str]` | yes | Label names; `[]` when there are none |
| `update_description(self, issue_key: str, markdown: str) -> None` | yes | Replaces the description; raises on failure |
| `add_comment(self, issue_key: str, comment: str) -> None` | yes | Adds a markdown comment; raises on failure |
| `transition(self, issue_key: str, transition_id: str, target_status: str \| None = None) -> None` | yes | Moves the card; raises if it could not be moved |
| `discover(self) -> str` | yes | Human-readable statuses and transitions for setup |
| `get_card_status(self, issue_key: str) -> str` | no (default `""`) | `"<status name>\|<status id>"` |
| `get_card_links(self, issue_key: str) -> str` | no (default `""`) | Dependency links, one pipe-delimited line each |
| `get_card_priority(self, issue_key: str) -> str` | no (default `""`) | The board's priority value |
| `get_card_created_at(self, issue_key: str) -> str` | no (default `""`) | Creation time as ISO-8601 |
| `get_card_summary(self, issue_key: str) -> str` | no | `Key:` / `Summary:` lines (the built-in adapters add `Status:`, `Type:`, `Priority:`); not used by the built-in runners |
| `clear_cache(self, issue_key: str \| None = None) -> None` | no (default no-op) | Drops cached data for one card, or for everything |

Reads may raise; runners catch the exception and skip the card. Writes (`update_description`, `add_comment`, `transition`) must raise when the board rejects them, so the runner records a failure instead of reporting a move that did not happen.

### `get_cards_in_status`

Returns the IDs at positions `start_at` to `start_at + max_count - 1` of the lane. `BaseRunner` uses `start_at` to page past batches in which no card succeeded. Keep the order stable between calls (the built-in adapters sort by rank or creation date) so paging does not skip or repeat cards.

When `status` is empty, log `No status ID configured for this runner. Check RUNNER_*_FROM in .env.` and return `[]`, as the built-in adapters do.

### `get_card_comments`

The thread is plain text, oldest comment first. Each comment is a bare `---` line, an `Author:` line, a `Date:` line and the body (markdown):

```
---
Author: Jane Doe
Date: 2026-01-15T10:30:00.000+0000
Can we export as CSV too?
---
Author: Sorta.Fit Bot
Date: 2026-01-15T11:02:41.000+0000
Card refined by Sorta.Fit on 2026-01-15 11:02. Review and move to Agent lane when ready.
---
Author: Jane Doe
Date: 2026-01-16T09:12:00.000+0000
--- CSV only, no XLSX
```

- The `Date:` value is whatever the board returns.
- With `for_prompt=True` the `Date:` lines are left out, and comments for which `is_bot_comment(body)` (in `sortafit/adapters/base.py`) is true are dropped. Those are Sorta.Fit's own bookkeeping comments, recognized by their first characters (`Sorta.Fit`, `Card refined by Sorta.Fit`, `PR opened:` and the others in `_BOT_COMMENT_PREFIXES`).
- With no comments (or none left after filtering), return the string `No comments`.

Other code depends on this framing. `split_comments()` in `sortafit/comment_thread.py` and `is_deterministically_blocked()` in `sortafit/runner_lib.py` split the thread at a line that is exactly `---` followed by a line starting with `Author: `. The "already done", bounce and deterministic-failure checks and `extract_pr_url()` all read the newest comment from the end of the thread, so the order must be oldest first.

### `transition`

`runner_transition()` in `sortafit/runner_lib.py` builds the call: it turns the runner's target status into `TRANSITION_TO_<sanitized status id>`, reads the transition ID from `config.adapter_transitions`, and calls `adapter.transition(issue_key, transition_id, target_status=<raw status id>)`. Adapters whose transition ID already names the target (Linear, GitHub Issues) can ignore `target_status`. Jira uses it to pick a transition that is valid from the card's current status. Raise when the card could not be moved; `runner_transition()` then logs a `card_transition_failed` event and the card counts as failed.

### `get_card_status` and `get_card_links`

Both feed [dependency detection](features/dependency-detection.md) (`sortafit/deps.py`).

`get_card_status()` returns `"<status name>|<status id>"`, where the ID uses the same identifiers as `RUNNER_*_FROM` and `DEPS_DONE_STATUSES`; `""` means unknown.

`get_card_links()` returns one line per link:

```
<type>|<direction>|<linked key>|<status name>|<status id>
```

| Field | Values |
|---|---|
| `type` | `blocks`, `parent`, `subtask` or `label` |
| `direction` | `inward`: the linked card blocks this one; `outward`: this card blocks it |
| `linked key` | Issue key of the other card (may be empty for a `label` line) |
| `status name`, `status id` | The other card's status; an empty ID counts as not done |

`sortafit/deps.py` ignores lines with fewer than five fields, outward `blocks` lines and `subtask` lines, and `parent` lines unless `DEPS_CHECK_PARENTS=true`. For `label` lines it looks the linked card's status up with `get_card_status()`. A linked key whose prefix differs from `BOARD_PROJECT_KEY` is treated as cross-project and does not block (the check special-cases `GH-` keys for GitHub Issues). An adapter that returns `""` never blocks anything.

### `get_card_labels`, `get_card_priority`, `get_card_created_at`

Labels drive [multi-repo routing](features/multi-repo-routing.md) (`repo:<key>` labels) and, with priority and creation time, the [priority queue](features/parallel-queue.md). Return `[]` or `""` rather than `None` when the board has no value.

### `discover`

Returns text listing the board's statuses and transitions, ideally with ready-to-paste `STATUS_<id>=` and `TRANSITION_TO_<id>=` lines. See [Discovery](#discovery).

### Caching and `clear_cache`

All three built-in adapters cache each card's payload (and comment list) per issue key, so the title, type, description, labels and status of one card cost one request. The contract:

- `clear_cache()` with no argument drops everything, including cards cached as a side effect (for example during dependency lookups). `BaseRunner.run()` calls it at the start of every runner run.
- `clear_cache(issue_key)` drops one card. `BaseRunner` calls it after each card. Runners also call it before re-reading a description they are about to overwrite (`fresh_description()` in `sortafit/runners/architect.py`).
- Write methods invalidate the cache of the card they changed.
- `get_card_key()` fetches fresh data and may store it under the key, which warms the cache for the calls that follow.

When `MAX_CONCURRENT_CARDS` is above 1, worker threads call the adapter for different cards at the same time. Keep cached data keyed by card.

---

## Request timeouts and retry

Use `request_with_retry()` from `sortafit/adapters/base.py` for every HTTP call:

```python
request_with_retry(session, method, url, *, label, max_retries=3, retry_on=None, **kwargs) -> requests.Response
```

- Sets `timeout=DEFAULT_TIMEOUT`, which is `(10, 60)` seconds (connect, read), unless you pass one. Without a timeout a hung connection would block the polling loop and hold `.automation.lock`.
- Retries HTTP 429 and 503, and 403 when it is a rate limit (it carries `Retry-After` or `x-ratelimit-remaining: 0`). A plain 403 is a permissions error and is not retried.
- Waits as long as `Retry-After` (seconds or an HTTP date) or `x-ratelimit-reset` asks, capped at `MAX_RETRY_WAIT` (60 seconds) per wait. If the server asks for a single wait longer than `MAX_RETRIES * MAX_RETRY_WAIT` (180 seconds), it gives up at once. Without such a header it backs off 1, 2, then 4 seconds.
- `retry_on` is an extra check for throttling the status code does not show. Linear passes one that detects a `RATELIMITED` GraphQL error.
- Network errors are not retried (a timed-out POST may already have been applied, and retrying could post a comment twice). They propagate to the caller.
- Returns the last response whatever its status. Your adapter checks the status itself.

Each built-in adapter wraps it in a helper (`JiraAdapter._request()`, `LinearAdapter._graphql()`, `GitHubIssuesAdapter._api_http()`) that raises `requests.HTTPError` for HTTP 400 and above and for HTML responses (a login or error page instead of JSON), with a log line that names the setting to check.

The GitHub Issues adapter's `gh api` path cannot use `requests`: it runs `gh` with a 90-second timeout (`GH_API_TIMEOUT`), retries when stderr mentions HTTP 429, 503 or a rate limit (waiting 5, 20, then 60 seconds), and raises `RuntimeError` on any other failure.

Tests patch `sortafit.adapters.base._sleep` so retries do not slow the suite down.

---

## Adapter config files

Each board has one config file, `adapters/<BOARD_ADAPTER>.config.sh`, that maps the board's status IDs to names and transitions. The setup wizard writes it; you can also copy `adapters/<board>.config.sh.example` and edit it. It is read once, at startup: restart the loop after changing it.

```bash
# Status ID -> display name
STATUS_10000="To Do"
STATUS_10070="Refined"

# How to move a card TO each status: TRANSITION_TO_<status id>=<transition id>
TRANSITION_TO_10070=5
export TRANSITION_TO_10000=11   # 'export' and inline comments are fine
```

The file is not executed. `sortafit/adapters/config_loader.py` parses it with the same parser it uses for `.env`:

- blank lines and lines starting with `#` are skipped;
- an `export ` prefix is allowed;
- values may be in `"double"` or `'single'` quotes (the outer pair is removed);
- an inline ` # comment` is ignored when the `#` follows whitespace (`a#b` stays literal) or comes after a closing quote;
- CRLF line endings and a UTF-8 BOM are accepted;
- a later duplicate key wins;
- only `STATUS_*` and `TRANSITION_TO_*` keys are kept.

The part of each key after `STATUS_` or `TRANSITION_TO_` is the status ID with every character outside `[A-Za-z0-9_]` replaced by `_`. Values keep the real IDs. So for Linear and GitHub Issues:

```bash
STATUS_f2b1c3d4_5678_9abc_def0_1234567890ab="Todo"
TRANSITION_TO_f2b1c3d4_5678_9abc_def0_1234567890ab=f2b1c3d4-5678-9abc-def0-1234567890ab

STATUS_status_in_progress="In Progress"
TRANSITION_TO_status_in_progress=status:in-progress
```

Lane settings in `.env` (`RUNNER_*_FROM`, `RUNNER_*_TO`, `DEPS_DONE_STATUSES`) always use the real IDs. `runner_transition()` sanitizes the target lane ID itself when it looks up `TRANSITION_TO_<id>`.

`TRANSITION_TO_*` entries are what move cards: a lane without one is processed but cards stay put (with a warning). `STATUS_*` entries are display names for the setup wizard and dashboard, and the GitHub Issues adapter uses them for status names; cards are queried by the IDs in `RUNNER_*_FROM`, not through these entries. If the file is missing, cards are processed but never moved, and `python -m sortafit --validate` reports `Adapter config not found`.

---

## Discovery

`discover()` returns the statuses and transitions for the configured project. Run it from the terminal once `.env` has the board settings:

```bash
python -c "from sortafit.config import load_config; from sortafit.loop import create_adapter; print(create_adapter(load_config()).discover())"
```

| Adapter | What `discover()` prints |
|---|---|
| Jira | The project's statuses (`GET /project/<KEY>/statuses`); then, for each status (up to 40), the transitions available from one issue in that status; then a "Suggested adapter config" block with `STATUS_` and `TRANSITION_TO_` lines |
| Linear | Every workflow state of the team, with its `Config key: STATUS_...` and `Transition: TRANSITION_TO_...` lines |
| GitHub Issues | Every `status:` label, with config lines; the label's description is used as the display name. Without `status:` labels it lists all labels and says to create them |

Jira only reports transitions from existing issues. A status that no current issue can move into is missing from the output until an issue can reach it.

The setup wizard (`python setup_wizard.py`, port 3456) has its own implementation in its **Connect Board** step: **Test Connection** and then **Discover Board** call the board APIs from `_handle_test_connection()` and `_handle_discover_board()` in `sortafit/setup/server.py`, not through the adapter classes. When you save, the wizard writes `adapters/<adapter>.config.sh` (replacing the file) with the sanitized keys. For Jira it warns about statuses it could not find a transition into.

---

## Supported adapters

All three apply a timeout to every request and retry throttled requests as described in [Request timeouts and retry](#request-timeouts-and-retry). Lists are read at most 100 items per page, up to 50 pages.

### Jira (`jira`)

- **Auth:** HTTP Basic with `BOARD_EMAIL:BOARD_API_TOKEN`. Base URL `https://<BOARD_DOMAIN>/rest/api/3` (Jira Cloud).
- **Cards in a lane:** `POST /search/jql` with `project=<BOARD_PROJECT_KEY> AND status=<status id> ORDER BY rank ASC`. The endpoint ignores `startAt` and pages with `nextPageToken`, so the adapter collects `start_at + max_count` IDs and slices locally.
- **Card data:** one cached `GET /issue/<key>` serves title, type (`issuetype.name`), description, labels, priority (`priority.name`), creation time, status and links.
- **Rich text:** descriptions and comments are Atlassian Document Format. `sortafit/adapters/jira_adf.py` converts ADF to markdown on read (`adf_to_markdown`) and markdown to ADF on write (`markdown_to_adf`). Headings, nested lists, tables, code blocks, links, mentions and task items survive the round trip; attachments read as `![name](attachment:<id>)` and are rebuilt on write.
- **Comment size:** a comment over Jira's 32,767-character limit is truncated with a visible note instead of being rejected.
- **Links:** issue links whose link type name contains "block" or "depend" (`blocks|inward` or `blocks|outward`), the parent (`parent|inward`), subtasks (`subtask|outward`), a `depends-on:<KEY>` label (`label|inward|<KEY>|Unknown|`) and a `blocked` label (`label|inward||Unknown|`).
- **Transitions:** Jira transition IDs belong to a workflow and a source status. `transition()` lists the card's available transitions and uses the configured ID if it reaches `target_status`, otherwise the first one that does. If the card is already in the target status it does nothing. If no transition reaches the target it raises `RuntimeError` naming the transitions that are available. If listing fails, it tries the configured ID.

### Linear (`linear`)

- **Auth:** `Authorization: <BOARD_API_TOKEN>` for a personal API key (`lin_api_...`, sent without `Bearer`, as Linear requires) or `Authorization: Bearer <token>` for an OAuth token (`linear_auth_header()` in `sortafit/adapters/linear_auth.py`), against `https://<BOARD_DOMAIN>/graphql`, with `BOARD_DOMAIN=api.linear.app`. `BOARD_PROJECT_KEY` is the team key.
- **Cards in a lane:** issues filtered by team key and workflow state ID, with Linear's `orderBy: createdAt`.
- **Keys:** Linear identifiers (`ENG-123`). Lookups query the configured team by issue number, so keys from another team do not resolve.
- **Card data:** one cached issue query per card; comments and labels are paged to the end and comments are sorted by `createdAt`. Descriptions and comments are markdown already.
- **Issue types:** Linear has none, so `get_card_type()` uses labels: a label inside a label group named Type (or Types, Issue type, Issue types, Kind); then a known type label, normalized by `canonical_issue_type()` (`bug` and `defect` become `Bug`, `enhancement` and `feature` become `Feature`, `chore` becomes `Task`, and so on); then the first other label that is not in a group, not `blocked`, and has no `prefix:` or `prefix/` form (so `repo:`, `priority:` and `status:` labels are never used). Otherwise `Issue`.
- **Priority:** `priorityLabel`.
- **Links:** `blocks` relations (inverse ones as `blocks|inward`, the card's own as `blocks|outward`), the parent issue and sub-issues, with workflow state IDs as status IDs. Up to 100 of each are read.
- **Transitions:** an `issueUpdate` mutation that sets `stateId` to the transition ID (the target state UUID). `target_status` is ignored.
- **Errors:** GraphQL errors raise `RuntimeError`; a mutation that does not return `success: true` raises as well.

### GitHub Issues (`github-issues`)

- **Auth:** when the adapter is created it runs `gh auth status` (with `--hostname` on GitHub Enterprise). If `gh` is logged in, every call goes through `gh api`. Otherwise it uses HTTPS with `Authorization: token <BOARD_API_TOKEN>`, or no auth header at all when the token is empty (enough to read a public repository, not to write). This is the only adapter for which `load_config()` accepts a blank `BOARD_API_TOKEN`.
- **Statuses:** lanes are labels with a `status:` prefix (`status:todo`, `status:qa`). The repository is `BOARD_PROJECT_KEY` in `owner/repo` form.
- **Cards in a lane:** `GET /repos/<owner>/<repo>/issues?labels=<label>&state=open&sort=created&direction=asc`. Only open issues are listed, and pull requests (which the issues API also returns) are dropped.
- **Keys:** `GH-<number>`. Methods also accept `#42` and `42`.
- **Issue types:** the issue's native GitHub issue type when it has one, otherwise the first label that `canonical_issue_type()` recognizes (`bug` becomes `Bug`, `enhancement` becomes `Feature`, ...), otherwise `Issue`. Unlike Linear, other labels are not used as a fallback.
- **Priority:** the value of a `priority:<value>` label (prefix matched case-insensitively).
- **Comments:** every page is read; the author is the GitHub login.
- **Status:** `get_card_status()` returns `"<display name>|<status label>"`, with the display name taken from the `STATUS_<sanitized label>` entry in the adapter config (or the label without its prefix). An issue without a status label reports `open|open` or `closed|closed`.
- **Links:** GitHub's issues API has no blocking links, so the adapter reads the issue body for `Depends on` / `Blocked by` followed by references: `#12`, `owner/repo#12`, or an issue URL on the same host, separated by commas, `&` or `and`. Only references to the configured repository count. Each becomes `blocks|inward|GH-<n>|<status name>|<status id>`; closed issues are left out (resolved), and a reference that cannot be fetched is reported with status `Unknown` and no ID, so it blocks.
- **Transitions:** a label swap. The adapter re-reads the issue's labels without the cache, adds the target label if it is missing (`POST .../labels`), then removes every other `status:` label one at a time (`DELETE .../labels/<name>`; an already-removed label is fine). Other labels, including ones a person added while Claude was working, are never touched. Adding before removing means a failure leaves the card in some lane. `target_status` is ignored.
- **GitHub Enterprise:** when `BOARD_DOMAIN` is not `github.com` (or `api.github.com` / `www.github.com`), the REST base becomes `https://<BOARD_DOMAIN>/api/v3`, `gh` calls get `--hostname <BOARD_DOMAIN>`, and issue URLs in `Depends on` lines must be on that host.

---

## Writing a new adapter

### 1. Implement the class

Create `sortafit/adapters/<name>.py` with a class that implements every abstract method. The constructor takes the `Config`. The skeleton below targets a hypothetical REST API (`/api/v1/issues/...`); the endpoints are placeholders, the structure is what matters:

```python
"""Sorta.Fit Acme adapter -- example board integration (hypothetical REST API)."""
from __future__ import annotations

import re

import requests

from sortafit.adapters.base import BoardAdapter, is_bot_comment, request_with_retry
from sortafit.config import Config
from sortafit.utils import log_error


class AcmeAdapter(BoardAdapter):
    """Acme REST API adapter."""

    def __init__(self, config: Config):
        self.config = config
        self.base_url = f"https://{config.board_domain}/api/v1"
        self.session = requests.Session()
        self.session.headers.update({
            "Authorization": f"Bearer {config.board_api_token}",
            "Content-Type": "application/json",
        })
        self._issues: dict[str, dict] = {}
        self._comments: dict[str, list[dict]] = {}

    def _request(self, method: str, path: str, **kwargs) -> dict:
        """Timeout + throttle retry; raise on HTTP errors and HTML pages."""
        url = f"{self.base_url}/{path}"
        resp = request_with_retry(self.session, method, url, label="Acme", **kwargs)
        if resp.status_code >= 400 or resp.text.lstrip()[:1] == "<":
            log_error(f"Acme API error (HTTP {resp.status_code})")
            raise requests.HTTPError(f"Acme API error (HTTP {resp.status_code})", response=resp)
        return resp.json() if resp.text.strip() else {}

    def _issue(self, issue_key: str) -> dict:
        if issue_key not in self._issues:
            self._issues[issue_key] = self._request("GET", f"issues/{issue_key}")
        return self._issues[issue_key]

    def clear_cache(self, issue_key: str | None = None) -> None:
        if issue_key is None:
            self._issues.clear()
            self._comments.clear()
        else:
            self._issues.pop(issue_key, None)
            self._comments.pop(issue_key, None)

    # -- reads -----------------------------------------------------------

    def get_cards_in_status(self, status: str, max_count: int = 10, start_at: int = 0) -> list[str]:
        if not status:
            log_error("No status ID configured for this runner. Check RUNNER_*_FROM in .env.")
            return []
        data = self._request("GET", "issues", params={
            "project": self.config.board_project_key, "status": status,
            "offset": start_at, "limit": max_count,
        })
        return [str(issue["id"]) for issue in data.get("issues", [])]

    def get_card_key(self, issue_id: str) -> str:
        data = self._request("GET", f"issues/{issue_id}")
        self._issues[data["key"]] = data  # fresh copy warms the cache
        return data["key"]

    def get_card_title(self, issue_key: str) -> str:
        return self._issue(issue_key).get("title", "")

    def get_card_type(self, issue_key: str) -> str:
        return self._issue(issue_key).get("type") or "Issue"

    def get_card_description(self, issue_key: str) -> str:
        return self._issue(issue_key).get("body") or ""

    def get_card_labels(self, issue_key: str) -> list[str]:
        return [str(label) for label in self._issue(issue_key).get("labels") or []]

    def get_card_comments(self, issue_key: str, for_prompt: bool = False) -> str:
        if issue_key not in self._comments:
            data = self._request("GET", f"issues/{issue_key}/comments")
            self._comments[issue_key] = sorted(
                data.get("comments", []), key=lambda c: c.get("created", ""))  # oldest first
        parts: list[str] = []
        for c in self._comments[issue_key]:
            body = c.get("body") or ""
            if for_prompt and is_bot_comment(body):
                continue
            parts.append("---")
            parts.append(f"Author: {c.get('author') or 'Unknown'}")
            if not for_prompt:
                parts.append(f"Date: {c.get('created', '')}")
            parts.append(body)
        return "\n".join(parts) if parts else "No comments"

    def get_card_status(self, issue_key: str) -> str:
        status = self._issue(issue_key).get("status") or {}
        return f"{status.get('name', '')}|{status['id']}" if status.get("id") else ""

    # -- writes: raise on failure ---------------------------------------

    def update_description(self, issue_key: str, markdown: str) -> None:
        self._request("PATCH", f"issues/{issue_key}", json={"body": markdown})
        self._issues.pop(issue_key, None)

    def add_comment(self, issue_key: str, comment: str) -> None:
        self._request("POST", f"issues/{issue_key}/comments", json={"body": comment})
        self._comments.pop(issue_key, None)

    def transition(self, issue_key: str, transition_id: str,
                   target_status: str | None = None) -> None:
        self._request("POST", f"issues/{issue_key}/transitions", json={"id": transition_id})
        self._issues.pop(issue_key, None)

    def discover(self) -> str:
        data = self._request("GET", f"projects/{self.config.board_project_key}/statuses")
        lines = ["=== Statuses ==="]
        for status in data.get("statuses", []):
            safe = re.sub(r"[^a-zA-Z0-9_]", "_", str(status["id"]))
            lines.append(f"{status['id']} - {status['name']}")
            lines.append(f'  STATUS_{safe}="{status["name"]}"')
            lines.append(f"  TRANSITION_TO_{safe}={status['id']}")
        return "\n".join(lines)
```

Guidelines:

- Read credentials and project settings from `config` (`board_domain`, `board_api_token`, `board_email`, `board_project_key`), never from `os.environ`; `.env` values are not exported to the environment.
- Never log a token or the full request headers.
- Convert rich text to markdown on read and back on write, without dropping links, code blocks or tables.
- Implement `get_card_status()` and `get_card_links()` if the board has dependency links, and `get_card_priority()` / `get_card_created_at()` if it has those fields.
- Log with `log_error` / `log_warn` from `sortafit.utils`; never `print()`.

### 2. Register it

- Add the name to `ADAPTER_REGISTRY` in `sortafit/adapters/__init__.py`: `"acme": ("sortafit.adapters.acme", "AcmeAdapter")`.
- Add the name to the allowed adapters in `load_config()` in `sortafit/config.py` (the `if adapter not in ("jira", "linear", "github-issues")` check and its `BOARD_ADAPTER not set (...)` message). If your board needs no token, extend the `BOARD_API_TOKEN` check there too.
- Check `_is_cross_project()` in `sortafit/deps.py`: it assumes keys look like `<BOARD_PROJECT_KEY>-<n>`. If yours do not, linked cards may be treated as cross-project and never block.

### 3. Add a config example

Create `adapters/<name>.config.sh.example` with commented `STATUS_<id>="Name"` and `TRANSITION_TO_<id>=<transition id>` lines and a note on where the IDs come from.

### 4. Add it to the setup wizard

The wizard does not use the adapter class. Add a branch for the new board to `_handle_test_connection()` and `_handle_discover_board()` in `sortafit/setup/server.py` (discovery returns `statuses` as `{"id", "name"}` and `transitions` as `{"id", "name", "toName", "toId"}`), and an `<option>` to the adapter dropdown of the Connect Board step in `setup/index.html`. Until then the wizard replies that the adapter is not yet supported.

### 5. Test it

Put the tests in `tests/integration/test_<name>_adapter.py`. Model them on `tests/integration/test_linear_adapter.py`: build a `Config` with fake credentials (`test-token-do-not-use`), mock HTTP with the `responses` library, and patch `sortafit.adapters.base._sleep` in an autouse fixture. Cover the comment framing (oldest first, the `for_prompt` view, `No comments`), paging with `start_at`, cache invalidation on writes, errors on failed writes, and the `get_card_links()` lines. `tests/integration/test_github_issues_adapter.py` shows how to fake `gh` subprocess calls. `tests/unit/test_adapter_base.py` and `tests/unit/test_config_loader.py` cover the shared helpers.

### 6. Try it against a real board

1. Set `BOARD_ADAPTER=<name>` and the board settings in `.env`, then run the [discovery command](#discovery) and write `adapters/<name>.config.sh`.
2. Run `python -m sortafit --validate`.
3. Set `DRY_RUN=true`, enable one runner (for example `RUNNERS_ENABLED=refine`), run `python -m sortafit` for a cycle, and check `.sorta/dry-run-report.jsonl`.
4. Turn `DRY_RUN` off and confirm that comments, description updates and transitions land on the board.
