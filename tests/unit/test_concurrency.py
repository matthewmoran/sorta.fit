"""Unit tests for sortafit.concurrency -- conflict tracker + worker pool."""
from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

import pytest

from sortafit.concurrency import ConflictTracker, _DispatchOutcome, dispatch_cards
from sortafit.config import Config
from sortafit.runners.base import ClaudeRateLimited


def _config(tmp_path: Path, max_concurrent: int = 4) -> Config:
    (tmp_path / ".sorta").mkdir(exist_ok=True)
    return Config(
        board_adapter="jira",
        board_domain="test.atlassian.net",
        board_project_key="TEST",
        target_repo=str(tmp_path),
        sorta_root=str(tmp_path),
        event_logging="on",
        max_concurrent_cards=max_concurrent,
    )


@dataclass
class _FakeRunner:
    """Minimal stand-in for a BaseRunner -- exposes ``name`` and ``adapter``."""
    name: str = "code"
    adapter: object = None


class TestConflictTrackerOverlap:
    def test_disjoint_sets_do_not_conflict(self):
        t = ConflictTracker()
        t.register("A", {"a.py", "b.py"})
        assert t.can_start({"c.py", "d.py"}) is True

    def test_overlapping_sets_conflict(self):
        t = ConflictTracker()
        t.register("A", {"a.py", "shared.py"})
        assert t.can_start({"shared.py", "c.py"}) is False
        conflicts = t.find_conflicts({"shared.py"})
        assert len(conflicts) == 1
        key, files = conflicts[0]
        assert key == "A"
        assert "shared.py" in files

    def test_unknown_blocks_everything(self):
        t = ConflictTracker()
        t.register("A", None)
        assert t.can_start({"only.py"}) is False
        assert t.can_start(None) is False

    def test_unknown_candidate_blocks_against_known(self):
        t = ConflictTracker()
        t.register("A", {"a.py"})
        assert t.can_start(None) is False

    def test_release_unblocks(self):
        t = ConflictTracker()
        t.register("A", {"a.py"})
        assert t.can_start({"a.py"}) is False
        t.release("A")
        assert t.can_start({"a.py"}) is True

    def test_empty_in_flight_allows_anything(self):
        t = ConflictTracker()
        assert t.can_start(None) is True
        assert t.can_start(set()) is True
        assert t.can_start({"a.py"}) is True


class TestConflictTrackerWaitAndRegister:
    """Direct tests on the atomic wait-and-register operation. The older
    ``wait_until_clear`` method was removed (TOCTOU window); these tests
    pin the replacement so the contract stays explicit.
    """

    def test_returns_immediately_when_clear(self):
        t = ConflictTracker()
        conflicts = t.wait_and_register("X", {"x.py"})
        assert conflicts == []

    def test_returns_first_conflict_set(self):
        t = ConflictTracker()
        t.register("A", {"shared.py"})

        def _release_later():
            time.sleep(0.05)
            t.release("A")
        threading.Thread(target=_release_later).start()
        conflicts = t.wait_and_register("X", {"shared.py"})
        # When X cleared, A had been released so it isn't in the in-flight
        # snapshot any more. The first conflict observed (against A) is
        # what's returned -- callers use it to emit the serialization event.
        assert len(conflicts) == 1
        assert conflicts[0][0] == "A"

    def test_waits_for_release(self):
        t = ConflictTracker()
        t.register("A", {"shared.py"})
        started = threading.Event()
        finished = threading.Event()

        def _waiter():
            started.set()
            t.wait_and_register("X", {"shared.py"})
            finished.set()

        threading.Thread(target=_waiter).start()
        started.wait(timeout=1)
        assert not finished.is_set()
        t.release("A")
        finished.wait(timeout=1)
        assert finished.is_set()


