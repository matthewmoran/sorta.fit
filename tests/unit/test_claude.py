"""Unit tests for sortafit.claude — rate limit reset time parsing and BYOK."""
import io
import os
import sys
import textwrap
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover
    ZoneInfo = None  # type: ignore[assignment]

import sortafit.claude as claude_mod
from sortafit.claude import (
    _check_rate_limit_text,
    get_last_blocker,
    get_last_stderr,
    get_last_usage,
    get_rate_limit_reset,
    parse_rate_limit_reset,
    run_claude,
)


@pytest.fixture(autouse=True)
def _claude_on_path(monkeypatch):
    """Pretend ``claude`` resolves on PATH for the mocked-Popen tests.

    ``run_claude`` resolves the CLI via ``shutil.which`` before spawning it;
    CI machines don't have Claude Code installed. Tests that need a real
    child process override this with ``_use_fake_cli``.
    """
    monkeypatch.setattr(
        "sortafit.claude._resolve_claude_cmd", lambda *a, **k: ["claude"],
    )


def _make_fake_datetime(fixed_now: datetime):
    """Return a `datetime` subclass whose `now(tz)` returns a pinned moment.

    `fixed_now` must be timezone-aware. The fake class delegates everything
    else (replace, timestamp, comparison) to the real `datetime`.
    """
    assert fixed_now.tzinfo is not None, "fixed_now must be tz-aware"

    class FakeDatetime(datetime):
        @classmethod
        def now(cls, tz=None):  # type: ignore[override]
            if tz is None:
                return fixed_now.replace(tzinfo=None)
            return fixed_now.astimezone(tz)

    return FakeDatetime


