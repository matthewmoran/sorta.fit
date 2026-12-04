"""Forward local events to the team companion server.

A daemon background thread reads from a process-wide queue and POSTs events to
``SORTA_TEAM_SERVER_URL``. Failure modes match ``sortafit/events.py`` semantics:
no exception ever escapes ``log_event`` because of this module. Transient
failures (network error, 5xx, 408, 429) are spooled to
``<sorta_root>/.sorta/team-events-pending.jsonl`` and re-tried on the next
successful flush. A 401/403 from the server means the team access token
(``SORTA_TEAM_SERVER_TOKEN``) was rejected; that is treated as permanent: the
worker logs once, stops, and stops spooling so the JSONL can't grow without
bound under a misconfigured token. Other 4xx responses (e.g. 422
for a malformed event payload) are non-retryable: the offending batch is
dropped and a warning is emitted instead of looping the same payload forever.

Drain takes ownership of the spool file with an atomic ``os.replace`` to avoid
races with producer threads that fall back to direct-spool when the in-memory
queue is full. Without that ownership, a producer write between read and
unlink would be silently dropped on a successful flush.
"""
from __future__ import annotations

import json
import os
import queue
import threading
from pathlib import Path
from typing import Iterable
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from sortafit.utils import log_warn


_DEFAULT_QUEUE_MAX = 1024
_FLUSH_BATCH = 50
_FLUSH_TIMEOUT_SEC = 10
_REQUEST_TIMEOUT_SEC = 8
_SPOOL_MAX_BYTES = 10 * 1024 * 1024  # 10 MB cap on the pending file
# Soft cap on serialized batch size — stays below the server's 1 MB hard limit
# (``MAX_PAYLOAD_BYTES`` in ``team_server/server.py``) with comfortable headroom.
# When ``_flush`` builds a body bigger than this it splits the batch in half and
# recurses, so a 413 response can never be triggered by oversized batches.
_BATCH_BYTE_SOFT_LIMIT = 900_000


# Producer threads (any thread calling ``log_event``) can drop into ``_spool``
# when the in-memory queue is full. Append-mode writes are not atomic across
# threads on Windows for any non-trivial line, so all spool I/O is serialized
# under this module-level lock — same pattern as ``_LOG_LOCK`` in ``events.py``.
_SPOOL_LOCK = threading.Lock()


