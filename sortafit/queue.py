"""Sorta.Fit card queue — priority-ordered card scheduler.

Enabled with ``PARALLEL_QUEUE_ENABLED=true``. The queue is consumed lazily
by ``sortafit.runners.base.BaseRunner._maybe_reorder``; when the queue is
disabled (or raises) the runner falls back to the adapter's native
ordering with no behavior change.

Scoring signals (in precedence order):

1. Priority label match -- highest weight, runs first. Labels are
   matched exactly (case-insensitive); ``priority:<level>`` labels are
   compared by level so ``priority:low`` never counts as priority work
2. Board priority field (``priority.name`` for Jira, ``priorityLabel``
   for Linear, ``priority:`` label prefix for GitHub Issues)
3. Card age (older cards bubble up)
4. Retry/bounce count from card comments (each ``Bounced by Sorta``
   marker subtracts the bounce penalty)
"""
from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any

from sortafit.events import log_event
from sortafit.utils import log_warn


# Map of common priority strings to numeric ranks (higher is better).
# Comparisons are done after lowercasing the input. ``lowest``/``p4``/
# ``trivial`` are explicitly mapped to 0 so cards marked with the lowest
# Jira priority don't accidentally outrank a "no priority field set"
# card via the same fallback.
_PRIORITY_RANKS: dict[str, int] = {
    "highest": 4,
    "urgent": 4,
    "p0": 4,
    "high": 3,
    "p1": 3,
    "medium": 2,
    "normal": 2,
    "p2": 2,
    "low": 1,
    "p3": 1,
    "lowest": 0,
    "p4": 0,
    "trivial": 0,
}

# Match a trailing numeric timezone offset without the ISO-8601 colon
# (e.g. ``+0000`` / ``-0700``). Jira's REST API returns ``created`` in
# this form; Python 3.10's ``datetime.fromisoformat`` rejects it (the
# tolerant parser only landed in 3.11), so we normalize to ``+HH:MM``.
_OFFSET_NO_COLON = re.compile(r"([+-])(\d{2})(\d{2})$")

# Bounce-count regex copied verbatim from sortafit/runners/bounce.py:49 so
# the queue's score reflects exactly what bounce.py counts.
_BOUNCE_PATTERN = re.compile(r"Bounced by Sorta")


def _priority_rank(value: str) -> int:
    """Map a priority string to its numeric rank (0 if unknown)."""
    if not value:
        return 0
    return _PRIORITY_RANKS.get(value.strip().lower(), 0)


# Labels that encode a priority level, e.g. ``priority:low``,
# ``Priority: High``, ``priority/p1``, ``low-priority``, ``High Priority``.
_PRIORITY_PREFIX_LABEL = re.compile(r"^priority\s*[:/=_\-\s]\s*([a-z0-9]+)$")
_PRIORITY_SUFFIX_LABEL = re.compile(r"^([a-z0-9]+)\s*[:/_\-\s]\s*priority$")

# Levels a bare ``priority`` entry in ``QUEUE_PRIORITY_LABELS`` treats as
# high-priority work. ``critical``/``blocker`` are common label spellings
# that the board-field rank table doesn't carry.
_HIGH_LABEL_LEVELS = {"critical", "blocker"}
_HIGH_RANK_THRESHOLD = 3


def _normalize_label(value: Any) -> str:
    """Lowercase and strip a label; non-string / empty values become ``""``."""
    if value is None or isinstance(value, bool):
        return ""
    return str(value).strip().lower()


def _priority_label_level(label: str) -> str | None:
    """Return the level of a ``priority:<level>``-style label, else None.

    ``label`` must already be normalized (lowercase, stripped).
    """
    m = _PRIORITY_PREFIX_LABEL.match(label) or _PRIORITY_SUFFIX_LABEL.match(label)
    if not m:
        return None
    level = m.group(1)
    return None if level == "priority" else level


def _is_high_level(level: str) -> bool:
    """True when a label priority level counts as high-priority work."""
    return level in _HIGH_LABEL_LEVELS or _priority_rank(level) >= _HIGH_RANK_THRESHOLD