class TestParseRateLimitReset:
    """Tests for extracting reset time from Claude CLI rate limit messages."""

    def test_parses_pm_time_with_timezone_exact_epoch(self, monkeypatch):
        """Pin `now` and verify the epoch matches the parsed-TZ calculation."""
        if ZoneInfo is None:
            pytest.skip("zoneinfo not available")
        # 2026-05-04 06:00 UTC == 23:00 PDT on 2026-05-03 (PDT = UTC-7).
        # So 1pm Pacific is later today (Pacific) -- 13:00 PDT = 20:00 UTC.
        fixed = datetime(2026, 5, 4, 6, 0, tzinfo=timezone.utc)
        monkeypatch.setattr("sortafit.claude.datetime", _make_fake_datetime(fixed))

        result = parse_rate_limit_reset("resets 1pm (America/Los_Angeles)")
        expected = datetime(2026, 5, 4, 13, 0, tzinfo=ZoneInfo("America/Los_Angeles"))
        assert result == int(expected.timestamp())

    def test_parses_time_with_minutes_exact_epoch(self, monkeypatch):
        if ZoneInfo is None:
            pytest.skip("zoneinfo not available")
        fixed = datetime(2026, 5, 4, 12, 0, tzinfo=timezone.utc)
        monkeypatch.setattr("sortafit.claude.datetime", _make_fake_datetime(fixed))

        result = parse_rate_limit_reset("resets 1:30pm (America/New_York)")
        expected = datetime(2026, 5, 4, 13, 30, tzinfo=ZoneInfo("America/New_York"))
        assert result == int(expected.timestamp())

    def test_parses_utc_timezone_exact_epoch(self, monkeypatch):
        fixed = datetime(2026, 5, 4, 9, 0, tzinfo=timezone.utc)
        monkeypatch.setattr("sortafit.claude.datetime", _make_fake_datetime(fixed))

        result = parse_rate_limit_reset("resets 1pm (UTC)")
        expected = datetime(2026, 5, 4, 13, 0, tzinfo=timezone.utc)
        assert result == int(expected.timestamp())

    def test_returns_none_for_no_match(self):
        assert parse_rate_limit_reset("some random error") is None

    def test_returns_none_for_empty_string(self):
        assert parse_rate_limit_reset("") is None

    def test_handles_12pm_noon(self, monkeypatch):
        # Pin morning UTC so 12pm UTC is in the future.
        fixed = datetime(2026, 5, 4, 9, 0, tzinfo=timezone.utc)
        monkeypatch.setattr("sortafit.claude.datetime", _make_fake_datetime(fixed))
        result = parse_rate_limit_reset("resets 12pm (UTC)")
        expected = datetime(2026, 5, 4, 12, 0, tzinfo=timezone.utc)
        assert result == int(expected.timestamp())

    def test_handles_12am_midnight(self, monkeypatch):
        # 12am is midnight -- if "now" is past midnight, the next 12am is tomorrow.
        fixed = datetime(2026, 5, 4, 9, 0, tzinfo=timezone.utc)
        monkeypatch.setattr("sortafit.claude.datetime", _make_fake_datetime(fixed))
        result = parse_rate_limit_reset("resets 12am (UTC)")
        # Tomorrow's midnight UTC.
        expected = datetime(2026, 5, 5, 0, 0, tzinfo=timezone.utc)
        assert result == int(expected.timestamp())

    def test_warns_and_falls_back_to_utc_on_unknown_tz(self, monkeypatch, capsys):
        """An unresolvable TZ string must log a warning AND fall back to UTC,
        not silently to local time."""
        fixed = datetime(2026, 5, 4, 9, 0, tzinfo=timezone.utc)
        monkeypatch.setattr("sortafit.claude.datetime", _make_fake_datetime(fixed))

        result = parse_rate_limit_reset("resets 1pm (Bogus/Zone)")

        captured = capsys.readouterr()
        assert "Bogus/Zone" in captured.err
        assert "WARN" in captured.err

        # Falls back to UTC, NOT to local time.
        expected = datetime(2026, 5, 4, 13, 0, tzinfo=timezone.utc)
        assert result == int(expected.timestamp())

    def test_zoneinfo_import_failure_falls_back_to_utc(self, monkeypatch, capsys):
        """If ZoneInfo() raises (e.g., tzdata missing on Windows), warn + UTC."""
        fixed = datetime(2026, 5, 4, 9, 0, tzinfo=timezone.utc)
        monkeypatch.setattr("sortafit.claude.datetime", _make_fake_datetime(fixed))

        # Force ZoneInfo to raise for any zone, mimicking missing tzdata.
        import zoneinfo as _zi

        def _boom(name, *a, **kw):
            raise _zi.ZoneInfoNotFoundError(f"No tzdata for {name}")

        monkeypatch.setattr("zoneinfo.ZoneInfo", _boom)

        result = parse_rate_limit_reset("resets 1pm (America/Los_Angeles)")

        captured = capsys.readouterr()
        assert "America/Los_Angeles" in captured.err
        assert "WARN" in captured.err

        # Computed from UTC, not local.
        expected = datetime(2026, 5, 4, 13, 0, tzinfo=timezone.utc)
        assert result == int(expected.timestamp())

    def test_cross_timezone_pacific_from_eastern(self, monkeypatch):
        """Pin "now" in UTC and assert epoch math is correct regardless of
        the test machine's local timezone."""
        if ZoneInfo is None:
            pytest.skip("zoneinfo not available")
        # 2026-05-04 17:00 UTC == 13:00 EDT == 10:00 PDT.
        # Reset string says 1:30pm Pacific -> 13:30 PDT == 20:30 UTC.
        fixed = datetime(2026, 5, 4, 17, 0, tzinfo=timezone.utc)
        monkeypatch.setattr("sortafit.claude.datetime", _make_fake_datetime(fixed))

        result = parse_rate_limit_reset(
            "You've hit your limit · resets 1:30pm (America/Los_Angeles)"
        )
        expected = datetime(2026, 5, 4, 13, 30, tzinfo=ZoneInfo("America/Los_Angeles"))
        assert result == int(expected.timestamp())
        # Must be in the future relative to pinned "now".
        assert result > int(fixed.timestamp())

    def test_day_rollover_when_reset_is_earlier_today(self, monkeypatch):
        """If parsed reset is before "now" in the parsed timezone, it rolls
        to tomorrow -- the returned epoch must be ~23h in the future, not
        negative, not >24h out."""
        if ZoneInfo is None:
            pytest.skip("zoneinfo not available")
        # 2026-05-04 21:00 UTC == 14:00 PDT.
        fixed = datetime(2026, 5, 4, 21, 0, tzinfo=timezone.utc)
        monkeypatch.setattr("sortafit.claude.datetime", _make_fake_datetime(fixed))

        result = parse_rate_limit_reset("resets 1pm (America/Los_Angeles)")
        # Tomorrow 1pm PDT.
        expected = datetime(2026, 5, 5, 13, 0, tzinfo=ZoneInfo("America/Los_Angeles"))
        assert result == int(expected.timestamp())

        delta = result - int(fixed.timestamp())
        assert 22 * 3600 <= delta <= 24 * 3600, (
            f"Expected ~23h delta, got {delta}s"
        )

    def test_dst_spring_forward(self, monkeypatch):
        """Around spring-forward (2am -> 3am), parsing must not raise and
        must return a valid future epoch."""
        if ZoneInfo is None:
            pytest.skip("zoneinfo not available")
        # 2026 spring-forward in US Pacific is 2026-03-08 02:00 PST -> 03:00 PDT.
        # Pin "now" to just before the transition: 2026-03-08 09:30 UTC == 01:30 PST.
        fixed = datetime(2026, 3, 8, 9, 30, tzinfo=timezone.utc)
        monkeypatch.setattr("sortafit.claude.datetime", _make_fake_datetime(fixed))

        # 2:30am Pacific is in the spring-forward gap (skipped). zoneinfo
        # resolves with fold=0 -- the parser must not raise and must return
        # a valid epoch in the (near) future.
        result = parse_rate_limit_reset("resets 2:30am (America/Los_Angeles)")
        assert result is not None
        # Either the resolution lands "today" (~1h out) or rolls to tomorrow,
        # but never negative.
        assert result > int(fixed.timestamp()) - 3600

    def test_dst_fall_back(self, monkeypatch):
        """Around fall-back (2am -> 1am), parsing must not raise and must
        return a valid future epoch."""
        if ZoneInfo is None:
            pytest.skip("zoneinfo not available")
        # 2026 fall-back in US Pacific: 2026-11-01 02:00 PDT -> 01:00 PST.
        # Pin "now" just before transition: 2026-11-01 08:30 UTC == 01:30 PDT.
        fixed = datetime(2026, 11, 1, 8, 30, tzinfo=timezone.utc)
        monkeypatch.setattr("sortafit.claude.datetime", _make_fake_datetime(fixed))

        # 1:30am Pacific is ambiguous (occurs twice). zoneinfo resolves with
        # fold=0 (first occurrence, PDT). The parser must not raise.
        result = parse_rate_limit_reset("resets 1:30am (America/Los_Angeles)")
        assert result is not None


