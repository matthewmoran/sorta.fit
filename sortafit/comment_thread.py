"""Sorta.Fit comment-thread helpers -- read the board comment thread as data.

Every adapter's ``get_card_comments`` returns the thread as text blocks::

    ---
    Author: <name>
    Date: <timestamp>          (omitted when ``for_prompt=True``)
    <body>

Runners need positional answers from that text ("is there a human comment
after Sorta's last refinement?", "has the latest bounce been reworked?",
"what did the last code review say?"). These helpers split the thread back
into per-comment bodies and answer those questions in one place, together
with the comment markers the runners post, so the producer and the consumers
of a marker can never drift apart.

A comment counts as Sorta's own when ``adapters.base.is_bot_comment`` says so
(the body starts with a known Sorta.Fit prefix). Anything else is treated as
human input.
"""
from __future__ import annotations

import re
from collections.abc import Callable, Iterable

from sortafit.adapters.base import is_bot_comment

# -- Comment markers posted by the runners ---------------------------------

# Posted by the code runner on every rework push (also matched by the review
# and bounce runners to detect "rework after the last review").
REWORK_PUSHED = "Rework pushed by Sorta.Fit"
REWORK_PUSHED_RE = re.compile(r"Rework pushed by Sorta\.Fit")

# Header line of the review runner's card comment.
CODE_REVIEW_RE = re.compile(r"Code Review (?:—|--)")

# Completion comments of the read-only runners (refine/architect/triage).
REFINED_MARKER = "Card refined by Sorta.Fit"
ARCHITECTED_MARKER = "Card architected by Sorta.Fit"
TRIAGED_MARKER = "Bug triaged by Sorta.Fit"

# Bounce comments (the review-rejection and merge-conflict flavours).
BOUNCE_PREFIXES = ("Bounced by Sorta.Fit", "Conflict bounced by Sorta.Fit")

# Comments the code runner posts once a PR carries its (re)work.
PR_POSTED_PREFIXES = ("PR opened:", "PR updated:")

_RETRY_MARKER_RE = re.compile(r"\s*<!--\s*sortafit-retry-category:[^>]*-->\s*")

# A comment block starts with a bare ``---`` line followed by ``Author:``.
_BOUNDARY_RE = re.compile(r"(?m)^---[ \t]*\r?\n(?=Author: )")

# Upper bound on feedback text injected into a prompt.
FEEDBACK_MAX_CHARS = 8000


def format_thread(
    bodies: list[str],
    *,
    for_prompt: bool = False,
    author: str = "Someone",
) -> str:
    """Format comment bodies the way the adapters do (inverse of ``split_comments``).

    With ``for_prompt=True`` Sorta's own comments are dropped and the
    ``Date:`` line is omitted, mirroring the adapters' prompt view.
    """
    parts: list[str] = []
    for body in bodies:
        if for_prompt and is_bot_comment(body):
            continue
        parts.append("---")
        parts.append(f"Author: {author}")
        if not for_prompt:
            parts.append("Date: 2026-01-01T00:00:00Z")
        parts.append(body)
    if not parts:
        return "No comments"
    return "\n".join(parts)


def split_comments(thread: object) -> list[str]:
    """Split an adapter-formatted thread into comment bodies (oldest first).

    Text without the ``---``/``Author:`` framing is returned as a single
    comment so hand-written strings still behave sensibly.
    """
    if not isinstance(thread, str):
        return []
    stripped = thread.strip()
    if not stripped or stripped == "No comments":
        return []
    pieces = _BOUNDARY_RE.split(thread)
    if len(pieces) == 1:
        return [thread.strip("\r\n")]
    bodies: list[str] = []
    for i, piece in enumerate(pieces):
        if i == 0:
            if piece.strip():
                bodies.append(piece.strip("\r\n"))
            continue
        lines = piece.split("\n")
        idx = 0
        if lines and lines[0].startswith("Author: "):
            idx = 1
        if idx < len(lines) and lines[idx].startswith("Date: "):
            idx += 1
        bodies.append("\n".join(lines[idx:]).strip("\r\n"))
    return bodies


def _last_index(bodies: list[str], predicate: Callable[[str], bool]) -> int:
    for i in range(len(bodies) - 1, -1, -1):
        if predicate(bodies[i]):
            return i
    return -1


def _starts_with(body: str, prefixes: Iterable[str]) -> bool:
    return body.lstrip().startswith(tuple(prefixes))


def human_comment_after(bodies: list[str], index: int) -> bool:
    """True when any comment after ``index`` is not one of Sorta's own."""
    return any(not is_bot_comment(b) for b in bodies[index + 1:])


def already_done(
    thread: object,
    completion_prefix: str,
    *,
    reopen_prefixes: Iterable[str] = (),
) -> bool:
    """True when this runner already finished the card and nothing new arrived.

    "Finished" means a comment starting with ``completion_prefix`` exists.
    The card is re-opened by any later human comment (for example a ``---``
    answer) or by a later comment starting with one of ``reopen_prefixes``
    (the architect uses this to re-plan after a bounce).
    """
    bodies = split_comments(thread)
    idx = _last_index(bodies, lambda b: _starts_with(b, (completion_prefix,)))
    if idx == -1:
        return False
    if human_comment_after(bodies, idx):
        return False
    reopen = tuple(reopen_prefixes)
    if reopen and any(_starts_with(b, reopen) for b in bodies[idx + 1:]):
        return False
    return True


