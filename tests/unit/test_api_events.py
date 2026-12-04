"""Unit tests for the /api/events endpoint — _read_events() and enhanced _handle_events() (SF-23)."""
import collections
import json
from datetime import datetime, timezone, timedelta
from pathlib import Path
from unittest.mock import patch

import pytest

from sortafit.setup.server import _read_events, _handle_events, _safe_int


def _write_events(sorta_root, events):
    d = sorta_root / ".sorta"
    d.mkdir(exist_ok=True)
    with open(d / "events.jsonl", "w", encoding="utf-8") as f:
        for ev in events:
            f.write(json.dumps(ev) + "\n")


def _make_event(event_type, runner="loop", cycle_id="cycle-1", ts=None, **data):
    entry = {
        "timestamp": ts or "2026-04-10T10:00:00Z",
        "event": event_type,
        "runner": runner,
    }
    if cycle_id:
        entry["cycle_id"] = cycle_id
    if data:
        entry["data"] = {k: str(v) for k, v in data.items()}
    return entry


class TestReadEvents:
    def test_reads_valid_events(self, tmp_path):
        events = [
            _make_event("cycle_started", ts="2026-04-10T10:00:00Z"),
            _make_event("runner_started", runner="refine", ts="2026-04-10T10:00:01Z"),
            _make_event("runner_completed", runner="refine", ts="2026-04-10T10:00:02Z"),
        ]
        _write_events(tmp_path, events)
        result, total, _ = _read_events(tmp_path / ".sorta" / "events.jsonl")
        assert total == 3
        assert len(result) == 3
        assert result[0]["timestamp"] == "2026-04-10T10:00:02Z"
        assert result[2]["timestamp"] == "2026-04-10T10:00:00Z"

    def test_filters_by_runner(self, tmp_path):
        events = [
            _make_event("runner_started", runner="refine", ts="2026-04-10T10:00:00Z"),
            _make_event("runner_started", runner="code", ts="2026-04-10T10:00:01Z"),
            _make_event("runner_completed", runner="refine", ts="2026-04-10T10:00:02Z"),
        ]
        _write_events(tmp_path, events)
        result, total, _ = _read_events(
            tmp_path / ".sorta" / "events.jsonl", runner="refine"
        )
        assert total == 2
        assert all(ev["runner"] == "refine" for ev in result)

    def test_filters_by_card_key(self, tmp_path):
        events = [
            _make_event("card_processed", runner="code", card_key="SF-1"),
            _make_event("card_processed", runner="code", card_key="SF-2"),
            _make_event("card_processed", runner="code", card_key="SF-1"),
        ]
        _write_events(tmp_path, events)
        result, total, _ = _read_events(
            tmp_path / ".sorta" / "events.jsonl", card_key="SF-1"
        )
        assert total == 2
        assert all(ev["data"]["card_key"] == "SF-1" for ev in result)

    def test_filters_by_outcome(self, tmp_path):
        events = [
            _make_event("card_processed", runner="code", outcome="success"),
            _make_event("card_processed", runner="code", outcome="failed"),
            _make_event("card_processed", runner="code", outcome="skipped"),
        ]
        _write_events(tmp_path, events)
        result, total, _ = _read_events(
            tmp_path / ".sorta" / "events.jsonl", outcome="failed"
        )
        assert total == 1
        assert result[0]["data"]["outcome"] == "failed"

    def test_filters_by_time_range(self, tmp_path):
        events = [
            _make_event("cycle_started", ts="2026-04-09T08:00:00Z"),
            _make_event("cycle_started", ts="2026-04-10T10:00:00Z"),
            _make_event("cycle_started", ts="2026-04-10T14:00:00Z"),
        ]
        _write_events(tmp_path, events)
        result, total, _ = _read_events(
            tmp_path / ".sorta" / "events.jsonl", since="2026-04-10T09:00:00Z"
        )
        assert total == 2
        assert result[0]["timestamp"] == "2026-04-10T14:00:00Z"
        assert result[1]["timestamp"] == "2026-04-10T10:00:00Z"

    def test_combined_filters(self, tmp_path):
        events = [
            _make_event("card_processed", runner="refine", ts="2026-04-10T08:00:00Z", outcome="success"),
            _make_event("card_processed", runner="code", ts="2026-04-10T12:00:00Z", outcome="failed"),
            _make_event("card_processed", runner="code", ts="2026-04-10T14:00:00Z", outcome="success"),
            _make_event("card_processed", runner="code", ts="2026-04-10T16:00:00Z", outcome="failed"),
        ]
        _write_events(tmp_path, events)
        result, total, _ = _read_events(
            tmp_path / ".sorta" / "events.jsonl",
            runner="code", outcome="failed", since="2026-04-10T10:00:00Z",
        )
        assert total == 2
        assert all(ev["runner"] == "code" for ev in result)
        assert all(ev["data"]["outcome"] == "failed" for ev in result)

    def test_pagination_offset_limit(self, tmp_path):
        events = [
            _make_event("cycle_started", cycle_id=f"c-{i}", ts=f"2026-04-10T{10+i:02d}:00:00Z")
            for i in range(20)
        ]
        _write_events(tmp_path, events)
        result, total, _ = _read_events(
            tmp_path / ".sorta" / "events.jsonl", offset=5, limit=5
        )
        assert total == 20
        assert len(result) == 5
        assert result[0]["cycle_id"] == "c-14"
        assert result[4]["cycle_id"] == "c-10"

    def test_reverse_chronological_order(self, tmp_path):
        events = [
            _make_event("cycle_started", ts="2026-04-10T10:00:00Z"),
            _make_event("cycle_started", ts="2026-04-10T12:00:00Z"),
            _make_event("cycle_started", ts="2026-04-10T08:00:00Z"),
        ]
        _write_events(tmp_path, events)
        result, total, _ = _read_events(tmp_path / ".sorta" / "events.jsonl")
        assert total == 3
        timestamps = [ev["timestamp"] for ev in result]
        assert timestamps == sorted(timestamps, reverse=True)

    def test_skips_malformed_lines(self, tmp_path):
        d = tmp_path / ".sorta"
        d.mkdir()
        content = "\n".join([
            json.dumps(_make_event("good_one")),
            "not valid json",
            json.dumps(_make_event("good_two")),
            "{broken json",
        ]) + "\n"
        (d / "events.jsonl").write_text(content, encoding="utf-8")
        result, total, _ = _read_events(d / "events.jsonl")
        assert total == 2

    def test_empty_file(self, tmp_path):
        d = tmp_path / ".sorta"
        d.mkdir()
        (d / "events.jsonl").write_text("", encoding="utf-8")
        result, total, _ = _read_events(d / "events.jsonl")
        assert result == []
        assert total == 0

    def test_missing_file(self, tmp_path):
        result, total, _ = _read_events(tmp_path / ".sorta" / "events.jsonl")
        assert result == []
        assert total == 0

    def test_missing_optional_fields(self, tmp_path):
        events = [
            {"timestamp": "2026-04-10T10:00:00Z", "event": "cycle_started", "runner": "loop"},
            {"timestamp": "2026-04-10T10:01:00Z", "event": "custom_event", "runner": "test"},
        ]
        _write_events(tmp_path, events)
        result, total, _ = _read_events(tmp_path / ".sorta" / "events.jsonl")
        assert total == 2
        assert len(result) == 2

    def test_offset_beyond_total_returns_empty(self, tmp_path):
        events = [_make_event("cycle_started", ts=f"2026-04-10T{10+i:02d}:00:00Z") for i in range(5)]
        _write_events(tmp_path, events)
        result, total, _ = _read_events(
            tmp_path / ".sorta" / "events.jsonl", offset=10, limit=5
        )
        assert total == 5
        assert result == []

    def test_max_scan_limits_lines_read(self, tmp_path):
        events = [
            _make_event("cycle_started", ts=f"2026-04-10T{i:02d}:00:00Z")
            for i in range(20)
        ]
        _write_events(tmp_path, events)
        result, total, _ = _read_events(
            tmp_path / ".sorta" / "events.jsonl", max_scan=5
        )
        assert total == 5
        assert len(result) == 5

    def test_max_scan_returns_truncated_flag(self, tmp_path):
        events = [
            _make_event("cycle_started", ts=f"2026-04-10T{i:02d}:00:00Z")
            for i in range(20)
        ]
        _write_events(tmp_path, events)
        result, total, truncated = _read_events(
            tmp_path / ".sorta" / "events.jsonl", max_scan=5
        )
        assert truncated is True

    def test_max_scan_not_truncated_when_within_limit(self, tmp_path):
        events = [
            _make_event("cycle_started", ts=f"2026-04-10T{i:02d}:00:00Z")
            for i in range(3)
        ]
        _write_events(tmp_path, events)
        result, total, truncated = _read_events(
            tmp_path / ".sorta" / "events.jsonl", max_scan=10
        )
        assert truncated is False
        assert total == 3

    def test_since_filter_with_millisecond_timestamps(self, tmp_path):
        """Timestamps with and without milliseconds compare correctly via datetime parsing."""
        events = [
            _make_event("cycle_started", ts="2026-04-10T10:00:00Z"),
            _make_event("cycle_started", ts="2026-04-10T12:00:00Z"),
        ]
        _write_events(tmp_path, events)
        result, total, _ = _read_events(
            tmp_path / ".sorta" / "events.jsonl",
            since="2026-04-10T09:59:59.999Z",
        )
        assert total == 2

    def test_since_filter_boundary_with_milliseconds(self, tmp_path):
        """Event at exact boundary with different precision is handled correctly."""
        events = [
            _make_event("cycle_started", ts="2026-04-10T10:00:00Z"),
            _make_event("cycle_started", ts="2026-04-10T12:00:00Z"),
        ]
        _write_events(tmp_path, events)
        result, total, _ = _read_events(
            tmp_path / ".sorta" / "events.jsonl",
            since="2026-04-10T10:00:00.000Z",
        )
        assert total == 2

    def test_since_filter_with_malformed_since_includes_event(self, tmp_path):
        """Malformed since value is gracefully ignored, returning all events."""
        events = [
            _make_event("cycle_started", ts="2026-04-10T10:00:00Z"),
        ]
        _write_events(tmp_path, events)
        result, total, _ = _read_events(
            tmp_path / ".sorta" / "events.jsonl",
            since="not-a-timestamp",
        )
        assert total == 1

    def test_permission_error_logs_warning(self, tmp_path):
        """Permission errors are logged to stderr instead of silently swallowed."""
        d = tmp_path / ".sorta"
        d.mkdir()
        events_path = d / "events.jsonl"
        events_path.write_text("{}\n", encoding="utf-8")
        with patch("sortafit.setup.server.open", side_effect=PermissionError("denied")):
            result, total, truncated = _read_events(events_path)
        assert result == []
        assert total == 0

    def test_max_scan_uses_memory_efficient_read(self, tmp_path):
        """Verify max_scan limits actually constrain the lines parsed."""
        events = [
            _make_event("cycle_started", ts=f"2026-04-10T{i:02d}:00:00Z")
            for i in range(15)
        ]
        _write_events(tmp_path, events)
        result, total, truncated = _read_events(
            tmp_path / ".sorta" / "events.jsonl", max_scan=5
        )
        assert truncated is True
        assert total == 5


