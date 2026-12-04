"""Sorta.Fit Claude CLI wrapper -- port of run_claude() from core/utils.sh"""
from __future__ import annotations

import json
import os
import re
import subprocess
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from sortafit.utils import log_error, log_info, log_warn

# Last parsed rate limit reset epoch — read by base runner to set the rate file
_last_rate_limit_reset: int | None = None

# Last stderr content from Claude run — read by runners for failure classification
_last_stderr: str = ""

# Usage info captured from the most recent Claude run's stream-json `result`
# event. ``None`` means the last run produced no usage data (e.g. failed
# before emitting a result event); the caller decides whether to skip the
# usage event entirely. Populated as a dict shaped like:
#   {
#       "model": str,
#       "input_tokens": int,
#       "output_tokens": int,
#       "cache_creation_tokens": int,
#       "cache_read_tokens": int,
#       "total_cost_usd": float | None,
#   }
_last_usage: dict | None = None

# The model's last repeated message when a run was aborted for non-progress.
# Empty unless the most recent ``run_claude`` returned 3.
_last_blocker: str = ""

# Number of consecutive identical assistant messages (with no intervening tool
# use) that signals the model is stuck — e.g. pinned by a target-repo Stop hook
# it cannot satisfy — and the run should be aborted instead of looping to the
# turn cap and burning the token budget.
_NONPROGRESS_REPEAT_LIMIT = 3

# Distinct return code for a non-progress abort, kept separate from 1 (failure)
# and 2 (rate limited) so runners can surface the model's own blocker and skip
# a deterministic retry.
CLAUDE_NONPROGRESS = 3


def get_rate_limit_reset() -> int | None:
    """Return the parsed reset epoch from the last rate-limited Claude run."""
    return _last_rate_limit_reset


def get_last_blocker() -> str:
    """Return the model's repeated message from a non-progress abort (rc 3).

    Empty unless the previous :func:`run_claude` returned
    :data:`CLAUDE_NONPROGRESS`.
    """
    return _last_blocker


def get_last_stderr() -> str:
    """Return the stderr content from the last Claude run."""
    return _last_stderr


def get_last_usage() -> dict | None:
    """Return parsed token usage from the most recent Claude run.

    Returns ``None`` when the last run did not produce a parseable
    ``result`` event (e.g. the CLI errored before emitting one). Otherwise
    returns a dict with ``model``, ``input_tokens``, ``output_tokens``,
    ``cache_creation_tokens``, ``cache_read_tokens``, and
    ``total_cost_usd`` (which may itself be ``None`` when the CLI did not
    surface a cost).
    """
    return _last_usage


_RATE_LIMIT_RE = re.compile(
    r"rate.limit|too.many.requests|usage.limit|capacity|throttl|hit your limit",
    re.IGNORECASE,
)


def _check_rate_limit_text(text: str) -> bool:
    """Check if text contains a rate limit indicator."""
    return bool(_RATE_LIMIT_RE.search(text))


def parse_rate_limit_reset(text: str) -> int | None:
    """Parse reset time from Claude CLI rate limit message.

    Expected format: "resets 1pm (America/Los_Angeles)" or "resets 1:30pm (UTC)"
    Returns a Unix epoch, or None if the input does not match the expected
    "resets <time> (<tz>)" format.

    Timezone resolution: the named timezone is resolved via
    :class:`zoneinfo.ZoneInfo` (which requires the system tz database or the
    ``tzdata`` package on Windows). If resolution fails, a warning is logged
    via :func:`log_warn` and the function falls back to **UTC** (not local
    time) so that the resulting epoch stays deterministic across machines and
    a misconfiguration is visible in the logs.

    DST note: when the parsed wall-clock time falls inside a DST transition
    (the spring-forward gap or the fall-back overlap), :class:`zoneinfo`
    resolves via ``fold=0`` (the standard-time interpretation). The reset
    epoch may therefore be off by at most one hour twice a year — acceptable
    for a rate-limit reset window.
    """
    match = re.search(
        r"resets\s+(\d{1,2}(?::\d{2})?\s*[ap]m)\s*\(([^)]+)\)",
        text, re.IGNORECASE,
    )
    if not match:
        return None

    time_str = match.group(1).strip()
    tz_str = match.group(2).strip()

    # Resolve timezone: try zoneinfo (needs tzdata on Windows). Never silently
    # fall back to local time -- that would cause datetime.now(None) to return
    # a naive local datetime and reset_dt.timestamp() would interpret the
    # parsed wall-clock as the operator's local time, which is wrong.
    if tz_str.upper() == "UTC":
        tz = timezone.utc
    else:
        try:
            from zoneinfo import ZoneInfo
            tz = ZoneInfo(tz_str)
        except Exception as e:
            log_warn(
                f"Could not resolve timezone {tz_str!r} ({e}); "
                "falling back to UTC. Install tzdata to fix."
            )
            tz = timezone.utc

    now = datetime.now(tz)

    # Parse "1pm", "1:30pm", "12am" etc. manually (strptime is too picky)
    tm = re.match(r"(\d{1,2})(?::(\d{2}))?\s*([ap]m)", time_str, re.IGNORECASE)
    if not tm:
        return None
    hour = int(tm.group(1))
    minute = int(tm.group(2) or "0")
    ampm = tm.group(3).lower()
    if ampm == "pm" and hour != 12:
        hour += 12
    elif ampm == "am" and hour == 12:
        hour = 0

    reset_dt = now.replace(
        hour=hour, minute=minute, second=0, microsecond=0,
    )

    # If the reset time appears to be in the past, it means tomorrow
    if reset_dt <= now:
        reset_dt += timedelta(days=1)

    return int(reset_dt.timestamp())


