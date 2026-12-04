"""Unit tests for sortafit.team_server.db — SQLite default driver."""
import os
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from sortafit.team_server import db as db_module
from sortafit.team_server.db import (
    EventStore,
    init_schema,
    insert_event,
    insert_events,
    list_machines,
    open_store,
    query_events,
)


@pytest.fixture
def store(tmp_path):
    s = open_store(database_url="", sorta_root=tmp_path)
    yield s
    s.close()


def _event(machine_id="mach-1", event="cycle_started", **extra):
    base = {
        "event": event,
        "runner": "loop",
        "machine_id": machine_id,
        "timestamp": "2026-01-01T00:00:00Z",
    }
    base.update(extra)
    return base


class TestSqliteRoundTrip:
    def test_default_path_under_sorta_root(self, tmp_path):
        s = open_store(database_url="", sorta_root=tmp_path)
        try:
            insert_event(s, "team-1", _event())
        finally:
            s.close()
        db_path = tmp_path / ".sorta" / "team-server.db"
        assert db_path.exists()

    def test_round_trip_single_event(self, store):
        insert_event(store, "team-1", _event(card_key="X-1"))
        rows = query_events(store, "team-1")
        assert len(rows) == 1
        assert rows[0]["machine_id"] == "mach-1"
        assert rows[0]["event"] == "cycle_started"

    def test_round_trip_with_data_dict(self, store):
        ev = _event(event="card_processed")
        ev["data"] = {"card_key": "X-1", "outcome": "success"}
        insert_event(store, "team-1", ev)
        rows = query_events(store, "team-1")
        assert rows[0]["data"] == {"card_key": "X-1", "outcome": "success"}

    def test_insert_events_batch(self, store):
        batch = [_event(event="cycle_started", cycle_id="c-1"),
                 _event(event="runner_started", cycle_id="c-1"),
                 _event(event="cycle_completed", cycle_id="c-1")]
        n = insert_events(store, "team-1", batch)
        assert n == 3
        assert len(query_events(store, "team-1")) == 3

    def test_query_returns_oldest_first(self, store):
        insert_event(store, "team-1", _event(event="a", cycle_id="1"))
        insert_event(store, "team-1", _event(event="b", cycle_id="1"))
        insert_event(store, "team-1", _event(event="c", cycle_id="1"))
        rows = query_events(store, "team-1")
        assert [r["event"] for r in rows] == ["a", "b", "c"]

    def test_query_filtered_by_machine(self, store):
        insert_event(store, "team-1", _event(machine_id="mach-A", event="a"))
        insert_event(store, "team-1", _event(machine_id="mach-B", event="b"))
        only_a = query_events(store, "team-1", machine_id="mach-A")
        assert len(only_a) == 1
        assert only_a[0]["machine_id"] == "mach-A"

    def test_list_machines_distinct(self, store):
        insert_event(store, "team-1", _event(machine_id="mach-A"))
        insert_event(store, "team-1", _event(machine_id="mach-B"))
        insert_event(store, "team-1", _event(machine_id="mach-A"))
        assert list_machines(store, "team-1") == ["mach-A", "mach-B"]

    def test_query_limit_clamped(self, store):
        for i in range(5):
            insert_event(store, "team-1", _event(event=f"e{i}"))
        assert len(query_events(store, "team-1", limit=2)) == 2


class TestRejectsUnknownDriver:
    def test_unsupported_scheme_raises(self, tmp_path):
        with pytest.raises(ValueError):
            open_store("mysql://x/y", sorta_root=tmp_path)


class TestPostgresConcurrencySerialization:
    """Postgres cursor usage must be serialized under the per-store lock.

    psycopg3 explicitly forbids *concurrent* use of one connection across
    threads (sharing is permitted, simultaneous use is not). The store
    therefore takes ``self.lock`` for every cursor acquisition. The test
    verifies the lock is held for the full cursor lifetime — without it,
    two HTTP threads landing on the same connection at the same time would
    interleave protocol traffic and corrupt responses.
    """

    def test_cursor_acquired_under_lock(self):
        observed_lock_states: list[bool] = []

        cursor = MagicMock()
        cursor.__enter__ = MagicMock(return_value=cursor)
        cursor.__exit__ = MagicMock(return_value=False)

        def execute(_sql, *args, **kwargs):
            # The store's lock must be held for the duration of the cursor.
            observed_lock_states.append(store.lock.locked())

        cursor.execute = MagicMock(side_effect=execute)

        conn = MagicMock()
        conn.cursor = MagicMock(return_value=cursor)

        store = EventStore(conn=conn, driver="postgres")

        # init_schema runs three statements; each must observe a held lock.
        init_schema(store)

        assert observed_lock_states, "expected cursor acquisitions"
        assert all(observed_lock_states), (
            "psycopg cursor must be used while the store lock is held; "
            f"saw {observed_lock_states!r}"
        )
        # Lock must be released after the cursor closes.
        assert store.lock.locked() is False


