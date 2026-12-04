"""Sorta.Fit main polling loop — port of core/loop.sh

``run_loop`` takes an already-loaded ``Config``, validates BYOK and CLI
dependencies, then runs every enabled runner once per cycle under
``.automation.lock`` and sleeps adaptively between cycles.
"""
import importlib
import os
import sys
import time
from pathlib import Path

from sortafit import team_event_uploader
from sortafit.adapters import ADAPTER_REGISTRY
from sortafit.byok import KEY_INVALID, KEY_UNVERIFIED, check_anthropic_key
from sortafit.byok_budget import evaluate_budget
from sortafit.cloud_config_sync import sync_team_config
from sortafit.config import Config
from sortafit.events import log_event
from sortafit.gh_auth import refresh_gh_token
from sortafit.runners import RUNNER_REGISTRY
from sortafit.runners.base import ClaudeRateLimited
from sortafit.utils import (
    get_rate_limit_reset_epoch,
    is_rate_limited,
    lock_acquire,
    lock_release,
    log_error,
    log_info,
    log_step,
    log_warn,
    preflight_check,
)


def create_adapter(config: Config):
    """Create the appropriate board adapter based on config."""
    if config.board_adapter not in ADAPTER_REGISTRY:
        raise ValueError(f"Unknown adapter: {config.board_adapter}")
    module_path, class_name = ADAPTER_REGISTRY[config.board_adapter]
    module = importlib.import_module(module_path)
    cls = getattr(module, class_name)
    return cls(config)


def create_runner(name: str, config: Config, adapter):
    """Create a runner instance by name."""
    if name not in RUNNER_REGISTRY:
        raise ValueError(f"Unknown runner: {name}")
    cls = RUNNER_REGISTRY[name]
    return cls(config, adapter)


def _next_sleep(config: Config, cards_processed: int, elapsed: float) -> int:
    """Compute seconds to sleep before the next cycle.

    Uses the active interval when work was found, idle when not.
    Subtracts elapsed cycle time so long-running cycles don't add
    unnecessary delay.  Returns 0 (run immediately) when the cycle
    took longer than the chosen interval.
    """
    interval = config.poll_interval_active if cards_processed > 0 else config.poll_interval_idle
    return max(0, int(interval - elapsed))


def print_banner(config: Config) -> None:
    """Print the startup banner."""
    print("================================================")
    print("  Sorta.Fit")
    print("================================================")
    print(f"  Adapter:  {config.board_adapter}")
    print(f"  Project:  {config.board_project_key}")
    print(f"  Target:   {config.target_repo}")
    if config.target_repos:
        default_label = config.default_repo or "none"
        print(f"  Repos:    {len(config.target_repos)} (default: {default_label})")
    print(f"  Runners:  {','.join(config.runners_enabled)}")
    print(f"  Interval: {config.poll_interval_active // 60}m active / {config.poll_interval_idle // 60}m idle")
    print(f"  Base branch: {config.git_base_branch}")
    timeout_minutes = getattr(config, "claude_timeout_minutes", 60)
    print(
        f"  Claude timeout: {timeout_minutes} min" if timeout_minutes
        else "  Claude timeout: none"
    )
    if config.dry_run:
        print("  DRY_RUN:  ON")
    auth_mode = "API key (BYOK)" if config.anthropic_api_key else "subscription"
    print(f"  Auth:     {auth_mode}")
    if config.team_server_enabled and config.team_server_url:
        print(f"  Team upload: enabled ({config.team_server_url})")
    else:
        print("  Team upload: disabled")
    if config.max_concurrent_cards == 1:
        print("  Concurrency: 1 (sequential)")
    else:
        print(f"  Concurrency: {config.max_concurrent_cards} cards in parallel")
    print("================================================")
    print()


