"""Unit tests for sortafit.queue -- priority card queue scoring and ordering."""
from __future__ import annotations

import re
from datetime import datetime, timezone

import pytest

from sortafit.config import Config
from sortafit.queue import (
    CardQueue,
    _age_days,
    _bounce_count,
    _label_match,
    _priority_rank,
)
from sortafit.runners.base import BaseRunner


def _now() -> datetime:
    """Fixed reference time used by the queue scoring tests."""
    return datetime(2026, 5, 5, 12, 0, 0, tzinfo=timezone.utc)


def _config(**overrides) -> Config:
    """Build a minimal Config for queue tests.

    Pre-populates the priority labels and weights so individual tests
    only need to override behavior they care about.
    """
    cfg = Config(
        board_adapter="jira",
        board_domain="test.atlassian.net",
        board_project_key="TEST",
        target_repo="/tmp/repo",
        sorta_root="/tmp/sorta",
        parallel_queue_enabled=True,
    )
    for key, value in overrides.items():
        setattr(cfg, key, value)
    return cfg


class _StubAdapter:
    """In-memory adapter stub keyed by issue ID."""

    def __init__(self, cards: dict[str, dict]) -> None:
        self._cards = cards

    def get_card_key(self, issue_id):
        return self._cards[str(issue_id)].get("key", str(issue_id))

    def get_card_labels(self, issue_key):
        for c in self._cards.values():
            if c.get("key") == issue_key:
                return list(c.get("labels", []))
        return []

    def get_card_priority(self, issue_key):
        for c in self._cards.values():
            if c.get("key") == issue_key:
                return c.get("priority", "")
        return ""

    def get_card_comments(self, issue_key):
        for c in self._cards.values():
            if c.get("key") == issue_key:
                return c.get("comments", "")
        return ""

    def get_card_created_at(self, issue_key):
        for c in self._cards.values():
            if c.get("key") == issue_key:
                return c.get("created_at", "")
        return ""


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


class TestPriorityRank:
    def test_unknown_returns_zero(self):
        assert _priority_rank("nonsense") == 0

    def test_empty_returns_zero(self):
        assert _priority_rank("") == 0

    def test_known_levels(self):
        assert _priority_rank("Highest") == 4
        assert _priority_rank("urgent") == 4
        assert _priority_rank("p0") == 4
        assert _priority_rank("High") == 3
        assert _priority_rank("p1") == 3
        assert _priority_rank("medium") == 2
        assert _priority_rank("normal") == 2
        assert _priority_rank("low") == 1

    def test_lowest_levels_explicit_zero(self):
        # Jira's standard scale includes "Lowest". p4/trivial show up on
        # some boards. They should rank at zero (matching "no priority
        # set") rather than fall through to the unknown branch silently.
        assert _priority_rank("Lowest") == 0
        assert _priority_rank("p4") == 0
        assert _priority_rank("Trivial") == 0


class TestLabelMatch:
    def test_no_labels(self):
        assert _label_match([], ["priority"]) is False

    def test_no_priority_labels(self):
        assert _label_match(["bug"], []) is False

    def test_exact_match_case_insensitive(self):
        assert _label_match(["Priority:High"], ["priority:high"]) is True
        assert _label_match(["URGENT"], ["urgent"]) is True
        assert _label_match([" p0 "], ["P0"]) is True

    def test_substring_does_not_match(self):
        # Labels are matched exactly, not by substring: "urgent" must
        # not light up "not-urgent" or "URGENT-fix".
        assert _label_match(["not-urgent"], ["urgent"]) is False
        assert _label_match(["URGENT-fix"], ["urgent"]) is False
        assert _label_match(["p0-followup"], ["p0"]) is False

    def test_bare_priority_does_not_match_low_priority_labels(self):
        # The default list contains a bare "priority" entry. It must not
        # score low-priority labels as high-priority work.
        defaults = ["priority", "urgent", "p0", "priority:high"]
        for label in (
            "priority:low", "Priority: Low", "low-priority", "Low Priority",
            "priority:lowest", "priority:medium", "priority:p3",
            "priority:trivial", "priority:normal", "medium-priority",
        ):
            assert _label_match([label], defaults) is False, label

    def test_bare_priority_matches_high_level_priority_labels(self):
        for label in (
            "priority", "PRIORITY", "priority:high", "priority:urgent",
            "Priority: Highest", "high-priority", "priority:p0", "priority:p1",
        ):
            assert _label_match([label], ["priority"]) is True, label

    def test_priority_level_labels_compared_by_level(self):
        # "priority:high" configured matches equivalent spellings of the
        # same level, but not a different level.
        assert _label_match(["priority: High"], ["priority:high"]) is True
        assert _label_match(["high-priority"], ["priority:high"]) is True
        assert _label_match(["priority:low"], ["priority:high"]) is False
        # A bare level entry matches a priority:<level> label of that level.
        assert _label_match(["priority:urgent"], ["urgent"]) is True
        assert _label_match(["priority:p0"], ["p0"]) is True
        assert _label_match(["priority:p1"], ["p0"]) is False

    def test_explicit_low_priority_entry_still_matches(self):
        # Operators who deliberately list a low level get what they asked for.
        assert _label_match(["priority:low"], ["priority:low"]) is True

    def test_no_match(self):
        assert _label_match(["bug", "frontend"], ["priority", "p0"]) is False

    def test_skips_blank_priority_entries(self):
        assert _label_match(["bug"], [" ", ""]) is False

    def test_non_string_labels_ignored(self):
        assert _label_match([None, "", 5], ["priority"]) is False


