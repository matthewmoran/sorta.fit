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

        def fake_flush(batch):
            flushed_calls["n"] += 1
            # Simulate a producer hitting queue.Full mid-flush, writing to
            # the original spool path. Because drain has already renamed
            # the file via os.replace, this creates a fresh path.
            uploader._spool([{
                "event": "during-flush",
                "machine_id": "m2",
                "timestamp": "t2",
            }])
            return True

        monkeypatch.setattr(uploader, "_flush", fake_flush)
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

        monkeypatch.setattr(uploader, "_flush", lambda batch: False)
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

        def fake_flush(batch):
            uploader._state.auth_rejected = True
            return False

        monkeypatch.setattr(uploader, "_flush", fake_flush)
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
