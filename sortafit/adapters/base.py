"""Sorta.Fit abstract board adapter interface and shared adapter helpers.

Besides the ``BoardAdapter`` ABC this module holds the pieces every adapter
shares: the bot-comment filter, the HTTP request helper (default timeouts and
bounded retry on 429/503/secondary rate limits) and the canonical issue-type
mapping used by label-based boards.
"""
from __future__ import annotations

import re
import time
from abc import ABC, abstractmethod
from collections.abc import Callable
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

import requests

from sortafit.utils import log_warn

# (connect, read) timeout applied to every adapter HTTP request. Without it a
# hung connection blocks the polling loop (and the automation lock) forever.
DEFAULT_TIMEOUT: tuple[float, float] = (10, 60)

# Retry policy for transient throttling: HTTP 429, 503 and GitHub's 403
# rate-limit responses. Each wait is capped at MAX_RETRY_WAIT seconds; if the
# server asks for longer than the whole retry budget we fail immediately.
MAX_RETRIES = 3
MAX_RETRY_WAIT = 60.0
_RETRY_STATUSES = frozenset({429, 503})


def _sleep(seconds: float) -> None:
    """Indirection so tests can skip real waits."""
    time.sleep(seconds)


def _header_wait(resp: requests.Response) -> float | None:
    """Seconds the server asked us to wait, from Retry-After / x-ratelimit-reset."""
    retry_after = resp.headers.get("Retry-After")
    if retry_after:
        retry_after = retry_after.strip()
        if retry_after.isdigit():
            return float(retry_after)
        try:
            when = parsedate_to_datetime(retry_after)
            if when.tzinfo is None:
                when = when.replace(tzinfo=timezone.utc)
            return max(0.0, (when - datetime.now(timezone.utc)).total_seconds())
        except (TypeError, ValueError, IndexError):
            pass
    if resp.headers.get("x-ratelimit-remaining") == "0":
        reset = resp.headers.get("x-ratelimit-reset", "")
        if reset.isdigit():
            return max(0.0, int(reset) - time.time())
    return None


def retry_wait_seconds(resp: requests.Response, attempt: int) -> float | None:
    """Return how long to wait before retrying ``resp``, or None to not retry.

    Retries 429 and 503, plus 403 when it is a rate limit (GitHub signals
    primary and secondary rate limits with 403 + ``Retry-After`` or
    ``x-ratelimit-remaining: 0``). A plain 403 is a permissions error and is
    never retried.
    """
    status = resp.status_code
    header_wait = _header_wait(resp)
    if status == 403 and header_wait is None:
        return None
    if status not in _RETRY_STATUSES and status != 403:
        return None
    if header_wait is not None:
        if header_wait > MAX_RETRIES * MAX_RETRY_WAIT:
            return None
        return min(max(header_wait, 0.0), MAX_RETRY_WAIT)
    return min(float(2 ** attempt), MAX_RETRY_WAIT)


def request_with_retry(
    session: requests.Session,
    method: str,
    url: str,
    *,
    label: str,
    max_retries: int = MAX_RETRIES,
    retry_on: Callable[[requests.Response], bool] | None = None,
    **kwargs,
) -> requests.Response:
    """Send an HTTP request with a default timeout and bounded throttle retry.

    ``retry_on`` lets an adapter flag extra throttled responses (e.g. Linear's
    ``RATELIMITED`` GraphQL error); those back off like a 503.

    Network errors propagate unretried (a POST that timed out may have been
    applied, so retrying could duplicate a comment). The final response is
    returned whatever its status — callers keep their own error handling.
    """
    kwargs.setdefault("timeout", DEFAULT_TIMEOUT)
    attempt = 0
    while True:
        resp = session.request(method, url, **kwargs)
        wait = None
        if attempt < max_retries:
            wait = retry_wait_seconds(resp, attempt)
            if wait is None and retry_on is not None and retry_on(resp):
                header_wait = _header_wait(resp)
                wait = min(header_wait if header_wait is not None else float(2 ** attempt),
                           MAX_RETRY_WAIT)
        if wait is None:
            return resp
        attempt += 1
        log_warn(
            f"{label} API throttled (HTTP {resp.status_code}); retrying in {wait:.0f}s "
            f"(attempt {attempt}/{max_retries})"
        )
        _sleep(wait)


# Known issue-type labels (lowercased, after stripping a ``type:``/``kind/``
# style prefix) mapped to the canonical type name runners filter on.
_TYPE_LABELS = {
    "bug": "Bug", "bugs": "Bug", "defect": "Bug", "bug report": "Bug",
    "feature": "Feature", "features": "Feature", "enhancement": "Feature",
    "feature request": "Feature", "new feature": "Feature",
    "task": "Task", "chore": "Task",
    "story": "Story", "user story": "Story",
    "epic": "Epic",
    "improvement": "Improvement",
    "documentation": "Documentation", "docs": "Documentation",
    "spike": "Spike",
}
_TYPE_PREFIX_RE = re.compile(r"^(?:type|kind|issue[ _-]?type)\s*[:/]\s*", re.IGNORECASE)


def canonical_issue_type(label: str) -> str | None:
    """Map a type-ish label (``bug``, ``type: bug``, ``enhancement``) to a
    canonical issue type (``Bug``, ``Feature`` ...). Returns None for labels
    that do not name an issue type."""
    if not label:
        return None
    name = _TYPE_PREFIX_RE.sub("", label.strip()).strip().lower()
    return _TYPE_LABELS.get(name)


