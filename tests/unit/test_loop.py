"""Unit tests for adaptive polling in sortafit.loop."""
import time
from unittest.mock import MagicMock, patch

import pytest

from sortafit.config import Config
from sortafit.loop import _next_sleep, _sleep_until_reset, print_banner


class TestNextSleep:
    """Tests for _next_sleep() which computes how long to wait between cycles."""

    def _config(self, active=300, idle=900):
        return Config(
            poll_interval_active=active,
            poll_interval_idle=idle,
        )

    def test_idle_when_no_work(self):
        """No work done → use idle interval."""
        cfg = self._config(active=300, idle=900)
        assert _next_sleep(cfg, cards_processed=0, elapsed=0) == 900

    def test_active_when_work_done(self):
        """Work done → use active interval."""
        cfg = self._config(active=300, idle=900)
        assert _next_sleep(cfg, cards_processed=3, elapsed=0) == 300

    def test_subtracts_elapsed_time(self):
        """Elapsed cycle time is subtracted from the interval."""
        cfg = self._config(active=300, idle=900)
        assert _next_sleep(cfg, cards_processed=1, elapsed=120) == 180

    def test_zero_floor_when_cycle_exceeds_interval(self):
        """If the cycle took longer than the interval, return 0 (run immediately)."""
        cfg = self._config(active=300, idle=900)
        assert _next_sleep(cfg, cards_processed=1, elapsed=500) == 0

    def test_idle_subtracts_elapsed(self):
        """Idle interval also subtracts elapsed time."""
        cfg = self._config(active=300, idle=900)
        assert _next_sleep(cfg, cards_processed=0, elapsed=200) == 700

    def test_idle_zero_floor(self):
        """Idle cycle that ran longer than idle interval → 0."""
        cfg = self._config(active=300, idle=900)
        assert _next_sleep(cfg, cards_processed=0, elapsed=1000) == 0


def _byok_config(tmp_path, *, key=""):
    (tmp_path / ".sorta").mkdir(exist_ok=True)
    return Config(
        board_adapter="jira",
        board_domain="test.atlassian.net",
        board_project_key="TEST",
        target_repo=str(tmp_path),
        sorta_root=str(tmp_path),
        runners_enabled=["refine"],
        anthropic_api_key=key,
    )


def _patch_loop_dependencies(mocker):
    """Stub the side-effecting helpers run_loop calls between gate and cycle.

    Centralizes the long list of patches the BYOK tests share so each test
    only has to declare the behaviour it cares about.
    """
    mocker.patch("sortafit.loop.print_banner")
    mocker.patch("sortafit.loop.preflight_check", return_value=True)
    mocker.patch("sortafit.loop.create_adapter")
    mocker.patch("sortafit.loop.lock_acquire", return_value=True)
    mocker.patch("sortafit.loop.lock_release")
    mocker.patch("sortafit.loop.refresh_gh_token", return_value=True)
    mocker.patch("sortafit.loop.is_rate_limited", return_value=False)
    mock_runner = MagicMock()
    mock_runner.run.return_value = 0
    mock_create_runner = mocker.patch("sortafit.loop.create_runner", return_value=mock_runner)
    mocker.patch("time.sleep", side_effect=KeyboardInterrupt)
    return mock_create_runner, mock_runner


class TestBannerAuthMode:
    def test_banner_shows_subscription_when_no_key(self, tmp_path, capsys):
        config = _byok_config(tmp_path, key="")
        print_banner(config)
        captured = capsys.readouterr()
        assert "Auth:" in captured.out
        assert "subscription" in captured.out
        assert "BYOK" not in captured.out

    def test_banner_shows_byok_when_key_set(self, tmp_path, capsys):
        config = _byok_config(tmp_path, key="sk-ant-test-do-not-use")
        print_banner(config)
        captured = capsys.readouterr()
        assert "API key (BYOK)" in captured.out

    def test_banner_does_not_print_key_value(self, tmp_path, capsys):
        config = _byok_config(tmp_path, key="sk-ant-secret-do-not-use")
        print_banner(config)
        captured = capsys.readouterr()
        assert "sk-ant-secret-do-not-use" not in captured.out
        assert "sk-ant-secret-do-not-use" not in captured.err


