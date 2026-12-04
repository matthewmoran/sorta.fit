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

Delivery is at-least-once, made idempotent on the server: every event gets a
random ``event_uuid`` when it is enqueued (or before its first upload attempt,
for spool lines written by older versions), and the team server ignores a
uuid it has already stored. That makes it safe to re-send anything whose
outcome is unknown — a timed-out request, the batch in flight at shutdown, or
a ``.draining`` file left behind by a process that died mid-drain.

The worker is a daemon thread, so ``start()`` registers ``stop()`` with
``atexit``: on interpreter exit the events still queued in memory (and a batch
still in flight) are appended to the spool and uploaded by the next run,
instead of dying with the thread.
"""
from __future__ import annotations

import atexit
import json
import os
import queue
import threading
import uuid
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
# The team server's hard request-size cap (``MAX_PAYLOAD_BYTES`` in
# ``team_server/server.py``; a test keeps the two in sync — the server module
# isn't imported here to keep the runner's import graph small). A single event
# whose one-element batch serializes larger than this can never be accepted,
# so it is dropped with a warning instead of being retried forever.
_SERVER_MAX_PAYLOAD_BYTES = 1_048_576
# Soft cap on serialized batch size — stays below the server's hard limit with
# comfortable headroom. When ``_send`` builds a multi-event body bigger than
# this it splits the batch in half and recurses, so oversized *batches* never
# trigger a 413.
_BATCH_BYTE_SOFT_LIMIT = 900_000

# ``stop`` is registered with ``atexit`` at most once per process, however many
# times ``start``/``stop`` cycle (tests do this constantly).
_ATEXIT_REGISTERED = False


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
        # The batch the worker is currently uploading (``None`` when idle).
        # ``stop()`` spools it if the worker is still busy when the join
        # times out — the server dedupes by ``event_uuid``, so a copy that
        # did arrive is ignored on the re-send.
        self.inflight: list[dict] | None = None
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

    On the first successful start, ``stop`` is registered with ``atexit`` so
    queued events are spooled (not lost) when the process exits.
    """
    global _ATEXIT_REGISTERED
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
        # A fresh event per worker: a previous worker still finishing a slow
        # request after ``stop()`` keeps its own (set) event and exits,
        # instead of being revived by this start clearing a shared one.
        _state.stop_event = threading.Event()
        _state.inflight = None
        _state.auth_rejected = False
        _state.warned_no_machine_id = False
        _state.started = True
        thread = threading.Thread(target=_run_worker, args=(_state.stop_event,),
                                  name="team-event-uploader", daemon=True)
        _state.thread = thread
        thread.start()
        if not _ATEXIT_REGISTERED:
            atexit.register(stop)
            _ATEXIT_REGISTERED = True


def stop(timeout: float | None = 2.0) -> None:
    """Stop the worker and persist anything not yet uploaded. Idempotent.

    Waits up to ``timeout`` seconds for the worker to finish its current
    request, then appends to the spool every event still queued in memory —
    plus the in-flight batch if the worker is still busy (the server dedupes
    by ``event_uuid``, so re-sending a batch that did arrive is harmless).
    The next process's worker uploads the spool on startup. Nothing is
    spooled once the server has rejected the token (401/403).

    Registered with ``atexit`` by ``start()``.
    """
    with _state.lock:
        if not _state.started:
            return
        _state.stop_event.set()
        thread = _state.thread
        q = _state.queue
        _state.started = False
        _state.thread = None
        _state.queue = None
    if q is not None:
        try:
            q.put_nowait({"__stop__": True})
        except Exception:
            pass
    if thread is not None and thread is not threading.current_thread():
        thread.join(timeout=timeout)

    leftover: list[dict] = []
    if thread is not None and thread.is_alive():
        inflight = _state.inflight
        if inflight:
            leftover.extend(inflight)
    if q is not None:
        while True:
            try:
                item = q.get_nowait()
            except queue.Empty:
                break
            if isinstance(item, dict) and not item.get("__stop__"):
                leftover.append(item)
    if leftover and not _state.auth_rejected:
        try:
            _spool(leftover)
        except Exception:
            pass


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
        item = dict(entry)
        if not _valid_uuid(item.get("event_uuid")):
            item["event_uuid"] = _new_uuid()
        try:
            q.put_nowait(item)
        except queue.Full:
            _spool([item])
    except Exception:
        pass