def run_claude(
    prompt_file: Path,
    result_file: Path,
    work_dir: str = "",
    agent: str = "",
    api_key: str = "",
) -> int:
    """Run Claude Code CLI and extract the result.

    Port of bash run_claude(). Shells out to `claude -p --verbose --output-format stream-json`,
    parses the JSON stream, logs tool activity, and writes the result to result_file.

    When ``api_key`` is non-empty, it is injected into the child process
    environment as ``ANTHROPIC_API_KEY`` so the Claude CLI authenticates with
    the BYOK key instead of the user's subscription.  The key is never logged
    or passed via argv.

    When ``api_key`` is empty, any ``ANTHROPIC_API_KEY`` inherited from the
    parent shell is **stripped** from the child environment. BYOK is opt-in
    via ``.env``: without this, a key that merely happens to be exported in
    the operator's shell would silently switch the Claude CLI from
    subscription auth to pay-per-token API billing.

    Returns:
        0 on success, 1 on failure, 2 on rate limit.
    """
    # Reset module-level state captured from the previous run so a failed
    # run does not leak stale usage/stderr data into the next caller.
    global _last_usage, _last_stderr, _last_rate_limit_reset, _last_blocker
    _last_usage = None
    _last_stderr = ""
    _last_rate_limit_reset = None
    _last_blocker = ""

    cmd = ["claude", "-p", "--verbose", "--output-format", "stream-json"]
    if agent:
        cmd.extend(["--agent", agent])

    cwd = work_dir or None

    child_env = os.environ.copy()
    if api_key:
        child_env["ANTHROPIC_API_KEY"] = api_key
    else:
        # BYOK is opt-in via .env: a parent-shell ANTHROPIC_API_KEY must
        # not leak into the Claude subprocess when BYOK is not configured.
        child_env.pop("ANTHROPIC_API_KEY", None)

    try:
        with open(prompt_file, "r", encoding="utf-8") as stdin_file:
            proc = subprocess.Popen(
                cmd,
                stdin=stdin_file,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                cwd=cwd,
                text=True,
                encoding="utf-8",
                env=child_env,
            )
    except FileNotFoundError:
        log_error("'claude' command not found")
        return 1

    result_text = ""
    stdout_text_lines: list[str] = []
    nonprogress = False
    prev_assistant_text: str | None = None
    same_streak = 0
    try:
        for line in proc.stdout:
            line = line.rstrip("\n")
            if not line:
                continue
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue

            # Extract result
            if event.get("type") == "result":
                result_text = event.get("result", "")
                _last_usage = _parse_usage_event(event)

            # Log tool activity (matching the Node.js stream parser)
            if event.get("type") == "assistant":
                content_list = event.get("message", {}).get("content", [])
                had_tool_use = False
                turn_texts: list[str] = []
                for content in content_list:
                    if content.get("type") == "tool_use":
                        had_tool_use = True
                        _log_tool_use(content)
                    elif content.get("type") == "text" and content.get("text"):
                        text = content["text"]
                        stdout_text_lines.append(text)
                        turn_texts.append(text)
                        first_line = text.split("\n")[0].strip()
                        if first_line:
                            log_info(f"  [CLAUDE] {first_line[:120]}")

                # Non-progress guard. A turn that uses a tool is progress, so
                # reset the detector. A pure-text turn that restates the prior
                # turn verbatim means the model is stuck (e.g. pinned by a
                # target-repo Stop hook it cannot satisfy); after
                # ``_NONPROGRESS_REPEAT_LIMIT`` identical restatements, abort
                # rather than loop to the turn cap.
                if had_tool_use:
                    same_streak = 0
                    prev_assistant_text = None
                else:
                    combined = "\n".join(turn_texts).strip()
                    if combined:
                        if combined == prev_assistant_text:
                            same_streak += 1
                        else:
                            same_streak = 1
                            prev_assistant_text = combined
                        if same_streak >= _NONPROGRESS_REPEAT_LIMIT:
                            _last_blocker = combined
                            nonprogress = True
                            break
    except Exception:
        pass

    if nonprogress:
        # Stop the stuck run; it will not make progress on its own.
        try:
            proc.kill()
        except Exception:
            pass

    proc.wait()

    # Read stderr
    stderr_content = ""
    try:
        stderr_content = proc.stderr.read()
    except Exception:
        pass
    _last_stderr = stderr_content

    if nonprogress:
        log_warn(
            "Claude made no progress — it repeated the same message "
            f"{_NONPROGRESS_REPEAT_LIMIT}× with no tool use. Aborting the run."
        )
        return CLAUDE_NONPROGRESS

    if proc.returncode != 0:
        if stderr_content:
            log_error(f"Claude stderr: {stderr_content[:300]}")

        # Check both stderr and stdout text for rate limit indicators.
        # Claude sometimes reports the limit in its text output (rc=1)
        # rather than via stderr (rc=2).
        stdout_text = "\n".join(stdout_text_lines)
        if _check_rate_limit_text(stderr_content) or _check_rate_limit_text(stdout_text):
            combined = stderr_content + "\n" + stdout_text
            _last_rate_limit_reset = parse_rate_limit_reset(combined)
            log_warn("Claude rate limit detected. Pausing further runs.")
            return 2

        return 1

    # Log stderr warnings even on success
    if stderr_content:
        log_warn(f"Claude stderr: {stderr_content[:200]}")

    # Write result
    result_file.write_text(result_text, encoding="utf-8")
    return 0