class TestDispatchCards:
    def test_disjoint_cards_run_concurrently(self, tmp_path):
        cfg = _config(tmp_path, max_concurrent=2)
        started = {"a": threading.Event(), "b": threading.Event()}
        order_lock = threading.Lock()
        order: list[str] = []

        def fetch(issue_id):
            return {
                "issue_key": issue_id,
                "predicted_files": {f"{issue_id}.py"},
            }

        def process_one(issue_key, fetch_result):
            with order_lock:
                order.append(f"start:{issue_key}")
            started[issue_key].set()
            # wait for the other to start so we know they run concurrently
            other = "b" if issue_key == "a" else "a"
            started[other].wait(timeout=1)
            with order_lock:
                order.append(f"end:{issue_key}")
            return _DispatchOutcome(issue_key, "success")

        results = dispatch_cards(["a", "b"], _FakeRunner(), cfg, fetch, process_one)
        assert {r.issue_key for r in results} == {"a", "b"}
        assert all(r.outcome == "success" for r in results)
        # Both started before either ended -- concurrent.
        assert order.index("end:a") > order.index("start:b")
        assert order.index("end:b") > order.index("start:a")

    def test_overlapping_cards_serialize(self, tmp_path):
        cfg = _config(tmp_path, max_concurrent=2)
        a_started = threading.Event()
        a_can_finish = threading.Event()
        order: list[str] = []
        order_lock = threading.Lock()

        def fetch(issue_id):
            return {
                "issue_key": issue_id,
                # both predict the same file -- must serialize
                "predicted_files": {"shared.py"},
            }

        def process_one(issue_key, fetch_result):
            with order_lock:
                order.append(f"start:{issue_key}")
            if issue_key == "a":
                a_started.set()
                a_can_finish.wait(timeout=1)
            with order_lock:
                order.append(f"end:{issue_key}")
            return _DispatchOutcome(issue_key, "success")

        def runner():
            return dispatch_cards(["a", "b"], _FakeRunner(), cfg, fetch, process_one)

        result_holder = {}
        def _go():
            result_holder["results"] = runner()
        thread = threading.Thread(target=_go)
        thread.start()

        a_started.wait(timeout=1)
        # b should NOT have started yet (waiting on conflict)
        time.sleep(0.05)
        with order_lock:
            assert "start:b" not in order

        a_can_finish.set()
        thread.join(timeout=2)
        assert "results" in result_holder
        assert {r.issue_key for r in result_holder["results"]} == {"a", "b"}
        # b started only after a finished
        assert order.index("end:a") < order.index("start:b")

    def test_unknown_files_serialize_against_all(self, tmp_path):
        cfg = _config(tmp_path, max_concurrent=2)
        a_started = threading.Event()
        a_can_finish = threading.Event()
        order: list[str] = []
        order_lock = threading.Lock()

        def fetch(issue_id):
            # First card has known files, second has None -> must serialize
            predicted = None if issue_id == "b" else {"a.py"}
            return {"issue_key": issue_id, "predicted_files": predicted}

        def process_one(issue_key, fetch_result):
            with order_lock:
                order.append(f"start:{issue_key}")
            if issue_key == "a":
                a_started.set()
                a_can_finish.wait(timeout=1)
            with order_lock:
                order.append(f"end:{issue_key}")
            return _DispatchOutcome(issue_key, "success")

        thread = threading.Thread(
            target=lambda: dispatch_cards(["a", "b"], _FakeRunner(), cfg, fetch, process_one),
        )
        thread.start()
        a_started.wait(timeout=1)
        time.sleep(0.05)
        with order_lock:
            assert "start:b" not in order
        a_can_finish.set()
        thread.join(timeout=2)
        assert order.index("end:a") < order.index("start:b")

    def test_pool_size_respects_max_concurrent_cards(self, tmp_path):
        cfg = _config(tmp_path, max_concurrent=2)
        active = []
        max_active = [0]
        active_lock = threading.Lock()

        def fetch(issue_id):
            return {
                "issue_key": issue_id,
                "predicted_files": {f"{issue_id}.py"},
            }

        def process_one(issue_key, fetch_result):
            with active_lock:
                active.append(issue_key)
                max_active[0] = max(max_active[0], len(active))
            time.sleep(0.05)
            with active_lock:
                active.remove(issue_key)
            return _DispatchOutcome(issue_key, "success")

        dispatch_cards(["a", "b", "c", "d"], _FakeRunner(), cfg, fetch, process_one)
        assert max_active[0] <= 2

    def test_pool_size_capped_at_batch_size(self, tmp_path):
        cfg = _config(tmp_path, max_concurrent=8)
        # Only 1 issue -- pool should still work without idling 7 threads.
        def fetch(issue_id):
            return {"issue_key": issue_id, "predicted_files": {f"{issue_id}.py"}}
        def process_one(issue_key, fetch_result):
            return _DispatchOutcome(issue_key, "success")
        results = dispatch_cards(["only"], _FakeRunner(), cfg, fetch, process_one)
        assert len(results) == 1
        assert results[0].outcome == "success"

    def test_claude_rate_limited_propagates(self, tmp_path):
        cfg = _config(tmp_path, max_concurrent=2)

        def fetch(issue_id):
            return {"issue_key": issue_id, "predicted_files": {f"{issue_id}.py"}}

        def process_one(issue_key, fetch_result):
            if issue_key == "rate":
                raise ClaudeRateLimited(reset_epoch=12345)
            return _DispatchOutcome(issue_key, "success")

        with pytest.raises(ClaudeRateLimited):
            dispatch_cards(["rate", "a", "b"], _FakeRunner(), cfg, fetch, process_one)

    def test_worker_exception_does_not_kill_other_workers(self, tmp_path):
        cfg = _config(tmp_path, max_concurrent=2)

        def fetch(issue_id):
            return {"issue_key": issue_id, "predicted_files": {f"{issue_id}.py"}}

        def process_one(issue_key, fetch_result):
            if issue_key == "boom":
                # process_one is responsible for converting exceptions into
                # _DispatchOutcome("failed"). The dispatcher must still
                # finish the others.
                return _DispatchOutcome(issue_key, "failed", "test_failure")
            return _DispatchOutcome(issue_key, "success")

        results = dispatch_cards(["boom", "ok"], _FakeRunner(), cfg, fetch, process_one)
        outcomes = {r.issue_key: r.outcome for r in results}
        assert outcomes["boom"] == "failed"
        assert outcomes["ok"] == "success"

    def test_fetch_failure_skips_card_silently(self, tmp_path):
        cfg = _config(tmp_path, max_concurrent=2)

        def fetch(issue_id):
            if issue_id == "bad":
                return None
            return {"issue_key": issue_id, "predicted_files": {f"{issue_id}.py"}}

        def process_one(issue_key, fetch_result):
            return _DispatchOutcome(issue_key, "success")

        results = dispatch_cards(["bad", "ok"], _FakeRunner(), cfg, fetch, process_one)
        # bad is silently dropped; ok succeeds
        assert {r.issue_key for r in results} == {"ok"}

    def test_overlapping_cards_never_run_concurrently_under_load(self, tmp_path):
        """Regression test for the TOCTOU window between "wait_until_clear" and
        "register". With N workers all predicting the same file, max
        in-flight count must never exceed 1 -- otherwise the conflict
        guarantee is silently broken.
        """
        cfg = _config(tmp_path, max_concurrent=4)
        active = []
        max_active = [0]
        active_lock = threading.Lock()

        def fetch(issue_id):
            return {"issue_key": issue_id, "predicted_files": {"shared.py"}}

        def process_one(issue_key, fetch_result):
            with active_lock:
                active.append(issue_key)
                max_active[0] = max(max_active[0], len(active))
            # Hold long enough that any TOCTOU window would manifest as
            # multiple workers seeing each other in `active`.
            time.sleep(0.02)
            with active_lock:
                active.remove(issue_key)
            return _DispatchOutcome(issue_key, "success")

        results = dispatch_cards(
            ["a", "b", "c", "d", "e", "f"],
            _FakeRunner(), cfg, fetch, process_one,
        )
        assert max_active[0] == 1, (
            f"Conflicting cards ran concurrently (max in flight = "
            f"{max_active[0]}) -- TOCTOU regression"
        )
        assert {r.issue_key for r in results} == {"a", "b", "c", "d", "e", "f"}

    def test_wait_and_register_is_atomic(self):
        """Direct check on ConflictTracker.wait_and_register: between
        "no conflicts" and "registered" there must be no observable gap.
        """
        t = ConflictTracker()
        starts = []
        starts_lock = threading.Lock()

        def race():
            # Each thread predicts the same file, so only ONE can ever be
            # registered at a time.
            t.wait_and_register(threading.current_thread().name, {"f.py"})
            with starts_lock:
                starts.append(threading.current_thread().name)
            time.sleep(0.01)
            t.release(threading.current_thread().name)

        threads = [threading.Thread(target=race, name=f"w{i}") for i in range(8)]
        for th in threads:
            th.start()
        for th in threads:
            th.join(timeout=2)
        assert len(starts) == 8

    def test_worker_leak_exception_is_logged(self, tmp_path, capsys):
        """Issue #5: a non-rate-limited worker exception must be logged
        via ``log_warn`` so it isn't silently swallowed.
        """
        cfg = _config(tmp_path, max_concurrent=2)

        def fetch(issue_id):
            return {"issue_key": issue_id, "predicted_files": {f"{issue_id}.py"}}

        def process_one(issue_key, fetch_result):
            if issue_key == "boom":
                # Bypass per-card normal handling: raise from process_one to
                # simulate a worker bug that leaks through dispatch_cards.
                raise RuntimeError("worker bug: NameError style leak")
            return _DispatchOutcome(issue_key, "success")

        # Should not raise; the leak is logged.
        results = dispatch_cards(
            ["boom", "ok"], _FakeRunner(), cfg, fetch, process_one,
        )
        # "ok" still ran to success.
        assert any(r.issue_key == "ok" and r.outcome == "success" for r in results)
        # The leak surfaces as a warning on stderr (log_warn writes to stderr).
        captured = capsys.readouterr()
        assert "worker bug" in captured.err.lower() or "leaked exception" in captured.err.lower()

    def test_cancelled_workers_are_not_logged_as_bugs(self, tmp_path, capsys):
        """Issue #3 regression: when a worker raises ClaudeRateLimited and
        the dispatcher cancels pending tasks, ``Future.result()`` raises
        ``CancelledError`` (a subclass of ``Exception``). We must not log
        cancelled futures as "worker bug" warnings -- cancellation is the
        intentional cleanup path.
        """
        cfg = _config(tmp_path, max_concurrent=2)

        rate_started = threading.Event()
        # Make rate limit fire AFTER pending tasks would have been queued
        # but before they could run, so the cancel actually has work to do.

        def fetch(issue_id):
            return {"issue_key": issue_id, "predicted_files": {f"{issue_id}.py"}}

        def process_one(issue_key, fetch_result):
            if issue_key == "rate":
                rate_started.set()
                raise ClaudeRateLimited(reset_epoch=99)
            # For "later" cards, hold long enough that one or more get
            # cancelled. The first card that runs sets the rate flag, then
            # its cancellation propagates.
            rate_started.wait(timeout=0.5)
            time.sleep(0.05)
            return _DispatchOutcome(issue_key, "success")

        with pytest.raises(ClaudeRateLimited):
            dispatch_cards(
                ["rate", "a", "b", "c", "d", "e", "f", "g"],
                _FakeRunner(), cfg, fetch, process_one,
            )

        captured = capsys.readouterr()
        # Critical: no "worker bug" noise for cancelled futures.
        assert "worker bug" not in captured.err.lower()
        assert "leaked exception" not in captured.err.lower()

    def test_serialization_event_is_logged(self, tmp_path):
        import json
        cfg = _config(tmp_path, max_concurrent=2)

        # Gate ``b``'s fetch on ``a`` having registered with the tracker so
        # the test is deterministic regardless of ThreadPoolExecutor's
        # worker-start order. Without this, ``b`` could race ahead of ``a``
        # and end up being the registered (not the serialized) card,
        # depending on scheduling.
        a_registered = threading.Event()
        a_can_finish = threading.Event()

        def fetch(issue_id):
            if issue_id == "b":
                # Wait until a has registered with the tracker so b
                # observes a's predicted files and serializes against it.
                a_registered.wait(timeout=1)
            return {"issue_key": issue_id, "predicted_files": {"shared.py"}}

        def process_one(issue_key, fetch_result):
            if issue_key == "a":
                # By the time process_one runs, wait_and_register has
                # already registered ``a`` with the tracker -- safe to
                # release ``b``'s fetch.
                a_registered.set()
                a_can_finish.wait(timeout=1)
            return _DispatchOutcome(issue_key, "success")

        thread = threading.Thread(
            target=lambda: dispatch_cards(["a", "b"], _FakeRunner(), cfg, fetch, process_one),
        )
        thread.start()
        a_registered.wait(timeout=1)
        # Give b time to reach wait_and_register and observe the conflict
        # before we let a finish.
        time.sleep(0.05)
        a_can_finish.set()
        thread.join(timeout=2)

        events = [
            json.loads(line)
            for line in (tmp_path / ".sorta" / "events.jsonl").read_text().splitlines()
            if line
        ]
        kinds = {e["event"] for e in events}
        assert "cards_serialized_for_conflict" in kinds
        serialized = [e for e in events if e["event"] == "cards_serialized_for_conflict"]
        # Exactly one serialization event with the overlapping file. Don't
        # pin the serialized card_key -- with deterministic ordering above
        # it should be ``b``, but the contract is "exactly one of the two
        # was serialized against the other on shared.py".
        assert len(serialized) == 1
        assert serialized[0]["data"]["card_key"] == "b"
        assert "a" in serialized[0]["data"]["conflicting_card_keys"]
        assert "shared.py" in serialized[0]["data"]["overlapping_files"]