def _new_uuid() -> str:
    return uuid.uuid4().hex


def _valid_uuid(value: object) -> bool:
    # Mirrors the server's ``MAX_EVENT_UUID_LEN`` (64): longer values are
    # stored without dedupe, so replace them here.
    return isinstance(value, str) and 0 < len(value.strip()) <= 64


def _ensure_event_uuids(batch: list[dict]) -> None:
    """Stamp a uuid on events that lack one (spool lines from older versions).

    Mutates the dicts in place so a re-spooled event keeps the uuid it was
    first sent with, and its retry is recognised as a duplicate.
    """
    for entry in batch:
        if isinstance(entry, dict) and not _valid_uuid(entry.get("event_uuid")):
            entry["event_uuid"] = _new_uuid()


def _run_worker(stop_event: threading.Event | None = None) -> None:
    """Background loop: drain spool, then drain queue, repeat until stopped.

    The on-disk spool is drained at startup AND after every successful flush
    so a transient outage doesn't leave events stuck on disk until the next
    process restart.
    """
    if stop_event is None:
        stop_event = _state.stop_event
    try:
        _drain_spool()
    except Exception:
        pass

    while not stop_event.is_set():
        batch = _collect_batch()
        if not batch:
            continue
        _process_batch(batch, stop_event)


def _process_batch(
    batch: list[dict], stop_event: threading.Event | None = None,
) -> None:
    """Upload one batch; spool only the events that still need a retry.

    On full success the on-disk spool is drained as well (the server is
    evidently reachable again) -- unless the worker has been stopped
    meanwhile: the spool then holds what ``stop()`` saved for the next run,
    and a stopping worker must not start another upload.
    """
    _state.inflight = batch
    try:
        try:
            remaining = _send(batch)
        except Exception:
            remaining = batch
        if remaining and not _state.auth_rejected:
            try:
                _spool(remaining)
            except Exception:
                pass
    finally:
        # Cleared only after the remainder is safely on disk, so ``stop()``
        # never sees an empty slot while events exist only in memory.
        _state.inflight = None
    if not remaining and not (stop_event is not None and stop_event.is_set()):
        try:
            _drain_spool()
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
    """POST a batch; True when nothing is left to retry (see ``_send``)."""
    return not _send(batch)


def _send(batch: Iterable[dict]) -> list[dict]:
    """POST a batch to the team server; return the events still to retry.

    An empty list means the whole batch was consumed: accepted (2xx), or
    dropped because retrying can't help — a non-retryable 4xx such as 422,
    or a single event too large for the server's payload cap (both logged).
    Transient failures (network error, 408, 429, 5xx) return the unsent
    events so the caller spools them.

    Oversized payloads are split in half and each half sent separately
    (before sending, above ``_BATCH_BYTE_SOFT_LIMIT``, or after a 413 in
    case the server's cap is tighter than expected). Only the halves that
    failed are returned — re-sending an accepted half would store it twice
    on servers without uuid dedupe. This keeps a single fat event from
    taking its siblings down with it.

    A 401/403 response means the server rejected the team access token; it
    is treated as permanent: the auth-rejected flag is set so future events
    skip the queue and spool rather than repeating the same losing dance
    forever.
    """
    batch_list = list(batch)
    if not batch_list:
        return []
    _ensure_event_uuids(batch_list)
    if not _state.url or not _state.token:
        return batch_list

    body = json.dumps(batch_list).encode("utf-8")
    if len(body) > _BATCH_BYTE_SOFT_LIMIT and len(batch_list) > 1:
        return _flush_split(batch_list)
    if len(body) > _SERVER_MAX_PAYLOAD_BYTES:
        _warn_dropped_oversized(batch_list[0], len(body))
        return []

    try:
        req = Request(
            f"{_state.url}/api/v1/events",
            data=body,
            method="POST",
        )
        req.add_header("Content-Type", "application/json")
        req.add_header("Authorization", f"Bearer {_state.token}")
        with urlopen(req, timeout=_REQUEST_TIMEOUT_SEC) as resp:
            return [] if 200 <= resp.status < 300 else batch_list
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
            return batch_list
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
            return []
        return batch_list
    except (URLError, TimeoutError, OSError):
        return batch_list
    except Exception:
        return batch_list


