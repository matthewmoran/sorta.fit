"""Sorta.Fit Claude CLI wrapper -- port of run_claude() from core/utils.sh

``run_claude`` shells out to ``claude -p --verbose --output-format
stream-json``, parses the JSON stream line by line, logs tool activity, and
writes the final ``result`` event's text to ``result_file``.

Per-run state (token usage, stderr, rate-limit reset epoch, non-progress
blocker) lives in a ``threading.local``: every card is processed entirely on
one worker thread, so the ``get_last_*`` accessors always return the state of
the calling thread's most recent run, never a sibling worker's.

Robustness guarantees (each one a past production bug):

* Every stream line is parsed and logged in isolation -- a malformed event or
  a log line the console cannot encode (``→`` / ``✅`` on a cp1252 file
  redirect) is skipped, never aborts the stream, so the ``result`` event is
  always read.
* stderr goes to a temp file (never a pipe read after stdout EOF, which
  deadlocked once the child wrote more than the ~4 KB Windows pipe buffer).
* stdout is drained on a reader thread and the run has an optional
  wall-clock timeout that kills the whole process tree (``claude.cmd`` ->
  node on Windows), so a stuck CLI can never hold ``.automation.lock``
  forever.
* Rate limits are recognised only from stderr, a ``result`` event flagged
  ``is_error`` and CLI-generated (``<synthetic>``) messages, using the CLI's
  specific usage-limit phrasing -- never from the model's narration.
"""
from __future__ import annotations

import json
import os
import queue
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path

from sortafit.utils import log_error, log_info, log_warn

# Number of consecutive identical assistant messages (with no intervening tool
# use) that signals the model is stuck — e.g. pinned by a target-repo Stop hook
# it cannot satisfy — and the run should be aborted instead of looping to the
# turn cap and burning the token budget.
_NONPROGRESS_REPEAT_LIMIT = 3

# Distinct return code for a non-progress abort, kept separate from 1 (failure)
# and 2 (rate limited) so runners can surface the model's own blocker and skip
# a deterministic retry.
CLAUDE_NONPROGRESS = 3

# Cap on the stderr text kept in memory per run (the tail is kept -- errors
# are usually at the end).
_MAX_STDERR_CHARS = 200_000

# How long to wait for the process (tree) to exit after it was killed.
_KILL_WAIT_SECONDS = 30


# ---------------------------------------------------------------------------
# Per-thread run state
# ---------------------------------------------------------------------------

_state = threading.local()

# ``usage``: dict captured from the stream-json ``result`` event, or None when
#   the run produced no usage data. Shaped like {"model": str,
#   "input_tokens": int, "output_tokens": int, "cache_creation_tokens": int,
#   "cache_read_tokens": int, "total_cost_usd": float | None}.
# ``stderr``: stderr text of the run (plus a Sorta-generated explanation for
#   timeouts / missing result events).
# ``rate_limit_reset``: parsed reset epoch when the run was rate limited.
# ``blocker``: the model's repeated message when the run returned 3.
_STATE_DEFAULTS: dict[str, object] = {
    "usage": None,
    "stderr": "",
    "rate_limit_reset": None,
    "blocker": "",
}


def _get_state(name: str):
    return getattr(_state, name, _STATE_DEFAULTS[name])


def _set_state(name: str, value) -> None:
    setattr(_state, name, value)


def _reset_state() -> None:
    for name, default in _STATE_DEFAULTS.items():
        setattr(_state, name, default)


class _ClaudeModule(types.ModuleType):
    """Module type that maps the legacy ``_last_*`` globals to thread-local state.

    Older callers and tests read or assign ``sortafit.claude._last_usage``
    (etc.) directly. Routing those attributes through properties keeps them
    working while making the value per-thread, exactly like the
    ``get_last_*`` accessors.
    """


def _tls_property(name: str) -> property:
    return property(
        lambda _mod: _get_state(name),
        lambda _mod, value: _set_state(name, value),
    )