def _safe_int(value, default: int = 0) -> int:
    """Coerce ``value`` to int, returning ``default`` for None or bad types."""
    if value is None:
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _parse_usage_event(event: dict) -> dict:
    """Extract token usage and model info from a stream-json ``result`` event.

    Resilient to missing or malformed fields: any missing token count becomes
    0 and a missing model becomes ``"unknown"``. ``total_cost_usd`` is
    surfaced as a float when present and parseable, else ``None``.
    """
    usage_raw = event.get("usage") if isinstance(event.get("usage"), dict) else {}
    cost_raw = event.get("total_cost_usd")
    cost_val: float | None
    if cost_raw is None:
        cost_val = None
    else:
        try:
            cost_val = float(cost_raw)
        except (TypeError, ValueError):
            cost_val = None
    model = event.get("model")
    if not isinstance(model, str) or not model:
        model = "unknown"
    return {
        "model": model,
        "input_tokens": _safe_int(usage_raw.get("input_tokens")),
        "output_tokens": _safe_int(usage_raw.get("output_tokens")),
        "cache_creation_tokens": _safe_int(usage_raw.get("cache_creation_input_tokens")),
        "cache_read_tokens": _safe_int(usage_raw.get("cache_read_input_tokens")),
        "total_cost_usd": cost_val,
    }


def _log_tool_use(content: dict) -> None:
    """Log a Claude tool use event (matching Node.js activity logger)."""
    name = content.get("name", "")
    inp = content.get("input", {})
    detail = inp.get("file_path", "") or inp.get("pattern", "")
    if name == "Bash":
        detail = (inp.get("command", ""))[:80]
    elif name == "Edit":
        detail = inp.get("file_path", "") + (" (modify)" if inp.get("old_string") else "")
    elif name == "Write":
        detail = inp.get("file_path", "") + " (create)"
    log_info(f"  [CLAUDE] {name}" + (f": {detail}" if detail else ""))
