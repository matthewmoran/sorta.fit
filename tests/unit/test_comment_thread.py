"""Unit tests for sortafit.comment_thread -- parsing the adapter comment thread."""
from __future__ import annotations

from sortafit.comment_thread import (
    already_done,
    format_thread,
    last_bot_comment_matches,
    last_review_comment,
    latest_review_feedback,
    pending_bounce_comment,
    split_comments,
)


def _thread(*bodies: str, for_prompt: bool = False) -> str:
    """Format bodies exactly like the real adapters do."""
    return format_thread(list(bodies), for_prompt=for_prompt)


class TestSplitComments:
    def test_framed_thread_returns_bodies(self):
        text = _thread("first body", "second\nmulti-line body")
        assert split_comments(text) == ["first body", "second\nmulti-line body"]

    def test_prompt_format_without_date_lines(self):
        text = _thread("a", "b", for_prompt=True)
        assert split_comments(text) == ["a", "b"]

    def test_body_containing_triple_dash_lines_is_not_split(self):
        text = _thread("--- answer: use postgres\n---\nmore", "next")
        assert split_comments(text) == [
            "--- answer: use postgres\n---\nmore", "next",
        ]

    def test_no_comments_sentinel(self):
        assert split_comments("No comments") == []
        assert split_comments("") == []
        assert split_comments(None) == []

    def test_unframed_text_is_one_comment(self):
        assert split_comments("PR opened: x\nBounced by Sorta") == [
            "PR opened: x\nBounced by Sorta",
        ]


class TestAlreadyDone:
    def test_not_done_without_marker(self):
        text = _thread("please refine this")
        assert already_done(text, "Card refined by Sorta.Fit") is False

    def test_done_when_marker_is_latest(self):
        text = _thread("please refine", "Card refined by Sorta.Fit on 2026-01-01.")
        assert already_done(text, "Card refined by Sorta.Fit") is True

    def test_newer_human_comment_reopens(self):
        text = _thread(
            "Card refined by Sorta.Fit on 2026-01-01.",
            "--- the API is REST, not GraphQL",
        )
        assert already_done(text, "Card refined by Sorta.Fit") is False

    def test_newer_bot_comment_does_not_reopen(self):
        text = _thread(
            "Card refined by Sorta.Fit on 2026-01-01.",
            "Sorta.Fit: something else happened",
        )
        assert already_done(text, "Card refined by Sorta.Fit") is True

    def test_extra_input_prefix_reopens(self):
        text = _thread(
            "Card architected by Sorta.Fit on 2026-01-01.",
            "Bounced by Sorta.Fit on 2026-01-02 (attempt 1/3).",
        )
        assert already_done(
            text, "Card architected by Sorta.Fit",
            reopen_prefixes=("Bounced by Sorta.Fit",),
        ) is False


class TestPendingBounce:
    def test_bounce_without_later_rework_is_pending(self):
        text = _thread(
            "PR opened: https://github.com/o/r/pull/1 — Sorta.Fit 2026",
            "Bounced by Sorta.Fit ...\n\n<!-- sortafit-retry-category: test_failure -->",
        )
        assert "test_failure" in pending_bounce_comment(text)

    def test_bounce_followed_by_rework_is_stale(self):
        text = _thread(
            "Bounced by Sorta.Fit ...\n\n<!-- sortafit-retry-category: test_failure -->",
            "PR updated: https://github.com/o/r/pull/1 — Rework pushed by Sorta.Fit 2026",
        )
        assert pending_bounce_comment(text) == ""

    def test_conflict_bounce_is_pending(self):
        text = _thread(
            "Conflict bounced by Sorta.Fit ... PR: x\n\n"
            "<!-- sortafit-retry-category: merge_conflict -->",
        )
        assert "merge_conflict" in pending_bounce_comment(text)


class TestLatestReviewFeedback:
    def test_returns_full_review_comment(self):
        review = (
            "Code Review — Changes Requested (https://github.com/o/r/pull/1)\n\n"
            "### 1. Missing null check\n- **Severity**: Critical"
        )
        text = _thread(
            review,
            "Bounced by Sorta.Fit on x (attempt 1/3). Failure type: Logic.\n\n"
            "Review feedback:\n### 1. Missing null check\n\n"
            "<!-- sortafit-retry-category: review_rejection_logic -->",
        )
        feedback = latest_review_feedback(text)
        assert "Missing null check" in feedback
        assert "Severity" in feedback
        assert "sortafit-retry-category" not in feedback

    def test_bounce_only_feedback(self):
        text = _thread(
            "Conflict bounced by Sorta.Fit on x. Auto-rebase failed. PR: y\n\n"
            "<!-- sortafit-retry-category: merge_conflict -->",
        )
        feedback = latest_review_feedback(text)
        assert "Auto-rebase failed" in feedback
        assert "sortafit-retry-category" not in feedback

    def test_empty_when_no_review_or_bounce(self):
        assert latest_review_feedback(_thread("hello")) == ""


class TestLastReviewComment:
    def test_returns_header_through_end_of_comment(self):
        text = _thread(
            "Code Review — Approved (u1)\n\nold review",
            "Code Review — Changes Requested (u2)\n\n### 1. Naming\n- inconsistent naming",
            "--- human note",
        )
        body = last_review_comment(text)
        assert body.startswith("Code Review — Changes Requested")
        assert "inconsistent naming" in body
        assert "human note" not in body
        assert "old review" not in body

    def test_unframed_text(self):
        text = "PR opened: u\nCode Review -- Changes Requested (u)\nwrong algorithm"
        assert last_review_comment(text) == (
            "Code Review -- Changes Requested (u)\nwrong algorithm"
        )

    def test_none(self):
        assert last_review_comment(_thread("x")) == ""


class TestLastBotCommentMatches:
    def test_matches_latest_bot_comment(self):
        text = _thread(
            "Sorta.Fit: PR has merge conflicts — resolve. PR: u1 (2026)",
            "--- human chatter",
        )
        assert last_bot_comment_matches(
            text, "Sorta.Fit: PR has merge conflicts", contains="u1",
        ) is True

    def test_different_latest_bot_comment(self):
        text = _thread(
            "Sorta.Fit: PR has merge conflicts — resolve. PR: u1 (2026)",
            "Code Review — Approved (u1)",
        )
        assert last_bot_comment_matches(
            text, "Sorta.Fit: PR has merge conflicts",
        ) is False

    def test_contains_mismatch(self):
        text = _thread("Sorta.Fit merge failed on x. PR: u1. Error: boom")
        assert last_bot_comment_matches(
            text, "Sorta.Fit merge failed", contains="u2",
        ) is False