def validate_runners(config: Config) -> None:
    """Validate runner configuration and exit. Port of --validate mode."""
    log_step("Running validation checks...")
    failed = False

    adapter_config = Path(config.sorta_root) / "adapters" / f"{config.board_adapter}.config.sh"
    if not adapter_config.exists():
        log_error(f"Adapter config not found: {adapter_config}")
        failed = True

    valid_runners = list(RUNNER_REGISTRY.keys())
    for runner_name in config.runners_enabled:
        runner_name = runner_name.strip()
        if runner_name not in valid_runners:
            log_error(f"Unknown runner: {runner_name}")
            failed = True
            continue

        from_attr = f"runner_{runner_name}_from"
        from_val = getattr(config, from_attr, "")
        if not from_val:
            log_warn(f"Runner '{runner_name}': RUNNER_{runner_name.upper()}_FROM is not set — runner will not know which lane to read from")

    if config.max_concurrent_cards == 1:
        log_info("Concurrency: 1 (sequential)")
    else:
        log_info(f"Concurrency: {config.max_concurrent_cards} cards in parallel")

    if config.target_repos:
        default_label = config.default_repo or "none"
        log_info(
            f"Multi-repo registry: {len(config.target_repos)} repos "
            f"(default: {default_label})"
        )

    auth_mode = "API key (BYOK)" if config.anthropic_api_key else "subscription"
    log_info(f"Auth mode: {auth_mode}")
    if config.anthropic_api_key:
        status, message = check_anthropic_key(
            config.anthropic_api_key, model=config.anthropic_validation_model,
        )
        if status == KEY_INVALID:
            log_error(f"BYOK validation failed: {message}")
            failed = True
        elif status == KEY_UNVERIFIED:
            log_warn(f"BYOK key could not be verified right now: {message}")
        else:
            log_info("BYOK validation: ok")

    if failed:
        log_error("Validation failed.")
        sys.exit(1)

    log_info("Validation passed.")
    sys.exit(0)


def _sleep_until_reset(config: Config) -> None:
    """Sleep until the rate limit resets, then resume.

    Logs the reset time in BOTH the operator's local timezone AND UTC so a
    timezone mismatch is visible before the sleep begins. After the initial
    sleep, re-checks ``time.time() >= reset_epoch`` and sleeps any remaining
    delta — this prevents tripping the rate limit again on early wake-ups
    caused by clock skew or short sleeps.
    """
    reset_epoch = get_rate_limit_reset_epoch(config.sorta_root)
    if not reset_epoch:
        # No parsed reset time — wait the idle interval rather than racing
        # straight into another rate-limited cycle.
        wait = config.poll_interval_idle if config.poll_interval_idle > 0 else 900
        log_info(f"No reset time available. Waiting {wait // 60} minutes.")
        time.sleep(wait)
        return

    now = int(time.time())
    wait = reset_epoch - now

    local_str = time.strftime("%H:%M %Z", time.localtime(reset_epoch))
    utc_str = time.strftime("%H:%M UTC", time.gmtime(reset_epoch))

    if wait <= 0:
        log_info(
            f"Rate limit has already reset (epoch={reset_epoch}, "
            f"local: {local_str} / {utc_str})."
        )
        rate_file = Path(config.sorta_root) / ".rate-limited"
        rate_file.unlink(missing_ok=True)
        return

    minutes = wait // 60
    log_info(
        f"Rate-limited sleep starting. Reset epoch={reset_epoch} "
        f"(local: {local_str} / {utc_str}). Sleeping {minutes}m."
    )

    # Verify-loop: sleep until we are genuinely past reset_epoch. A single
    # time.sleep() can return early on some platforms or after a clock jump,
    # so re-check and sleep any remainder rather than racing the next cycle
    # straight into another rate-limit hit.
    first = True
    while True:
        remaining = reset_epoch - int(time.time())
        if remaining <= 0:
            break
        if not first:
            log_info(f"Wake-up early by {remaining}s — sleeping remainder.")
        first = False
        time.sleep(remaining)

    log_info(
        f"Rate limit window passed at {time.strftime('%H:%M:%S')}. Resuming."
    )

    # Clear the rate file
    rate_file = Path(config.sorta_root) / ".rate-limited"
    rate_file.unlink(missing_ok=True)