class TestBounceCount:
    def test_no_comments(self):
        assert _bounce_count("") == 0

    def test_single_bounce(self):
        text = "Bounced by Sorta.Fit on 2026-05-04. Failed."
        assert _bounce_count(text) == 1

    def test_multiple_bounces(self):
        text = (
            "Bounced by Sorta on day 1\n"
            "Bounced by Sorta on day 2\n"
            "Bounced by Sorta on day 3"
        )
        assert _bounce_count(text) == 3

    def test_matches_bounce_runner_regex(self):
        """Behaviour must match sortafit.runners.bounce.py:49."""
        comments = "First Bounced by Sorta. Second Bounced by Sorta.Fit."
        assert _bounce_count(comments) == len(
            re.findall(r"Bounced by Sorta", comments)
        )


class TestAgeDays:
    def test_empty_returns_zero(self):
        assert _age_days("") == 0.0

    def test_unparseable_returns_zero(self):
        assert _age_days("not-a-date") == 0.0

    def test_zulu_suffix(self):
        # 1 day before _now()
        assert _age_days("2026-05-04T12:00:00Z", now=_now()) == pytest.approx(1.0)

    def test_offset_suffix(self):
        assert _age_days("2026-05-04T12:00:00+00:00", now=_now()) == pytest.approx(1.0)

    def test_naive_treated_as_utc(self):
        assert _age_days("2026-05-04T12:00:00", now=_now()) == pytest.approx(1.0)

    def test_future_clamped_to_zero(self):
        assert _age_days("2027-01-01T00:00:00Z", now=_now()) == 0.0

    def test_jira_offset_no_colon(self):
        # Jira's REST API returns ``created`` as ``...+0000`` (no colon).
        # Python 3.10's fromisoformat rejects that form, so the queue must
        # normalize it. Otherwise every Jira card silently scores age=0.
        assert _age_days(
            "2026-05-04T12:00:00.000+0000", now=_now()
        ) == pytest.approx(1.0)

    def test_jira_offset_no_colon_negative(self):
        assert _age_days(
            "2026-05-04T05:00:00.000-0700", now=_now()
        ) == pytest.approx(1.0)


# ---------------------------------------------------------------------------
# CardQueue scoring & ordering
# ---------------------------------------------------------------------------


class TestCardQueueScoring:
    def test_priority_label_outranks_priority_field(self):
        cards = {
            "1": {"key": "T-1", "labels": ["bug"], "priority": "Highest"},
            "2": {"key": "T-2", "labels": ["priority:high"], "priority": "Low"},
        }
        cfg = _config()
        queue = CardQueue(cfg, _StubAdapter(cards))
        ordered = queue.build(["1", "2"])
        assert ordered == ["2", "1"]

    def test_low_priority_label_does_not_get_label_weight(self):
        # Regression: with the default QUEUE_PRIORITY_LABELS (which
        # contains a bare "priority"), a "priority:low" card used to
        # score +1000 and jump ahead of a High-priority card.
        cards = {
            "1": {"key": "T-1", "labels": [], "priority": "High"},
            "2": {"key": "T-2", "labels": ["priority:low"], "priority": "Low"},
            "3": {"key": "T-3", "labels": ["low-priority"], "priority": ""},
        }
        cfg = _config(queue_priority_labels=["priority", "urgent", "p0", "priority:high"])
        queue = CardQueue(cfg, _StubAdapter(cards))
        signals = queue._signals("2")
        queue.score(signals)
        assert signals["_label_hit"] == 0
        assert queue.build(["2", "3", "1"]) == ["1", "2", "3"]

    def test_priority_field_outranks_age(self):
        # Card 1 is older but has no priority field. Card 2 is newer but High.
        cards = {
            "1": {
                "key": "T-1", "priority": "",
                "created_at": "2026-04-01T00:00:00Z",
            },
            "2": {
                "key": "T-2", "priority": "High",
                "created_at": "2026-05-01T00:00:00Z",
            },
        }
        cfg = _config()
        queue = CardQueue(cfg, _StubAdapter(cards))
        ordered = queue.build(["1", "2"])
        assert ordered == ["2", "1"]

    def test_age_outranks_bounce_penalty(self):
        # Card 1: very old, no bounces.  Card 2: brand new, no bounces.
        cards = {
            "1": {
                "key": "T-1", "priority": "",
                "created_at": "2025-01-01T00:00:00Z",
            },
            "2": {
                "key": "T-2", "priority": "",
                "created_at": "2026-05-05T11:00:00Z",
            },
        }
        cfg = _config()
        queue = CardQueue(cfg, _StubAdapter(cards))
        ordered = queue.build(["1", "2"])
        assert ordered == ["1", "2"]

    def test_bounce_count_drops_priority(self):
        cards = {
            "1": {
                "key": "T-1", "priority": "High",
                "comments": "Bounced by Sorta\nBounced by Sorta\nBounced by Sorta",
            },
            "2": {
                "key": "T-2", "priority": "High",
                "comments": "",
            },
        }
        # Default bounce penalty is 50; 3 bounces = 150 < 100*High_rank=300,
        # but card 2 still wins because it has no penalty.
        cfg = _config()
        queue = CardQueue(cfg, _StubAdapter(cards))
        ordered = queue.build(["1", "2"])
        assert ordered == ["2", "1"]

    def test_bounce_penalty_can_flip_order(self):
        cards = {
            "1": {
                "key": "T-1", "priority": "High",
                # 5 bounces × 50 penalty = 250; field=High×100=300; net=50
                "comments": "Bounced by Sorta\n" * 5,
            },
            "2": {
                "key": "T-2", "priority": "Medium",
                "comments": "",
            },
        }
        # Card 2 score: 200; Card 1 score: 50 → card 2 wins.
        cfg = _config()
        queue = CardQueue(cfg, _StubAdapter(cards))
        ordered = queue.build(["1", "2"])
        assert ordered == ["2", "1"]