class TestRunLoopByok:
    def test_auth_mode_event_emitted_subscription(self, tmp_path, mocker):
        from sortafit.loop import run_loop

        config = _byok_config(tmp_path, key="")
        mock_log_event = mocker.patch("sortafit.loop.log_event")
        _patch_loop_dependencies(mocker)

        try:
            run_loop(config)
        except KeyboardInterrupt:
            pass

        # Event 'auth_mode_selected' is emitted regardless of mode so dashboards
        # can chart subscription vs BYOK adoption. 'byok_enabled' is only
        # emitted when the api-key path is actually taken.
        auth_events = [c for c in mock_log_event.call_args_list
                       if c[0][0] == "auth_mode_selected"]
        assert len(auth_events) == 1
        assert auth_events[0][1]["auth_mode"] == "subscription"

        byok_events = [c for c in mock_log_event.call_args_list
                       if c[0][0] == "byok_enabled"]
        assert byok_events == []

    def test_byok_event_emitted_api_key(self, tmp_path, mocker):
        from sortafit.loop import run_loop

        config = _byok_config(tmp_path, key="sk-ant-test-do-not-use")
        mock_log_event = mocker.patch("sortafit.loop.log_event")
        _patch_loop_dependencies(mocker)
        mocker.patch("sortafit.loop.check_anthropic_key", return_value=("valid", "ok"))

        try:
            run_loop(config)
        except KeyboardInterrupt:
            pass

        auth_events = [c for c in mock_log_event.call_args_list
                       if c[0][0] == "auth_mode_selected"]
        assert len(auth_events) == 1
        assert auth_events[0][1]["auth_mode"] == "api_key"

        byok_events = [c for c in mock_log_event.call_args_list
                       if c[0][0] == "byok_enabled"]
        assert len(byok_events) == 1

    def test_byok_validation_failure_exits_nonzero(self, tmp_path, mocker):
        from sortafit.loop import run_loop

        config = _byok_config(tmp_path, key="sk-ant-bad-do-not-use")
        mocker.patch("sortafit.loop.log_event")
        mocker.patch("sortafit.loop.print_banner")
        mocker.patch("sortafit.loop.check_anthropic_key",
                     return_value=("invalid", "Invalid API key (HTTP 401)"))

        with pytest.raises(SystemExit) as exc_info:
            run_loop(config)
        assert exc_info.value.code == 1

    @pytest.mark.parametrize("message", [
        "Anthropic API overloaded (HTTP 529)",
        "Anthropic API rate limited the check (HTTP 429)",
        "Could not reach Anthropic API: connection error",
    ])
    def test_byok_unverified_key_warns_and_continues(self, tmp_path, mocker, capsys, message):
        """A transient error during the startup check must not kill the runner."""
        from sortafit.loop import run_loop

        config = _byok_config(tmp_path, key="sk-ant-test-do-not-use")
        mock_log_event = mocker.patch("sortafit.loop.log_event")
        mock_create_runner, _ = _patch_loop_dependencies(mocker)
        mocker.patch("sortafit.loop.check_anthropic_key", return_value=("unverified", message))

        try:
            run_loop(config)
        except KeyboardInterrupt:
            pass

        err = capsys.readouterr().err
        assert message in err
        assert "sk-ant-test-do-not-use" not in err
        # The cycle still ran.
        assert mock_create_runner.call_count >= 1
        events = [c[0][0] for c in mock_log_event.call_args_list]
        assert "byok_enabled" in events

    def test_byok_no_validation_when_key_absent(self, tmp_path, mocker):
        from sortafit.loop import run_loop

        config = _byok_config(tmp_path, key="")
        mocker.patch("sortafit.loop.log_event")
        _patch_loop_dependencies(mocker)
        mock_validate = mocker.patch("sortafit.loop.check_anthropic_key")

        try:
            run_loop(config)
        except KeyboardInterrupt:
            pass

        mock_validate.assert_not_called()

    def test_byok_key_is_never_cleared_at_startup(self, tmp_path, mocker):
        """There is no license gating: a configured BYOK key is kept and validated."""
        from sortafit.loop import run_loop

        config = _byok_config(tmp_path, key="sk-ant-test-do-not-use")
        mocker.patch("sortafit.loop.log_event")
        _patch_loop_dependencies(mocker)
        mock_validate = mocker.patch(
            "sortafit.loop.check_anthropic_key", return_value=("valid", "ok"),
        )

        try:
            run_loop(config)
        except KeyboardInterrupt:
            pass

        mock_validate.assert_called_once()
        assert mock_validate.call_args[0][0] == "sk-ant-test-do-not-use"
        assert config.anthropic_api_key == "sk-ant-test-do-not-use"

    def test_validation_model_from_config_is_passed(self, tmp_path, mocker):
        """ANTHROPIC_VALIDATION_MODEL lives in .env, which never reaches os.environ."""
        from sortafit.loop import run_loop

        config = _byok_config(tmp_path, key="sk-ant-test-do-not-use")
        config.anthropic_validation_model = "claude-from-dotenv"
        mocker.patch("sortafit.loop.log_event")
        _patch_loop_dependencies(mocker)
        mock_check = mocker.patch(
            "sortafit.loop.check_anthropic_key", return_value=("valid", "ok"),
        )

        try:
            run_loop(config)
        except KeyboardInterrupt:
            pass

        assert mock_check.call_args[1]["model"] == "claude-from-dotenv"


