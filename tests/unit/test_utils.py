"""Unit tests for sortafit.utils — port of tests/unit/utils.bats"""
import json
import os
import time
from pathlib import Path

import pytest

from sortafit.utils import (
    extract_pr_url,
    is_rate_limited,
    lock_acquire,
    lock_release,
    matches_type_filter,
    require_command,
    set_rate_limited,
    slugify,
)


class TestSlugify:
    def test_uppercase_to_lowercase(self):
        assert slugify("HELLO WORLD") == "hello-world"

    def test_spaces_to_dashes(self):
        assert slugify("hello world") == "hello-world"

    def test_removes_special_chars(self):
        assert slugify("hello@world!foo") == "hello-world-foo"

    def test_collapses_consecutive_dashes(self):
        assert slugify("hello---world") == "hello-world"

    def test_strips_leading_dashes(self):
        assert slugify("---hello") == "hello"

    def test_strips_trailing_dashes(self):
        assert slugify("hello---") == "hello"

    def test_truncates_to_40_chars(self):
        result = slugify("this is a very long string that should be truncated to forty characters maximum")
        assert len(result) <= 40

    def test_empty_input(self):
        assert slugify("") == ""

    def test_mixed_case_and_special(self):
        assert slugify("SF-16 Add Tests & Validations!") == "sf-16-add-tests-validations"


class TestMatchesTypeFilter:
    def test_empty_filter_matches_all(self):
        assert matches_type_filter("Bug", "") is True

    def test_exact_match(self):
        assert matches_type_filter("Bug", "Bug") is True

    def test_no_match(self):
        assert matches_type_filter("Story", "Bug") is False

    def test_multiple_types_match(self):
        assert matches_type_filter("Bug", "Story,Bug,Task") is True

    def test_multiple_types_no_match(self):
        assert matches_type_filter("Epic", "Story,Bug,Task") is False

    def test_whitespace_trimmed(self):
        assert matches_type_filter("Bug", "Story , Bug , Task") is True

    def test_case_insensitive_lowercase_card_type(self):
        """GitHub's default label is lowercase ``bug``; the default triage filter is ``Bug``."""
        assert matches_type_filter("bug", "Bug") is True

    def test_case_insensitive_filter_side(self):
        assert matches_type_filter("Story", "STORY,task") is True

    def test_case_insensitive_still_rejects_other_types(self):
        assert matches_type_filter("feature", "Bug") is False


_BOT_PR = "https://github.com/acme/app/pull/12"
_FOREIGN_PR = "https://github.com/someone-else/other/pull/999"


