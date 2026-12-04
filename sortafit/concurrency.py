"""Sorta.Fit parallel-card dispatch.

Provides ``ConflictTracker`` (in-flight work registry with file-overlap
detection) and ``dispatch_cards`` (the worker-pool driver used by
``BaseRunner.run`` when ``max_concurrent_cards > 1``).

Designed so the sequential code path (``max_concurrent_cards == 1`` or
runner doesn't ``supports_parallel``) never imports or instantiates any
of this -- behavior is byte-for-byte identical to the pre-feature loop
in that case.
"""
from __future__ import annotations

import threading
from concurrent.futures import CancelledError, Future, ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from typing import Callable, Iterable, Optional

from sortafit.events import log_event
from sortafit.utils import (
    clear_log_context,
    log_warn,
    set_log_context,
)


@dataclass
class _DispatchOutcome:
    """Per-card result from a worker, used to emit ``card_processed`` on the main thread."""

    issue_key: str
    outcome: str  # "success" | "skipped" | "failed"
    failure_category: str = ""


# Sentinel value -- a tracker entry whose predicted file set is None
# treats every overlap test as "blocked" until that entry is released.
# Pulled out as a name so the conflict-detection rule reads cleanly.
_UNKNOWN: None = None


class ConflictTracker:
    """In-flight work registry that gates dispatch on predicted file overlap.

    Each entry is a ``(card_key, predicted_files)`` pair. ``predicted_files``
    of ``None`` means "unknown" -- the conservative path: blocks every
    candidate until released.

    Two entries are considered to overlap when:
      * either side's prediction is ``None``, OR
      * the intersection of their predicted file sets is non-empty, OR
      * (``glob_aware=True``, used when ``CONFLICT_PREVENTION`` is on) a
        glob/basename in one set matches a path in the other
        (``conflict.files_overlap``).

    Otherwise they're disjoint and may run concurrently.
    """

    def __init__(self, glob_aware: bool = False) -> None:
        self._lock = threading.Lock()
        self._cv = threading.Condition(self._lock)
        self._in_flight: dict[str, Optional[set[str]]] = {}
        self._glob_aware = glob_aware

    def _shared_files(self, a: set[str], b: set[str]) -> set[str]:
        """Files (or ``a<->b`` glob matches) shared by two known predictions."""
        shared = a & b
        if self._glob_aware and not shared:
            from sortafit.conflict import files_overlap
            shared = files_overlap(a, b)
        return shared

    def _overlaps(
        self,
        a: Optional[set[str]],
        b: Optional[set[str]],
    ) -> bool:
        if a is None or b is None:
            return True
        return bool(self._shared_files(a, b))

    def find_conflicts(
        self,
        predicted: Optional[set[str]],
        exclude: Optional[str] = None,
    ) -> list[tuple[str, set[str]]]:
        """Return list of (in-flight card_key, overlapping_files) entries.

        Empty list means there is no conflict. ``overlapping_files`` is
        the actual intersection (possibly empty when one side is None,
        in which case the entire file list of the known side stands in).
        """
        with self._cv:
            return self._conflicts_locked(exclude or "", predicted)

    def can_start(
        self,
        predicted: Optional[set[str]],
        exclude: Optional[str] = None,
    ) -> bool:
        return not self.find_conflicts(predicted, exclude=exclude)

    def register(self, card_key: str, predicted: Optional[set[str]]) -> None:
        with self._cv:
            self._in_flight[card_key] = predicted
            self._cv.notify_all()

    def release(self, card_key: str) -> None:
        with self._cv:
            self._in_flight.pop(card_key, None)
            self._cv.notify_all()

    def _conflicts_locked(
        self,
        card_key: str,
        predicted: Optional[set[str]],
    ) -> list[tuple[str, set[str]]]:
        """Compute conflicts assuming the caller already holds ``self._cv``."""
        conflicts: list[tuple[str, set[str]]] = []
        for key, in_flight_predicted in self._in_flight.items():
            if key == card_key:
                continue
            if not self._overlaps(in_flight_predicted, predicted):
                continue
            if predicted is None and in_flight_predicted is None:
                overlap = set()
            elif predicted is None:
                overlap = set(in_flight_predicted or set())
            elif in_flight_predicted is None:
                overlap = set(predicted)
            else:
                overlap = self._shared_files(predicted, in_flight_predicted)
            conflicts.append((key, overlap))
        return conflicts

    def wait_and_register(
        self,
        card_key: str,
        predicted: Optional[set[str]],
        abort: Optional[threading.Event] = None,
    ) -> Optional[list[tuple[str, set[str]]]]:
        """Atomically wait until clear, then register the entry.

        Holds the condition-variable lock across the "no conflicts" check
        and the registration so two workers with overlapping predictions
        cannot both pass the gate concurrently.

        Returns the list of conflicts observed on the *first* check
        (empty when the card cleared immediately). Callers use that to
        emit a ``cards_serialized_for_conflict`` event before processing.

        When ``abort`` is set (checked on entry and every time the waiter
        wakes), returns ``None`` *without* registering -- the dispatcher uses
        this to stop queued cards once the batch hit a rate limit.
        """
        first_conflicts: Optional[list[tuple[str, set[str]]]] = None
        with self._cv:
            while True:
                if abort is not None and abort.is_set():
                    return None
                conflicts = self._conflicts_locked(card_key, predicted)
                if first_conflicts is None:
                    first_conflicts = conflicts
                if not conflicts:
                    self._in_flight[card_key] = predicted
                    self._cv.notify_all()
                    return first_conflicts or []
                self._cv.wait()