class TestCheckRateLimitText:
    """Only the CLI's specific usage-limit phrasing counts as a rate limit.

    Generic words ("rate limit", "capacity", "throttle", "too many
    requests") appear in ordinary failures -- e.g. a card *about*
    rate-limiting -- and must never stall the lane.
    """

    def test_detects_hit_your_limit(self):
        assert _check_rate_limit_text("You've hit your limit · resets 1pm (America/Los_Angeles)") is True

    def test_detects_usage_limit_reached_with_epoch(self):
        assert _check_rate_limit_text("Claude AI usage limit reached|1749924000") is True

    def test_detects_usage_limit(self):
        assert _check_rate_limit_text("usage limit reached") is True

    def test_detects_session_limit_reached_resets(self):
        assert _check_rate_limit_text("5-hour limit reached ∙ resets 3pm (UTC)") is True

    def test_detects_api_429(self):
        assert _check_rate_limit_text("API Error: 429 Too Many Requests") is True

    def test_detects_rate_limit_error_type(self):
        assert _check_rate_limit_text('{"type":"error","error":{"type":"rate_limit_error"}}') is True

    @pytest.mark.parametrize("text", [
        "rate limit exceeded",
        "too many requests, please try again",
        "Added a token-bucket rate limiter with capacity 10 and throttling",
        "Implement rate-limit handling for the API client",
    ])
    def test_generic_words_are_not_rate_limits(self, text):
        assert _check_rate_limit_text(text) is False

    def test_ignores_normal_text(self):
        assert _check_rate_limit_text("Implementing the feature as described") is False

    def test_ignores_empty(self):
        assert _check_rate_limit_text("") is False


def _make_proc(stdout_lines=None, stderr_text="", returncode=0):
    """Build a mock Popen-like object for run_claude tests.

    ``stderr_text`` is ignored here -- run_claude sends stderr to a temp
    file, so use ``_popen_writing_stderr`` when a test needs stderr content.
    """
    proc = MagicMock()
    proc.stdout = iter(stdout_lines or [])
    proc.returncode = returncode
    proc.wait.return_value = returncode
    proc.poll.return_value = returncode
    return proc


def _popen_writing_stderr(stdout_lines=None, stderr_text="", returncode=0, captured=None):
    """Fake ``Popen`` that writes ``stderr_text`` into the stderr file run_claude passes."""
    def _popen(cmd, *args, **kwargs):
        if captured is not None:
            captured["cmd"] = cmd
            captured.update(kwargs)
        err = kwargs.get("stderr")
        if stderr_text and hasattr(err, "write"):
            err.write(stderr_text.encode("utf-8"))
            err.flush()
        return _make_proc(stdout_lines=stdout_lines, returncode=returncode)
    return _popen


class TestRunClaudeApiKey:
    """Tests for the BYOK API key injection path in run_claude."""

    def test_api_key_injected_into_child_env(self, tmp_path):
        prompt = tmp_path / "prompt.txt"
        prompt.write_text("hello")
        result = tmp_path / "result.txt"

        captured_env = {}

        def _popen(*args, **kwargs):
            captured_env.update(kwargs.get("env") or {})
            return _make_proc(stdout_lines=['{"type":"result","result":"ok"}\n'])

        with patch("sortafit.claude.subprocess.Popen", side_effect=_popen):
            run_claude(prompt, result, api_key="sk-ant-fake-do-not-use")

        assert captured_env.get("ANTHROPIC_API_KEY") == "sk-ant-fake-do-not-use"

    def test_no_api_key_means_no_var_added(self, tmp_path, monkeypatch):
        prompt = tmp_path / "prompt.txt"
        prompt.write_text("hello")
        result = tmp_path / "result.txt"

        # Ensure ANTHROPIC_API_KEY is NOT in the parent env
        monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)

        captured = {}

        def _popen(*args, **kwargs):
            captured["env"] = kwargs.get("env") or {}
            return _make_proc(stdout_lines=['{"type":"result","result":"ok"}\n'])

        with patch("sortafit.claude.subprocess.Popen", side_effect=_popen):
            run_claude(prompt, result)

        assert "ANTHROPIC_API_KEY" not in captured["env"]

    def test_parent_env_preserved_when_no_key(self, tmp_path, monkeypatch):
        prompt = tmp_path / "prompt.txt"
        prompt.write_text("hello")
        result = tmp_path / "result.txt"

        monkeypatch.setenv("MY_TEST_VAR", "preserved")

        captured = {}

        def _popen(*args, **kwargs):
            captured["env"] = kwargs.get("env") or {}
            return _make_proc(stdout_lines=['{"type":"result","result":"ok"}\n'])

        with patch("sortafit.claude.subprocess.Popen", side_effect=_popen):
            run_claude(prompt, result)

        assert captured["env"].get("MY_TEST_VAR") == "preserved"

    def test_api_key_not_in_argv(self, tmp_path):
        prompt = tmp_path / "prompt.txt"
        prompt.write_text("hello")
        result = tmp_path / "result.txt"

        captured_args = {}

        def _popen(cmd, *args, **kwargs):
            captured_args["cmd"] = cmd
            return _make_proc(stdout_lines=['{"type":"result","result":"ok"}\n'])

        with patch("sortafit.claude.subprocess.Popen", side_effect=_popen):
            run_claude(prompt, result, api_key="sk-ant-secret-do-not-use")

        for token in captured_args["cmd"]:
            assert "sk-ant-secret-do-not-use" not in token

    def test_parent_shell_key_stripped_when_no_byok(self, tmp_path, monkeypatch):
        """A shell-exported ANTHROPIC_API_KEY must not leak to the child when
        BYOK is not in effect.  BYOK is opt-in via .env, so a stray shell
        export must not silently switch billing to the API key.
        """
        prompt = tmp_path / "prompt.txt"
        prompt.write_text("hello")
        result = tmp_path / "result.txt"

        # Simulate a parent shell with ANTHROPIC_API_KEY exported.
        monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-shell-leak-do-not-use")

        captured = {}

        def _popen(*args, **kwargs):
            captured["env"] = kwargs.get("env") or {}
            return _make_proc(stdout_lines=['{"type":"result","result":"ok"}\n'])

        # No api_key passed -> simulates BYOK gated off (or never set in .env).
        with patch("sortafit.claude.subprocess.Popen", side_effect=_popen):
            run_claude(prompt, result)

        assert "ANTHROPIC_API_KEY" not in captured["env"]

    def test_api_key_not_logged_on_failure(self, tmp_path, capsys):
        prompt = tmp_path / "prompt.txt"
        prompt.write_text("hello")
        result = tmp_path / "result.txt"

        _popen = _popen_writing_stderr(
            stdout_lines=[],
            stderr_text="Some failure unrelated to auth",
            returncode=1,
        )

        with patch("sortafit.claude.subprocess.Popen", side_effect=_popen):
            rc = run_claude(prompt, result, api_key="sk-ant-leaky-do-not-use")

        assert rc == 1
        assert get_last_stderr() == "Some failure unrelated to auth"
        captured = capsys.readouterr()
        assert "Some failure unrelated to auth" in captured.err
        assert "sk-ant-leaky-do-not-use" not in captured.out
        assert "sk-ant-leaky-do-not-use" not in captured.err


