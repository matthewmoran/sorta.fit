"""Unit tests for sortafit.team_server.db — SQLite default driver."""
import os
import threading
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


class TestSqlitePragmas:
    """SQLite is opened with WAL + busy_timeout so dashboard reads don't
    block ingest writes and brief lock contention is retried inside SQLite.
    (These PRAGMAs are *not* what makes the store thread-safe — see
    ``TestSqliteConcurrency`` for that.)
    """

    def test_wal_mode_enabled(self, tmp_path):
        s = open_store("", sorta_root=tmp_path)
        try:
            with s.lock:
                mode = s.conn.execute("PRAGMA journal_mode").fetchone()[0]
                timeout = s.conn.execute("PRAGMA busy_timeout").fetchone()[0]
        finally:
            s.close()
        assert str(mode).lower() == "wal"
        assert int(timeout) >= 1000


class TestSqliteBatchAtomicity:
    def test_failed_batch_writes_nothing(self, store):
        """A batch is one transaction: an error mid-batch rolls back the rows
        already inserted, so a retried batch never leaves half a copy behind."""
        batch = [_event(event="a"), _event(event="b"),
                 _event(event="c", data=object()),  # not JSON-serializable
                 _event(event="d")]
        with pytest.raises(TypeError):
            insert_events(store, "team-1", batch)
        assert query_events(store, "team-1") == []
        # The connection is usable afterwards (no transaction left open).
        assert insert_events(store, "team-1", [_event(event="ok")]) == 1
        assert [r["event"] for r in query_events(store, "team-1")] == ["ok"]


class TestSqliteConcurrency:
    """The HTTP server is a ``ThreadingMixIn`` server, so ingest and dashboard
    calls arrive on many threads at once and share one ``EventStore``.

    Regression: the store used to share a single ``check_same_thread=False``
    connection with no serialization, so concurrent ``insert_events`` calls
    interleaved ``BEGIN``/``COMMIT`` on the same connection — "cannot start a
    transaction within a transaction", ``InterfaceError``, and batches that
    were partially committed or lost (4 threads x 200 batches wrote only
    410-592 of 4000 rows).
    """

    def test_concurrent_batches_all_committed(self, store):
        threads_n, batches_n, per_batch = 4, 150, 5
        errors: list[BaseException] = []
        start = threading.Barrier(threads_n + 1)

        def writer(tid: int) -> None:
            start.wait()
            for b in range(batches_n):
                batch = [
                    _event(machine_id=f"mach-{tid}", event=f"e{b}-{i}")
                    for i in range(per_batch)
                ]
                try:
                    insert_events(store, "team-1", batch)
                except BaseException as exc:  # noqa: BLE001 — collected
                    errors.append(exc)

        def reader() -> None:
            start.wait()
            for _ in range(100):
                try:
                    query_events(store, "team-1", limit=50)
                    list_machines(store, "team-1")
                except BaseException as exc:  # noqa: BLE001 — collected
                    errors.append(exc)

        workers = [threading.Thread(target=writer, args=(t,))
                   for t in range(threads_n - 1)]
        workers.append(threading.Thread(target=reader))
        for t in workers:
            t.start()
        start.wait()
        for t in workers:
            t.join(timeout=60)

        assert not errors, f"concurrent store use raised: {errors[:3]!r}"
        expected = (threads_n - 1) * batches_n * per_batch
        with store.lock:
            count = store.conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]
        assert count == expected

    def test_sqlite_calls_hold_store_lock(self, tmp_path):
        """Every SQLite operation runs under ``store.lock`` (like Postgres)."""
        s = open_store("", sorta_root=tmp_path)
        observed: list[bool] = []
        real_conn = s.conn

        class _Spy:
            def __getattr__(self, name):
                attr = getattr(real_conn, name)
                if name in ("execute", "executemany", "executescript"):
                    def wrapped(*a, **kw):
                        observed.append(s.lock.locked())
                        return attr(*a, **kw)
                    return wrapped
                return attr

        s.conn = _Spy()
        try:
            insert_event(s, "team-1", _event())
            insert_events(s, "team-1", [_event(), _event()])
            query_events(s, "team-1")
            list_machines(s, "team-1")
        finally:
            s.conn = real_conn
            s.close()
        assert observed and all(observed), observed
        assert s.lock.locked() is False