class TestPrintBanner:
    def test_banner_has_no_license_or_seat_lines(self, capsys):
        from sortafit.loop import print_banner
        cfg = Config(
            board_adapter="jira",
            board_project_key="TEST",
            target_repo="/tmp/repo",
        )
        print_banner(cfg)
        out = capsys.readouterr().out
        assert "License" not in out
        assert "Seats" not in out
        assert "Pro:" not in out

    def test_banner_includes_concurrency(self, capsys):
        from sortafit.loop import print_banner
        cfg = Config(
            board_adapter="jira",
            board_project_key="TEST",
            target_repo="/tmp/repo",
            poll_interval_active=300,
            poll_interval_idle=900,
            max_concurrent_cards=4,
        )
        print_banner(cfg)
        out = capsys.readouterr().out
        assert "Concurrency" in out
        assert "4" in out


class TestValidateRunners:
    def test_validate_logs_concurrency(self, capsys, tmp_path):
        from sortafit.loop import validate_runners
        # validate_runners calls sys.exit, so wrap in pytest.raises.
        sorta_root = tmp_path
        adapter_dir = sorta_root / "adapters"
        adapter_dir.mkdir()
        (adapter_dir / "jira.config.sh").write_text("")
        cfg = Config(
            board_adapter="jira",
            board_project_key="TEST",
            target_repo=str(tmp_path),
            sorta_root=str(sorta_root),
            runners_enabled=[],
            max_concurrent_cards=2,
        )
        with pytest.raises(SystemExit):
            validate_runners(cfg)
        out = capsys.readouterr().out
        assert "Concurrency" in out
        assert "2" in out