class TestRunClaudeCwd:
    """Tests that run_claude forwards work_dir to the subprocess cwd.

    Documents the ``cwd = work_dir or None`` behavior (SF-56): a non-empty
    work_dir becomes the child cwd (so Claude loads that repo's CLAUDE.md /
    .claude / agents), while an empty work_dir maps to ``None`` (which leaks
    sorta.fit's own directory — the bug the runner callers fix by passing an
    explicit target repo).
    """

    def _run_capture_cwd(self, tmp_path, work_dir):
        prompt = tmp_path / "prompt.txt"
        prompt.write_text("hello")
        result = tmp_path / "result.txt"

        captured = {}

        def _popen(*args, **kwargs):
            captured["cwd"] = kwargs.get("cwd")
            return _make_proc(stdout_lines=['{"type":"result","result":"ok"}\n'])

        with patch("sortafit.claude.subprocess.Popen", side_effect=_popen):
            run_claude(prompt, result, work_dir=work_dir)

        return captured["cwd"]

    def test_non_empty_work_dir_forwarded_as_cwd(self, tmp_path):
        target = str(tmp_path / "target-repo")
        assert self._run_capture_cwd(tmp_path, target) == target

    def test_empty_work_dir_maps_to_none(self, tmp_path):
        assert self._run_capture_cwd(tmp_path, "") is None


class TestRunClaudeUsageCapture:
    """Tests that run_claude parses the result event's usage fields."""

    def _run(self, tmp_path, stdout_lines, returncode=0):
        prompt = tmp_path / "prompt.txt"
        prompt.write_text("hello")
        result = tmp_path / "result.txt"

        def _popen(*args, **kwargs):
            return _make_proc(stdout_lines=stdout_lines, returncode=returncode)

        with patch("sortafit.claude.subprocess.Popen", side_effect=_popen):
            return run_claude(prompt, result)

    def test_parses_usage_and_model(self, tmp_path):
        result_event = (
            '{"type":"result","result":"ok","model":"claude-3-5-sonnet-20241022",'
            '"usage":{"input_tokens":1000,"output_tokens":500,'
            '"cache_creation_input_tokens":100,"cache_read_input_tokens":200},'
            '"total_cost_usd":0.0123}'
        )
        rc = self._run(tmp_path, [result_event + "\n"])
        assert rc == 0
        usage = get_last_usage()
        assert usage is not None
        assert usage["model"] == "claude-3-5-sonnet-20241022"
        assert usage["input_tokens"] == 1000
        assert usage["output_tokens"] == 500
        assert usage["cache_creation_tokens"] == 100
        assert usage["cache_read_tokens"] == 200
        assert usage["total_cost_usd"] == 0.0123

    def test_missing_usage_falls_back_to_zeros_and_unknown(self, tmp_path):
        result_event = '{"type":"result","result":"ok"}'
        rc = self._run(tmp_path, [result_event + "\n"])
        assert rc == 0
        usage = get_last_usage()
        assert usage is not None
        assert usage["model"] == "unknown"
        assert usage["input_tokens"] == 0
        assert usage["output_tokens"] == 0
        assert usage["cache_creation_tokens"] == 0
        assert usage["cache_read_tokens"] == 0
        assert usage["total_cost_usd"] is None

    def test_no_result_event_clears_usage(self, tmp_path):
        # First run sets usage
        first = (
            '{"type":"result","result":"ok","model":"claude-3-5-sonnet-20241022",'
            '"usage":{"input_tokens":50,"output_tokens":50}}'
        )
        self._run(tmp_path, [first + "\n"])
        assert get_last_usage() is not None

        # Second run has no result event -- usage should reset to None
        self._run(tmp_path, ['{"type":"assistant","message":{"content":[]}}\n'])
        assert get_last_usage() is None

    def test_malformed_usage_field_handled(self, tmp_path):
        # ``usage`` is not a dict -- treat as missing.
        result_event = (
            '{"type":"result","result":"ok","model":"claude-3-5-haiku-latest",'
            '"usage":"oops","total_cost_usd":"bad"}'
        )
        rc = self._run(tmp_path, [result_event + "\n"])
        assert rc == 0
        usage = get_last_usage()
        assert usage is not None
        assert usage["model"] == "claude-3-5-haiku-latest"
        assert usage["input_tokens"] == 0
        assert usage["total_cost_usd"] is None