def dispatch_cards(
    issue_ids: list,
    runner,
    config,
    fetch_card_data: Callable[[object], Optional[dict]],
    process_one: Callable[[str, Optional[dict]], _DispatchOutcome],
) -> list[_DispatchOutcome]:
    """Dispatch a batch of cards to a thread pool with conflict gating.

    Args:
        issue_ids:        Raw issue IDs from the adapter (the runner resolves
                          these to ``issue_key`` before per-card work).
        runner:           The runner instance (used for ``self.name`` and
                          ``self.adapter`` for event metadata).
        config:           ``Config`` -- used for log_event.
        fetch_card_data:  Worker hook -- given an ``issue_id``, returns
                          a dict containing at least ``issue_key`` and
                          ``predicted_files`` (a set or None), or ``None``
                          to indicate "skip this card silently". Runs on
                          the worker thread before conflict gating so we
                          can do the file prediction concurrently.
        process_one:      Worker hook -- given an ``issue_key`` and the
                          fetch dict, returns a ``_DispatchOutcome``. Raises
                          ``ClaudeRateLimited`` to halt new dispatch.

    Returns the list of ``_DispatchOutcome`` results, one per processed
    card (skipped/failed/success). Cards that couldn't be fetched are
    omitted from the result list, matching today's sequential behavior
    where a ``get_card_key`` failure ``continue``s without an event.

    On ``ClaudeRateLimited`` from any worker: a shared stop event is set
    *before* that worker releases its tracker slot, so workers blocked in
    ``wait_and_register`` (or still fetching) bail out without running
    Claude; ``as_completed`` surfaces the exception immediately, pending
    (not-yet-started) tasks are cancelled via ``Future.cancel()``, workers
    already inside ``process_one`` finish their current card, and the
    exception is re-raised once all workers settle. Bailed-out cards get no
    outcome (like cancelled ones) and are picked up again next cycle.
    Worker-bug exceptions (anything other than ``ClaudeRateLimited``) are
    logged via ``log_warn`` rather than being silently swallowed -- per-card
    failures are normally converted to ``_DispatchOutcome("failed")`` inside
    ``process_one``, so any leak here is a regression worth surfacing.

    When ``config.conflict_prevention`` is on, the tracker compares
    predictions glob-aware (see ``ConflictTracker``).
    """
    from sortafit.runners.base import ClaudeRateLimited  # local import: avoids cycle

    pool_size = max(1, min(len(issue_ids), config.max_concurrent_cards))
    tracker = ConflictTracker(
        glob_aware=bool(getattr(config, "conflict_prevention", False)),
    )
    results: list[_DispatchOutcome] = []
    results_lock = threading.Lock()
    rate_limited_exc: list[BaseException] = []
    # Set as soon as any worker hits the rate limit; every other worker
    # checks it before starting Claude work.
    stop = threading.Event()

    def _worker(issue_id: object) -> None:
        if stop.is_set():
            return
        # Fetch happens off the conflict-tracker so multiple workers can
        # pull predicted-file data concurrently. Once we know the card's
        # predicted files, we wait for clearance against in-flight cards
        # and register atomically (no TOCTOU window between "clear" and
        # "registered").
        try:
            fetch_result = fetch_card_data(issue_id)
        except Exception as exc:
            log_warn(f"Worker fetch failed for {issue_id}: {exc}")
            return
        if fetch_result is None:
            return

        issue_key = fetch_result["issue_key"]
        predicted = fetch_result.get("predicted_files")

        set_log_context(issue_key)
        try:
            conflicts = tracker.wait_and_register(issue_key, predicted, abort=stop)
            if conflicts is None:
                # Rate limit hit while we waited: never registered, no-op.
                return
            try:
                if stop.is_set():
                    return  # slot released by the ``finally`` below
                if conflicts:
                    conflict_keys = sorted({k for k, _ in conflicts})
                    overlap_files: set[str] = set()
                    for _, files in conflicts:
                        overlap_files.update(files)
                    reason = "unknown_files" if predicted is None else "file_overlap"
                    log_event(
                        "cards_serialized_for_conflict", config,
                        runner_name=runner.name,
                        card_key=issue_key,
                        conflicting_card_keys=",".join(conflict_keys),
                        overlapping_files=",".join(sorted(overlap_files)),
                        reason=reason,
                    )

                outcome = process_one(issue_key, fetch_result)
                with results_lock:
                    results.append(outcome)
            except ClaudeRateLimited as exc:
                # Stop the batch *before* releasing the slot: release()
                # wakes waiters, and they must already see the stop flag.
                stop.set()
                with results_lock:
                    if not rate_limited_exc:
                        rate_limited_exc.append(exc)
                raise
            finally:
                tracker.release(issue_key)
        finally:
            clear_log_context()

    futures: list[Future] = []
    with ThreadPoolExecutor(max_workers=pool_size) as pool:
        for issue_id in issue_ids:
            futures.append(pool.submit(_worker, issue_id))

        # Use ``as_completed`` so we can react to ClaudeRateLimited the
        # moment a worker raises it, instead of waiting for every worker
        # ahead of it in submission order. Once we see one, cancel any
        # not-yet-started futures and drain the rest before re-raising.
        rate_limited_seen = False
        for fut in as_completed(futures):
            # Skip futures that we explicitly cancelled below -- those
            # raise ``CancelledError`` from ``.result()`` which is a
            # subclass of ``Exception``, so without this check every
            # cancellation would land in the "worker bug" branch.
            if fut.cancelled():
                continue
            try:
                fut.result()
            except ClaudeRateLimited:
                rate_limited_seen = True
                # Cancel any pending (not-yet-started) tasks immediately;
                # in-flight workers continue to completion.
                for f in futures:
                    if not f.done():
                        f.cancel()
            except CancelledError:
                # Cancellation is intentional (we cancelled pending tasks
                # after a rate-limit). Not a worker bug.
                continue
            except Exception as exc:
                # Per-card exceptions are handled inside ``process_one``
                # (matching ``BaseRunner.run`` semantics). A leak here
                # means a worker bug -- log it loudly so it's visible in
                # operator logs rather than being silently swallowed.
                log_warn(
                    f"Worker leaked exception (this is a worker bug): {exc}"
                )

        if rate_limited_seen:
            raise rate_limited_exc[0]  # type: ignore[misc]

    return results