class TestExtractPrUrl:
    """extract_pr_url only trusts PR URLs on Sorta.Fit's own bot-authored lines."""

    def test_pr_opened_line(self):
        text = f"PR opened: {_BOT_PR} \u2014 Sorta.Fit 2026-01-01 10:00"
        assert extract_pr_url(text) == _BOT_PR

    def test_no_url(self):
        assert extract_pr_url("no links here") == ""

    def test_empty_text(self):
        assert extract_pr_url("") == ""

    def test_human_comment_with_foreign_url_is_ignored(self):
        text = (
            "---\nAuthor: sorta-bot\nDate: 2026-01-01\n"
            f"PR opened: {_BOT_PR} \u2014 Sorta.Fit 2026-01-01 10:00\n"
            "---\nAuthor: Jane Human\nDate: 2026-01-02\n"
            f"FYI this is similar to {_FOREIGN_PR}, worth a look\n"
        )
        assert extract_pr_url(text) == _BOT_PR
        assert extract_pr_url(text, last=False) == _BOT_PR

    def test_human_url_alone_is_ignored(self):
        text = f"---\nAuthor: Jane Human\nDate: 2026-01-02\nPlease review {_FOREIGN_PR}\n"
        assert extract_pr_url(text) == ""

    def test_human_line_starting_with_url_is_ignored(self):
        assert extract_pr_url(f"{_FOREIGN_PR}\nsee above") == ""

    def test_human_mentioning_marker_mid_line_is_ignored(self):
        text = f"I think the PR opened: {_FOREIGN_PR} is the wrong one"
        assert extract_pr_url(text) == ""

    def test_human_plain_pr_prefix_is_ignored(self):
        assert extract_pr_url(f"PR: {_FOREIGN_PR}") == ""

    def test_pr_updated_line_is_latest(self):
        newer = "https://github.com/acme/app/pull/13"
        text = (
            f"PR opened: {_BOT_PR} \u2014 Sorta.Fit 2026-01-01 10:00\n"
            f"PR updated: {newer} \u2014 Rework pushed by Sorta.Fit 2026-01-02 10:00\n"
        )
        assert extract_pr_url(text) == newer
        assert extract_pr_url(text, last=False) == _BOT_PR

    def test_rework_pushed_to_branch_line(self):
        text = (
            f"Rework pushed to branch (PR body update failed): {_BOT_PR} "
            "\u2014 Sorta.Fit 2026-01-02 10:00"
        )
        assert extract_pr_url(text) == _BOT_PR

    def test_docs_pr_opened_line(self):
        text = f"Docs PR opened: {_BOT_PR} -- Sorta.Fit 2026-01-02 10:00"
        assert extract_pr_url(text) == _BOT_PR

    def test_code_review_header_line(self):
        text = (
            f"Code Review \u2014 Approved ({_BOT_PR})\n\n"
            f"Looks good. Unrelated upstream: {_FOREIGN_PR}\n"
        )
        assert extract_pr_url(text) == _BOT_PR

    def test_code_review_plain_dash_header_line(self):
        assert extract_pr_url(f"Code Review -- Approved ({_BOT_PR})") == _BOT_PR

    def test_merged_line(self):
        text = f"Merged by Sorta.Fit on 2026-01-03 10:00. PR: {_BOT_PR} (squash)"
        assert extract_pr_url(text) == _BOT_PR

    def test_merge_failed_line_uses_first_url_not_error_output(self):
        text = (
            f"Sorta.Fit merge failed on 2026-01-03 10:00. PR: {_BOT_PR}. "
            f"Error: blocked by {_FOREIGN_PR}"
        )
        assert extract_pr_url(text) == _BOT_PR

    def test_merge_conflict_line(self):
        text = (
            "Sorta.Fit: PR has merge conflicts \u2014 resolve conflicts and push "
            f"before review can proceed. PR: {_BOT_PR} (2026-01-03 10:00)"
        )
        assert extract_pr_url(text) == _BOT_PR

    def test_bounce_escalation_lines(self):
        for line in (
            f"Escalated by Sorta.Fit on 2026-01-03 10:00. This card has been bounced 3 times "
            f"and needs human attention. Last failure type: logic. PR: {_BOT_PR}",
            f"Conflict escalated by Sorta.Fit on 2026-01-03 10:00. This PR has bounced for "
            f"merge conflicts 3 times and needs human resolution. PR: {_BOT_PR}",
            f"Conflict bounced by Sorta.Fit on 2026-01-03 10:00 (attempt 1/3). Auto-rebase "
            f"via gh pr update-branch failed; manual conflict resolution needed. PR: {_BOT_PR}",
        ):
            assert extract_pr_url(line) == _BOT_PR, line

    def test_leading_whitespace_and_crlf_tolerated(self):
        text = f"   PR opened: {_BOT_PR} \u2014 Sorta.Fit 2026-01-01 10:00\r\n"
        assert extract_pr_url(text) == _BOT_PR

    def test_jira_markdown_link_form(self):
        """Jira ADF->markdown may render the URL as a markdown link."""
        text = f"PR opened: [{_BOT_PR}]({_BOT_PR}) \u2014 Sorta.Fit 2026-01-01 10:00"
        assert extract_pr_url(text) == _BOT_PR


class TestRequireCommand:
    def test_existing_command(self):
        assert require_command("git") is True

    def test_missing_command(self):
        assert require_command("nonexistent_command_12345") is False

    def test_gh_found_via_windows_fallback(self, tmp_path, monkeypatch):
        import sortafit.utils as utils_mod
        gh = tmp_path / "gh.exe"
        gh.write_text("")
        monkeypatch.setattr(utils_mod.shutil, "which", lambda _cmd: None)
        monkeypatch.setattr(utils_mod, "_gh_fallback_paths", lambda: [gh])
        assert require_command("gh") is True