def _assistant_text_event(text):
    import json as _json
    return _json.dumps({
        "type": "assistant",
        "message": {"content": [{"type": "text", "text": text}]},
    }) + "\n"


def _assistant_tool_event(name="Edit", file_path="x.py"):
    import json as _json
    return _json.dumps({
        "type": "assistant",
        "message": {"content": [
            {"type": "tool_use", "name": name, "input": {"file_path": file_path}},
        ]},
    }) + "\n"


def _result_event(text="done"):
    import json as _json
    return _json.dumps({"type": "result", "result": text}) + "\n"


class TestRunClaudeNonProgress:
    """Non-progress detection: repeated identical output aborts as rc 3."""

    def _run(self, tmp_path, stdout_lines, returncode=0):
        prompt = tmp_path / "prompt.txt"
        prompt.write_text("hi")
        result = tmp_path / "result.txt"

        def _popen(*args, **kwargs):
            return _make_proc(stdout_lines=stdout_lines, returncode=returncode)

        with patch("sortafit.claude.subprocess.Popen", side_effect=_popen):
            return run_claude(prompt, result)

    def test_three_identical_text_turns_aborts(self, tmp_path):
        blocker = "Blocked. Nothing written. Awaiting a human decision."
        rc = self._run(tmp_path, [_assistant_text_event(blocker)] * 3, returncode=0)
        assert rc == 3
        assert get_last_blocker() == blocker

    def test_tool_use_between_resets_streak(self, tmp_path):
        blocker = "same message"
        lines = [
            _assistant_text_event(blocker),
            _assistant_text_event(blocker),
            _assistant_tool_event(),  # progress -> resets the stall detector
            _assistant_text_event(blocker),
            _assistant_text_event(blocker),
            _result_event("done"),
        ]
        assert self._run(tmp_path, lines, returncode=0) == 0

    def test_distinct_messages_do_not_abort(self, tmp_path):
        lines = [
            _assistant_text_event("first"),
            _assistant_text_event("second"),
            _assistant_text_event("third"),
            _result_event("done"),
        ]
        assert self._run(tmp_path, lines, returncode=0) == 0

    def test_two_identical_not_enough(self, tmp_path):
        lines = [
            _assistant_text_event("dup"),
            _assistant_text_event("dup"),
            _result_event("done"),
        ]
        assert self._run(tmp_path, lines, returncode=0) == 0

    def test_blocker_cleared_on_next_clean_run(self, tmp_path):
        blocker = "stuck forever"
        assert self._run(tmp_path, [_assistant_text_event(blocker)] * 3) == 3
        assert get_last_blocker() == blocker
        # A subsequent clean run must not leak the stale blocker.
        assert self._run(tmp_path, [_result_event("ok")]) == 0
        assert get_last_blocker() == ""


# ---------------------------------------------------------------------------
# Real-subprocess tests. A tiny Python script stands in for the Claude CLI so
# the real pipe/encoding/timeout behaviour is exercised (the mocked-Popen
# tests above cannot catch deadlocks, encoding crashes or shared state).
# The real ``claude`` CLI is never invoked.
# ---------------------------------------------------------------------------

def _use_fake_cli(monkeypatch, tmp_path, body: str) -> None:
    """Point run_claude at ``python -I <script>`` whose source is ``body``."""
    script = tmp_path / "fake_claude_cli.py"
    script.write_text(
        "import json, os, subprocess, sys, time\n"
        "def emit(obj):\n"
        "    sys.stdout.buffer.write((json.dumps(obj) + '\\n').encode('utf-8'))\n"
        "    sys.stdout.buffer.flush()\n"
        + textwrap.dedent(body),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        "sortafit.claude._resolve_claude_cmd",
        lambda *a, **k: [sys.executable, "-I", str(script)],
    )


def _prompt(tmp_path, text="do the thing"):
    p = tmp_path / "prompt.md"
    p.write_text(text, encoding="utf-8")
    return p


def _pid_alive(pid: int) -> bool:
    if os.name == "nt":
        import subprocess as _sp
        out = _sp.run(
            ["tasklist", "/FI", f"PID eq {pid}", "/NH", "/FO", "CSV"],
            capture_output=True, text=True,
        ).stdout
        return f'"{pid}"' in out
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:  # pragma: no cover
        return True
    # A zombie still answers kill(0); treat reaped-or-zombie as dead.
    try:
        with open(f"/proc/{pid}/stat") as fh:
            return fh.read().split()[2] != "Z"
    except OSError:
        return True


def _run_with_guard(seconds, fn, *args, **kwargs):
    """Run ``fn`` on a daemon thread; fail (instead of hanging) on deadlock.

    run_claude's state is thread-local, so the worker's state is copied back
    onto the calling thread for the ``get_last_*`` assertions.
    """
    box: dict = {}

    def _target():
        try:
            box["value"] = fn(*args, **kwargs)
            box["state"] = (
                get_last_usage(), get_last_stderr(),
                get_rate_limit_reset(), get_last_blocker(),
            )
        except BaseException as exc:  # pragma: no cover - surfaced below
            box["error"] = exc

    t = threading.Thread(target=_target, daemon=True)
    t.start()
    t.join(seconds)
    assert not t.is_alive(), f"run_claude did not return within {seconds}s (hang)"
    if "error" in box:
        raise box["error"]
    (claude_mod._last_usage, claude_mod._last_stderr,
     claude_mod._last_rate_limit_reset, claude_mod._last_blocker) = box["state"]
    return box["value"]


