"""Team server event store — driver-agnostic.

SQLite is the default driver (file under ``<sorta_root>/.sorta/team-server.db``);
Postgres can be selected via ``DATABASE_URL`` (``postgres://`` or ``postgresql://``)
when the optional ``psycopg`` package is installed.

The schema is intentionally narrow — the server is a thin durable buffer in front
of the dashboard view-model derivation, not a query engine.

Team scoping: every row is tagged with the team id resolved from the caller's
team access token (see ``sortafit.team_server.auth``). The column is named
``customer_id`` for historical reasons — keeping the name avoids a schema
migration for existing deployments — but it stores the team id. All helpers
in this module take that value as ``team_id``.

Concurrency model:
    The HTTP server uses ``ThreadingMixIn``, so every DB call may originate
    from a different thread. Both drivers use one shared connection, and the
    store's ``threading.Lock`` is held around *every* operation on it:

    * SQLite: a connection opened with ``check_same_thread=False`` may be
      shared, but not used concurrently — transaction state is per
      connection, so two request threads interleaving ``BEGIN``/``COMMIT``
      on it raise "cannot start a transaction within a transaction" and
      commit partial batches. Holding the lock for the whole batch keeps
      each batch one atomic transaction. WAL + ``busy_timeout`` remain for
      the benefit of other processes opening the same file (e.g. an
      operator's ``sqlite3`` shell).
    * Postgres: a single ``psycopg`` connection cannot be safely *used*
      concurrently across threads (per psycopg3's concurrency docs — sharing
      is allowed but use must be serialized). This keeps the dependency
      surface to ``psycopg`` alone (no ``psycopg-pool``) while ruling out
      interleaved protocol traffic.

    Throughput is adequate because every operation is short and the team
    server is sized for low-volume team telemetry, not a hot OLTP path.

Idempotent ingest:
    The uploader stamps every event with a random ``event_uuid`` and may
    re-send a batch after a timeout or partial failure. A unique index on
    ``(customer_id, event_uuid)`` plus ``ON CONFLICT DO NOTHING`` makes those
    retries harmless. Rows without a uuid (older clients, legacy rows) are
    never deduplicated — NULLs are distinct in a unique index. Existing
    databases are migrated in place by ``init_schema`` (the column is added
    when missing), so no manual migration is needed.
"""
from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Iterator


SCHEMA_SQLITE = """
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    customer_id TEXT NOT NULL,
    machine_id TEXT NOT NULL,
    runner TEXT,
    event TEXT NOT NULL,
    cycle_id TEXT,
    timestamp TEXT NOT NULL,
    data TEXT,
    received_at TEXT NOT NULL,
    event_uuid TEXT
);
CREATE INDEX IF NOT EXISTS events_customer_received
    ON events(customer_id, received_at DESC);
CREATE INDEX IF NOT EXISTS events_customer_machine
    ON events(customer_id, machine_id);
"""

# Indexes that depend on columns added after the first release. Created only
# after ``_migrate_sqlite`` has added any missing column to an old database.
SCHEMA_SQLITE_POST_MIGRATION = """
CREATE INDEX IF NOT EXISTS events_customer_machine_ts
    ON events(customer_id, machine_id, timestamp, id);
CREATE UNIQUE INDEX IF NOT EXISTS events_customer_uuid
    ON events(customer_id, event_uuid);
"""