class TestRateLimitStopsWaitingWorkers:
    """Bug 9: once one card hits the rate limit, workers already blocked in
    ``wait_and_register`` (or about to start) must not go on to run Claude."""

    def test_waiting_worker_does_not_process_after_rate_limit(self, tmp_path):
        cfg = _config(tmp_path, max_concurrent=2)
        processed: list[str] = []
        lock = threading.Lock()
        b_waiting = threading.Event()

        def fetch(issue_id):
            if issue_id == "b":
                b_waiting.set()
            # Same file -> b must wait on a's tracker slot.
            return {"issue_key": issue_id, "predicted_files": {"shared.py"}}

        def process_one(issue_key, fetch_result):
            with lock:
                processed.append(issue_key)
            if issue_key == "a":
                b_waiting.wait(timeout=2)
                time.sleep(0.1)  # let b reach wait_and_register
                raise ClaudeRateLimited(reset_epoch=1)
            return _DispatchOutcome(issue_key, "success")

        with pytest.raises(ClaudeRateLimited):
            dispatch_cards(["a", "b"], _FakeRunner(), cfg, fetch, process_one)
        assert processed == ["a"]

    def test_tracker_wait_aborts_when_event_set(self):
        t = ConflictTracker()
        t.register("A", {"f.py"})
        abort = threading.Event()
        box = {}

        def _waiter():
            box["result"] = t.wait_and_register("X", {"f.py"}, abort=abort)

        th = threading.Thread(target=_waiter)
        th.start()
        time.sleep(0.05)
        abort.set()
        t.release("A")  # wakes the waiter
        th.join(timeout=2)
        assert not th.is_alive()
        assert box["result"] is None
        # X was never registered.
        assert t.can_start({"f.py"}) is True

    def test_worker_mid_fetch_skips_after_rate_limit(self, tmp_path):
        """A disjoint card that was still fetching when a sibling hit the
        limit must not start Claude once its fetch completes."""
        cfg = _config(tmp_path, max_concurrent=2)
        processed: list[str] = []
        lock = threading.Lock()
        limited = threading.Event()
        b_fetching = threading.Event()

        def fetch(issue_id):
            if issue_id == "a":
                # Make sure b is genuinely running concurrently (mid-fetch).
                assert b_fetching.wait(timeout=2)
            else:
                b_fetching.set()
                limited.wait(timeout=2)
                time.sleep(0.2)  # let a's worker record the rate limit
            return {"issue_key": issue_id, "predicted_files": {f"{issue_id}.py"}}

        def process_one(issue_key, fetch_result):
            with lock:
                processed.append(issue_key)
            if issue_key == "a":
                try:
                    raise ClaudeRateLimited(reset_epoch=1)
                finally:
                    limited.set()
            return _DispatchOutcome(issue_key, "success")

        with pytest.raises(ClaudeRateLimited):
            dispatch_cards(["a", "b"], _FakeRunner(), cfg, fetch, process_one)
        assert processed == ["a"]