def _label_match(card_labels: list[str], priority_labels: list[str]) -> bool:
    """Return True when a card label matches a configured priority label.

    Matching is exact and case-insensitive -- ``urgent`` does not match
    ``not-urgent``. Labels that carry a priority level
    (``priority:<level>``, ``<level>-priority``, ...) are compared by
    level:

    * a configured ``priority:<level>`` entry matches any spelling of the
      same level (``Priority: High`` / ``high-priority``);
    * a configured bare level (``urgent``, ``p0``) matches a
      ``priority:<level>`` label of that level;
    * a configured bare ``priority`` matches the label ``priority`` and
      only *high* levels (high/highest/urgent/critical/blocker/p0/p1),
      so ``priority:low`` / ``low-priority`` never score as priority work.
    """
    if not card_labels or not priority_labels:
        return False
    needles = {_normalize_label(n) for n in priority_labels}
    needles.discard("")
    if not needles:
        return False
    needle_levels = {
        level for level in (_priority_label_level(n) for n in needles) if level
    }
    bare_priority = "priority" in needles

    for raw in card_labels:
        label = _normalize_label(raw)
        if not label:
            continue
        if label in needles:
            return True
        level = _priority_label_level(label)
        if level is None:
            continue
        if level in needle_levels or level in needles:
            return True
        if bare_priority and _is_high_level(level):
            return True
    return False


def _bounce_count(comments: str) -> int:
    """Count bounce markers in card comments."""
    if not comments:
        return 0
    return len(_BOUNCE_PATTERN.findall(comments))


def _age_days(created_iso: str, now: datetime | None = None) -> float:
    """Return the age in days for an ISO-8601 created timestamp.

    Returns 0.0 when the timestamp is empty or unparseable so a missing
    creation date contributes a neutral signal rather than crashing the
    queue.
    """
    if not created_iso:
        return 0.0
    raw = created_iso.strip()
    if not raw:
        return 0.0
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    m = _OFFSET_NO_COLON.search(raw)
    if m:
        raw = raw[: m.start()] + f"{m.group(1)}{m.group(2)}:{m.group(3)}"
    try:
        created = datetime.fromisoformat(raw)
    except ValueError:
        return 0.0
    if created.tzinfo is None:
        created = created.replace(tzinfo=timezone.utc)
    if now is None:
        now = datetime.now(timezone.utc)
    delta = now - created
    return max(0.0, delta.total_seconds() / 86400.0)