class TestFindGh:
    def test_prefers_path(self, monkeypatch):
        import sortafit.utils as utils_mod
        monkeypatch.setattr(utils_mod.shutil, "which", lambda _cmd: "/usr/bin/gh")
        assert utils_mod.find_gh() == "gh"

    def test_falls_back_to_program_files(self, tmp_path, monkeypatch):
        import sortafit.utils as utils_mod
        missing = tmp_path / "missing" / "gh.exe"
        gh = tmp_path / "GitHub CLI" / "gh.exe"
        gh.parent.mkdir()
        gh.write_text("")
        monkeypatch.setattr(utils_mod.shutil, "which", lambda _cmd: None)
        monkeypatch.setattr(utils_mod, "_gh_fallback_paths", lambda: [missing, gh])
        assert utils_mod.find_gh() == str(gh)

    def test_returns_bare_gh_when_nothing_found(self, tmp_path, monkeypatch):
        import sortafit.utils as utils_mod
        monkeypatch.setattr(utils_mod.shutil, "which", lambda _cmd: None)
        monkeypatch.setattr(utils_mod, "_gh_fallback_paths", lambda: [tmp_path / "nope.exe"])
        assert utils_mod.find_gh() == "gh"

    def test_fallback_paths_built_from_program_files_env(self):
        from sortafit.utils import _gh_fallback_paths
        env = {"ProgramFiles": r"D:\Apps", "ProgramFiles(x86)": r"D:\Apps86"}
        paths = [str(p).replace("\\", "/") for p in _gh_fallback_paths(environ=env, windows=True)]
        assert "D:/Apps/GitHub CLI/gh.exe" in paths
        assert "D:/Apps86/GitHub CLI/gh.exe" in paths
        # Never the Git-Bash style path that cannot resolve under Windows Python.
        assert not any(p.startswith("/c/") for p in paths)

    def test_fallback_paths_empty_off_windows(self):
        from sortafit.utils import _gh_fallback_paths
        assert _gh_fallback_paths(environ={"ProgramFiles": "/x"}, windows=False) == []


class TestPreflightCheck:
    def _stub_required(self, monkeypatch):
        import sortafit.utils as utils_mod
        monkeypatch.setattr(utils_mod, "require_command", lambda *_a, **_k: True)
        return utils_mod

    def test_missing_gh_binary_is_friendly_not_a_crash(self, monkeypatch, capsys):
        utils_mod = self._stub_required(monkeypatch)
        monkeypatch.setattr(utils_mod, "find_gh", lambda: "definitely-not-a-real-gh-xyz-123")
        assert utils_mod.preflight_check() is False
        err = capsys.readouterr().err
        assert "GitHub CLI" in err

    def test_gh_version_call_has_timeout(self, monkeypatch):
        utils_mod = self._stub_required(monkeypatch)
        monkeypatch.setattr(utils_mod, "find_gh", lambda: "gh")
        seen = {}

        def _fake_run(cmd, **kwargs):
            seen.update(kwargs)
            from unittest.mock import MagicMock
            return MagicMock(returncode=0, stdout="gh version 2", stderr="")

        monkeypatch.setattr(utils_mod.subprocess, "run", _fake_run)
        assert utils_mod.preflight_check() is True
        assert seen.get("timeout")

    def test_gh_version_timeout_is_reported(self, monkeypatch, capsys):
        import subprocess as _sp
        utils_mod = self._stub_required(monkeypatch)
        monkeypatch.setattr(utils_mod, "find_gh", lambda: "gh")

        def _hang(cmd, **kwargs):
            raise _sp.TimeoutExpired(cmd, kwargs.get("timeout", 0))

        monkeypatch.setattr(utils_mod.subprocess, "run", _hang)
        assert utils_mod.preflight_check() is False
        assert "GitHub CLI" in capsys.readouterr().err