def _flush_split(batch_list: list[dict]) -> list[dict]:
    """Split a too-large batch in half, send each half, return the remainder.

    If the first half comes back (partly) unsent the server is unreachable
    or failing, so the second half is returned untried rather than waiting
    out another request timeout. The ``len(batch_list) > 1`` guard at the
    call sites ensures a single oversized event never recurses here.
    """
    mid = len(batch_list) // 2
    left, right = batch_list[:mid], batch_list[mid:]
    left_remaining = _send(left)
    if left_remaining or _state.auth_rejected:
        return left_remaining + right
    return _send(right)


def _warn_dropped_oversized(entry: dict, size: int) -> None:
    try:
        name = str(entry.get("event") or "?") if isinstance(entry, dict) else "?"
        log_warn(
            f"Team uploader dropped a '{name}' event: {size} bytes serialized "
            f"exceeds the team server's {_SERVER_MAX_PAYLOAD_BYTES}-byte "
            "request limit."
        )
    except Exception:
        pass


def _spool(batch: Iterable[dict]) -> bool:
    """Append events to the on-disk pending JSONL spool, capped at _SPOOL_MAX_BYTES.

    When the spool exceeds the cap, the file is truncated to the most-recent
    half so transient outages can recover without unbounded growth. All file
    I/O is serialized under ``_SPOOL_LOCK`` because producers writing here
    race with the worker's ``_drain_spool`` and with each other. Returns
    True when the events were written. Never raises.
    """
    path = _state.spool_path
    if path is None:
        return False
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
        return True
    except Exception:
        return False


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


def _read_spool_lines(path: Path) -> list[dict]:
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except Exception:
        return []
    out: list[dict] = []
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            entry = json.loads(line)
        except (json.JSONDecodeError, ValueError):
            continue
        if isinstance(entry, dict):
            out.append(entry)
    return out


def _drain_spool() -> None:
    """Try to upload any previously-spooled events.

    Takes ownership of the spool file with ``os.replace`` (atomic on POSIX and
    Windows) before reading. Producers that hit ``queue.Full`` while drain is
    in flight then create a fresh ``team-events-pending.jsonl``, which the
    next drain pass picks up — there is no read/unlink race window in which
    producer-spooled events get silently discarded.

    Only the worker thread drains, so a ``.draining`` file that already
    exists is an orphan from a process that died mid-drain (or an unlink
    that failed). Its events may never have reached the server, so they are
    re-sent along with the spool rather than overwritten; the server ignores
    any it already stored (``event_uuid`` dedupe).

    Events that still need a retry are appended back to the spool path so
    they survive into the next drain; the temp file is then unlinked.
    """
    path = _state.spool_path
    if path is None:
        return
    tmp = path.with_suffix(path.suffix + ".draining")
    orphaned = _read_spool_lines(tmp) if tmp.exists() else []
    # Persist the orphan's events at the spool path first: ``os.replace``
    # below overwrites the orphan. If that write fails, leave both files
    # alone and try again on the next pass rather than lose them.
    if orphaned and not _spool(orphaned):
        return
    try:
        os.replace(path, tmp)
    except FileNotFoundError:
        try:
            tmp.unlink()
        except OSError:
            pass
        return
    except OSError:
        return
    pending = _read_spool_lines(tmp)

    if not pending:
        try:
            tmp.unlink()
        except OSError:
            pass
        return

    remaining = _send(pending)
    if not remaining:
        # Flush succeeded — drop the temp file. If the unlink fails (file
        # locked transiently on Windows, etc.) the next drain re-sends it,
        # which the server dedupes by ``event_uuid``.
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

    # Flush failed transiently — re-spool what's left so it survives into the
    # next drain.
    try:
        _spool(remaining)
    finally:
        try:
            tmp.unlink()
        except OSError:
            pass