_ClaudeModule._last_usage = _tls_property("usage")  # type: ignore[attr-defined]
_ClaudeModule._last_stderr = _tls_property("stderr")  # type: ignore[attr-defined]
_ClaudeModule._last_rate_limit_reset = _tls_property("rate_limit_reset")  # type: ignore[attr-defined]
_ClaudeModule._last_blocker = _tls_property("blocker")  # type: ignore[attr-defined]
sys.modules[__name__].__class__ = _ClaudeModule


def get_rate_limit_reset() -> int | None:
    """Return the parsed reset epoch from this thread's last rate-limited run."""
    return _get_state("rate_limit_reset")


def get_last_blocker() -> str:
    """Return the model's repeated message from a non-progress abort (rc 3).

    Empty unless this thread's previous :func:`run_claude` returned
    :data:`CLAUDE_NONPROGRESS`.
    """
    return _get_state("blocker")


def get_last_stderr() -> str:
    """Return the stderr content from this thread's last Claude run."""
    return _get_state("stderr")


def get_last_usage() -> dict | None:
    """Return parsed token usage from this thread's most recent Claude run.

    Returns ``None`` when the last run did not produce a parseable
    ``result`` event (e.g. the CLI errored before emitting one). Otherwise
    returns a dict with ``model``, ``input_tokens``, ``output_tokens``,
    ``cache_creation_tokens``, ``cache_read_tokens``, and
    ``total_cost_usd`` (which may itself be ``None`` when the CLI did not
    surface a cost).
    """
    return _get_state("usage")


# ---------------------------------------------------------------------------
# Rate-limit detection
# ---------------------------------------------------------------------------

# The Claude CLI's own usage/rate-limit phrasing. Deliberately specific:
# generic words ("rate limit", "capacity", "throttle", "too many requests")
# show up in ordinary failures -- e.g. a card about rate limiting -- and a
# false positive raises ClaudeRateLimited, ends the cycle and stalls the lane.
_RATE_LIMIT_RE = re.compile(
    r"usage limit reached"            # "Claude AI usage limit reached|<epoch>"
    r"|hit your (?:usage )?limit"     # "You've hit your limit · resets 1pm (TZ)"
    r"|\blimit reached\s*[|·∙•]"      # "5-hour limit reached ∙ resets 3pm (TZ)"
    r"|rate_limit_error"              # Anthropic API error type
    r"|API Error:\s*429\b",           # CLI's API error line for HTTP 429
    re.IGNORECASE,
)

# Older CLI versions append the reset time as a Unix epoch:
# "Claude AI usage limit reached|1749924000".
_EPOCH_RESET_RE = re.compile(r"limit reached\|(\d{9,11})\b", re.IGNORECASE)


def _check_rate_limit_text(text: str) -> bool:
    """True when ``text`` contains the CLI's specific usage-limit phrasing.

    Only pass CLI-originated text here (stderr, an ``is_error`` result
    event, ``<synthetic>`` messages) -- never the model's narration.
    """
    if not text:
        return False
    return bool(_RATE_LIMIT_RE.search(text))


def _parse_reset_epoch(text: str) -> int | None:
    """Extract the reset epoch from a usage-limit message, if present."""
    match = _EPOCH_RESET_RE.search(text or "")
    if match:
        return int(match.group(1))
    return parse_rate_limit_reset(text or "")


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


def _resolve_claude_cmd(search_path: str | None = None) -> list[str] | None:
    """Return the argv prefix that launches the Claude Code CLI, or ``None``.

    Resolves the *full path* with :func:`shutil.which`: on Windows npm
    installs ``claude`` as a ``claude.cmd`` shim, which ``CreateProcess``
    cannot start from a bare ``"claude"`` (it only appends ``.exe``), even
    though ``which`` finds it. Factored out so tests can substitute a fake
    CLI without touching ``PATH``.
    """
    found = shutil.which("claude", path=search_path)
    return [found] if found else None