# Prefixes that identify a Sorta.Fit-generated bookkeeping comment. These
# comments are useful on the human-visible board, but they carry no
# information that Claude needs to do its job — including them in the
# rendered prompt just wastes tokens and pads each subsequent runner's
# context with stale status pings. ``is_bot_comment`` strips them from the
# thread before adapters return it to the runners.
#
# Each entry must match the first non-whitespace characters of the comment
# body (case-sensitive — bot comments are produced by us, so casing is fixed).
_BOT_COMMENT_PREFIXES = (
    "Sorta.Fit",                       # any "Sorta.Fit: …"  /  "Sorta.Fit merge failed"
    "Card refined by Sorta.Fit",
    "Card architected by Sorta.Fit",
    "PR opened:",
    "PR updated:",
    "Docs PR opened:",
    "Rework pushed to branch",
    "Bounced by Sorta.Fit",
    "Escalated by Sorta.Fit",
    "Conflict bounced by Sorta.Fit",
    "Conflict escalated by Sorta.Fit",
    "Merged by Sorta.Fit",
    "Bug triaged by Sorta.Fit",
    "Code Review —",              # em-dash variant
    "Code Review --",                  # plain-dash variant
)


def is_bot_comment(body: str) -> bool:
    """Return True if the comment body looks like a Sorta.Fit-generated comment.

    Used by every adapter's ``get_card_comments`` to drop bookkeeping noise
    from the comment thread before it is passed to Claude.
    """
    if not body:
        return False
    return body.lstrip().startswith(_BOT_COMMENT_PREFIXES)


class BoardAdapter(ABC):
    """Interface that all board adapters must implement.

    Port of the board_* bash function interface.
    """

    @abstractmethod
    def get_cards_in_status(self, status: str, max_count: int = 10, start_at: int = 0) -> list[str]:
        """Return issue IDs in the given status."""

    @abstractmethod
    def get_card_key(self, issue_id: str) -> str:
        """Return the human-readable key (e.g., PROJ-123)."""

    @abstractmethod
    def get_card_title(self, issue_key: str) -> str:
        """Return just the title/summary text."""

    @abstractmethod
    def get_card_type(self, issue_key: str) -> str:
        """Return the issue type (Bug, Story, Task, etc.)."""

    @abstractmethod
    def get_card_description(self, issue_key: str) -> str:
        """Return the description as markdown text."""

    @abstractmethod
    def get_card_comments(self, issue_key: str, for_prompt: bool = False) -> str:
        """Return the comment thread as formatted text.

        ``for_prompt=False`` (default) returns every comment with author and
        timestamp — matches the original wire format used by the review,
        bounce, merge, and dependency-detection paths to extract PR URLs and
        recognise prior bot activity.

        ``for_prompt=True`` strips Sorta.Fit-generated bookkeeping comments
        and the per-comment ``Date:`` line. Used by runners that pipe the
        thread into a Claude prompt — bot status pings carry no information
        Claude can act on, and timestamps just pad the prompt.
        """

    @abstractmethod
    def get_card_labels(self, issue_key: str) -> list[str]:
        """Return the card's labels as a list of names."""

    @abstractmethod
    def update_description(self, issue_key: str, markdown: str) -> None:
        """Replace the card description with the given markdown."""

    @abstractmethod
    def add_comment(self, issue_key: str, comment: str) -> None:
        """Add a comment to the card."""

    @abstractmethod
    def transition(self, issue_key: str, transition_id: str,
                   target_status: str | None = None) -> None:
        """Move the card using the given transition ID.

        ``target_status`` is the status ID the card should end up in (the
        ``<id>`` of ``TRANSITION_TO_<id>``). Optional: adapters whose
        transition ID already is the target (Linear, GitHub) ignore it; Jira
        uses it to pick the right transition for the card's current status.
        Raises if the card could not be moved.
        """

    @abstractmethod
    def discover(self) -> str:
        """Return available statuses and transitions for setup."""

    def get_card_summary(self, issue_key: str) -> str:
        """Return formatted summary. Default implementation."""
        return f"Key: {issue_key}\nSummary: {self.get_card_title(issue_key)}"

    def get_card_status(self, issue_key: str) -> str:
        """Return ``"<status name>|<status id>"``. Optional — used by deps.

        The status id uses the same identifiers as ``RUNNER_*_FROM`` and
        ``DEPS_DONE_STATUSES``. Default returns "" (status unknown).
        """
        return ""

    def get_card_links(self, issue_key: str) -> str:
        """Return dependency links, one per line. Optional — used by deps.

        Line format: ``<type>|<direction>|<linked key>|<status name>|<status id>``
        where type is ``blocks``, ``parent``, ``subtask`` or ``label`` and
        direction ``inward`` means the linked card blocks this one. Default
        returns "" (no links), which deps treats as unblocked.
        """
        return ""

    def get_card_priority(self, issue_key: str) -> str:
        """Return the card's board priority field as a string.

        Optional — used by the priority card queue. Default returns an empty
        string so adapters that haven't implemented it (or boards
        without a priority field) gracefully degrade to a zero-priority
        signal in the queue scoring.
        """
        return ""

    def get_card_created_at(self, issue_key: str) -> str:
        """Return the card's creation timestamp as an ISO-8601 string.

        Optional — used by the priority card queue for age-based scoring.
        Default returns an empty string so adapters that haven't
        implemented it contribute zero age weight.
        """
        return ""

    def clear_cache(self, issue_key: str | None = None) -> None:
        """Clear any per-card caches. Optional — adapters with caches override.

        ``clear_cache(issue_key)`` drops one card; ``clear_cache()`` with no
        argument must drop ALL cached data (including cards cached as a side
        effect, e.g. dependency status lookups). The runner calls the no-arg
        form at the start of each run and the per-card form after each card,
        so cached data cannot serve stale reads across cycles.

        Default implementation is a no-op so adapters without caches need not
        override it.
        """
        return