class TestSleepUntilReset:
    """Tests for _sleep_until_reset(), which sleeps through a rate-limit window."""

    def _write_rate_file(self, tmp_path, reset_epoch: int):
        rate_file = tmp_path / ".rate-limited"
        rate_file.write_text(str(reset_epoch))
        return rate_file

    def _config(self, tmp_path):
        return Config(sorta_root=str(tmp_path), poll_interval=3600)

    def test_logs_both_local_and_utc_then_sleeps(self, tmp_path, monkeypatch, capsys):
        """The log line before sleeping must mention both local and UTC time
        so an operator can spot a timezone mismatch before the sleep."""
        cfg = self._config(tmp_path)
        # Reset 5 minutes from "now".
        fake_now = 1_780_000_000
        reset_epoch = fake_now + 300
        self._write_rate_file(tmp_path, reset_epoch)

        sleeps: list[int] = []
        # Sequence: initial check, loop iter 1 (sleep), loop iter 2 (break).
        time_values = iter([fake_now, fake_now, fake_now + 300])

        def _fake_sleep(seconds):
            sleeps.append(seconds)

        def _fake_time():
            return next(time_values)

        monkeypatch.setattr("sortafit.loop.time.sleep", _fake_sleep)
        monkeypatch.setattr("sortafit.loop.time.time", _fake_time)

        _sleep_until_reset(cfg)

        captured = capsys.readouterr()
        # Both timezones present in the entry log line.
        assert "UTC" in captured.out
        assert "local:" in captured.out
        # Sleep called once for the full delta.
        assert sleeps == [300]
        # Rate file cleared on exit.
        assert not (tmp_path / ".rate-limited").exists()

    def test_sleeps_remainder_when_woken_early(self, tmp_path, monkeypatch, capsys):
        """If `time.sleep` returns before reset_epoch (clock skew or short
        sleep), `_sleep_until_reset` must sleep the remainder instead of
        returning early and racing into another rate-limit hit."""
        cfg = self._config(tmp_path)
        fake_now = 1_780_000_000
        reset_epoch = fake_now + 600
        self._write_rate_file(tmp_path, reset_epoch)

        sleeps: list[int] = []
        # Sequence: initial check, iter 1 (sleep 600), iter 2 wakes 50s early
        # (sleep 50), iter 3 caught up (break).
        time_values = iter([
            fake_now,                # initial check
            fake_now,                # iter 1: full delta remaining
            fake_now + 550,          # iter 2: woke 50s early
            fake_now + 600,          # iter 3: caught up
        ])

        def _fake_sleep(seconds):
            sleeps.append(seconds)

        def _fake_time():
            return next(time_values)

        monkeypatch.setattr("sortafit.loop.time.sleep", _fake_sleep)
        monkeypatch.setattr("sortafit.loop.time.time", _fake_time)

        _sleep_until_reset(cfg)

        captured = capsys.readouterr()
        # First sleep covers the full delta; second sleep covers the 50s gap.
        assert sleeps == [600, 50]
        assert "Wake-up early by 50s" in captured.out
        assert not (tmp_path / ".rate-limited").exists()

    def test_no_sleep_when_already_past_reset(self, tmp_path, monkeypatch, capsys):
        """If reset_epoch is already in the past on entry, do not sleep, and
        clear the rate file."""
        cfg = self._config(tmp_path)
        fake_now = 1_780_000_000
        reset_epoch = fake_now - 100  # already past
        self._write_rate_file(tmp_path, reset_epoch)

        sleeps: list[int] = []

        monkeypatch.setattr("sortafit.loop.time.sleep", lambda s: sleeps.append(s))
        monkeypatch.setattr("sortafit.loop.time.time", lambda: fake_now)

        _sleep_until_reset(cfg)

        assert sleeps == []
        assert not (tmp_path / ".rate-limited").exists()

    def test_no_reset_file_falls_back_to_poll_interval(self, tmp_path, monkeypatch, capsys):
        """When rate-limited without a parsed reset time, actually wait the
        idle interval instead of racing straight into the next cycle."""
        cfg = self._config(tmp_path)
        cfg.poll_interval_idle = 900

        sleeps: list[int] = []
        monkeypatch.setattr("sortafit.loop.time.sleep", lambda s: sleeps.append(s))

        _sleep_until_reset(cfg)

        captured = capsys.readouterr()
        assert "No reset time available" in captured.out
        assert "15 minutes" in captured.out
        assert sleeps == [900]

    def test_no_reset_file_fallback_never_zero(self, tmp_path, monkeypatch):
        cfg = self._config(tmp_path)
        cfg.poll_interval_idle = 0

        sleeps: list[int] = []
        monkeypatch.setattr("sortafit.loop.time.sleep", lambda s: sleeps.append(s))

        _sleep_until_reset(cfg)

        assert len(sleeps) == 1 and sleeps[0] > 0


