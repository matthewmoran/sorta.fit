"""Unit tests for sortafit.dashboard_view.derive_dashboard_state.

Focus: event logs where only the ``cycle_started`` / ``cycle_completed``
markers carry a ``cycle_id`` -- the shape every ``events.jsonl`` written
before ``log_event`` defaulted ``cycle_id`` to ``config.current_cycle_id``
has (``runner_started`` / ``runner_completed`` / ``card_processed`` were
logged without one). Those events must be grouped by their position
between the cycle markers, so the dashboard's active runner and
cards-in-progress are not permanently empty for old logs.
"""
from __future__ import annotations

from sortafit.dashboard_view import derive_dashboard_state

MACHINE = "machine-test-0001"


def _ev(event, runner="loop", ts="2026-11-30T10:00:00Z", cycle_id=None, **data):
    """Build an event dict exactly as ``sortafit.events.log_event`` writes it."""
    entry = {
        "timestamp": ts,
        "event": event,
        "runner": runner,
        "machine_id": MACHINE,
    }
    if cycle_id:
        entry["cycle_id"] = cycle_id
    if data:
        entry["data"] = {k: str(v) for k, v in data.items()}
    return entry


def _legacy_cycle(cycle_id, *, cards=(), runner="refine", complete=True, outcome=None):
    """A full legacy cycle: only the cycle markers carry the cycle_id."""
    events = [
        _ev("team_config_sync_started"),
        _ev("cycle_started", cycle_id=cycle_id),
        _ev("runner_started", runner=runner),
        _ev("claude_started", runner=runner),
    ]
    for key in cards:
        events.append(_ev("card_processed", runner=runner, card_key=key, outcome="success"))
    events.append(_ev("runner_completed", runner=runner, cards_processed=len(cards)))
    if complete:
        extra = {"outcome": outcome} if outcome else {}
        events.append(_ev("cycle_completed", cycle_id=cycle_id, **extra))
    return events


class TestLegacyEventsWithoutCycleId:
    def test_active_runner_from_position_in_open_cycle(self):
        events = [
            _ev("cycle_started", cycle_id="4242-1700000000"),
            _ev("runner_started", runner="refine"),
            _ev("card_processed", runner="refine", card_key="SF-1", outcome="success"),
            _ev("runner_completed", runner="refine", cards_processed="1"),
            _ev("runner_started", runner="code"),
        ]
        state = derive_dashboard_state(events, None)
        assert state["active_runner"] == "code"
        assert state["cards_in_progress"] == [
            {"card_key": "SF-1", "runner": "refine", "outcome": "success"},
        ]
        assert state["last_poll_time"] == "2026-11-30T10:00:00Z"

    def test_previous_cycle_events_not_attributed_to_current_cycle(self):
        events = _legacy_cycle("4242-1", cards=["SF-9", "SF-10"]) + [
            _ev("cycle_started", cycle_id="4242-2", ts="2026-11-30T10:05:00Z"),
            _ev("runner_started", runner="code"),
        ]
        state = derive_dashboard_state(events, None)
        assert state["active_runner"] == "code"
        assert state["cards_in_progress"] == []
        assert state["last_poll_time"] == "2026-11-30T10:05:00Z"
        assert state["last_cycle"] == {
            "outcome": "completed",
            "cycle_id": "4242-1",
            "runners": [{"name": "refine", "cards_processed": 2}],
        }

    def test_last_cycle_counts_only_runners_inside_its_markers(self):
        events = (
            _legacy_cycle("c-1", cards=["SF-1"], runner="refine")
            + _legacy_cycle("c-2", cards=["SF-2", "SF-3"], runner="code")
            # Current cycle still running; its completed runner must not
            # leak into the last *completed* cycle's summary.
            + _legacy_cycle("c-3", cards=["SF-4"], runner="review", complete=False)
        )
        state = derive_dashboard_state(events, None)
        assert state["last_cycle"]["cycle_id"] == "c-2"
        assert state["last_cycle"]["runners"] == [{"name": "code", "cards_processed": 2}]
        assert state["active_runner"] is None  # review already completed
        assert [c["card_key"] for c in state["cards_in_progress"]] == ["SF-4"]

    def test_events_between_cycles_are_unassigned(self):
        events = _legacy_cycle("c-1", cards=["SF-1"]) + [
            # Something logged after the cycle closed and before the next
            # opened belongs to neither cycle.
            _ev("card_processed", runner="refine", card_key="SF-STRAY", outcome="failed"),
            _ev("runner_started", runner="stray"),
            _ev("cycle_started", cycle_id="c-2"),
        ]
        state = derive_dashboard_state(events, None)
        assert state["active_runner"] is None
        assert state["cards_in_progress"] == []
        assert state["last_cycle"]["runners"] == [{"name": "refine", "cards_processed": 1}]

    def test_crashed_cycle_does_not_leak_into_next(self):
        events = [
            _ev("cycle_started", cycle_id="c-1"),
            _ev("runner_started", runner="refine"),
            _ev("card_processed", runner="refine", card_key="SF-1", outcome="success"),
            # process died: no runner_completed / cycle_completed for c-1
            _ev("cycle_started", cycle_id="c-2"),
            _ev("runner_started", runner="code"),
        ]
        state = derive_dashboard_state(events, None)
        assert state["active_runner"] == "code"
        assert state["cards_in_progress"] == []

    def test_auth_failed_cycle_without_started_marker(self):
        events = _legacy_cycle("c-1", cards=["SF-1"]) + [
            _ev("cycle_completed", cycle_id="c-2", outcome="auth_failed"),
        ]
        state = derive_dashboard_state(events, None)
        assert state["last_cycle"] == {
            "outcome": "auth_failed", "cycle_id": "c-2", "runners": [],
        }
        assert state["active_runner"] is None

    def test_markers_without_any_cycle_id(self):
        """Very old logs: even the cycle markers lack a cycle_id."""
        events = [
            _ev("cycle_started"),
            _ev("runner_started", runner="refine"),
            _ev("runner_completed", runner="refine", cards_processed="2"),
            _ev("cycle_completed", outcome="completed"),
            _ev("cycle_started", ts="2026-11-30T11:00:00Z"),
            _ev("runner_started", runner="code"),
            _ev("card_processed", runner="code", card_key="SF-7", outcome="success"),
        ]
        state = derive_dashboard_state(events, None)
        assert state["active_runner"] == "code"
        assert [c["card_key"] for c in state["cards_in_progress"]] == ["SF-7"]
        assert state["last_poll_time"] == "2026-11-30T11:00:00Z"
        assert state["last_cycle"]["outcome"] == "completed"
        assert state["last_cycle"]["runners"] == [{"name": "refine", "cards_processed": 2}]