class TestSqliteConcurrencyPragmas:
    """SQLite must be opened with WAL + busy_timeout for the threading server.

    Without WAL, a writer blocks all readers and concurrent ingest from
    multiple runner instances surfaces as 500-storms. ``busy_timeout`` makes
    the engine retry internally for a few seconds before raising, so brief
    write contention doesn't bubble up to the HTTP layer.
    """

    def test_wal_mode_enabled(self, tmp_path):
        s = open_store("", sorta_root=tmp_path)
        try:
            mode = s.conn.execute("PRAGMA journal_mode").fetchone()[0]
            timeout = s.conn.execute("PRAGMA busy_timeout").fetchone()[0]
        finally:
            s.close()
        assert str(mode).lower() == "wal"
        assert int(timeout) >= 1000

    def test_insert_events_is_one_transaction(self, tmp_path):
        """A 50-event batch should be one fsync, not 50.

        Detection: the SQLite connection is in ``isolation_level=None``
        (autocommit) by design, so ``insert_events`` opens an explicit
        transaction. We assert that the autocommit flag is False mid-batch
        by hooking into the insert helper.
        """
        s = open_store("", sorta_root=tmp_path)
        try:
            in_tx = []
            real_insert = db_module.insert_event

            def trace(store, team_id, event):
                in_tx.append(store.conn.in_transaction)
                return real_insert(store, team_id, event)

            from unittest.mock import patch as _patch
            with _patch.object(db_module, "insert_event", side_effect=trace):
                batch = [_event(event=f"e{i}") for i in range(5)]
                insert_events(s, "team-x", batch)
            # Inside the explicit BEGIN, in_transaction must be True for
            # every per-row insert.
            assert all(in_tx), (
                f"expected all inserts inside one transaction, saw {in_tx!r}"
            )
        finally:
            s.close()


class TestSqliteUrlPathHandling:
    def test_relative_path_resolves_under_sorta_root(self, tmp_path):
        s = open_store("sqlite://team.db", sorta_root=tmp_path)
        try:
            insert_event(s, "team-1", _event())
        finally:
            s.close()
        assert (tmp_path / "team.db").exists()

    def test_absolute_posix_path_used_verbatim(self, tmp_path):
        target = tmp_path / "abs.db"
        url = f"sqlite://{target.as_posix()}"
        s = open_store(url, sorta_root=tmp_path / "elsewhere")
        try:
            insert_event(s, "team-1", _event())
        finally:
            s.close()
        assert target.exists()


class TestPostgresInitSchema:
    """Postgres schema must be initialised via individual statements.

    Running a multi-statement DDL string through psycopg's ``cursor.execute``
    is fragile (PgBouncer transaction mode rejects it; some pooler setups
    silently swallow all but the first statement). Issuing each statement
    separately matches the SQLite ``executescript`` behaviour and works
    everywhere.
    """

    def test_postgres_schema_executes_each_statement_separately(self):
        executed: list[str] = []

        cursor = MagicMock()
        cursor.__enter__ = MagicMock(return_value=cursor)
        cursor.__exit__ = MagicMock(return_value=False)
        cursor.execute = MagicMock(side_effect=lambda sql: executed.append(sql))

        conn = MagicMock()
        conn.cursor = MagicMock(return_value=cursor)

        store = EventStore(conn=conn, driver="postgres")
        init_schema(store)

        # Three statements: CREATE TABLE + 2 CREATE INDEX. They must be
        # individual execute() calls.
        assert len(executed) == 3, (
            f"expected 3 separate execute() calls, got {len(executed)}: "
            f"{executed!r}"
        )
        assert any("CREATE TABLE" in s for s in executed)
        assert sum("CREATE INDEX" in s for s in executed) == 2
        # No statement should bundle multiple DDL blocks via ';' separation.
        for stmt in executed:
            inner = stmt.strip().rstrip(";")
            assert ";" not in inner, (
                f"multi-statement bundle leaked through: {stmt!r}"
            )


@pytest.mark.skipif(
    not os.environ.get("TEST_DATABASE_URL"),
    reason="Postgres tests require TEST_DATABASE_URL",
)
class TestPostgresRoundTrip:
    def test_round_trip(self, tmp_path):
        url = os.environ["TEST_DATABASE_URL"]
        s = open_store(database_url=url, sorta_root=tmp_path)
        try:
            insert_event(s, "team-pg", _event(event="cycle_started"))
            rows = query_events(s, "team-pg")
            assert any(r["event"] == "cycle_started" for r in rows)
        finally:
            s.close()