def run_loop(config: Config, validate: bool = False) -> None:
    """Main polling loop. Port of core/loop.sh."""
    print_banner(config)

    try:
        team_event_uploader.start(config)
    except Exception as exc:
        log_warn(f"Team event uploader failed to start: {exc}")

    if validate:
        validate_runners(config)
        return

    auth_mode = "api_key" if config.anthropic_api_key else "subscription"
    log_event("auth_mode_selected", config, runner_name="loop", auth_mode=auth_mode)

    if config.anthropic_api_key:
        status, message = check_anthropic_key(
            config.anthropic_api_key, model=config.anthropic_validation_model,
        )
        if status == KEY_INVALID:
            # Only a definite auth rejection (401/403) is fatal.
            log_error(f"BYOK validation failed: {message}")
            sys.exit(1)
        if status == KEY_UNVERIFIED:
            log_warn(
                f"BYOK key could not be verified at startup ({message}). "
                "Continuing; Claude runs will report an auth error if the key is bad."
            )
        else:
            log_info("BYOK validation succeeded.")
        log_event("byok_enabled", config, runner_name="loop")

    if not preflight_check():
        sys.exit(1)

    adapter = create_adapter(config)
    lock_path = Path(config.sorta_root) / ".automation.lock"

    cycle_id = ""
    runner_name = "loop"

    def run_cycle() -> tuple[int, bool]:
        """Run one polling cycle. Returns (cards_processed, was_rate_limited)."""
        nonlocal cycle_id, runner_name

        if not lock_acquire(lock_path):
            return 0, False

        try:
            try:
                sync_team_config(config)
            except Exception as exc:
                log_warn(f"Team config sync raised an unexpected error: {exc}")

            if config.dry_run:
                report_path = Path(config.sorta_root) / ".sorta" / "dry-run-report.jsonl"
                report_path.parent.mkdir(parents=True, exist_ok=True)
                report_path.write_text("")

            cycle_id = f"{os.getpid()}-{int(time.time())}"
            config.current_cycle_id = cycle_id
            runner_name = "loop"

            if not refresh_gh_token(config):
                if config.gh_app_id and config.gh_app_installation_id:
                    log_error("GitHub App token refresh failed — skipping cycle (bot auth required)")
                    log_event("cycle_completed", config, runner_name=runner_name,
                              cycle_id=cycle_id, outcome="auth_failed")
                    return 0, False
                log_warn("GitHub App token refresh failed — falling back to default auth")

            log_event("cycle_started", config, runner_name=runner_name, cycle_id=cycle_id)
            log_info(f"Cycle starting at {time.strftime('%Y-%m-%d %H:%M:%S')}")

            runners_list = config.runners_enabled
            total = len(runners_list)
            rate_limited = False
            total_cards = 0
            for i, name in enumerate(runners_list, 1):
                name = name.strip()
                log_step(f"[{i}/{total}] Running: {name}")
                runner_name = name
                try:
                    runner = create_runner(name, config, adapter)
                    total_cards += runner.run()
                except ClaudeRateLimited:
                    log_warn(f"Rate limited during '{name}' — stopping remaining runners.")
                    rate_limited = True
                    break
                except Exception as e:
                    log_warn(f"Runner '{name}' encountered an error: {e}")
                    try:
                        from sortafit.notifications import notify
                        notify(
                            config, "runner_error",
                            runner_name=name, card_key="", card_title="",
                            error=str(e)[:500],
                        )
                    except Exception:
                        pass

            runner_name = "loop"
            if rate_limited:
                log_event("cycle_completed", config, runner_name=runner_name,
                          cycle_id=cycle_id, outcome="rate_limited")
            else:
                log_event("cycle_completed", config, runner_name=runner_name, cycle_id=cycle_id)

            try:
                evaluate_budget(config)
            except Exception as exc:
                log_warn(f"BYOK budget evaluation failed: {exc}")

            return total_cards, rate_limited
        finally:
            # Events logged between cycles must not inherit this cycle's id.
            config.current_cycle_id = ""
            lock_release(lock_path)

    # Run immediately
    cycle_start = time.monotonic()
    cards, was_rate_limited = run_cycle()
    elapsed = time.monotonic() - cycle_start

    # Then loop
    try:
        while True:
            if was_rate_limited or is_rate_limited(config.sorta_root):
                _sleep_until_reset(config)
            else:
                wait = _next_sleep(config, cards, elapsed)
                if wait > 0:
                    log_info(f"Next cycle in {wait // 60}m {wait % 60}s ({'active' if cards else 'idle'}).")
                    time.sleep(wait)
                else:
                    log_info("Cycle took longer than interval — starting next cycle immediately.")

            cycle_start = time.monotonic()
            cards, was_rate_limited = run_cycle()
            elapsed = time.monotonic() - cycle_start
    except KeyboardInterrupt:
        log_info("Loop stopped.")