class TestMixedOldAndNewEvents:
    def test_new_events_with_cycle_id_still_grouped_by_id(self):
        events = [
            _ev("cycle_started", cycle_id="c-1"),
            _ev("runner_started", runner="refine", cycle_id="c-1"),
            _ev("runner_completed", runner="refine", cycle_id="c-1", cards_processed="1"),
            _ev("cycle_completed", cycle_id="c-1"),
            _ev("cycle_started", cycle_id="c-2"),
            _ev("runner_started", runner="code", cycle_id="c-2"),
            _ev("card_processed", runner="code", cycle_id="c-2", card_key="SF-2", outcome="success"),
        ]
        state = derive_dashboard_state(events, None)
        assert state["active_runner"] == "code"
        assert [c["card_key"] for c in state["cards_in_progress"]] == ["SF-2"]
        assert state["last_cycle"]["runners"] == [{"name": "refine", "cards_processed": 1}]

    def test_explicit_cycle_id_wins_over_position(self):
        events = [
            _ev("cycle_started", cycle_id="c-1"),
            _ev("cycle_completed", cycle_id="c-1"),
            _ev("cycle_started", cycle_id="c-2"),
            # Written late, explicitly tagged for the previous cycle.
            _ev("card_processed", runner="code", cycle_id="c-1", card_key="SF-OLD", outcome="success"),
            _ev("card_processed", runner="code", card_key="SF-NEW", outcome="success"),
        ]
        state = derive_dashboard_state(events, None)
        assert [c["card_key"] for c in state["cards_in_progress"]] == ["SF-NEW"]

    def test_upgrade_mid_log(self):
        """Old cycle without ids followed by a new cycle with ids."""
        events = _legacy_cycle("c-1", cards=["SF-1"], runner="refine") + [
            _ev("cycle_started", cycle_id="c-2"),
            _ev("runner_started", runner="code", cycle_id="c-2"),
        ]
        state = derive_dashboard_state(events, None)
        assert state["active_runner"] == "code"
        assert state["last_cycle"]["runners"] == [{"name": "refine", "cards_processed": 1}]


class TestUnchangedBasics:
    def test_empty_events(self):
        state = derive_dashboard_state([], None)
        assert state == {
            "active_runner": None,
            "cards_in_progress": [],
            "last_poll_time": None,
            "last_cycle": None,
            "rate_limited": False,
        }

    def test_no_cycle_markers_at_all(self):
        events = [
            _ev("runner_started", runner="refine"),
            _ev("card_processed", runner="refine", card_key="SF-1", outcome="success"),
        ]
        state = derive_dashboard_state(events, None)
        assert state["active_runner"] is None
        assert state["cards_in_progress"] == []
        assert state["last_cycle"] is None
        assert state["last_poll_time"] is None