class TestCardQueueDeterminism:
    def test_equal_scores_use_stable_secondary_key(self):
        cards = {
            "10": {
                "key": "T-10", "priority": "High",
                "created_at": "2026-04-01T00:00:00Z",
            },
            "20": {
                "key": "T-20", "priority": "High",
                "created_at": "2026-04-01T00:00:00Z",
            },
            "30": {
                "key": "T-30", "priority": "High",
                "created_at": "2026-04-01T00:00:00Z",
            },
        }
        cfg = _config()
        queue = CardQueue(cfg, _StubAdapter(cards))
        first = queue.build(["10", "20", "30"])
        second = queue.build(["30", "20", "10"])
        # Both inputs yield identical ordering when scores tie.
        assert first == second
        # And the order is sorted by issue_id when created_at ties.
        assert first == ["10", "20", "30"]


class TestCardQueueEdges:
    def test_empty_input(self):
        queue = CardQueue(_config(), _StubAdapter({}))
        assert queue.build([]) == []

    def test_single_card_unchanged(self):
        cards = {"7": {"key": "T-7", "priority": "Low"}}
        queue = CardQueue(_config(), _StubAdapter(cards))
        assert queue.build(["7"]) == ["7"]

    def test_missing_priority_field(self):
        cards = {
            "1": {"key": "T-1"},
            "2": {"key": "T-2"},
        }
        queue = CardQueue(_config(), _StubAdapter(cards))
        # No fields set → all zero scores → falls back to (created, id) sort.
        ordered = queue.build(["1", "2"])
        assert ordered == ["1", "2"]

    def test_malformed_labels_handled_gracefully(self):
        cards = {
            "1": {"key": "T-1", "labels": [None, "", "priority:high"]},
        }
        queue = CardQueue(_config(), _StubAdapter(cards))
        ordered = queue.build(["1"])
        assert ordered == ["1"]


# ---------------------------------------------------------------------------
# BaseRunner._maybe_reorder fallback paths
# ---------------------------------------------------------------------------


class _DummyRunner(BaseRunner):
    name = "dummy"

    def process_card(self, issue_key):  # pragma: no cover - not exercised
        return "skipped"


def _runner(cfg: Config, adapter) -> _DummyRunner:
    return _DummyRunner(cfg, adapter)


class TestMaybeReorderFallback:
    def test_queue_disabled_returns_input_unchanged(self):
        cfg = _config(parallel_queue_enabled=False)
        runner = _runner(cfg, _StubAdapter({}))
        assert runner._maybe_reorder(["a", "b", "c"]) == ["a", "b", "c"]

    def test_empty_input_returns_empty(self):
        cfg = _config()
        runner = _runner(cfg, _StubAdapter({}))
        assert runner._maybe_reorder([]) == []

    def test_single_card_returns_unchanged(self):
        cfg = _config()
        runner = _runner(cfg, _StubAdapter({}))
        assert runner._maybe_reorder(["only"]) == ["only"]

    def test_queue_exception_falls_back_silently(self, monkeypatch, capsys):
        # _signals catches per-getter exceptions, so a failing adapter
        # alone will not surface to _maybe_reorder. To genuinely exercise
        # the silent-degradation branch we swap in a CardQueue whose
        # build() raises.
        import sortafit.runners.base as base_mod

        class _BoomQueue:
            def __init__(self, config, adapter):
                pass

            def build(self, issue_ids):
                raise RuntimeError("queue exploded")

        monkeypatch.setattr(base_mod, "CardQueue", _BoomQueue)

        cfg = _config()
        runner = _runner(cfg, _StubAdapter({}))
        result = runner._maybe_reorder(["1", "2"])

        # Falls back to the original adapter ordering, no exception raised.
        assert result == ["1", "2"]
        # And a warning is logged so operators know the queue degraded.
        err = capsys.readouterr().err
        assert "CardQueue failed" in err
