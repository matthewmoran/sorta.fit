"""Unit tests for sortafit.team_event_uploader — async forward of events."""
import io
import json
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError, URLError

import pytest

from sortafit import team_event_uploader as uploader


@dataclass
class _Cfg:
    team_server_enabled: bool
    team_server_url: str
    team_server_token: str
    sorta_root: str


@pytest.fixture(autouse=True)
def _reset_uploader():
    uploader.stop(timeout=2.0)
    yield
    uploader.stop(timeout=2.0)


def _wait_for(predicate, timeout=3.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return False


def _ok_resp():
    """Build a fake response object with .status attribute and context-manager support."""
    resp = MagicMock()
    resp.status = 200
    resp.__enter__ = MagicMock(return_value=resp)
    resp.__exit__ = MagicMock(return_value=False)
    return resp


class TestStartGuards:
    def test_disabled_does_not_start(self, tmp_path):
        cfg = _Cfg(False, "https://example.com", "k", str(tmp_path))
        uploader.start(cfg)
        assert uploader.is_started() is False

    def test_empty_url_does_not_start(self, tmp_path):
        cfg = _Cfg(True, "", "k", str(tmp_path))
        uploader.start(cfg)
        assert uploader.is_started() is False

    def test_empty_token_does_not_start(self, tmp_path):
        """Without a team access token the worker can't authenticate, so refuse to start.

        Otherwise every flush returns False, every batch is spooled, and the
        spool grows to the cap on every restart with no operator-visible
        signal that the URL is set but the credential is missing.
        """
        cfg = _Cfg(True, "https://example.com", "", str(tmp_path))
        uploader.start(cfg)
        assert uploader.is_started() is False

    def test_empty_token_warns_naming_env_var(self, tmp_path):
        cfg = _Cfg(True, "https://example.com", "", str(tmp_path))
        with patch.object(uploader, "log_warn") as mock_warn:
            uploader.start(cfg)
        assert uploader.is_started() is False
        assert mock_warn.call_count == 1
        message = mock_warn.call_args[0][0]
        assert "SORTA_TEAM_SERVER_TOKEN" in message
        assert "SORTA_TEAM_SERVER_URL" in message

    def test_config_without_token_attribute_does_not_start(self, tmp_path):
        """A config object that lacks ``team_server_token`` entirely (e.g. an
        older caller) must not start and must not fall back to some other
        credential attribute."""

        @dataclass
        class _NoTokenCfg:
            team_server_enabled: bool
            team_server_url: str
            sorta_root: str

        cfg = _NoTokenCfg(True, "https://example.com", str(tmp_path))
        uploader.start(cfg)
        assert uploader.is_started() is False

    def test_idempotent_start(self, tmp_path):
        cfg = _Cfg(True, "https://example.com", "k", str(tmp_path))
        uploader.start(cfg)
        uploader.start(cfg)
        assert uploader.is_started() is True


class TestSuccessPath:
    def test_event_posted_to_url(self, tmp_path):
        sent_requests = []

        def fake_urlopen(req, timeout=None):
            sent_requests.append(req)
            return _ok_resp()

        with patch.object(uploader, "urlopen", side_effect=fake_urlopen):
            cfg = _Cfg(True, "https://example.com", "tok-1", str(tmp_path))
            uploader.start(cfg)

            uploader.enqueue({"event": "x", "machine_id": "m", "timestamp": "t"})

            assert _wait_for(lambda: len(sent_requests) >= 1)

        req = sent_requests[0]
        assert req.full_url == "https://example.com/api/v1/events"
        assert req.get_header("Authorization") == "Bearer tok-1"
        body = json.loads(req.data.decode("utf-8"))
        assert isinstance(body, list)
        assert body[0]["event"] == "x"

    def test_bearer_is_config_team_server_token(self, tmp_path):
        """The real ``Config`` dataclass feeds ``team_server_token`` into the
        Authorization header (env ``SORTA_TEAM_SERVER_TOKEN``)."""
        from sortafit.config import Config

        sent_requests = []

        def fake_urlopen(req, timeout=None):
            sent_requests.append(req)
            return _ok_resp()

        cfg = Config(
            board_adapter="jira", board_domain="x.atlassian.net",
            board_project_key="X", target_repo=str(tmp_path),
            sorta_root=str(tmp_path),
            team_server_url="https://team.example.com/",
            team_server_token="test-token-do-not-use",
            team_server_enabled=True,
        )
        with patch.object(uploader, "urlopen", side_effect=fake_urlopen):
            uploader.start(cfg)
            assert uploader.is_started() is True
            uploader.enqueue({"event": "x", "machine_id": "m", "timestamp": "t"})
            assert _wait_for(lambda: len(sent_requests) >= 1)

        req = sent_requests[0]
        assert req.full_url == "https://team.example.com/api/v1/events"
        assert req.get_header("Authorization") == "Bearer test-token-do-not-use"


class TestNetworkErrorPath:
    def test_request_failure_does_not_raise(self, tmp_path):
        def fail(req, timeout=None):
            raise URLError("dns down")

        with patch.object(uploader, "urlopen", side_effect=fail):
            cfg = _Cfg(True, "https://example.com", "tok", str(tmp_path))
            uploader.start(cfg)

            uploader.enqueue({"event": "x", "machine_id": "m", "timestamp": "t"})
            spool = Path(tmp_path) / ".sorta" / "team-events-pending.jsonl"
            assert _wait_for(lambda: spool.exists(), timeout=4.0)

    def test_reconnect_drains_spool(self, tmp_path):
        spool = Path(tmp_path) / ".sorta" / "team-events-pending.jsonl"
        spool.parent.mkdir(parents=True, exist_ok=True)
        spool.write_text(
            json.dumps({"event": "spooled", "machine_id": "m", "timestamp": "t"}) + "\n",
            encoding="utf-8",
        )

        calls: list[object] = []

        def fake_urlopen(req, timeout=None):
            calls.append(req)
            return _ok_resp()

        with patch.object(uploader, "urlopen", side_effect=fake_urlopen):
            cfg = _Cfg(True, "https://example.com", "tok", str(tmp_path))
            uploader.start(cfg)
            assert _wait_for(lambda: len(calls) >= 1, timeout=4.0)
            assert _wait_for(lambda: not spool.exists(), timeout=4.0)
        assert len(calls) >= 1


class TestSpoolRetryDuringRuntime:
    def test_spool_drained_after_successful_flush(self, tmp_path):
        """A flush success during runtime must drain the on-disk spool too.

        Without this the spool sits on disk until the next process restart
        even after the network recovers, which defeats the point of the
        retry mechanism for long-running runners.
        """
        spool = Path(tmp_path) / ".sorta" / "team-events-pending.jsonl"
        # Fail first flush (network down) so the live event gets spooled.
        # Then succeed; the worker should drain the spool right after.
        outcomes = ["fail", "ok", "ok"]
        attempts = []

        def fake_urlopen(req, timeout=None):
            attempts.append(req)
            outcome = outcomes.pop(0) if outcomes else "ok"
            if outcome == "fail":
                raise URLError("offline")
            return _ok_resp()

        with patch.object(uploader, "urlopen", side_effect=fake_urlopen):
            cfg = _Cfg(True, "https://example.com", "tok", str(tmp_path))
            uploader.start(cfg)

            uploader.enqueue({"event": "live", "machine_id": "m", "timestamp": "t"})
            assert _wait_for(lambda: spool.exists(), timeout=4.0)

            # Trigger another event — when the worker flushes successfully it
            # should also drain the spool, removing the pending file.
            uploader.enqueue({"event": "next", "machine_id": "m", "timestamp": "t"})
            assert _wait_for(lambda: not spool.exists(), timeout=4.0)


class TestSpoolDrainRace:
    """Concurrent producer-spool during _drain_spool must not be discarded.

    The original implementation read the spool file into memory, called
    ``_flush``, then unlinked the file. A producer hitting ``queue.Full``
    during the in-flight POST would append to the same file, and on flush
    success the unlink would silently drop those producer-spooled events.
    The atomic-rename fix takes ownership of the file before reading, so
    producers create a fresh spool that is preserved into the next drain.
    """

    def test_producer_spool_during_drain_survives_flush_success(self, tmp_path):
        spool = uploader._spool_path_for(tmp_path)
        spool.parent.mkdir(parents=True, exist_ok=True)

        # Pre-existing pending events the worker should drain.
        spool.write_text(
            json.dumps({"event": "old", "machine_id": "m", "timestamp": "t"}) + "\n",
            encoding="utf-8",
        )

        producer_can_run = threading.Event()
        producer_done = threading.Event()

        def slow_urlopen(req, timeout=None):
            # Once the worker has started its POST, let the producer write
            # to the spool file, then complete the POST successfully.
            producer_can_run.set()
            producer_done.wait(timeout=2.0)
            return _ok_resp()

        def producer():
            producer_can_run.wait(timeout=2.0)
            # Simulate a producer hitting queue.Full and falling back to a
            # direct spool write — this is the exact path that used to lose
            # events.
            uploader._spool([{
                "event": "from-producer",
                "machine_id": "m2",
                "timestamp": "t2",
            }])
            producer_done.set()

        cfg = _Cfg(True, "https://example.com", "tok", str(tmp_path))
        with patch.object(uploader, "urlopen", side_effect=slow_urlopen):
            # Start uploader directly so we own the worker lifecycle.
            uploader.start(cfg)
            t = threading.Thread(target=producer)
            t.start()
            t.join(timeout=4.0)

            # The producer-spooled event must show up in *some* spool drain.
            # After the in-flight POST finishes the worker drains again, so
            # the producer event should be flushed too.
            posted: list[dict] = []

            def collect(req, timeout=None):
                posted.extend(json.loads(req.data.decode("utf-8")))
                return _ok_resp()

            # Swap the side_effect so the next drain captures the producer event.
            with patch.object(uploader, "urlopen", side_effect=collect):
                # Nudge the worker so it cycles and drains any leftover spool.
                uploader.enqueue({"event": "wake", "machine_id": "m", "timestamp": "t"})
                _wait_for(
                    lambda: any(p.get("event") == "from-producer" for p in posted),
                    timeout=5.0,
                )

        assert any(p.get("event") == "from-producer" for p in posted), (
            "producer event spooled during drain was lost"
        )

    def test_drain_spool_atomic_rename_takes_ownership(self, tmp_path, monkeypatch):
        """The drain pass must rename the spool file before reading.

        Direct unit test of the function: even when a producer creates a
        fresh spool during the in-flight flush, the original drain-pass
        events are removed on success and the new spool survives.
        """
        spool = tmp_path / ".sorta" / "team-events-pending.jsonl"
        spool.parent.mkdir(parents=True, exist_ok=True)
        spool.write_text(
            json.dumps({"event": "draining", "machine_id": "m", "timestamp": "t"}) + "\n",
            encoding="utf-8",
        )

        # Force singleton state without actually starting a worker.
        uploader._state.spool_path = spool
        uploader._state.url = "https://example.com"
        uploader._state.token = "tok"
        uploader._state.auth_rejected = False

        flushed_calls = {"n": 0}

        def fake_send(batch):
            flushed_calls["n"] += 1
            # Simulate a producer hitting queue.Full mid-flush, writing to
            # the original spool path. Because drain has already renamed
            # the file via os.replace, this creates a fresh path.
            uploader._spool([{
                "event": "during-flush",
                "machine_id": "m2",
                "timestamp": "t2",
            }])
            return []

        monkeypatch.setattr(uploader, "_send", fake_send)
        uploader._drain_spool()

        # The producer-spooled event must still be on disk: a fresh file at
        # the spool path that does NOT include the already-flushed event.
        assert spool.exists(), "producer's fresh spool file was deleted"
        contents = [
            json.loads(line) for line in spool.read_text(encoding="utf-8").splitlines() if line
        ]
        events = [c.get("event") for c in contents]
        assert "during-flush" in events
        assert "draining" not in events
        # The .draining temp file must be gone after a successful flush.
        tmp = spool.with_suffix(spool.suffix + ".draining")
        assert not tmp.exists()

    def test_drain_spool_re_spools_on_flush_failure(self, tmp_path, monkeypatch):
        """If flush fails, the events must survive (not get dropped)."""
        spool = tmp_path / ".sorta" / "team-events-pending.jsonl"
        spool.parent.mkdir(parents=True, exist_ok=True)
        spool.write_text(
            json.dumps({"event": "x", "machine_id": "m", "timestamp": "t"}) + "\n",
            encoding="utf-8",
        )

        uploader._state.spool_path = spool
        uploader._state.url = "https://example.com"
        uploader._state.token = "tok"
        uploader._state.auth_rejected = False

        monkeypatch.setattr(uploader, "_send", lambda batch: list(batch))
        uploader._drain_spool()

        assert spool.exists()
        contents = [
            json.loads(line) for line in spool.read_text(encoding="utf-8").splitlines() if line
        ]
        assert any(c.get("event") == "x" for c in contents)
        tmp = spool.with_suffix(spool.suffix + ".draining")
        assert not tmp.exists()

    def test_drain_spool_does_not_respool_on_auth_rejection(self, tmp_path, monkeypatch):
        """A flush that triggers auth rejection during startup drain must NOT
        re-spool the events. Otherwise a 10MB pending file would linger on
        disk every restart under a permanently-bad token, even though we
        already know nothing will ever upload successfully again.
        """
        spool = tmp_path / ".sorta" / "team-events-pending.jsonl"
        spool.parent.mkdir(parents=True, exist_ok=True)
        spool.write_text(
            json.dumps({"event": "x", "machine_id": "m", "timestamp": "t"}) + "\n",
            encoding="utf-8",
        )

        uploader._state.spool_path = spool
        uploader._state.url = "https://example.com"
        uploader._state.token = "tok"
        uploader._state.auth_rejected = False

        def fake_send(batch):
            uploader._state.auth_rejected = True
            return list(batch)

        monkeypatch.setattr(uploader, "_send", fake_send)
        uploader._drain_spool()

        assert not spool.exists(), (
            "auth-rejected drain must drop the spool, not re-write it"
        )
        tmp = spool.with_suffix(spool.suffix + ".draining")
        assert not tmp.exists()


class TestPermanentAuthRejection:
    def test_401_disables_uploader_and_skips_spool(self, tmp_path):
        """A 401 from the team server permanently disables forwarding.

        Without this, the uploader would respool the same batch forever and
        the pending JSONL would grow unbounded under a misconfigured key.
        """
        def reject(req, timeout=None):
            raise HTTPError(req.full_url, 401, "Unauthorized", {}, io.BytesIO(b""))

        spool = Path(tmp_path) / ".sorta" / "team-events-pending.jsonl"
        with patch.object(uploader, "urlopen", side_effect=reject):
            cfg = _Cfg(True, "https://example.com", "tok-bad", str(tmp_path))
            uploader.start(cfg)
            uploader.enqueue({"event": "x", "machine_id": "m", "timestamp": "t"})

            # Wait until the worker has consumed the queue and flipped the
            # auth-rejected flag.
            assert _wait_for(lambda: uploader._state.auth_rejected, timeout=4.0)

            # New events must be skipped silently — no spool, no exception.
            uploader.enqueue({"event": "y", "machine_id": "m", "timestamp": "t"})
            time.sleep(0.2)

        # The first failed batch is NOT spooled (auth-rejected path).
        assert not spool.exists()

    @pytest.mark.parametrize("code", [401, 403])
    def test_rejection_warns_once_naming_token_env_var(self, tmp_path, code):
        def reject(req, timeout=None):
            raise HTTPError(req.full_url, code, "Rejected", {}, io.BytesIO(b""))

        with patch.object(uploader, "urlopen", side_effect=reject),                 patch.object(uploader, "log_warn") as mock_warn:
            cfg = _Cfg(True, "https://example.com", "tok-bad", str(tmp_path))
            uploader.start(cfg)
            uploader.enqueue({"event": "x", "machine_id": "m", "timestamp": "t"})
            assert _wait_for(lambda: uploader._state.auth_rejected, timeout=4.0)

        messages = [c.args[0] for c in mock_warn.call_args_list]
        rejected = [m for m in messages if "SORTA_TEAM_SERVER_TOKEN" in m]
        assert len(rejected) == 1
        assert f"HTTP {code}" in rejected[0]
        assert "tok-bad" not in rejected[0]


class TestNonRetryable4xx:
    """Non-retryable 4xx responses (e.g. 422 validation errors) must not be
    spooled. Otherwise a misconfigured event payload causes the same batch to
    be re-uploaded forever, churning the spool until the size cap drops it.
    """

    def test_422_drops_batch_without_spooling(self, tmp_path):
        def reject_422(req, timeout=None):
            raise HTTPError(
                req.full_url, 422, "Unprocessable Entity", {}, io.BytesIO(b""),
            )

        spool = Path(tmp_path) / ".sorta" / "team-events-pending.jsonl"
        with patch.object(uploader, "urlopen", side_effect=reject_422):
            cfg = _Cfg(True, "https://example.com", "tok", str(tmp_path))
            uploader.start(cfg)
            uploader.enqueue({"event": "bad", "machine_id": "m", "timestamp": "t"})
            # Give the worker time to attempt and reject the batch.
            time.sleep(0.5)

        assert not spool.exists(), (
            "422 batch should be dropped, not spooled — otherwise the "
            "uploader churns the same bad payload forever."
        )
        # Worker is still alive and has not flipped auth_rejected.
        assert uploader._state.auth_rejected is False

    def test_500_is_retryable_and_spools(self, tmp_path):
        """Server-side 5xx is transient — must be spooled for retry."""
        def reject_500(req, timeout=None):
            raise HTTPError(
                req.full_url, 500, "Internal Server Error", {}, io.BytesIO(b""),
            )

        spool = Path(tmp_path) / ".sorta" / "team-events-pending.jsonl"
        with patch.object(uploader, "urlopen", side_effect=reject_500):
            cfg = _Cfg(True, "https://example.com", "tok", str(tmp_path))
            uploader.start(cfg)
            uploader.enqueue({"event": "x", "machine_id": "m", "timestamp": "t"})
            assert _wait_for(lambda: spool.exists(), timeout=3.0)

    def test_429_is_retryable_and_spools(self, tmp_path):
        """Rate-limit (429) is transient — must be spooled."""
        def reject_429(req, timeout=None):
            raise HTTPError(
                req.full_url, 429, "Too Many Requests", {}, io.BytesIO(b""),
            )

        spool = Path(tmp_path) / ".sorta" / "team-events-pending.jsonl"
        with patch.object(uploader, "urlopen", side_effect=reject_429):
            cfg = _Cfg(True, "https://example.com", "tok", str(tmp_path))
            uploader.start(cfg)
            uploader.enqueue({"event": "x", "machine_id": "m", "timestamp": "t"})
            assert _wait_for(lambda: spool.exists(), timeout=3.0)


class TestEnqueueValidation:
    """Producer-side guard: never forward events without a machine_id.

    The team server's REQUIRED_EVENT_FIELDS includes machine_id; a runner
    that briefly lacks one would otherwise emit batches that always fail
    server-side validation, contributing to the unbounded-spool problem.
    """

    def test_missing_machine_id_dropped(self, tmp_path):
        sent: list[object] = []

        def fake_urlopen(req, timeout=None):
            sent.append(req)
            return _ok_resp()

        with patch.object(uploader, "urlopen", side_effect=fake_urlopen):
            cfg = _Cfg(True, "https://example.com", "tok", str(tmp_path))
            uploader.start(cfg)

            uploader.enqueue({"event": "no-machine", "timestamp": "t"})
            uploader.enqueue({"event": "empty-machine",
                              "machine_id": "", "timestamp": "t"})
            uploader.enqueue({"event": "valid",
                              "machine_id": "m", "timestamp": "t"})

            assert _wait_for(lambda: len(sent) >= 1)

        # Only the valid event reaches the wire.
        body = json.loads(sent[0].data.decode("utf-8"))
        events_seen = [e.get("event") for e in body]
        assert "valid" in events_seen
        assert "no-machine" not in events_seen
        assert "empty-machine" not in events_seen

    def test_missing_machine_id_warns_once(self, tmp_path):
        """First drop logs a warning; subsequent drops are silent.

        Without the latch a misconfigured runner would flood stderr with one
        warning per ``log_event`` call. With it operators see the issue once
        per process and the hot path stays quiet.
        """
        cfg = _Cfg(True, "https://example.com", "tok", str(tmp_path))
        uploader.start(cfg)

        with patch.object(uploader, "log_warn") as mock_warn:
            for _ in range(5):
                uploader.enqueue({"event": "no-machine", "timestamp": "t"})

        assert mock_warn.call_count == 1
        message = mock_warn.call_args[0][0]
        assert "machine_id" in message


class TestOversizedBatchSplit:
    """A serialized batch larger than ``_BATCH_BYTE_SOFT_LIMIT`` must be
    split before sending so the server's 1 MB hard cap can never be hit.
    A 413 response with a multi-event batch must also fall back to split-
    and-retry, not spool the whole batch forever.
    """

    def test_oversized_batch_is_split_before_send(self, monkeypatch):
        # Force the soft cap low so test events trip it.
        monkeypatch.setattr(uploader, "_BATCH_BYTE_SOFT_LIMIT", 200)
        uploader._state.url = "https://example.com"
        uploader._state.token = "tok"
        uploader._state.auth_rejected = False
        uploader._state.spool_path = None

        sent_bodies: list[list] = []

        def fake_urlopen(req, timeout=None):
            sent_bodies.append(json.loads(req.data.decode("utf-8")))
            return _ok_resp()

        with patch.object(uploader, "urlopen", side_effect=fake_urlopen):
            big = [
                {"event": "e", "machine_id": "m" * 50, "timestamp": "t" * 30,
                 "data": "X" * 80}
                for _ in range(8)
            ]
            assert uploader._flush(big) is True

        # Batch was split into multiple smaller requests.
        assert len(sent_bodies) >= 2
        flat = [e for body in sent_bodies for e in body]
        assert len(flat) == 8

    def test_413_with_multi_event_batch_splits_and_retries(self, monkeypatch):
        uploader._state.url = "https://example.com"
        uploader._state.token = "tok"
        uploader._state.auth_rejected = False
        uploader._state.spool_path = None

        attempts: list[int] = []

        def fake_urlopen(req, timeout=None):
            body = json.loads(req.data.decode("utf-8"))
            attempts.append(len(body))
            # Reject batches with > 1 event with 413; accept singles.
            if len(body) > 1:
                raise HTTPError(req.full_url, 413, "Payload Too Large", {},
                                io.BytesIO(b""))
            return _ok_resp()

        with patch.object(uploader, "urlopen", side_effect=fake_urlopen):
            batch = [
                {"event": "e", "machine_id": "m", "timestamp": "t"}
                for _ in range(4)
            ]
            assert uploader._flush(batch) is True

        # Eventually all 4 events were sent as singletons.
        assert attempts.count(1) == 4

    def test_single_event_413_drops_with_warning(self, monkeypatch):
        """A 413 on a single event can't be split further — drop it as a
        non-retryable client error rather than spooling forever."""
        uploader._state.url = "https://example.com"
        uploader._state.token = "tok"
        uploader._state.auth_rejected = False
        uploader._state.spool_path = None

        def reject_413(req, timeout=None):
            raise HTTPError(req.full_url, 413, "Payload Too Large", {},
                            io.BytesIO(b""))

        with patch.object(uploader, "urlopen", side_effect=reject_413):
            assert uploader._flush(
                [{"event": "e", "machine_id": "m", "timestamp": "t"}]
            ) is True


class TestSpoolThreadSafety:
    """Concurrent producer threads writing to the spool must not interleave
    each other's JSONL lines. The pre-fix implementation called
    ``open(..., "a")`` without holding a lock — append-mode writes are not
    atomic across threads on Windows for any non-trivial line, so under
    sustained queue-full load the spool could end up with corrupt lines.
    The lock keeps every write atomic with respect to other producers and
    the worker's drain pass.
    """

    def test_concurrent_spool_writes_produce_clean_jsonl(self, tmp_path):
        spool = tmp_path / ".sorta" / "team-events-pending.jsonl"
        spool.parent.mkdir(parents=True, exist_ok=True)
        uploader._state.spool_path = spool

        def producer(machine_id: str, count: int):
            for i in range(count):
                uploader._spool([{
                    "event": f"e{i}",
                    "machine_id": machine_id,
                    "timestamp": "t",
                    "data": "x" * 200,
                }])

        threads = [
            threading.Thread(target=producer, args=(f"m{i}", 50))
            for i in range(6)
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10.0)

        # Every line must parse cleanly; if append-mode was racy we'd see
        # JSONDecodeError on at least one line under contention.
        lines = spool.read_text(encoding="utf-8").splitlines()
        assert len(lines) == 6 * 50
        for line in lines:
            json.loads(line)


class TestLogEventResilience:
    def test_log_event_writes_local_even_when_uploader_fails(self, tmp_path):
        """log_event must still write to the local JSONL when the upload fails."""
        def fail(req, timeout=None):
            raise URLError("offline")

        with patch.object(uploader, "urlopen", side_effect=fail):
            cfg = _Cfg(True, "https://example.com", "tok", str(tmp_path))
            uploader.start(cfg)

            from sortafit.config import Config
            from sortafit.events import log_event
            c = Config(
                board_adapter="jira", board_domain="x.atlassian.net",
                board_project_key="X", target_repo=str(tmp_path),
                sorta_root=str(tmp_path), event_logging="on",
                machine_id="m" * 32,
            )
            log_event("local_write_check", c, runner_name="test")

            line = (Path(tmp_path) / ".sorta" / "events.jsonl").read_text().strip()
            entry = json.loads(line)
            assert entry["event"] == "local_write_check"


def _prime_state(spool_path=None):
    """Point the singleton at a fake server without starting a worker."""
    uploader._state.url = "https://example.com"
    uploader._state.token = "tok"
    uploader._state.auth_rejected = False
    uploader._state.spool_path = spool_path


def _spooled(spool: Path) -> list[dict]:
    if not spool.exists():
        return []
    return [json.loads(line) for line in
            spool.read_text(encoding="utf-8").splitlines() if line]


class TestSplitRemainder:
    """When a split batch half-fails, only the unsent half is retried.

    Regression: ``_flush_split`` returned ``left and right`` and the worker
    re-spooled the *whole* batch, so the half the server had already accepted
    was uploaded again (the server stored it twice).
    """

    def test_send_returns_only_failed_half(self, monkeypatch):
        monkeypatch.setattr(uploader, "_BATCH_BYTE_SOFT_LIMIT", 200)
        _prime_state()
        posted: list[list[str]] = []

        def fake_urlopen(req, timeout=None):
            body = json.loads(req.data.decode("utf-8"))
            names = [e["event"] for e in body]
            posted.append(names)
            if "e2" in names or "e3" in names:
                raise URLError("connection dropped")
            return _ok_resp()

        batch = [{"event": f"e{i}", "machine_id": "m" * 40, "timestamp": "t",
                  "data": "x" * 40} for i in range(4)]
        with patch.object(uploader, "urlopen", side_effect=fake_urlopen):
            remaining = uploader._send(batch)

        assert [e["event"] for e in remaining] == ["e2", "e3"]
        assert ["e0"] in posted or ["e0", "e1"] in posted

    def test_worker_spools_only_remainder(self, tmp_path, monkeypatch):
        monkeypatch.setattr(uploader, "_BATCH_BYTE_SOFT_LIMIT", 200)
        spool = tmp_path / ".sorta" / "team-events-pending.jsonl"
        _prime_state(spool)

        def fake_urlopen(req, timeout=None):
            names = [e["event"] for e in json.loads(req.data.decode("utf-8"))]
            if "e3" in names:
                raise URLError("offline")
            return _ok_resp()

        batch = [{"event": f"e{i}", "machine_id": "m" * 40, "timestamp": "t",
                  "data": "x" * 40} for i in range(4)]
        with patch.object(uploader, "urlopen", side_effect=fake_urlopen):
            uploader._process_batch(batch)

        assert [e["event"] for e in _spooled(spool)] == ["e3"]

    def test_left_half_transient_failure_skips_right_half(self, monkeypatch):
        """Don't wait out a second timeout against a server that just failed."""
        monkeypatch.setattr(uploader, "_BATCH_BYTE_SOFT_LIMIT", 200)
        _prime_state()
        attempts = {"n": 0}

        def offline(req, timeout=None):
            attempts["n"] += 1
            raise URLError("offline")

        batch = [{"event": f"e{i}", "machine_id": "m" * 40, "timestamp": "t",
                  "data": "x" * 40} for i in range(4)]
        with patch.object(uploader, "urlopen", side_effect=offline):
            remaining = uploader._send(batch)
        assert [e["event"] for e in remaining] == ["e0", "e1", "e2", "e3"]
        assert attempts["n"] == 1


class TestEventUuid:
    def test_enqueue_stamps_uuid_without_mutating_caller(self, tmp_path):
        sent: list[dict] = []

        def fake_urlopen(req, timeout=None):
            sent.extend(json.loads(req.data.decode("utf-8")))
            return _ok_resp()

        original = {"event": "x", "machine_id": "m", "timestamp": "t"}
        with patch.object(uploader, "urlopen", side_effect=fake_urlopen):
            uploader.start(_Cfg(True, "https://example.com", "tok", str(tmp_path)))
            uploader.enqueue(original)
            uploader.enqueue(dict(original))
            assert _wait_for(lambda: len(sent) >= 2)

        assert "event_uuid" not in original
        uuids = [e["event_uuid"] for e in sent]
        assert all(isinstance(u, str) and len(u) == 32 for u in uuids)
        assert uuids[0] != uuids[1]

    def test_retry_resends_same_uuid(self, tmp_path):
        bodies: list[list[dict]] = []
        outcomes = ["fail"]

        def fake_urlopen(req, timeout=None):
            bodies.append(json.loads(req.data.decode("utf-8")))
            if outcomes:
                outcomes.pop(0)
                raise URLError("offline")
            return _ok_resp()

        with patch.object(uploader, "urlopen", side_effect=fake_urlopen):
            uploader.start(_Cfg(True, "https://example.com", "tok", str(tmp_path)))
            uploader.enqueue({"event": "first", "machine_id": "m", "timestamp": "t"})
            spool = Path(tmp_path) / ".sorta" / "team-events-pending.jsonl"
            assert _wait_for(lambda: spool.exists())
            uploader.enqueue({"event": "wake", "machine_id": "m", "timestamp": "t"})
            assert _wait_for(lambda: sum(
                1 for b in bodies for e in b if e["event"] == "first") >= 2)

        firsts = [e["event_uuid"] for b in bodies for e in b if e["event"] == "first"]
        assert len(set(firsts)) == 1

    def test_legacy_spooled_event_gets_uuid_before_send(self, tmp_path):
        """Spool lines written by an older version have no uuid; one is
        assigned before the first attempt and kept if it is re-spooled."""
        spool = tmp_path / ".sorta" / "team-events-pending.jsonl"
        spool.parent.mkdir(parents=True)
        spool.write_text(json.dumps(
            {"event": "legacy", "machine_id": "m", "timestamp": "t"}) + "\n",
            encoding="utf-8")
        _prime_state(spool)
        sent: list[dict] = []

        def offline(req, timeout=None):
            sent.extend(json.loads(req.data.decode("utf-8")))
            raise URLError("offline")

        with patch.object(uploader, "urlopen", side_effect=offline):
            uploader._drain_spool()

        respooled = _spooled(spool)
        assert sent[0]["event_uuid"]
        assert respooled[0]["event_uuid"] == sent[0]["event_uuid"]


class TestOrphanDrainingFile:
    def test_orphan_draining_file_is_resent_not_overwritten(self, tmp_path):
        """A ``.draining`` file left by a process that died mid-drain holds
        events that may never have reached the server. It used to be
        overwritten by the next drain's ``os.replace``; now its events are
        re-sent (the server ignores any it already stored, by uuid)."""
        spool = tmp_path / ".sorta" / "team-events-pending.jsonl"
        spool.parent.mkdir(parents=True)
        orphan = spool.with_suffix(spool.suffix + ".draining")
        orphan.write_text(json.dumps({"event": "orphan", "machine_id": "m",
                                      "timestamp": "t", "event_uuid": "u-o"})
                          + "\n", encoding="utf-8")
        spool.write_text(json.dumps({"event": "fresh", "machine_id": "m",
                                     "timestamp": "t", "event_uuid": "u-f"})
                         + "\n", encoding="utf-8")
        _prime_state(spool)
        sent: list[str] = []

        def ok(req, timeout=None):
            sent.extend(e["event"] for e in json.loads(req.data.decode("utf-8")))
            return _ok_resp()

        with patch.object(uploader, "urlopen", side_effect=ok):
            uploader._drain_spool()

        assert sorted(sent) == ["fresh", "orphan"]
        assert not spool.exists()
        assert not orphan.exists()

    def test_orphan_only_is_resent(self, tmp_path):
        spool = tmp_path / ".sorta" / "team-events-pending.jsonl"
        spool.parent.mkdir(parents=True)
        orphan = spool.with_suffix(spool.suffix + ".draining")
        orphan.write_text(json.dumps({"event": "orphan", "machine_id": "m",
                                      "timestamp": "t"}) + "\n", encoding="utf-8")
        _prime_state(spool)
        sent: list[str] = []

        def ok(req, timeout=None):
            sent.extend(e["event"] for e in json.loads(req.data.decode("utf-8")))
            return _ok_resp()

        with patch.object(uploader, "urlopen", side_effect=ok):
            uploader._drain_spool()
        assert sent == ["orphan"]
        assert not orphan.exists()


class TestOversizedSingleEvent:
    """An event that can never fit under the server's payload cap is dropped
    with a warning instead of being retried forever."""

    def test_client_cap_matches_server_cap(self):
        from sortafit.team_server.server import MAX_PAYLOAD_BYTES

        assert uploader._SERVER_MAX_PAYLOAD_BYTES == MAX_PAYLOAD_BYTES
        assert uploader._BATCH_BYTE_SOFT_LIMIT < MAX_PAYLOAD_BYTES

    def test_huge_event_dropped_without_request(self, monkeypatch):
        monkeypatch.setattr(uploader, "_SERVER_MAX_PAYLOAD_BYTES", 300)
        monkeypatch.setattr(uploader, "_BATCH_BYTE_SOFT_LIMIT", 250)
        _prime_state()
        posted: list[list[str]] = []

        def ok(req, timeout=None):
            posted.append([e["event"] for e in json.loads(req.data.decode("utf-8"))])
            return _ok_resp()

        batch = [
            {"event": "small-1", "machine_id": "m", "timestamp": "t"},
            {"event": "huge", "machine_id": "m", "timestamp": "t", "data": "x" * 500},
            {"event": "small-2", "machine_id": "m", "timestamp": "t"},
        ]
        with patch.object(uploader, "urlopen", side_effect=ok), \
                patch.object(uploader, "log_warn") as warn:
            remaining = uploader._send(batch)

        assert remaining == []
        flat = [name for body in posted for name in body]
        assert sorted(flat) == ["small-1", "small-2"]
        assert warn.call_count == 1
        assert "huge" in warn.call_args[0][0]

    def test_huge_event_not_spooled_by_worker(self, tmp_path, monkeypatch):
        monkeypatch.setattr(uploader, "_SERVER_MAX_PAYLOAD_BYTES", 300)
        spool = tmp_path / ".sorta" / "team-events-pending.jsonl"
        _prime_state(spool)
        with patch.object(uploader, "urlopen",
                          side_effect=OSError("connection reset")), \
                patch.object(uploader, "log_warn"):
            uploader._process_batch([{"event": "huge", "machine_id": "m",
                                      "timestamp": "t", "data": "x" * 500}])
        assert not spool.exists()


class TestStopDrainsQueue:
    """The worker is a daemon thread; at interpreter exit it is killed with
    whatever is still queued. ``start()`` registers ``stop()`` with atexit and
    ``stop()`` spools the queue (and any in-flight batch) for the next run.
    """

    def test_start_registers_stop_with_atexit_once(self, tmp_path, monkeypatch):
        registered = []
        monkeypatch.setattr(uploader, "_ATEXIT_REGISTERED", False)
        monkeypatch.setattr(uploader.atexit, "register",
                            lambda fn, *a, **k: registered.append(fn))
        cfg = _Cfg(True, "https://example.com", "tok", str(tmp_path))
        uploader.start(cfg)
        uploader.stop()
        uploader.start(cfg)
        assert registered == [uploader.stop]

    def test_stop_spools_queued_and_inflight_events(self, tmp_path):
        release = threading.Event()
        in_flight = threading.Event()

        def blocking_urlopen(req, timeout=None):
            in_flight.set()
            release.wait(timeout=5.0)
            return _ok_resp()

        spool = Path(tmp_path) / ".sorta" / "team-events-pending.jsonl"
        with patch.object(uploader, "urlopen", side_effect=blocking_urlopen) as mock_open:
            worker = None
            try:
                uploader.start(_Cfg(True, "https://example.com", "tok",
                                    str(tmp_path)))
                worker = uploader._state.thread
                uploader.enqueue({"event": "inflight", "machine_id": "m",
                                  "timestamp": "t"})
                assert in_flight.wait(timeout=3.0)
                for i in range(3):
                    uploader.enqueue({"event": f"queued-{i}", "machine_id": "m",
                                      "timestamp": "t"})
                uploader.stop(timeout=0.2)
                names = [e["event"] for e in _spooled(spool)]
            finally:
                # Let the stopped worker finish its request *while urlopen is
                # still patched*, and wait for it, so it can't leak into later
                # tests (or the real network).
                release.set()
                if worker is not None:
                    worker.join(timeout=5.0)

            assert worker is not None and not worker.is_alive()
            # The stopped worker must not go on to drain (upload) the spool
            # that ``stop()`` just wrote for the next run.
            assert mock_open.call_count == 1

        assert sorted(names) == ["inflight", "queued-0", "queued-1", "queued-2"]
        assert all(e.get("event_uuid") for e in _spooled(spool))
        assert sorted(e["event"] for e in _spooled(spool)) == sorted(names)

    def test_stop_after_auth_rejection_does_not_spool(self, tmp_path):
        def reject(req, timeout=None):
            raise HTTPError(req.full_url, 401, "Unauthorized", {}, io.BytesIO(b""))

        spool = Path(tmp_path) / ".sorta" / "team-events-pending.jsonl"
        with patch.object(uploader, "urlopen", side_effect=reject):
            uploader.start(_Cfg(True, "https://example.com", "tok", str(tmp_path)))
            uploader.enqueue({"event": "x", "machine_id": "m", "timestamp": "t"})
            assert _wait_for(lambda: uploader._state.auth_rejected)
            uploader.stop()
        assert not spool.exists()

    def test_stop_with_idle_worker_leaves_nothing_behind(self, tmp_path):
        sent: list[str] = []

        def ok(req, timeout=None):
            sent.extend(e["event"] for e in json.loads(req.data.decode("utf-8")))
            return _ok_resp()

        spool = Path(tmp_path) / ".sorta" / "team-events-pending.jsonl"
        with patch.object(uploader, "urlopen", side_effect=ok):
            uploader.start(_Cfg(True, "https://example.com", "tok", str(tmp_path)))
            uploader.enqueue({"event": "x", "machine_id": "m", "timestamp": "t"})
            assert _wait_for(lambda: sent == ["x"])
            uploader.stop()
        assert not spool.exists()