# Postgres DDL is issued as individual statements. psycopg's
# ``cursor.execute`` does support multi-statement queries when there are no
# parameters, but pooled environments (PgBouncer in transaction mode notably)
# refuse it. Splitting matches the SQLite ``executescript`` behaviour and
# works across pooler configurations.
SCHEMA_POSTGRES_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS events (
        id BIGSERIAL PRIMARY KEY,
        customer_id TEXT NOT NULL,
        machine_id TEXT NOT NULL,
        runner TEXT,
        event TEXT NOT NULL,
        cycle_id TEXT,
        timestamp TEXT NOT NULL,
        data TEXT,
        received_at TEXT NOT NULL,
        event_uuid TEXT
    )
    """.strip(),
    # Migration for databases created before ``event_uuid`` existed.
    "ALTER TABLE events ADD COLUMN IF NOT EXISTS event_uuid TEXT",
    "CREATE INDEX IF NOT EXISTS events_customer_received"
    " ON events(customer_id, received_at DESC)",
    "CREATE INDEX IF NOT EXISTS events_customer_machine"
    " ON events(customer_id, machine_id)",
    "CREATE INDEX IF NOT EXISTS events_customer_machine_ts"
    " ON events(customer_id, machine_id, timestamp, id)",
    "CREATE UNIQUE INDEX IF NOT EXISTS events_customer_uuid"
    " ON events(customer_id, event_uuid)",
)

# Longest accepted ``event_uuid``; anything longer (or not a string) is
# stored as NULL, i.e. the event is accepted but not deduplicated.
MAX_EVENT_UUID_LEN = 64

_COLUMNS = (
    "customer_id, machine_id, runner, event, cycle_id, timestamp, data,"
    " received_at, event_uuid"
)
_SQLITE_INSERT = (
    f"INSERT INTO events ({_COLUMNS}) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)"
    " ON CONFLICT DO NOTHING"
)
_PG_INSERT = (
    f"INSERT INTO events ({_COLUMNS})"
    " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING"
)


@dataclass
class EventStore:
    """Thin wrapper around a DB connection. Driver chosen by URL scheme.

    ``lock`` serializes every use of ``conn`` for both drivers (see module
    docstring). Code outside this module that touches ``conn`` directly must
    hold it too.
    """

    conn: Any
    driver: str  # "sqlite" | "postgres"
    lock: threading.Lock = field(default_factory=threading.Lock)

    @contextmanager
    def _pg_cursor(self) -> Iterator[Any]:
        """Acquire the Postgres cursor under the per-store lock.

        Internal helper — only the postgres branches in this module call it.
        Keeps the lock acquisition adjacent to the cursor lifetime so we never
        forget to release on exception.
        """
        with self.lock:
            with self.conn.cursor() as cur:
                yield cur

    @contextmanager
    def _pg_transaction_cursor(self) -> Iterator[Any]:
        """Postgres cursor inside one transaction, under the per-store lock."""
        with self.lock:
            with self.conn.transaction():
                with self.conn.cursor() as cur:
                    yield cur

    @contextmanager
    def _sqlite(self) -> Iterator[sqlite3.Connection]:
        """Yield the SQLite connection while holding the per-store lock."""
        with self.lock:
            yield self.conn

    def close(self) -> None:
        with self.lock:
            try:
                self.conn.close()
            except Exception:
                pass


def _default_sqlite_path(sorta_root: Path) -> Path:
    return sorta_root / ".sorta" / "team-server.db"


def open_store(database_url: str | None = None, sorta_root: Path | None = None) -> EventStore:
    """Open an event store using the given DATABASE_URL.

    Empty / ``sqlite://...`` → stdlib sqlite3.
    ``postgres://...`` / ``postgresql://...`` → psycopg (must be installed).

    For SQLite, ``sorta_root`` is used to resolve the default file path when the
    URL is empty. The directory is created on demand.
    """
    url = (database_url or "").strip()

    if not url or url.startswith("sqlite://"):
        if url.startswith("sqlite://"):
            raw_path = url[len("sqlite://") :]
            # ``Path.is_absolute`` handles both POSIX (``/var/...``) and
            # Windows (``C:/data/...``) styles. ``startswith("/")`` would
            # mis-classify drive-rooted paths as relative on Windows.
            if Path(raw_path).is_absolute():
                db_path = Path(raw_path)
            else:
                base = sorta_root or Path.cwd()
                db_path = (base / raw_path).resolve()
        else:
            base = sorta_root or Path.cwd()
            db_path = _default_sqlite_path(base)
        db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(db_path), check_same_thread=False, isolation_level=None)
        conn.row_factory = sqlite3.Row
        # WAL allows concurrent readers and a writer without blocking;
        # ``busy_timeout`` lets SQLite retry internally for up to 5s when a
        # writer hits a lock instead of raising ``OperationalError`` to
        # whichever request raced into the lock window. Both are best-effort:
        # ``:memory:`` connections (used in tests) silently no-op the WAL
        # PRAGMA, which is fine.
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA busy_timeout=5000")
            conn.execute("PRAGMA synchronous=NORMAL")
        except sqlite3.DatabaseError:
            pass
        store = EventStore(conn=conn, driver="sqlite")
        init_schema(store)
        return store

    if url.startswith("postgres://") or url.startswith("postgresql://"):
        try:
            import psycopg  # type: ignore
        except ImportError as exc:  # pragma: no cover — exercised via integration only
            raise RuntimeError(
                "DATABASE_URL points to Postgres but the 'psycopg' package "
                "is not installed. Install with "
                "`pip install '.[team-server-postgres]'`."
            ) from exc
        conn = psycopg.connect(url, autocommit=True)
        store = EventStore(conn=conn, driver="postgres")
        init_schema(store)
        return store

    raise ValueError(
        f"Unsupported DATABASE_URL scheme: {url!r}. "
        "Use 'sqlite://...' (default) or 'postgres://...' / 'postgresql://...'."
    )


def init_schema(store: EventStore) -> None:
    """Create the events table and indexes if they don't already exist.

    Also migrates databases created by older releases in place (adds the
    ``event_uuid`` column and its unique index). Safe to run on every start.
    """
    if store.driver == "sqlite":
        with store._sqlite() as conn:
            conn.executescript(SCHEMA_SQLITE)
            _migrate_sqlite(conn)
            conn.executescript(SCHEMA_SQLITE_POST_MIGRATION)
    else:
        for stmt in SCHEMA_POSTGRES_STATEMENTS:
            with store._pg_cursor() as cur:
                cur.execute(stmt)


def _migrate_sqlite(conn: sqlite3.Connection) -> None:
    """Add columns introduced after the first release to an existing table.

    SQLite has no ``ADD COLUMN IF NOT EXISTS``, so inspect the table first.
    Caller must hold the store lock.
    """
    columns = {str(row[1]) for row in conn.execute("PRAGMA table_info(events)")}
    if "event_uuid" not in columns:
        conn.execute("ALTER TABLE events ADD COLUMN event_uuid TEXT")


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _clean_event_uuid(value: Any) -> str | None:
    """Return a usable dedupe key, or ``None`` to store the event un-deduped."""
    if not isinstance(value, str):
        return None
    value = value.strip()
    if not value or len(value) > MAX_EVENT_UUID_LEN:
        return None
    return value


def _event_row(team_id: str, event: dict) -> tuple:
    """Build the INSERT parameter tuple for one event (column order: _COLUMNS)."""
    machine_id = str(event.get("machine_id") or "")
    runner = event.get("runner")
    event_type = str(event.get("event") or "")
    cycle_id = event.get("cycle_id")
    timestamp = str(event.get("timestamp") or _now_iso())
    raw_data = event.get("data")
    data_json = json.dumps(raw_data) if raw_data is not None else None
    received_at = _now_iso()
    event_uuid = _clean_event_uuid(event.get("event_uuid"))
    return (team_id, machine_id, runner, event_type, cycle_id, timestamp,
            data_json, received_at, event_uuid)


def insert_event(store: EventStore, team_id: str, event: dict) -> int:
    """Insert one event row scoped to ``team_id``. Returns rows written (0/1)."""
    return insert_events(store, team_id, [event])


def insert_events(store: EventStore, team_id: str, events: Iterable[dict]) -> int:
    """Insert many events atomically; returns the number of new rows written.

    The whole batch is one transaction (one fsync for SQLite instead of one
    per row) executed under the store lock, so a concurrent request can never
    interleave with it and a failure leaves no partial batch behind. Events
    whose ``event_uuid`` is already stored for the team are skipped, so the
    return value can be lower than ``len(events)`` on a retried upload.
    """
    rows = [_event_row(team_id, ev) for ev in events]
    if not rows:
        return 0
    written = 0
    if store.driver == "sqlite":
        with store._sqlite() as conn:
            conn.execute("BEGIN")
            try:
                for row in rows:
                    written += max(conn.execute(_SQLITE_INSERT, row).rowcount, 0)
                conn.execute("COMMIT")
            except BaseException:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.DatabaseError:
                    pass
                raise
        return written
    # Postgres (round-trip exercised by the opt-in TEST_DATABASE_URL test).
    with store._pg_transaction_cursor() as cur:
        for row in rows:
            cur.execute(_PG_INSERT, row)
            written += max(cur.rowcount or 0, 0)
    return written


def query_events(
    store: EventStore,
    team_id: str,
    limit: int = 500,
    machine_id: str | None = None,
) -> list[dict]:
    """Return the ``limit`` most recent events for one team (optionally one
    machine), selected by the event's own ``timestamp``.

    Ordering by ``received_at`` would treat a backlog replayed after an
    outage as the newest activity, so the event timestamp is used, with the
    row id breaking ties (insertion order within a batch). The list is
    reversed before returning so callers see oldest-first ordering (which
    matches the local ``events.jsonl`` shape consumed by
    ``derive_dashboard_state``).
    """
    if store.driver == "sqlite":
        sql = (
            "SELECT machine_id, runner, event, cycle_id, timestamp, data,"
            " received_at FROM events WHERE customer_id = ?"
        )
        params: list[Any] = [team_id]
        if machine_id:
            sql += " AND machine_id = ?"
            params.append(machine_id)
        sql += " ORDER BY timestamp DESC, id DESC LIMIT ?"
        params.append(int(limit))
        with store._sqlite() as conn:
            rows = conn.execute(sql, params).fetchall()
        result = [_row_to_dict(dict(r)) for r in rows]
    else:  # pragma: no cover
        sql = (
            "SELECT machine_id, runner, event, cycle_id, timestamp, data,"
            " received_at FROM events WHERE customer_id = %s"
        )
        params = [team_id]
        if machine_id:
            sql += " AND machine_id = %s"
            params.append(machine_id)
        sql += " ORDER BY timestamp DESC, id DESC LIMIT %s"
        params.append(int(limit))
        with store._pg_cursor() as cur:
            cur.execute(sql, params)
            cols = [d.name for d in cur.description]
            rows = [dict(zip(cols, row)) for row in cur.fetchall()]
        result = [_row_to_dict(r) for r in rows]

    result.reverse()
    return result


def list_machines(store: EventStore, team_id: str) -> list[str]:
    """Return distinct machine_ids that have reported events for the team."""
    if store.driver == "sqlite":
        with store._sqlite() as conn:
            rows = conn.execute(
                "SELECT DISTINCT machine_id FROM events WHERE customer_id = ?"
                " ORDER BY machine_id",
                (team_id,),
            ).fetchall()
        return [str(r["machine_id"]) for r in rows if r["machine_id"]]
    # pragma: no cover
    with store._pg_cursor() as cur:
        cur.execute(
            "SELECT DISTINCT machine_id FROM events WHERE customer_id = %s"
            " ORDER BY machine_id",
            (team_id,),
        )
        return [r[0] for r in cur.fetchall() if r[0]]


def _row_to_dict(row: dict) -> dict:
    """Normalize a DB row back into the JSONL-shaped event dict."""
    out: dict = {
        "event": row.get("event"),
        "runner": row.get("runner"),
        "machine_id": row.get("machine_id"),
        "timestamp": row.get("timestamp"),
        "received_at": row.get("received_at"),
    }
    cycle_id = row.get("cycle_id")
    if cycle_id:
        out["cycle_id"] = cycle_id
    raw = row.get("data")
    if raw:
        try:
            out["data"] = json.loads(raw)
        except (TypeError, ValueError, json.JSONDecodeError):
            out["data"] = {}
    return out