def pending_bounce_comment(thread: object) -> str:
    """Return the latest bounce comment that has not been reworked yet.

    A bounce is "pending" until the code runner posts ``PR opened:`` /
    ``PR updated:`` after it. Returns ``""`` when there is no bounce or the
    latest one was already addressed, so a stale retry marker from an old
    rework never steers a fresh attempt.
    """
    bodies = split_comments(thread)
    idx = _last_index(bodies, lambda b: _starts_with(b, BOUNCE_PREFIXES))
    if idx == -1:
        if len(bodies) == 1 and "sortafit-retry-category" in bodies[0]:
            # Unframed text: no ordering information beyond the marker.
            return bodies[0]
        return ""
    if any(_starts_with(b, PR_POSTED_PREFIXES) for b in bodies[idx + 1:]):
        return ""
    return bodies[idx]


def _strip_retry_marker(text: str) -> str:
    return _RETRY_MARKER_RE.sub("\n", text).strip()


def last_review_comment(thread: object) -> str:
    """Full text of the most recent ``Code Review —`` comment.

    Starts at the review header line and runs to the end of that comment
    (for unframed text: to the end of the text).
    """
    bodies = split_comments(thread)
    idx = _last_index(bodies, lambda b: bool(CODE_REVIEW_RE.search(b)))
    if idx == -1:
        return ""
    body = bodies[idx]
    header_matches = list(CODE_REVIEW_RE.finditer(body))
    start = body.rfind("\n", 0, header_matches[-1].start()) + 1
    return body[start:].strip()


def latest_review_feedback(thread: object) -> str:
    """Reviewer feedback to hand back to Claude on a rework.

    Combines the most recent ``Code Review —`` comment (the full review) with
    the latest bounce comment when that bounce is newer than the review
    (e.g. a merge-conflict bounce, or a review posted only to GitHub). The
    machine-readable retry marker is stripped. Capped at
    ``FEEDBACK_MAX_CHARS``.
    """
    bodies = split_comments(thread)
    review_idx = _last_index(bodies, lambda b: bool(CODE_REVIEW_RE.search(b)))
    bounce_idx = _last_index(bodies, lambda b: _starts_with(b, BOUNCE_PREFIXES))
    parts: list[str] = []
    if review_idx != -1:
        parts.append(last_review_comment(thread))
    if bounce_idx != -1 and bounce_idx > review_idx:
        bounce = _strip_retry_marker(bodies[bounce_idx])
        if review_idx != -1 and "Review feedback:" in bounce:
            # The review is already included in full above.
            bounce = bounce.split("Review feedback:", 1)[0].strip()
        parts.append(bounce)
    feedback = "\n\n".join(p for p in parts if p).strip()
    if len(feedback) > FEEDBACK_MAX_CHARS:
        feedback = feedback[:FEEDBACK_MAX_CHARS] + "\n\n[feedback truncated]"
    return feedback


def last_bot_comment_matches(thread: object, prefix: str, contains: str = "") -> bool:
    """True when Sorta's most recent comment starts with ``prefix``.

    Used to avoid re-posting the same status comment every polling cycle.
    ``contains`` optionally narrows the match (e.g. to the same PR URL).
    """
    bodies = split_comments(thread)
    idx = _last_index(bodies, is_bot_comment)
    if idx == -1:
        return False
    body = bodies[idx].lstrip()
    if not body.startswith(prefix):
        return False
    return not contains or contains in body


class CommentCollector:
    """Adapter proxy that records ``add_comment`` calls instead of posting.

    Lets a runner reuse a helper that comments on its own (for example the
    guardrail checks in ``runner_lib``) and then post the collected text
    once, combined with its own wording (such as the deterministic-block
    marker). Every other attribute is forwarded to the wrapped adapter.
    """

    def __init__(self, adapter) -> None:
        self._adapter = adapter
        self.comments: list[str] = []

    def add_comment(self, issue_key: str, comment: str) -> None:
        self.comments.append(comment)

    def __getattr__(self, name: str):
        return getattr(self._adapter, name)


__all__ = [
    "ARCHITECTED_MARKER",
    "BOUNCE_PREFIXES",
    "CODE_REVIEW_RE",
    "CommentCollector",
    "FEEDBACK_MAX_CHARS",
    "PR_POSTED_PREFIXES",
    "REFINED_MARKER",
    "REWORK_PUSHED",
    "REWORK_PUSHED_RE",
    "TRIAGED_MARKER",
    "already_done",
    "format_thread",
    "human_comment_after",
    "last_bot_comment_matches",
    "last_review_comment",
    "latest_review_feedback",
    "pending_bounce_comment",
    "split_comments",
]