class TestRunClaudeRealSubprocess:
    def test_happy_path_writes_result_and_usage(self, monkeypatch, tmp_path):
        _use_fake_cli(monkeypatch, tmp_path, """
            prompt = sys.stdin.read()
            emit({"type": "assistant", "message": {"content": [
                {"type": "text", "text": "Working on it"}]}})
            emit({"type": "result", "result": "echo:" + prompt,
                  "usage": {"input_tokens": 7, "output_tokens": 3}})
        """)
        result = tmp_path / "out.md"
        rc = _run_with_guard(30, run_claude, _prompt(tmp_path, "hello"), result)
        assert rc == 0
        assert result.read_text(encoding="utf-8") == "echo:hello"
        assert get_last_usage()["input_tokens"] == 7

    def test_unencodable_narration_does_not_abort_parsing(self, monkeypatch, tmp_path):
        """Bug 1: stdout redirected to a cp1252 file (the wizard does this on
        Windows). Logging ``→``/``✅`` used to raise UnicodeEncodeError, which
        the stream loop swallowed -- the result event was never read and the
        run "succeeded" with an empty result.
        """
        _use_fake_cli(monkeypatch, tmp_path, """
            sys.stdin.read()
            emit({"type": "assistant", "message": {"content": [
                {"type": "text", "text": "Step 1 \\u2192 done \\u2705"},
                {"type": "tool_use", "name": "Edit",
                 "input": {"file_path": "caf\\u00e9/\\u2192.py", "old_string": "x"}}]}})
            emit({"type": "result", "result": "All good \\u2705"})
        """)
        cp1252_out = io.TextIOWrapper(io.BytesIO(), encoding="cp1252", errors="strict")
        cp1252_err = io.TextIOWrapper(io.BytesIO(), encoding="cp1252", errors="strict")
        monkeypatch.setattr(sys, "stdout", cp1252_out)
        monkeypatch.setattr(sys, "stderr", cp1252_err)

        result = tmp_path / "out.md"
        rc = _run_with_guard(30, run_claude, _prompt(tmp_path), result)

        assert rc == 0
        assert result.read_text(encoding="utf-8") == "All good \u2705"
        cp1252_out.flush()
        logged = cp1252_out.buffer.getvalue().decode("cp1252")
        assert "[CLAUDE] Step 1" in logged

    def test_malformed_events_are_skipped_not_fatal(self, monkeypatch, tmp_path):
        _use_fake_cli(monkeypatch, tmp_path, """
            sys.stdin.read()
            sys.stdout.write("not json at all\\n")
            sys.stdout.write("[1, 2, 3]\\n")
            sys.stdout.write('"just a string"\\n')
            sys.stdout.flush()
            emit({"type": "assistant", "message": None})
            emit({"type": "assistant", "message": {"content": None}})
            emit({"type": "assistant", "message": {"content": ["str", None, 5,
                  {"type": "tool_use", "name": "Bash", "input": None},
                  {"type": "text", "text": None}]}})
            emit({"type": "result", "result": "survived"})
        """)
        result = tmp_path / "out.md"
        rc = _run_with_guard(30, run_claude, _prompt(tmp_path), result)
        assert rc == 0
        assert result.read_text(encoding="utf-8") == "survived"

    def test_large_stderr_does_not_deadlock(self, monkeypatch, tmp_path):
        """Bug 3: stderr was a PIPE read only after stdout EOF. A child that
        writes more than the pipe buffer to stderr before finishing stdout
        blocked forever."""
        _use_fake_cli(monkeypatch, tmp_path, """
            sys.stdin.read()
            sys.stderr.write("w" * (1024 * 1024))
            sys.stderr.flush()
            emit({"type": "result", "result": "finished"})
        """)
        result = tmp_path / "out.md"
        rc = _run_with_guard(60, run_claude, _prompt(tmp_path), result)
        assert rc == 0
        assert result.read_text(encoding="utf-8") == "finished"
        assert get_last_stderr().startswith("w")

    def test_timeout_kills_process_and_returns_1(self, monkeypatch, tmp_path):
        _use_fake_cli(monkeypatch, tmp_path, """
            sys.stdin.read()
            emit({"type": "assistant", "message": {"content": [
                {"type": "text", "text": "thinking forever"}]}})
            time.sleep(120)
            emit({"type": "result", "result": "too late"})
        """)
        result = tmp_path / "out.md"
        start = time.monotonic()
        rc = _run_with_guard(60, run_claude, _prompt(tmp_path), result,
                             timeout_seconds=1)
        assert rc == 1
        assert time.monotonic() - start < 45
        assert "timed out" in get_last_stderr().lower()
        assert not result.exists()

    def test_timeout_kills_grandchildren_holding_the_pipe(self, monkeypatch, tmp_path):
        """``claude.cmd`` -> node on Windows: killing only the direct child
        leaves the grandchild running and holding stdout open. The whole
        process tree must be killed."""
        pid_file = tmp_path / "grandchild.pid"
        monkeypatch.setenv("SORTA_TEST_GRANDCHILD_PID_FILE", str(pid_file))
        _use_fake_cli(monkeypatch, tmp_path, """
            sys.stdin.read()
            subprocess.Popen([sys.executable, "-I", "-c",
                "import os, time; "
                "open(os.environ['SORTA_TEST_GRANDCHILD_PID_FILE'], 'w')"
                ".write(str(os.getpid())); "
                "time.sleep(120)"])
            time.sleep(120)
        """)
        result = tmp_path / "out.md"
        start = time.monotonic()
        rc = _run_with_guard(60, run_claude, _prompt(tmp_path), result,
                             timeout_seconds=3)
        assert rc == 1
        assert time.monotonic() - start < 45
        assert pid_file.exists(), "grandchild never started"
        pid = int(pid_file.read_text())
        deadline = time.monotonic() + 15
        while _pid_alive(pid) and time.monotonic() < deadline:
            time.sleep(0.2)
        assert not _pid_alive(pid), "grandchild process survived the timeout kill"

    def test_no_timeout_when_none(self, monkeypatch, tmp_path):
        _use_fake_cli(monkeypatch, tmp_path, """
            sys.stdin.read()
            time.sleep(1.5)
            emit({"type": "result", "result": "slow but fine"})
        """)
        result = tmp_path / "out.md"
        rc = _run_with_guard(60, run_claude, _prompt(tmp_path), result,
                             timeout_seconds=None)
        assert rc == 0

    def test_normal_failure_on_rate_limit_card_is_not_rate_limited(self, monkeypatch, tmp_path):
        """Bug 2: narration about rate limiting + an ordinary non-zero exit
        used to return 2 (ClaudeRateLimited) and stall the lane forever."""
        _use_fake_cli(monkeypatch, tmp_path, """
            sys.stdin.read()
            emit({"type": "assistant", "message": {"content": [{"type": "text",
                  "text": "Adding rate limit handling: too many requests -> throttle, capacity 10"}]}})
            emit({"type": "result", "is_error": False,
                  "result": "Rate limit middleware added; usage limit configurable"})
            sys.stderr.write("Error: tests failed\\n")
            sys.exit(1)
        """)
        rc = _run_with_guard(30, run_claude, _prompt(tmp_path), tmp_path / "out.md")
        assert rc == 1
        assert get_rate_limit_reset() is None

    def test_usage_limit_in_error_result_returns_2(self, monkeypatch, tmp_path):
        _use_fake_cli(monkeypatch, tmp_path, """
            sys.stdin.read()
            emit({"type": "result", "is_error": True,
                  "result": "Claude AI usage limit reached|1749924000"})
            sys.exit(1)
        """)
        rc = _run_with_guard(30, run_claude, _prompt(tmp_path), tmp_path / "out.md")
        assert rc == 2
        assert get_rate_limit_reset() == 1749924000

    def test_hit_your_limit_in_stderr_returns_2(self, monkeypatch, tmp_path):
        _use_fake_cli(monkeypatch, tmp_path, """
            sys.stdin.read()
            sys.stderr.write("You've hit your limit \\u00b7 resets 1pm (UTC)\\n")
            sys.exit(1)
        """)
        rc = _run_with_guard(30, run_claude, _prompt(tmp_path), tmp_path / "out.md")
        assert rc == 2
        assert isinstance(get_rate_limit_reset(), int)

    def test_error_result_with_zero_exit_is_failure(self, monkeypatch, tmp_path):
        _use_fake_cli(monkeypatch, tmp_path, """
            sys.stdin.read()
            emit({"type": "result", "is_error": True, "subtype": "error_during_execution",
                  "result": "API Error: 500 internal"})
        """)
        result = tmp_path / "out.md"
        rc = _run_with_guard(30, run_claude, _prompt(tmp_path), result)
        assert rc == 1
        assert "API Error: 500" in get_last_stderr()
        assert not result.exists()

    def test_zero_exit_without_result_event_is_failure(self, monkeypatch, tmp_path):
        _use_fake_cli(monkeypatch, tmp_path, """
            sys.stdin.read()
            emit({"type": "assistant", "message": {"content": [
                {"type": "text", "text": "partial"}]}})
        """)
        rc = _run_with_guard(30, run_claude, _prompt(tmp_path), tmp_path / "out.md")
        assert rc == 1
        assert "result" in get_last_stderr().lower()