def _safe_log(log_fn, msg: str) -> None:
    """Log ``msg`` without ever raising.

    When stdout/stderr is redirected to a file with a legacy encoding
    (cp1252 on Windows), printing ``→`` or ``✅`` raises
    ``UnicodeEncodeError``. Retry with unencodable characters escaped; drop
    the line on any other failure. A log line must never abort a run.
    """
    try:
        log_fn(msg)
        return
    except UnicodeEncodeError:
        pass
    except Exception:
        return
    try:
        log_fn(msg.encode("ascii", "backslashreplace").decode("ascii"))
    except Exception:
        pass


def _kill_process_tree(proc) -> None:
    """Kill ``proc`` and every process it spawned. Best-effort, never raises.

    On Windows the CLI is usually ``claude.cmd`` -> ``cmd.exe`` -> ``node``;
    ``proc.kill()`` alone terminates only ``cmd.exe`` and leaves node running
    (and holding our stdout pipe open), so ``taskkill /T`` is used. On POSIX
    the child is started in its own session, so the process group is killed.
    """
    try:
        if proc.poll() is not None:
            return
    except Exception:
        pass
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                capture_output=True, timeout=_KILL_WAIT_SECONDS,
            )
        except Exception:
            pass
    else:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except Exception:
            pass
    try:
        proc.kill()
    except Exception:
        pass


_EOF = object()


def _pump_stdout(stream, sink: "queue.Queue") -> None:
    """Reader thread: forward every stdout line to ``sink``, then ``_EOF``."""
    try:
        for line in stream:
            sink.put(line)
    except Exception:
        pass
    finally:
        sink.put(_EOF)


def _read_stderr_file(handle) -> str:
    try:
        handle.flush()
        handle.seek(0)
        data = handle.read()
    except Exception:
        return ""
    text = data.decode("utf-8", errors="replace") if isinstance(data, bytes) else str(data)
    if len(text) > _MAX_STDERR_CHARS:
        text = text[-_MAX_STDERR_CHARS:]
    return text