class TestRunCycleTeamConfigSync:
    """SF-52 / TEAM-19: sync_team_config is invoked once per cycle."""

    def _config(self, tmp_path, *, enabled=True):
        (tmp_path / ".sorta").mkdir(exist_ok=True)
        return Config(
            board_adapter="jira",
            board_domain="test.atlassian.net",
            board_project_key="TEST",
            target_repo=str(tmp_path),
            sorta_root=str(tmp_path),
            runners_enabled=[],
            team_config_enabled=enabled,
            cloud_companion_url="https://companion.example.com",
            cloud_companion_token="team-companion-token-do-not-use",
        )

    def test_sync_called_at_cycle_start(self, tmp_path, mocker):
        from sortafit.loop import run_loop

        config = self._config(tmp_path, enabled=True)
        mocker.patch("sortafit.loop.log_event")
        _patch_loop_dependencies(mocker)
        mock_sync = mocker.patch("sortafit.loop.sync_team_config")

        try:
            run_loop(config)
        except KeyboardInterrupt:
            pass

        assert mock_sync.call_count >= 1
        # First positional argument is the config.
        assert mock_sync.call_args_list[0][0][0] is config

    def test_sync_failure_does_not_abort_cycle(self, tmp_path, mocker, capsys):
        from sortafit.loop import run_loop

        config = self._config(tmp_path, enabled=True)
        config.runners_enabled = ["refine"]
        mock_log_event = mocker.patch("sortafit.loop.log_event")
        mock_create_runner, mock_runner = _patch_loop_dependencies(mocker)
        mocker.patch(
            "sortafit.loop.sync_team_config",
            side_effect=RuntimeError("boom"),
        )

        try:
            run_loop(config)
        except KeyboardInterrupt:
            pass

        err = capsys.readouterr().err
        assert "Team config sync raised" in err
        # The cycle still ran: the runner was created and run, and the
        # cycle completed normally.
        mock_create_runner.assert_called_once()
        assert mock_create_runner.call_args[0][0] == "refine"
        mock_runner.run.assert_called_once()
        events = [c[0][0] for c in mock_log_event.call_args_list]
        assert "cycle_started" in events
        assert "cycle_completed" in events


class TestRunLoopRateLimitFallback:
    def test_rate_limited_cycle_without_reset_file_sleeps(self, tmp_path, mocker):
        """ClaudeRateLimited with no .rate-limited epoch must not spin."""
        from sortafit.loop import run_loop
        from sortafit.runners.base import ClaudeRateLimited

        config = _byok_config(tmp_path, key="")
        config.poll_interval_idle = 600
        mocker.patch("sortafit.loop.log_event")
        mock_create_runner, mock_runner = _patch_loop_dependencies(mocker)
        runs = {"n": 0}

        def _run():
            runs["n"] += 1
            if runs["n"] > 1:
                # A second cycle without any sleep in between is the bug:
                # stop the loop instead of spinning forever.
                raise KeyboardInterrupt
            raise ClaudeRateLimited()

        mock_runner.run.side_effect = _run
        sleeps: list = []

        def _sleep(seconds):
            sleeps.append(seconds)
            raise KeyboardInterrupt

        mocker.patch("time.sleep", side_effect=_sleep)

        try:
            run_loop(config)
        except KeyboardInterrupt:
            pass

        assert sleeps == [600]
        assert mock_create_runner.call_count == 1


class TestBannerShowsClaudeTimeout:
    """Re-review: the new CLAUDE_TIMEOUT_MINUTES default (60) silently applied
    to upgrading users; the startup banner now states the effective limit."""

    def _banner(self, capsys, minutes):
        from sortafit.loop import print_banner
        cfg = Config(
            board_adapter="jira", board_project_key="TEST", target_repo="/tmp/repo",
            claude_timeout_minutes=minutes,
        )
        print_banner(cfg)
        return capsys.readouterr().out

    def test_shows_minutes(self, capsys):
        assert "Claude timeout: 60 min" in self._banner(capsys, 60)

    def test_shows_no_limit(self, capsys):
        out = self._banner(capsys, 0)
        assert "Claude timeout: none" in out
