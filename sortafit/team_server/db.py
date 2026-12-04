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
    from a different thread.

    * SQLite: one shared connection with ``check_same_thread=False`` plus WAL
      and ``busy_timeout`` — readers and the single writer don't block each
      other, and contended writes are retried inside SQLite for up to 5 s
      instead of raising ``OperationalError`` to a request thread.
    * Postgres: a single ``psycopg`` connection cannot be safely *used*
      concurrently across threads (per psycopg3's concurrency docs — sharing
      is allowed but use must be serialized). The store therefore carries a
      ``threading.Lock`` and acquires it around every cursor operation. This
      keeps the dependency surface to ``psycopg`` alone (no ``psycopg-pool``)
      while ruling out interleaved protocol traffic; throughput is still
      adequate because every query is a single short statement and the team
      server is sized for low-volume team telemetry, not a hot OLTP path.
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
    received_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS events_customer_received
    ON events(customer_id, received_at DESC);
CREATE INDEX IF NOT EXISTS events_customer_machine
    ON events(customer_id, machine_id);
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
        received_at TEXT NOT NULL
    )
    """.strip(),
    "CREATE INDEX IF NOT EXISTS events_customer_received"
    " ON events(customer_id, received_at DESC)",
    "CREATE INDEX IF NOT EXISTS events_customer_machine"
    " ON events(customer_id, machine_id)",
)


@dataclass
class EventStore:
    """Thin wrapper around a DB connection. Driver chosen by URL scheme.

    ``lock`` serializes Postgres usage (see module docstring). For SQLite it
    is unused — the connection is configured with ``check_same_thread=False``
    and SQLite handles internal locking via ``busy_timeout`` + WAL.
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

    def close(self) -> None:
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
    """Create the events table and indexes if they don't already exist."""
    if store.driver == "sqlite":
        store.conn.executescript(SCHEMA_SQLITE)
    else:
        for stmt in SCHEMA_POSTGRES_STATEMENTS:
            with store._pg_cursor() as cur:
                cur.execute(stmt)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def insert_event(store: EventStore, team_id: str, event: dict) -> None:
    """Insert one event row scoped to ``team_id``."""
    machine_id = str(event.get("machine_id") or "")
    runner = event.get("runner")
    event_type = str(event.get("event") or "")
    cycle_id = event.get("cycle_id")
    timestamp = str(event.get("timestamp") or _now_iso())
    raw_data = event.get("data")
    data_json = json.dumps(raw_data) if raw_data is not None else None
    received_at = _now_iso()

    if store.driver == "sqlite":
        store.conn.execute(
            "INSERT INTO events (customer_id, machine_id, runner, event, cycle_id,"
            " timestamp, data, received_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (team_id, machine_id, runner, event_type, cycle_id, timestamp,
             data_json, received_at),
        )
    else:  # pragma: no cover — postgres exercised via opt-in integration test
        with store._pg_cursor() as cur:
            cur.execute(
                "INSERT INTO events (customer_id, machine_id, runner, event,"
                " cycle_id, timestamp, data, received_at)"
                " VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
                (team_id, machine_id, runner, event_type, cycle_id,
                 timestamp, data_json, received_at),
            )


def insert_events(store: EventStore, team_id: str, events: Iterable[dict]) -> int:
    """Insert many events; returns the number written.

    For SQLite, the inserts are wrapped in a single ``BEGIN/COMMIT`` so a
    50-event batch is one transaction (one fsync) instead of 50, and a partial
    write is never visible to a concurrent dashboard query. Postgres operates
    under ``autocommit=True`` to keep the connection-pooler-friendly behaviour
    documented in ``open_store``; per-row commits there are tolerable.
    """
    events_list = list(events)
    if not events_list:
        return 0
    if store.driver == "sqlite":
        store.conn.execute("BEGIN")
        try:
            for ev in events_list:
                insert_event(store, team_id, ev)
            store.conn.execute("COMMIT")
        except Exception:
            try:
                store.conn.execute("ROLLBACK")
            except sqlite3.DatabaseError:
                pass
            raise
        return len(events_list)
    count = 0
    for ev in events_list:
        insert_event(store, team_id, ev)
        count += 1
    return count


def query_events(
    store: EventStore,
    team_id: str,
    limit: int = 500,
    machine_id: str | None = None,
) -> list[dict]:
    """Return recent events for one team, newest-first by ``received_at``.

    The list is reversed before returning so callers see oldest-first ordering
    (which matches the local ``events.jsonl`` shape consumed by
    ``_derive_dashboard_state``).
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
        sql += " ORDER BY received_at DESC LIMIT ?"
        params.append(int(limit))
        rows = store.conn.execute(sql, params).fetchall()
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
        sql += " ORDER BY received_at DESC LIMIT %s"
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
        rows = store.conn.execute(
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
