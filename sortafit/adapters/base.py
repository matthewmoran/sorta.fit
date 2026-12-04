"""Sorta.Fit abstract board adapter interface."""
from abc import ABC, abstractmethod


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
    def transition(self, issue_key: str, transition_id: str) -> None:
        """Move the card using the given transition ID."""

    @abstractmethod
    def discover(self) -> str:
        """Return available statuses and transitions for setup."""

    def get_card_summary(self, issue_key: str) -> str:
        """Return formatted summary. Default implementation."""
        return f"Key: {issue_key}\nSummary: {self.get_card_title(issue_key)}"

    def get_card_status(self, issue_key: str) -> str:
        """Return status name|status_id. Optional — used by deps."""
        return ""

    def get_card_links(self, issue_key: str) -> str:
        """Return dependency links. Optional — used by deps."""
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

        BaseRunner.process_card calls this after each card finishes so that
        cached data does not outlive its scope (and cannot serve stale reads
        if a user externally edits the card between runner cycles).

        Default implementation is a no-op so adapters without caches need not
        override it.
        """
        return