class _UploaderState:
    """Module-level singleton state. Indirected so tests can reset cleanly."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.queue: queue.Queue[dict] | None = None
        self.thread: threading.Thread | None = None
        self.started: bool = False
        self.url: str = ""
        self.token: str = ""
        self.spool_path: Path | None = None
        self.stop_event: threading.Event = threading.Event()
        # Set when the server returns 401/403 — the team access token is
        # rejected, so we stop the worker and skip-without-spooling for the
        # rest of the process lifetime.
        self.auth_rejected: bool = False
        # Tracks whether we've already logged the "events dropped due to
        # missing machine_id" warning. Without the latch we'd log on every
        # ``log_event`` call under a misconfigured runner and flood stderr;
        # with it we surface the misconfiguration once per process.
        self.warned_no_machine_id: bool = False


_state = _UploaderState()


def is_started() -> bool:
    """Test/diagnostic helper — returns True when the worker thread is running."""
    return _state.started


def _spool_path_for(sorta_root: str | Path) -> Path:
    return Path(sorta_root) / ".sorta" / "team-events-pending.jsonl"


def start(config) -> None:
    """Start the uploader if config enables it. Idempotent.

    The uploader requires ``team_server_url`` (``SORTA_TEAM_SERVER_URL``),
    ``team_server_enabled`` (set by ``load_config`` whenever the URL is set),
    and a non-empty ``team_server_token`` (``SORTA_TEAM_SERVER_TOKEN``) — one
    of the tokens configured on the server via ``TEAM_SERVER_TOKENS``. If the
    token is missing the worker is *not* started — every flush would
    otherwise be rejected and grow the spool until the cap is hit on every
    restart, with no operator-visible signal that the server URL is set but
    the credential is not.
    """
    with _state.lock:
        if _state.started:
            return
        if not getattr(config, "team_server_enabled", False):
            return
        url = getattr(config, "team_server_url", "") or ""
        if not url:
            return
        token = (getattr(config, "team_server_token", "") or "").strip()
        if not token:
            try:
                log_warn(
                    "SORTA_TEAM_SERVER_URL is set but SORTA_TEAM_SERVER_TOKEN is "
                    "empty; team event forwarding stays disabled."
                )
            except Exception:
                pass
            return
        _state.url = url.rstrip("/")
        _state.token = token
        _state.spool_path = _spool_path_for(getattr(config, "sorta_root", "."))
        _state.queue = queue.Queue(maxsize=_DEFAULT_QUEUE_MAX)
        _state.stop_event.clear()
        _state.auth_rejected = False
        _state.warned_no_machine_id = False
        _state.started = True
        thread = threading.Thread(target=_run_worker, name="team-event-uploader",
                                  daemon=True)
        _state.thread = thread
        thread.start()


def stop(timeout: float | None = 2.0) -> None:
    """Best-effort shutdown for tests."""
    with _state.lock:
        if not _state.started:
            return
        _state.stop_event.set()
        thread = _state.thread
        q = _state.queue
        _state.started = False
        _state.thread = None
        _state.queue = None
    if thread is not None:
        if q is not None:
            try:
                q.put_nowait({"__stop__": True})
            except Exception:
                pass
        thread.join(timeout=timeout)


def enqueue(entry: dict) -> None:
    """Non-blocking. Spools to disk if the queue is full or worker isn't running.

    Drops events that lack ``machine_id`` — the team server requires it
    and would reject the batch with a 422, which would burn through the
    spool cap forever under a misconfigured runner. The producer-side
    guard keeps malformed events from ever entering the pipeline. The
    first such drop is logged once via the ``warned_no_machine_id`` latch
    so a misconfigured ``Config`` (e.g. ``sortafit.machine_id`` failed to
    read the machine-id file at startup) surfaces in stderr instead of
    silently losing 100% of forwarded telemetry.
    """
    try:
        if not isinstance(entry, dict):
            return
        if not entry.get("machine_id"):
            if not _state.warned_no_machine_id:
                _state.warned_no_machine_id = True
                try:
                    log_warn(
                        "Team uploader dropped an event with no machine_id; "
                        "check that sortafit.machine_id.get_machine_id() returns a "
                        "non-empty value. Further drops will be silent."
                    )
                except Exception:
                    pass
            return
        if not _state.started or _state.auth_rejected:
            return
        q = _state.queue
        if q is None:
            return
        try:
            q.put_nowait(dict(entry))
        except queue.Full:
            _spool([entry])
    except Exception:
        pass


def _run_worker() -> None:
    """Background loop: drain spool, then drain queue, repeat until stopped.

    The on-disk spool is drained at startup AND after every successful flush
    so a transient outage doesn't leave events stuck on disk until the next
    process restart.
    """
    try:
        _drain_spool()
    except Exception:
        pass

    while not _state.stop_event.is_set():
        batch = _collect_batch()
        if not batch:
            continue
        ok = _flush(batch)
        if ok:
            try:
                _drain_spool()
            except Exception:
                pass
        elif not _state.auth_rejected:
            try:
                _spool(batch)
            except Exception:
                pass


def _collect_batch() -> list[dict]:
    """Block briefly for the first event, then drain up to the batch limit.

    Sleeps for ~1s on the stop_event when the queue is missing (which can
    happen briefly during ``stop()``); otherwise the worker would spin tight
    between the queue-cleared moment and the stop_event tripping the loop.
    """
    q = _state.queue
    if q is None:
        _state.stop_event.wait(timeout=1.0)
        return []
    batch: list[dict] = []
    try:
        first = q.get(timeout=1.0)
    except queue.Empty:
        return []
    if isinstance(first, dict) and not first.get("__stop__"):
        batch.append(first)
    while len(batch) < _FLUSH_BATCH:
        try:
            item = q.get_nowait()
        except queue.Empty:
            break
        if isinstance(item, dict) and not item.get("__stop__"):
            batch.append(item)
    return batch


_RETRYABLE_HTTP_CODES = frozenset({408, 429})


def _flush(batch: Iterable[dict]) -> bool:
    """POST a batch to the team server. Returns True if the batch was consumed.

    Returns ``True`` on 2xx (success) AND on non-retryable 4xx (the batch is
    dropped — re-uploading would just repeat the rejection). Returns ``False``
    on transient failures (network error, 408, 429, 5xx) so the worker spools
    the batch for retry.

    Oversized payloads are handled by splitting the batch in half and
    recursing before the request is sent (``_BATCH_BYTE_SOFT_LIMIT``) and on
    a 413 response from the server (in case ``MAX_PAYLOAD_BYTES`` is tighter
    on the server than the client expects). This keeps a single fat event
    from silently dropping its siblings on the way through.

    A 401/403 response means the server rejected the team access token; it
    is treated as permanent: the auth-rejected flag is set so future events
    skip the queue and spool rather than repeating the same losing dance
    forever.
    """
    batch_list = list(batch)
    if not batch_list:
        return True
    if not _state.url or not _state.token:
        return False

    body = json.dumps(batch_list).encode("utf-8")
    if len(body) > _BATCH_BYTE_SOFT_LIMIT and len(batch_list) > 1:
        return _flush_split(batch_list)

    try:
        req = Request(
            f"{_state.url}/api/v1/events",
            data=body,
            method="POST",
        )
        req.add_header("Content-Type", "application/json")
        req.add_header("Authorization", f"Bearer {_state.token}")
        with urlopen(req, timeout=_REQUEST_TIMEOUT_SEC) as resp:
            return 200 <= resp.status < 300
    except HTTPError as exc:
        if exc.code in (401, 403):
            if not _state.auth_rejected:
                _state.auth_rejected = True
                try:
                    log_warn(
                        "Team server rejected SORTA_TEAM_SERVER_TOKEN "
                        f"(HTTP {exc.code}); event forwarding disabled. Check "
                        "that it matches one of the server's TEAM_SERVER_TOKENS."
                    )
                except Exception:
                    pass
            _state.stop_event.set()
            return False
        if exc.code == 413 and len(batch_list) > 1:
            return _flush_split(batch_list)
        if 400 <= exc.code < 500 and exc.code not in _RETRYABLE_HTTP_CODES:
            # Non-retryable client error (e.g. 422 validation failure, or a
            # single oversized event we can't split further). Re-uploading
            # would just repeat the same rejection, so drop the batch and log
            # so operators can see the misconfiguration.
            try:
                log_warn(
                    f"Team server rejected batch (HTTP {exc.code}); "
                    f"dropping {len(batch_list)} event(s)."
                )
            except Exception:
                pass
            return True
        return False
    except (URLError, TimeoutError, OSError):
        return False
    except Exception:
        return False


def _flush_split(batch_list: list[dict]) -> bool:
    """Split a too-large batch in half and flush each half.

    Both halves must succeed for the caller to treat the batch as consumed,
    otherwise the un-flushed portion gets re-spooled by the worker. The
    ``len(batch_list) > 1`` guard at the call site ensures a single oversized
    event falls through to the normal 413 / non-retryable path so it can be
    dropped with a warning rather than recursing infinitely.
    """
    mid = len(batch_list) // 2
    left = _flush(batch_list[:mid])
    right = _flush(batch_list[mid:])
    return left and right


def _spool(batch: Iterable[dict]) -> None:
    """Append events to the on-disk pending JSONL spool, capped at _SPOOL_MAX_BYTES.

    When the spool exceeds the cap, the file is truncated to the most-recent
    half so transient outages can recover without unbounded growth. All file
    I/O is serialized under ``_SPOOL_LOCK`` because producers writing here
    race with the worker's ``_drain_spool`` and with each other.
    """
    path = _state.spool_path
    if path is None:
        return
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with _SPOOL_LOCK:
            with open(path, "a", encoding="utf-8") as f:
                for entry in batch:
                    f.write(json.dumps(entry) + "\n")
            try:
                if path.stat().st_size > _SPOOL_MAX_BYTES:
                    _trim_spool(path)
            except OSError:
                pass
    except Exception:
        pass


def _trim_spool(path: Path) -> None:
    """Drop the older half of the spool when it exceeds the size cap.

    Caller must hold ``_SPOOL_LOCK`` — ``_spool`` is the only caller and it
    already takes the lock around the read/write pair.
    """
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return
    if not lines:
        return
    keep = lines[len(lines) // 2 :]
    try:
        path.write_text("\n".join(keep) + ("\n" if keep else ""), encoding="utf-8")
    except OSError:
        pass


def _drain_spool() -> None:
    """Try to upload any previously-spooled events.

    Takes ownership of the spool file with ``os.replace`` (atomic on POSIX and
    Windows) before reading. Producers that hit ``queue.Full`` while drain is
    in flight then create a fresh ``team-events-pending.jsonl``, which the
    next drain pass picks up — there is no read/unlink race window in which
    producer-spooled events get silently discarded.

    On flush failure, the events are appended back to the spool path so they
    survive into the next drain. On flush success, the temp file is unlinked;
    if the unlink fails the orphan ``.draining`` file is overwritten by the
    next drain via ``os.replace``, so already-ingested rows are not re-shipped.
    """
    path = _state.spool_path
    if path is None:
        return
    tmp = path.with_suffix(path.suffix + ".draining")
    try:
        os.replace(path, tmp)
    except FileNotFoundError:
        return
    except OSError:
        return
    try:
        lines = tmp.read_text(encoding="utf-8").splitlines()
    except Exception:
        try:
            tmp.unlink()
        except OSError:
            pass
        return

    pending: list[dict] = []
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            pending.append(json.loads(line))
        except (json.JSONDecodeError, ValueError):
            continue

    if not pending:
        try:
            tmp.unlink()
        except OSError:
            pass
        return

    if _flush(pending):
        # Flush succeeded — drop the temp file. If the unlink fails (file
        # locked transiently on Windows, etc.) we leave the temp on disk; the
        # next drain pass overwrites it via ``os.replace(path, tmp)`` with
        # fresh events, so already-ingested rows are not re-shipped.
        try:
            tmp.unlink()
        except OSError:
            pass
        return

    # Permanent auth rejection: never re-spool. Mirror the worker loop's
    # ``elif not _state.auth_rejected`` guard. Without this, a 401/403 during
    # the startup drain would re-write the spool file on every restart even
    # though we know the upload will never succeed with this token — so a
    # 10MB pending file would linger on disk indefinitely.
    if _state.auth_rejected:
        try:
            tmp.unlink()
        except OSError:
            pass
        return

    # Flush failed transiently — re-spool so events survive into the next drain.
    try:
        _spool(pending)
    finally:
        try:
            tmp.unlink()
        except OSError:
            pass