class TestLock:
    def test_fresh_acquire(self, tmp_path):
        lock_dir = tmp_path / ".test.lock"
        assert lock_acquire(lock_dir) is True
        assert lock_dir.is_dir()
        lock_release(lock_dir)

    def test_double_acquire_fails(self, tmp_path):
        lock_dir = tmp_path / ".test.lock"
        assert lock_acquire(lock_dir) is True
        assert lock_acquire(lock_dir) is False
        lock_release(lock_dir)

    def test_release_then_reacquire(self, tmp_path):
        lock_dir = tmp_path / ".test.lock"
        assert lock_acquire(lock_dir) is True
        lock_release(lock_dir)
        assert lock_acquire(lock_dir) is True
        lock_release(lock_dir)

    def test_stale_lock_cleaned(self, tmp_path):
        from sortafit.utils import _pid_alive
        lock_dir = tmp_path / ".test.lock"
        lock_dir.mkdir()
        (lock_dir / "pid").write_text("999999")
        # Verify that PID doesn't exist (never os.kill(pid, 0): on Windows
        # that is GenerateConsoleCtrlEvent, not a liveness probe).
        if _pid_alive(999999):
            pytest.skip("PID 999999 unexpectedly alive")
        assert lock_acquire(lock_dir) is True
        lock_release(lock_dir)

    def test_live_process_in_other_console_keeps_lock(self, tmp_path):
        """A live runner's lock must never be stolen (Windows os.kill bug)."""
        import subprocess
        import sys
        lock_dir = tmp_path / ".test.lock"
        lock_dir.mkdir()
        proc = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(60)"],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            (lock_dir / "pid").write_text(str(proc.pid))
            assert lock_acquire(lock_dir) is False
            assert (lock_dir / "pid").read_text().strip() == str(proc.pid)
        finally:
            proc.kill()
            proc.wait(timeout=30)

    def test_dead_process_lock_is_reclaimed(self, tmp_path):
        import subprocess
        import sys
        dead = subprocess.Popen([sys.executable, "-c", "pass"])
        dead.wait(timeout=30)
        lock_dir = tmp_path / ".test.lock"
        lock_dir.mkdir()
        (lock_dir / "pid").write_text(str(dead.pid))
        assert lock_acquire(lock_dir) is True
        assert (lock_dir / "pid").read_text().strip() == str(os.getpid())
        lock_release(lock_dir)

    def test_release_keeps_lock_owned_by_another_process(self, tmp_path):
        import subprocess
        import sys
        lock_dir = tmp_path / ".test.lock"
        lock_dir.mkdir()
        proc = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(60)"],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            (lock_dir / "pid").write_text(str(proc.pid))
            lock_release(lock_dir)
            assert lock_dir.is_dir()
            assert (lock_dir / "pid").read_text().strip() == str(proc.pid)
        finally:
            proc.kill()
            proc.wait(timeout=30)

    def test_release_removes_own_lock(self, tmp_path):
        lock_dir = tmp_path / ".test.lock"
        assert lock_acquire(lock_dir) is True
        lock_release(lock_dir)
        assert not lock_dir.exists()

    def test_just_created_lock_without_pid_counts_as_held(self, tmp_path):
        """Another process may have done mkdir but not yet written its pid."""
        lock_dir = tmp_path / ".test.lock"
        lock_dir.mkdir()
        assert lock_acquire(lock_dir) is False
        assert lock_dir.is_dir()

    def test_just_created_lock_with_empty_pid_counts_as_held(self, tmp_path):
        lock_dir = tmp_path / ".test.lock"
        lock_dir.mkdir()
        (lock_dir / "pid").write_text("")
        assert lock_acquire(lock_dir) is False

    def test_old_lock_without_pid_is_stale(self, tmp_path):
        lock_dir = tmp_path / ".test.lock"
        lock_dir.mkdir()
        old = time.time() - 3600
        os.utime(lock_dir, (old, old))
        assert lock_acquire(lock_dir) is True
        assert (lock_dir / "pid").read_text().strip() == str(os.getpid())
        lock_release(lock_dir)

    def test_pid_written_atomically_without_leftovers(self, tmp_path):
        lock_dir = tmp_path / ".test.lock"
        assert lock_acquire(lock_dir) is True
        assert sorted(p.name for p in lock_dir.iterdir()) == ["pid"]
        assert (lock_dir / "pid").read_text().strip() == str(os.getpid())
        lock_release(lock_dir)


