"""Unit tests for the ingest handler — sortafit.team_server.handlers.handle_ingest."""
import json

import pytest

from sortafit.team_server.db import open_store, query_events
from sortafit.team_server.handlers import handle_ingest, parse_body_json


@pytest.fixture
def store(tmp_path):
    s = open_store("", sorta_root=tmp_path)
    yield s
    s.close()


TEAM_ID = "core"


@pytest.fixture
def team_id():
    return TEAM_ID


def _event(**extra):
    base = {
        "event": "cycle_started",
        "runner": "loop",
        "machine_id": "mach-1",
        "timestamp": "2026-01-01T00:00:00Z",
    }
    base.update(extra)
    return base


class TestSingleEventIngest:
    def test_single_dict_stored(self, store, team_id):
        status, body = handle_ingest(_event(), store, team_id)
        assert status == 200
        assert body["written"] == 1
        rows = query_events(store, TEAM_ID)
        assert len(rows) == 1
        assert rows[0]["event"] == "cycle_started"


class TestBatchIngest:
    def test_batch_array_stored(self, store, team_id):
        batch = [_event(event="a"), _event(event="b"), _event(event="c")]
        status, body = handle_ingest(batch, store, team_id)
        assert status == 200
        assert body["written"] == 3
        rows = query_events(store, TEAM_ID)
        assert [r["event"] for r in rows] == ["a", "b", "c"]


class TestValidation:
    def test_non_object_or_list_returns_422(self, store, team_id):
        status, body = handle_ingest("oops", store, team_id)
        assert status == 422
        assert "error" in body

    def test_list_with_non_dict_returns_422(self, store, team_id):
        status, body = handle_ingest([_event(), "garbage"], store, team_id)
        assert status == 422

    def test_missing_event_field_returns_422(self, store, team_id):
        ev = _event()
        ev.pop("event")
        status, body = handle_ingest(ev, store, team_id)
        assert status == 422

    def test_missing_machine_id_returns_422(self, store, team_id):
        ev = _event()
        ev.pop("machine_id")
        status, body = handle_ingest(ev, store, team_id)
        assert status == 422

    def test_missing_timestamp_returns_422(self, store, team_id):
        ev = _event()
        ev.pop("timestamp")
        status, body = handle_ingest(ev, store, team_id)
        assert status == 422


class TestParseBodyJson:
    def test_empty_body_returns_empty_dict(self):
        ok, val = parse_body_json(b"")
        assert ok is True
        assert val == {}

    def test_malformed_returns_false(self):
        ok, val = parse_body_json(b"{not json}")
        assert ok is False

    def test_valid_json_decodes(self):
        ok, val = parse_body_json(b'{"a": 1}')
        assert ok is True
        assert val == {"a": 1}


class TestUnauthenticatedCallReturns401:
    def test_missing_team_id(self, store):
        status, body = handle_ingest(_event(), store, None)
        assert status == 401

    def test_blank_team_id(self, store):
        status, body = handle_ingest(_event(), store, "")
        assert status == 401
        assert query_events(store, "") == []