class TestGlobAwareTracker:
    def test_glob_overlap_blocks_when_enabled(self):
        t = ConflictTracker(glob_aware=True)
        t.register("A", {"sortafit/runners/*.py"})
        assert t.can_start({"sortafit/runners/code.py"}) is False
        assert t.can_start({"docs/x.md"}) is True

    def test_exact_match_only_by_default(self):
        t = ConflictTracker()
        t.register("A", {"sortafit/runners/*.py"})
        assert t.can_start({"sortafit/runners/code.py"}) is True

    def test_dispatch_uses_glob_overlap_when_conflict_prevention_on(self, tmp_path):
        cfg = _config(tmp_path, max_concurrent=2)
        cfg.conflict_prevention = True
        active: list[str] = []
        max_active = [0]
        lock = threading.Lock()

        def fetch(issue_id):
            files = {"pkg/*.py"} if issue_id == "a" else {"pkg/mod.py"}
            return {"issue_key": issue_id, "predicted_files": files}

        def process_one(issue_key, fetch_result):
            with lock:
                active.append(issue_key)
                max_active[0] = max(max_active[0], len(active))
            time.sleep(0.05)
            with lock:
                active.remove(issue_key)
            return _DispatchOutcome(issue_key, "success")

        dispatch_cards(["a", "b"], _FakeRunner(), cfg, fetch, process_one)
        assert max_active[0] == 1