class TestEventUuidDedupe:
    """Uploader retries re-send events; ``event_uuid`` makes ingest idempotent."""

    def test_same_uuid_inserted_once(self, store):
        ev = _event(event_uuid="u-1")
        assert insert_events(store, "team-1", [ev]) == 1
        assert insert_events(store, "team-1", [ev, _event(event_uuid="u-2")]) == 1
        rows = query_events(store, "team-1")
        assert len(rows) == 2

    def test_duplicate_inside_one_batch(self, store):
        ev = _event(event_uuid="u-1")
        assert insert_events(store, "team-1", [ev, dict(ev)]) == 1
        assert len(query_events(store, "team-1")) == 1

    def test_uuid_scoped_per_team(self, store):
        ev = _event(event_uuid="u-1")
        insert_events(store, "team-1", [ev])
        assert insert_events(store, "team-2", [ev]) == 1
        assert len(query_events(store, "team-2")) == 1

    def test_events_without_uuid_are_not_deduped(self, store):
        assert insert_events(store, "team-1", [_event(), _event()]) == 2
        assert len(query_events(store, "team-1")) == 2

    def test_non_string_or_oversized_uuid_ignored(self, store):
        assert insert_events(store, "team-1", [
            _event(event_uuid=123), _event(event_uuid=123),
            _event(event_uuid="x" * 500), _event(event_uuid="x" * 500),
        ]) == 4

    def test_existing_db_without_uuid_column_is_migrated(self, tmp_path):
        import sqlite3

        db_path = tmp_path / ".sorta" / "team-server.db"
        db_path.parent.mkdir(parents=True)
        legacy = sqlite3.connect(str(db_path))
        legacy.executescript(
            """
            CREATE TABLE events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                customer_id TEXT NOT NULL,
                machine_id TEXT NOT NULL,
                runner TEXT,
                event TEXT NOT NULL,
                cycle_id TEXT,
                timestamp TEXT NOT NULL,
                data TEXT,
                received_at TEXT NOT NULL
            );
            INSERT INTO events (customer_id, machine_id, runner, event,
                timestamp, received_at)
            VALUES ('team-1', 'mach-1', 'loop', 'legacy',
                '2025-01-01T00:00:00Z', '2025-01-01T00:00:00Z');
            """
        )
        legacy.commit()
        legacy.close()

        s = open_store("", sorta_root=tmp_path)
        try:
            ev = _event(event_uuid="u-1")
            assert insert_events(s, "team-1", [ev]) == 1
            assert insert_events(s, "team-1", [ev]) == 0
            events = [r["event"] for r in query_events(s, "team-1")]
            assert events == ["legacy", "cycle_started"]
        finally:
            s.close()
        # Re-opening an already-migrated DB is a no-op.
        s2 = open_store("", sorta_root=tmp_path)
        s2.close()