def _format_seconds(seconds: float) -> str:
    if seconds >= 60 and seconds % 60 == 0:
        minutes = int(seconds // 60)
        return f"{minutes} minute" + ("" if minutes == 1 else "s")
    return f"{seconds:g} seconds"


class _StreamParser:
    """Incremental parser for the CLI's stream-json output.

    Each line is handled in isolation: undecodable JSON, non-object events,
    ``"message": null`` and other malformed shapes are skipped, and any
    unexpected error while handling one event is logged and ignored so the
    rest of the stream -- crucially the final ``result`` event -- is still
    read.
    """

    def __init__(self) -> None:
        self.result_event: dict | None = None
        # Text of CLI-generated assistant messages (model "<synthetic>"):
        # API errors and usage-limit notices, never model narration.
        self.synthetic_texts: list[str] = []
        self.nonprogress = False
        self.blocker = ""
        # Model names seen before the result event, used when the result
        # event itself doesn't name the model (the CLI often omits it).
        self.init_model = ""
        self.assistant_model = ""
        self._prev_text: str | None = None
        self._streak = 0

    def feed(self, raw_line: str) -> None:
        line = (raw_line or "").strip()
        if not line:
            return
        try:
            event = json.loads(line)
        except ValueError:
            return
        if not isinstance(event, dict):
            return
        try:
            self._handle(event)
        except Exception as exc:  # noqa: BLE001 -- one bad event never ends the stream
            _safe_log(
                log_warn,
                f"  [CLAUDE] skipped malformed stream event "
                f"({type(exc).__name__}: {exc})",
            )

    def _handle(self, event: dict) -> None:
        etype = event.get("type")
        if etype == "result":
            self.result_event = event
            _set_state(
                "usage",
                _parse_usage_event(
                    event, fallback_model=self.assistant_model or self.init_model,
                ),
            )
            return
        if etype == "system" and event.get("subtype") == "init":
            model = event.get("model")
            if isinstance(model, str) and model:
                self.init_model = model
            return
        if etype != "assistant":
            return

        message = event.get("message")
        if not isinstance(message, dict):
            return
        content_list = message.get("content")
        if not isinstance(content_list, list):
            content_list = []
        synthetic = message.get("model") == "<synthetic>"
        msg_model = message.get("model")
        if not synthetic and isinstance(msg_model, str) and msg_model:
            self.assistant_model = msg_model

        had_tool_use = False
        turn_texts: list[str] = []
        for content in content_list:
            if not isinstance(content, dict):
                continue
            ctype = content.get("type")
            if ctype == "tool_use":
                had_tool_use = True
                _log_tool_use(content)
            elif ctype == "text":
                text = content.get("text")
                if not isinstance(text, str) or not text:
                    continue
                turn_texts.append(text)
                if synthetic:
                    self.synthetic_texts.append(text)
                first_line = text.split("\n")[0].strip()
                if first_line:
                    _safe_log(log_info, f"  [CLAUDE] {first_line[:120]}")

        # Non-progress guard. A turn that uses a tool is progress, so reset
        # the detector. A pure-text turn that restates the prior turn
        # verbatim means the model is stuck (e.g. pinned by a target-repo
        # Stop hook it cannot satisfy); after ``_NONPROGRESS_REPEAT_LIMIT``
        # identical restatements, abort rather than loop to the turn cap.
        if had_tool_use:
            self._streak = 0
            self._prev_text = None
            return
        combined = "\n".join(turn_texts).strip()
        if not combined:
            return
        if combined == self._prev_text:
            self._streak += 1
        else:
            self._streak = 1
            self._prev_text = combined
        if self._streak >= _NONPROGRESS_REPEAT_LIMIT:
            self.blocker = combined
            self.nonprogress = True


def run_claude(
    prompt_file: Path,
    result_file: Path,
    work_dir: str = "",
    agent: str = "",
    api_key: str = "",
    *,
    timeout_seconds: float | None = None,
    disallowed_tools: list[str] | None = None,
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

    Args:
        timeout_seconds: Wall-clock limit for the run. ``None`` or ``<= 0``
            means no limit. On expiry the whole process tree is killed and
            the run returns 1 with a "timed out" message in
            :func:`get_last_stderr`.
        disallowed_tools: Tool rules passed as ``--disallowedTools`` (e.g.
            ``["Write", "Edit", "Bash(git push:*)"]``). ``None``/empty adds
            no flag.

    Returns:
        0 on success, 1 on failure (including timeout, a missing CLI, an
        ``is_error`` result or a run with no ``result`` event), 2 on rate
        limit, 3 (:data:`CLAUDE_NONPROGRESS`) on a non-progress abort.
    """
    # Reset this thread's state so a failed run never leaks stale
    # usage/stderr data from the previous run into the next caller.
    _reset_state()

    child_env = os.environ.copy()
    if api_key:
        child_env["ANTHROPIC_API_KEY"] = api_key
    else:
        # BYOK is opt-in via .env: a parent-shell ANTHROPIC_API_KEY must
        # not leak into the Claude subprocess when BYOK is not configured.
        child_env.pop("ANTHROPIC_API_KEY", None)

    base_cmd = _resolve_claude_cmd(child_env.get("PATH"))
    if not base_cmd:
        msg = (
            "'claude' command not found on PATH. Install the Claude Code CLI "
            "and make sure `claude` is on the PATH of the process running "
            "Sorta.Fit."
        )
        _set_state("stderr", msg)
        _safe_log(log_error, msg)
        return 1

    cmd = [*base_cmd, "-p", "--verbose", "--output-format", "stream-json"]
    if agent:
        cmd.extend(["--agent", agent])
    if disallowed_tools:
        cmd.extend(["--disallowedTools", *disallowed_tools])

    timeout = float(timeout_seconds) if timeout_seconds and timeout_seconds > 0 else None
    cwd = work_dir or None

    popen_extra: dict = {}
    if os.name != "nt":
        # Own process group so a timeout can kill the CLI and everything it
        # spawned (see _kill_process_tree).
        popen_extra["start_new_session"] = True

    # stderr goes to a temp file, never a pipe: a pipe that is only read
    # after stdout EOF deadlocks once the child fills its buffer.
    with tempfile.TemporaryFile() as stderr_file:
        try:
            with open(prompt_file, "r", encoding="utf-8") as stdin_file:
                proc = subprocess.Popen(
                    cmd,
                    stdin=stdin_file,
                    stdout=subprocess.PIPE,
                    stderr=stderr_file,
                    cwd=cwd,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    env=child_env,
                    **popen_extra,
                )
        except OSError as exc:
            msg = f"Could not start the Claude Code CLI ({base_cmd[0]}): {exc}"
            _set_state("stderr", msg)
            _safe_log(log_error, msg)
            return 1

        parser = _StreamParser()
        try:
            timed_out = _consume_stream(proc, parser, timeout)
        except BaseException:
            # KeyboardInterrupt / unexpected bug: never leave the CLI running.
            _kill_process_tree(proc)
            raise

        stderr_text = _read_stderr_file(stderr_file)

    if timed_out:
        msg = (
            f"Claude timed out after {_format_seconds(timeout or 0)} and was "
            f"killed (CLAUDE_TIMEOUT_MINUTES)."
        )
        _set_state("stderr", f"{msg}\n{stderr_text}" if stderr_text else msg)
        _safe_log(log_error, msg)
        return 1

    _set_state("stderr", stderr_text)

    if parser.nonprogress:
        _set_state("blocker", parser.blocker)
        _safe_log(
            log_warn,
            "Claude made no progress — it repeated the same message "
            f"{_NONPROGRESS_REPEAT_LIMIT}× with no tool use. Aborting the run.",
        )
        return CLAUDE_NONPROGRESS

    result_event = parser.result_event
    is_error = bool(result_event.get("is_error")) if result_event else False
    result_text = ""
    if result_event is not None:
        raw = result_event.get("result")
        result_text = raw if isinstance(raw, str) else ("" if raw is None else str(raw))

    if proc.returncode != 0 or is_error:
        if stderr_text:
            _safe_log(log_error, f"Claude stderr: {stderr_text[:300]}")
        # Rate-limit signals come only from CLI-originated text: stderr, an
        # error result, and <synthetic> CLI messages -- never the narration.
        signals = [stderr_text]
        if result_event is not None and (
            is_error or str(result_event.get("subtype") or "").startswith("error")
        ):
            signals.append(result_text)
        signals.extend(parser.synthetic_texts)
        signal_text = "\n".join(s for s in signals if s)
        if _check_rate_limit_text(signal_text):
            _set_state("rate_limit_reset", _parse_reset_epoch(signal_text))
            _safe_log(log_warn, "Claude rate limit detected. Pausing further runs.")
            return 2
        if not stderr_text:
            detail = result_text if is_error and result_text else ""
            if not detail:
                detail = f"Claude exited with code {proc.returncode}"
            _set_state("stderr", detail)
        elif is_error and result_text:
            _set_state("stderr", f"{stderr_text}\n{result_text}")
        if is_error and proc.returncode == 0:
            _safe_log(log_error, f"Claude reported an error result: {result_text[:300]}")
        return 1

    if result_event is None:
        msg = (
            "Claude exited 0 but emitted no result event; treating the run "
            "as failed."
        )
        _set_state("stderr", f"{msg}\n{stderr_text}" if stderr_text else msg)
        _safe_log(log_error, msg)
        return 1

    # Log stderr warnings even on success
    if stderr_text:
        _safe_log(log_warn, f"Claude stderr: {stderr_text[:200]}")

    result_file.write_text(result_text, encoding="utf-8")
    return 0


def _consume_stream(proc, parser: _StreamParser, timeout: float | None) -> bool:
    """Drain ``proc.stdout`` through ``parser`` until EOF, abort or timeout.

    stdout is read on a daemon thread so the deadline is enforced even when
    the CLI (or a grandchild holding the pipe) stops writing. Kills the
    process tree on timeout or a non-progress abort. Returns ``True`` when
    the run timed out.
    """
    lines: queue.Queue = queue.Queue()
    reader = threading.Thread(
        target=_pump_stdout, args=(proc.stdout, lines),
        name="claude-stdout-reader", daemon=True,
    )
    reader.start()

    deadline = time.monotonic() + timeout if timeout else None
    timed_out = False
    while True:
        # Poll in short slices so Ctrl+C stays responsive on Windows.
        wait = 0.5
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                timed_out = True
                break
            wait = min(wait, remaining)
        try:
            item = lines.get(timeout=wait)
        except queue.Empty:
            continue
        if item is _EOF:
            break
        parser.feed(item)
        if parser.nonprogress:
            break

    killed = timed_out or parser.nonprogress
    if killed:
        _kill_process_tree(proc)
    try:
        if killed:
            proc.wait(timeout=_KILL_WAIT_SECONDS)
        elif deadline is not None:
            proc.wait(timeout=max(1.0, deadline - time.monotonic()))
        else:
            proc.wait()
    except subprocess.TimeoutExpired:
        # stdout closed but the CLI kept running past the deadline.
        if not killed:
            timed_out = True
        _kill_process_tree(proc)
        try:
            proc.wait(timeout=_KILL_WAIT_SECONDS)
        except Exception:
            pass
    reader.join(timeout=5)
    return timed_out


def _safe_int(value, default: int = 0) -> int:
    """Coerce ``value`` to int, returning ``default`` for None or bad types."""
    if value is None:
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _model_from_model_usage(event: dict) -> str:
    """Return the model with the most output tokens in ``modelUsage``, or ""."""
    model_usage = event.get("modelUsage")
    if not isinstance(model_usage, dict) or not model_usage:
        return ""
    best, best_tokens = "", -1
    for name, stats in model_usage.items():
        if not isinstance(name, str) or not name:
            continue
        tokens = _safe_int(stats.get("outputTokens")) if isinstance(stats, dict) else 0
        if tokens > best_tokens:
            best, best_tokens = name, tokens
    return best


def _parse_usage_event(event: dict, fallback_model: str = "") -> dict:
    """Extract token usage and model info from a stream-json ``result`` event.

    Resilient to missing or malformed fields: any missing token count becomes
    0. The model comes from the result's ``model``, else its ``modelUsage``
    (the model with the most output tokens), else *fallback_model* (seen on
    an earlier assistant or ``system``/``init`` event), else ``"unknown"``.
    ``total_cost_usd`` is surfaced as a float when present and parseable,
    else ``None``.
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
        model = _model_from_model_usage(event) or fallback_model or "unknown"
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
    name = content.get("name") or ""
    if not isinstance(name, str):
        name = str(name)
    inp = content.get("input")
    if not isinstance(inp, dict):
        inp = {}
    detail = str(inp.get("file_path") or inp.get("pattern") or "")
    if name == "Bash":
        detail = str(inp.get("command") or "")[:80]
    elif name == "Edit":
        detail = str(inp.get("file_path") or "") + (" (modify)" if inp.get("old_string") else "")
    elif name == "Write":
        detail = str(inp.get("file_path") or "") + " (create)"
    _safe_log(log_info, f"  [CLAUDE] {name}" + (f": {detail}" if detail else ""))