class CardQueue:
    """Priority queue for cards consumed by the parallel processor.

    The queue does not bypass the adapter -- callers pass in the issue
    IDs returned by ``adapter.get_cards_in_status(...)`` and receive the
    same IDs back in priority order.
    """

    def __init__(self, config: Any, adapter: Any) -> None:
        self.config = config
        self.adapter = adapter

    def _signals(self, issue_id: str) -> dict[str, Any]:
        """Fetch the per-card scoring signals.

        Each adapter call is wrapped so a single failing field doesn't
        knock the card out of the queue -- it just contributes a neutral
        signal for that axis.
        """
        try:
            issue_key = self.adapter.get_card_key(issue_id)
        except Exception as exc:  # noqa: BLE001 — failure-tolerant by design
            log_warn(f"CardQueue: get_card_key failed for {issue_id}: {exc}")
            issue_key = str(issue_id)

        try:
            labels = self.adapter.get_card_labels(issue_key) or []
        except Exception as exc:  # noqa: BLE001
            log_warn(f"CardQueue: get_card_labels failed for {issue_key}: {exc}")
            labels = []

        try:
            priority = self.adapter.get_card_priority(issue_key) or ""
        except Exception as exc:  # noqa: BLE001
            log_warn(f"CardQueue: get_card_priority failed for {issue_key}: {exc}")
            priority = ""

        try:
            comments = self.adapter.get_card_comments(issue_key) or ""
        except Exception as exc:  # noqa: BLE001
            log_warn(f"CardQueue: get_card_comments failed for {issue_key}: {exc}")
            comments = ""

        try:
            created_at = self.adapter.get_card_created_at(issue_key) or ""
        except Exception as exc:  # noqa: BLE001
            log_warn(f"CardQueue: get_card_created_at failed for {issue_key}: {exc}")
            created_at = ""

        return {
            "issue_id": str(issue_id),
            "issue_key": issue_key,
            "labels": list(labels),
            "priority": priority,
            "comments": comments,
            "created_at": created_at,
        }

    def score(self, signals: dict[str, Any], now: datetime | None = None) -> float:
        """Compute the composite score for a card.

        Stores the per-axis components back on ``signals`` so the verbose
        logging path can read the exact values that drove the ordering
        without recomputing (and without risk of drift if the formula
        changes later).
        """
        priority_labels = self.config.queue_priority_labels or []
        label_hit = 1 if _label_match(signals["labels"], priority_labels) else 0
        priority_rank = _priority_rank(signals["priority"])
        age = _age_days(signals["created_at"], now=now)
        bounces = _bounce_count(signals["comments"])

        score_value = (
            (label_hit * float(self.config.queue_label_weight))
            + (priority_rank * float(self.config.queue_priority_field_weight))
            + (age * float(self.config.queue_age_weight))
            - (bounces * float(self.config.queue_bounce_penalty))
        )

        signals["_label_hit"] = label_hit
        signals["_priority_rank"] = priority_rank
        signals["_age_days"] = age
        signals["_bounce_count"] = bounces
        signals["_score"] = score_value

        return score_value

    def build(self, issue_ids: list[str]) -> list[str]:
        """Reorder ``issue_ids`` by computed priority score.

        Returns a new list of IDs in the same shape as the input. Empty
        / single-card inputs are returned as-is. Sort is stable: cards
        with identical scores resolve to ``(created_at, issue_id)`` so
        ordering is deterministic across runs.
        """
        if not issue_ids:
            log_event(
                "queue_built", self.config, runner_name="queue",
                size="0", top_card_key="",
            )
            return []

        if len(issue_ids) == 1:
            # No reordering possible; skip the per-card adapter calls and
            # log a minimal event. The card key is unknown without an
            # adapter round-trip, so emit the issue id as-is.
            log_event(
                "queue_built", self.config, runner_name="queue",
                size="1", top_card_key=str(issue_ids[0]),
            )
            return list(issue_ids)

        now = datetime.now(timezone.utc)
        scored: list[tuple[float, str, str, str, dict[str, Any]]] = []
        for issue_id in issue_ids:
            signals = self._signals(issue_id)
            s = self.score(signals, now=now)
            scored.append(
                (s, signals.get("created_at") or "", str(issue_id), signals["issue_key"], signals)
            )

        scored.sort(key=lambda row: (-row[0], row[1], row[2]))

        ordered_ids = [row[2] for row in scored]
        top_key = scored[0][3] if scored else ""
        log_event(
            "queue_built", self.config, runner_name="queue",
            size=str(len(ordered_ids)), top_card_key=top_key,
        )

        # Per-card scoring breakdown is gated by a dedicated flag rather
        # than ``EVENT_LOGGING=verbose`` because ``log_event`` short-circuits
        # on anything other than ``on`` -- a verbose check there silently
        # drops the events. ``QUEUE_VERBOSE_LOGGING`` is independent of the
        # global event-logging mode (which still has to be ``on`` for
        # ``log_event`` to write at all).
        if bool(getattr(self.config, "queue_verbose_logging", False)):
            for s, _created, issue_id, issue_key, signals in scored:
                log_event(
                    "queue_card_scored", self.config, runner_name="queue",
                    card_key=issue_key,
                    issue_id=str(issue_id),
                    score=f"{s:.4f}",
                    priority=signals["priority"],
                    bounce_count=str(signals.get("_bounce_count", 0)),
                    label_match=str(bool(signals.get("_label_hit", 0))),
                    age_days=f"{signals.get('_age_days', 0.0):.4f}",
                    priority_rank=str(signals.get("_priority_rank", 0)),
                )

        return ordered_ids