class TestRunClaudeThreadLocalState:
    """Bug 4: parallel workers must never read another worker's run state."""

    def test_concurrent_runs_keep_their_own_state(self, monkeypatch, tmp_path):
        _use_fake_cli(monkeypatch, tmp_path, """
            prompt = sys.stdin.read()
            sys.stderr.write("stderr-for-" + prompt)
            sys.stderr.flush()
            emit({"type": "result", "result": prompt,
                  "usage": {"input_tokens": len(prompt), "output_tokens": 1}})
        """)
        barrier = threading.Barrier(2, timeout=30)
        seen: dict = {}

        def _worker(name, size):
            prompt = tmp_path / f"{name}.md"
            prompt.write_text(name * size, encoding="utf-8")
            rc = run_claude(prompt, tmp_path / f"{name}.out")
            barrier.wait()  # both runs finished before either reads state
            seen[name] = (rc, get_last_usage(), get_last_stderr())

        threads = [
            threading.Thread(target=_worker, args=("a", 3)),
            threading.Thread(target=_worker, args=("b", 11)),
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(60)
        assert seen["a"][0] == 0 and seen["b"][0] == 0
        assert seen["a"][1]["input_tokens"] == 3
        assert seen["b"][1]["input_tokens"] == 11
        assert seen["a"][2] == "stderr-for-aaa"
        assert seen["b"][2] == "stderr-for-" + "b" * 11

    def test_state_from_other_thread_is_invisible(self):
        claude_mod._last_blocker = "main-thread-blocker"
        box = {}
        t = threading.Thread(target=lambda: box.update(v=get_last_blocker()))
        t.start()
        t.join(5)
        assert box["v"] == ""
        assert get_last_blocker() == "main-thread-blocker"
        claude_mod._last_blocker = ""

    def test_legacy_module_attribute_assignment_still_works(self):
        """Callers/tests that assign ``sortafit.claude._last_usage`` directly
        (e.g. a stubbed run_claude) must still be seen by get_last_usage()."""
        claude_mod._last_usage = {"model": "m", "input_tokens": 1}
        try:
            assert get_last_usage() == {"model": "m", "input_tokens": 1}
            assert claude_mod._last_usage == {"model": "m", "input_tokens": 1}
        finally:
            claude_mod._last_usage = None


class TestRunClaudeCommandLine:
    def test_resolves_full_path_of_cmd_shim(self, monkeypatch, tmp_path):
        """Bug 5: Popen(["claude"]) can't start npm's ``claude.cmd`` on
        Windows even though shutil.which finds it -- pass the full path."""
        monkeypatch.undo()  # drop the autouse resolver stub
        shim = r"C:\Users\someone\AppData\Roaming\npm\claude.cmd"
        monkeypatch.setattr("sortafit.claude.shutil.which", lambda name, path=None: shim)
        captured = {}
        _popen = _popen_writing_stderr(
            stdout_lines=['{"type":"result","result":"ok"}\n'], captured=captured,
        )
        with patch("sortafit.claude.subprocess.Popen", side_effect=_popen):
            rc = run_claude(_prompt(tmp_path), tmp_path / "out.md")
        assert rc == 0
        assert captured["cmd"][0] == shim

    def test_missing_cli_returns_1_with_clear_error(self, monkeypatch, tmp_path, capsys):
        monkeypatch.undo()
        monkeypatch.setattr("sortafit.claude.shutil.which", lambda name, path=None: None)
        with patch("sortafit.claude.subprocess.Popen") as mock_popen:
            rc = run_claude(_prompt(tmp_path), tmp_path / "out.md")
        assert rc == 1
        mock_popen.assert_not_called()
        assert "not found" in capsys.readouterr().err
        assert "not found" in get_last_stderr()

    def test_disallowed_tools_passed_to_cli(self, tmp_path):
        captured = {}
        _popen = _popen_writing_stderr(
            stdout_lines=['{"type":"result","result":"ok"}\n'], captured=captured,
        )
        with patch("sortafit.claude.subprocess.Popen", side_effect=_popen):
            run_claude(_prompt(tmp_path), tmp_path / "out.md",
                       disallowed_tools=["Write", "Edit", "Bash(git push:*)"])
        cmd = captured["cmd"]
        idx = cmd.index("--disallowedTools")
        assert cmd[idx + 1:idx + 4] == ["Write", "Edit", "Bash(git push:*)"]

    def test_no_disallowed_tools_flag_by_default(self, tmp_path):
        captured = {}
        _popen = _popen_writing_stderr(
            stdout_lines=['{"type":"result","result":"ok"}\n'], captured=captured,
        )
        with patch("sortafit.claude.subprocess.Popen", side_effect=_popen):
            run_claude(_prompt(tmp_path), tmp_path / "out.md")
        assert "--disallowedTools" not in captured["cmd"]

    def test_stderr_not_a_pipe(self, tmp_path):
        captured = {}
        _popen = _popen_writing_stderr(
            stdout_lines=['{"type":"result","result":"ok"}\n'], captured=captured,
        )
        with patch("sortafit.claude.subprocess.Popen", side_effect=_popen):
            run_claude(_prompt(tmp_path), tmp_path / "out.md")
        import subprocess as _sp
        assert captured["stderr"] is not _sp.PIPE


class TestUsageModelFallbacks:
    """The CLI's ``result`` event does not always carry ``model``.

    Without a model the cost estimate can't pick a price, so fall back to
    ``modelUsage`` on the result, then the assistant messages, then the
    ``system``/``init`` event.
    """

    _run = TestRunClaudeUsageCapture._run

    _RESULT_NO_MODEL = (
        '{"type":"result","result":"ok",'
        '"usage":{"input_tokens":10,"output_tokens":5}}'
    )

    def test_model_from_model_usage(self, tmp_path):
        result = (
            '{"type":"result","result":"ok",'
            '"usage":{"input_tokens":10,"output_tokens":5},'
            '"modelUsage":{"claude-haiku-5-5":{"outputTokens":1},'
            '"claude-opus-5-5":{"outputTokens":900}}}'
        )
        assert self._run(tmp_path, [result + "\n"]) == 0
        assert get_last_usage()["model"] == "claude-opus-5-5"

    def test_model_from_assistant_message(self, tmp_path):
        lines = [
            '{"type":"assistant","message":{"model":"claude-sonnet-5-5",'
            '"content":[{"type":"text","text":"working"}]}}\n',
            self._RESULT_NO_MODEL + "\n",
        ]
        assert self._run(tmp_path, lines) == 0
        assert get_last_usage()["model"] == "claude-sonnet-5-5"

    def test_model_from_system_init(self, tmp_path):
        lines = [
            '{"type":"system","subtype":"init","model":"claude-opus-5-5"}\n',
            self._RESULT_NO_MODEL + "\n",
        ]
        assert self._run(tmp_path, lines) == 0
        assert get_last_usage()["model"] == "claude-opus-5-5"

    def test_synthetic_assistant_model_is_ignored(self, tmp_path):
        lines = [
            '{"type":"system","subtype":"init","model":"claude-opus-5-5"}\n',
            '{"type":"assistant","message":{"model":"<synthetic>",'
            '"content":[{"type":"text","text":"API Error"}]}}\n',
            self._RESULT_NO_MODEL + "\n",
        ]
        assert self._run(tmp_path, lines) == 0
        assert get_last_usage()["model"] == "claude-opus-5-5"