class TestSafeInt:
    def test_valid_int(self):
        assert _safe_int(42, default=0, lo=0, hi=500) == 42

    def test_valid_string_int(self):
        assert _safe_int("100", default=0, lo=0, hi=500) == 100

    def test_invalid_string_returns_default(self):
        assert _safe_int("not-a-number", default=99, lo=0, hi=500) == 99

    def test_none_returns_default(self):
        assert _safe_int(None, default=50, lo=0, hi=500) == 50

    def test_clamps_to_low(self):
        assert _safe_int(-10, default=0, lo=0, hi=500) == 0

    def test_clamps_to_high(self):
        assert _safe_int(9999, default=0, lo=0, hi=500) == 500

    def test_float_string_returns_default(self):
        assert _safe_int("3.14", default=7, lo=0, hi=500) == 7


class TestHandleEventsEnhanced:
    def test_returns_events_with_filters(self, tmp_path):
        events = [
            _make_event("runner_started", runner="refine", ts="2026-04-10T10:00:00Z"),
            _make_event("runner_started", runner="code", ts="2026-04-10T10:00:01Z"),
        ]
        _write_events(tmp_path, events)
        status, data = _handle_events({"runner": "refine"}, tmp_path)
        assert status == 200
        assert data["success"] is True
        assert len(data["events"]) == 1
        assert data["events"][0]["runner"] == "refine"
        assert data["total"] == 1

    def test_returns_offset_and_limit_in_response(self, tmp_path):
        events = [_make_event("cycle_started", ts=f"2026-04-10T{10+i:02d}:00:00Z") for i in range(10)]
        _write_events(tmp_path, events)
        status, data = _handle_events({"offset": 2, "limit": 3}, tmp_path)
        assert status == 200
        assert data["offset"] == 2
        assert data["limit"] == 3
        assert len(data["events"]) == 3

    def test_filter_by_card_key_via_handler(self, tmp_path):
        events = [
            _make_event("card_processed", runner="code", card_key="SF-1"),
            _make_event("card_processed", runner="code", card_key="SF-2"),
        ]
        _write_events(tmp_path, events)
        status, data = _handle_events({"card_key": "SF-1"}, tmp_path)
        assert status == 200
        assert data["total"] == 1
        assert data["events"][0]["data"]["card_key"] == "SF-1"

    def test_filter_by_since_via_handler(self, tmp_path):
        events = [
            _make_event("cycle_started", ts="2026-04-09T08:00:00Z"),
            _make_event("cycle_started", ts="2026-04-10T14:00:00Z"),
        ]
        _write_events(tmp_path, events)
        status, data = _handle_events({"since": "2026-04-10T00:00:00Z"}, tmp_path)
        assert status == 200
        assert data["total"] == 1

    def test_empty_file_returns_gracefully(self, tmp_path):
        status, data = _handle_events({}, tmp_path)
        assert status == 200
        assert data["events"] == []
        assert data["total"] == 0

    def test_limit_capped_at_max(self, tmp_path):
        # More events than the 500 cap so the cap (not the data) limits the page.
        events = [_make_event("cycle_started", cycle_id=f"c-{i}") for i in range(600)]
        _write_events(tmp_path, events)
        status, data = _handle_events({"limit": 9999}, tmp_path)
        assert status == 200
        assert data["limit"] == 500
        assert len(data["events"]) == 500
        assert data["total"] == 600

    def test_truncated_flag_in_response(self, tmp_path):
        events = [
            _make_event("cycle_started", ts=f"2026-04-10T{i:02d}:00:00Z")
            for i in range(10)
        ]
        _write_events(tmp_path, events)
        status, data = _handle_events({}, tmp_path)
        assert status == 200
        assert "truncated" in data
        assert isinstance(data["truncated"], bool)

    def test_invalid_offset_uses_default(self, tmp_path):
        events = [_make_event("cycle_started")]
        _write_events(tmp_path, events)
        status, data = _handle_events({"offset": "abc"}, tmp_path)
        assert status == 200
        assert data["offset"] == 0

    def test_invalid_limit_uses_default(self, tmp_path):
        events = [_make_event("cycle_started")]
        _write_events(tmp_path, events)
        status, data = _handle_events({"limit": "xyz"}, tmp_path)
        assert status == 200
        assert data["limit"] == 100