class TestQueryOrdering:
    """Events are ordered by their own ``timestamp``, not by ``received_at``.

    After an outage the uploader replays a backlog of *old* events; ordering
    by arrival time made that backlog look like the latest activity.
    """

    def test_late_arriving_backlog_is_not_latest(self, store):
        insert_event(store, "team-1", _event(event="new",
                                             timestamp="2026-01-02T00:00:00Z"))
        # Backlog uploaded afterwards, but it happened earlier.
        insert_event(store, "team-1", _event(event="old",
                                             timestamp="2026-01-01T00:00:00Z"))
        rows = query_events(store, "team-1")
        assert [r["event"] for r in rows] == ["old", "new"]
        latest = query_events(store, "team-1", limit=1)
        assert [r["event"] for r in latest] == ["new"]

    def test_equal_timestamps_keep_insert_order(self, store):
        insert_events(store, "team-1", [_event(event=e) for e in "abc"])
        assert [r["event"] for r in query_events(store, "team-1")] == ["a", "b", "c"]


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

        # CREATE TABLE, the event_uuid migration, and four indexes — each
        # an individual execute() call.
        assert len(executed) == 6, (
            f"expected 6 separate execute() calls, got {len(executed)}: "
            f"{executed!r}"
        )
        assert any("CREATE TABLE" in s for s in executed)
        assert sum("CREATE INDEX" in s or "CREATE UNIQUE INDEX" in s
                   for s in executed) == 4
        # Existing deployments are migrated in place, idempotently.
        assert any("ADD COLUMN IF NOT EXISTS event_uuid" in s for s in executed)
        assert any("CREATE UNIQUE INDEX IF NOT EXISTS" in s
                   and "event_uuid" in s for s in executed)
        # The migration must run before the unique index that needs it.
        alter_idx = next(i for i, s in enumerate(executed) if "ALTER TABLE" in s)
        uniq_idx = next(i for i, s in enumerate(executed) if "UNIQUE" in s)
        assert alter_idx < uniq_idx
        # No statement should bundle multiple DDL blocks via ';' separation.
        for stmt in executed:
            inner = stmt.strip().rstrip(";")
            assert ";" not in inner, (
                f"multi-statement bundle leaked through: {stmt!r}"
            )


class TestPostgresInsertEvents:
    def test_batch_is_one_locked_transaction_and_dedupes(self):
        """Postgres batches run inside ``conn.transaction()`` under the store
        lock and use ``ON CONFLICT DO NOTHING`` so uuid duplicates are skipped
        (rowcount 0) instead of failing the batch."""
        lock_held: list[bool] = []
        executed: list[tuple[str, tuple]] = []
        rowcounts = iter([1, 0, 1])

        cursor = MagicMock()
        cursor.__enter__ = MagicMock(return_value=cursor)
        cursor.__exit__ = MagicMock(return_value=False)

        def execute(sql, params=None):
            lock_held.append(store.lock.locked())
            executed.append((sql, params))
            cursor.rowcount = next(rowcounts)

        cursor.execute = MagicMock(side_effect=execute)
        conn = MagicMock()
        conn.cursor = MagicMock(return_value=cursor)
        store = EventStore(conn=conn, driver="postgres")

        written = insert_events(store, "team-1", [
            _event(event_uuid="u-1"), _event(event_uuid="u-1"),
            _event(event_uuid="u-2"),
        ])
        assert written == 2
        assert conn.transaction.call_count == 1
        assert all(lock_held)
        assert all("ON CONFLICT DO NOTHING" in sql for sql, _ in executed)
        assert executed[0][1][-1] == "u-1"


class TestSqliteRollback:
    def test_db_error_mid_batch_rolls_back(self, tmp_path):
        import sqlite3

        s = open_store("", sorta_root=tmp_path)
        real_conn = s.conn
        inserts = {"n": 0}

        class _FailThirdInsert:
            def __getattr__(self, name):
                return getattr(real_conn, name)

            def execute(self, sql, *args):
                if sql.startswith("INSERT"):
                    inserts["n"] += 1
                    if inserts["n"] == 3:
                        raise sqlite3.OperationalError("disk I/O error")
                return real_conn.execute(sql, *args)

        s.conn = _FailThirdInsert()
        try:
            with pytest.raises(sqlite3.OperationalError):
                insert_events(s, "team-1",
                              [_event(event=f"e{i}") for i in range(5)])
        finally:
            s.conn = real_conn
        try:
            assert query_events(s, "team-1") == []
            assert real_conn.in_transaction is False
        finally:
            s.close()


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
