"""Unit tests for sortafit.claude — rate limit reset time parsing and BYOK."""
import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover
    ZoneInfo = None  # type: ignore[assignment]

from sortafit.claude import (
    _check_rate_limit_text,
    get_last_blocker,
    get_last_usage,
    parse_rate_limit_reset,
    run_claude,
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
    """Tests for detecting rate limit from Claude stdout text content."""

    def test_detects_hit_your_limit(self):
        assert _check_rate_limit_text("You've hit your limit · resets 1pm (America/Los_Angeles)") is True

    def test_detects_rate_limit(self):
        assert _check_rate_limit_text("rate limit exceeded") is True

    def test_detects_usage_limit(self):
        assert _check_rate_limit_text("usage limit reached") is True

    def test_detects_too_many_requests(self):
        assert _check_rate_limit_text("too many requests, please try again") is True

    def test_ignores_normal_text(self):
        assert _check_rate_limit_text("Implementing the feature as described") is False

    def test_ignores_empty(self):
        assert _check_rate_limit_text("") is False


def _make_proc(stdout_lines=None, stderr_text="", returncode=0):
    """Build a mock Popen-like object for run_claude tests."""
    proc = MagicMock()
    proc.stdout = iter(stdout_lines or [])
    proc.stderr = MagicMock()
    proc.stderr.read.return_value = stderr_text
    proc.returncode = returncode
    proc.wait.return_value = None
    return proc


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

        def _popen(*args, **kwargs):
            return _make_proc(
                stdout_lines=[],
                stderr_text="Some failure unrelated to auth",
                returncode=1,
            )

        with patch("sortafit.claude.subprocess.Popen", side_effect=_popen):
            run_claude(prompt, result, api_key="sk-ant-leaky-do-not-use")

        captured = capsys.readouterr()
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