class TestPidAlive:
    def test_own_process_is_alive(self):
        from sortafit.utils import _pid_alive
        assert _pid_alive(os.getpid()) is True

    def test_invalid_pids_are_not_alive(self):
        from sortafit.utils import _pid_alive
        assert _pid_alive(0) is False
        assert _pid_alive(-5) is False

    def test_exited_child_is_not_alive(self):
        import subprocess
        import sys
        from sortafit.utils import _pid_alive
        child = subprocess.Popen([sys.executable, "-c", "pass"])
        child.wait(timeout=30)
        assert _pid_alive(child.pid) is False

    def test_posix_eperm_counts_as_alive(self, monkeypatch):
        import sortafit.utils as utils_mod

        def _deny(_pid, _sig):
            raise PermissionError(1, "Operation not permitted")

        monkeypatch.setattr(utils_mod.os, "kill", _deny)
        assert utils_mod._posix_pid_alive(4321) is True

    def test_posix_esrch_counts_as_dead(self, monkeypatch):
        import sortafit.utils as utils_mod

        def _gone(_pid, _sig):
            raise ProcessLookupError(3, "No such process")

        monkeypatch.setattr(utils_mod.os, "kill", _gone)
        assert utils_mod._posix_pid_alive(4321) is False


class TestLogEncodingSafety:
    """log_* must never raise on text the console encoding cannot represent."""

    def _cp1252_stream(self):
        import io
        buf = io.BytesIO()
        return buf, io.TextIOWrapper(buf, encoding="cp1252", errors="strict")

    def test_log_info_on_cp1252_stdout_does_not_raise(self, monkeypatch):
        import sys
        from sortafit.utils import log_info
        buf, stream = self._cp1252_stream()
        monkeypatch.setattr(sys, "stdout", stream)
        log_info("moved To Do \u2192 Refined \u2705 \U0001F680")
        stream.flush()
        out = buf.getvalue().decode("cp1252")
        assert "[INFO] moved To Do" in out
        assert "Refined" in out

    def test_log_warn_and_error_on_cp1252_stderr_do_not_raise(self, monkeypatch):
        import sys
        from sortafit.utils import log_error, log_step, log_warn
        buf, stream = self._cp1252_stream()
        monkeypatch.setattr(sys, "stderr", stream)
        monkeypatch.setattr(sys, "stdout", stream)
        log_warn("warn \u2192 \U0001F525")
        log_error("error \u2192 \U0001F525")
        log_step("step \u2192 \U0001F525")
        stream.flush()
        out = buf.getvalue().decode("cp1252")
        assert "[WARN] warn" in out and "[ERROR] error" in out and "[STEP] step" in out

    def test_configure_utf8_stdio_reconfigures_streams(self, monkeypatch):
        import sys
        from sortafit.utils import configure_utf8_stdio
        _, out_stream = self._cp1252_stream()
        _, err_stream = self._cp1252_stream()
        monkeypatch.setattr(sys, "stdout", out_stream)
        monkeypatch.setattr(sys, "stderr", err_stream)
        configure_utf8_stdio()
        assert out_stream.encoding.lower().replace("-", "") == "utf8"
        assert err_stream.errors == "replace"

    def test_configure_utf8_stdio_tolerates_streams_without_reconfigure(self, monkeypatch):
        import sys
        from sortafit.utils import configure_utf8_stdio

        class _Bare:
            def write(self, _s):
                return 0

            def flush(self):
                pass

        monkeypatch.setattr(sys, "stdout", _Bare())
        monkeypatch.setattr(sys, "stderr", None)
        configure_utf8_stdio()  # must not raise

    def test_redirected_cp1252_child_process_logs_unicode(self, tmp_path):
        """End to end: a runner whose stdout is a pipe/log file under cp1252."""
        import subprocess
        import sys
        repo_root = Path(__file__).resolve().parents[2]
        env = dict(os.environ)
        env["PYTHONIOENCODING"] = "cp1252"
        env.pop("PYTHONUTF8", None)
        code = (
            "from sortafit.utils import configure_utf8_stdio, log_info\n"
            "configure_utf8_stdio()\n"
            "log_info('arrow \\u2192 done \\u2705')\n"
        )
        result = subprocess.run(
            [sys.executable, "-c", code], cwd=str(repo_root), env=env,
            capture_output=True, timeout=60,
        )
        assert result.returncode == 0, result.stderr.decode("utf-8", "replace")
        assert "arrow \u2192 done \u2705" in result.stdout.decode("utf-8")


class TestRateLimited:
    def test_no_file_not_limited(self, tmp_path):
        assert is_rate_limited(str(tmp_path)) is False

    def test_future_reset_is_limited(self, tmp_path):
        rate_file = tmp_path / ".rate-limited"
        rate_file.write_text(str(int(time.time()) + 1800))
        assert is_rate_limited(str(tmp_path)) is True

    def test_past_reset_not_limited(self, tmp_path):
        rate_file = tmp_path / ".rate-limited"
        rate_file.write_text(str(int(time.time()) - 60))
        assert is_rate_limited(str(tmp_path)) is False
        assert not rate_file.exists()

    def test_set_rate_limited_with_reset_epoch(self, tmp_path):
        from sortafit.utils import set_rate_limited
        reset_epoch = int(time.time()) + 3600
        set_rate_limited(str(tmp_path), reset_epoch)
        rate_file = tmp_path / ".rate-limited"
        assert rate_file.exists()
        assert int(rate_file.read_text().strip()) == reset_epoch

    def test_set_rate_limited_default_fallback(self, tmp_path):
        from sortafit.utils import set_rate_limited
        set_rate_limited(str(tmp_path))
        rate_file = tmp_path / ".rate-limited"
        stored = int(rate_file.read_text().strip())
        # Default should be ~30 min from now
        assert stored > int(time.time()) + 1700
        assert stored < int(time.time()) + 1900

    def test_remaining_seconds_in_log(self, tmp_path, capsys):
        rate_file = tmp_path / ".rate-limited"
        rate_file.write_text(str(int(time.time()) + 600))
        is_rate_limited(str(tmp_path))
        captured = capsys.readouterr()
        assert "remaining" in captured.err.lower()


class TestLogContext:
    def test_no_prefix_by_default(self, capsys):
        from sortafit.utils import clear_log_context, log_info
        clear_log_context()
        log_info("hello")
        captured = capsys.readouterr()
        assert captured.out == "[INFO] hello\n"

    def test_prefix_added_when_set(self, capsys):
        from sortafit.utils import set_log_context, clear_log_context, log_info
        set_log_context("SF-41")
        try:
            log_info("hello")
            captured = capsys.readouterr()
            assert captured.out == "[INFO] [SF-41] hello\n"
        finally:
            clear_log_context()

    def test_prefix_applies_to_warn_error_step(self, capsys):
        from sortafit.utils import set_log_context, clear_log_context, log_warn, log_error, log_step
        set_log_context("SF-9")
        try:
            log_warn("a warn")
            log_error("an error")
            log_step("a step")
            captured = capsys.readouterr()
            assert "[WARN] [SF-9] a warn" in captured.err
            assert "[ERROR] [SF-9] an error" in captured.err
            assert "[STEP] [SF-9] a step" in captured.out
        finally:
            clear_log_context()

    def test_prefix_is_per_thread(self, capsys):
        import threading
        from sortafit.utils import set_log_context, clear_log_context, _get_log_prefix

        clear_log_context()
        seen = {}

        def worker(name: str) -> None:
            set_log_context(name)
            seen[name] = _get_log_prefix()

        t1 = threading.Thread(target=worker, args=("A",))
        t2 = threading.Thread(target=worker, args=("B",))
        t1.start(); t2.start(); t1.join(); t2.join()
        assert seen == {"A": "A", "B": "B"}
        # Main thread context untouched
        assert _get_log_prefix() == ""

    def test_clear_resets_prefix(self):
        from sortafit.utils import set_log_context, clear_log_context, _get_log_prefix
        set_log_context("X")
        assert _get_log_prefix() == "X"
        clear_log_context()
        assert _get_log_prefix() == ""


class TestSetRateLimitedIdempotent:
    def test_does_not_overwrite_later_epoch(self, tmp_path):
        from sortafit.utils import set_rate_limited
        later = int(time.time()) + 7200
        earlier = int(time.time()) + 600
        set_rate_limited(str(tmp_path), later)
        set_rate_limited(str(tmp_path), earlier)
        rate_file = tmp_path / ".rate-limited"
        assert int(rate_file.read_text().strip()) == later

    def test_overwrites_when_new_is_later(self, tmp_path):
        from sortafit.utils import set_rate_limited
        earlier = int(time.time()) + 600
        later = int(time.time()) + 7200
        set_rate_limited(str(tmp_path), earlier)
        set_rate_limited(str(tmp_path), later)
        rate_file = tmp_path / ".rate-limited"
        assert int(rate_file.read_text().strip()) == later
