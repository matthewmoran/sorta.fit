"""Sorta.Fit utilities -- port of core/utils.sh

Logging, console encoding setup, lock management, template rendering,
card/PR text helpers, rate-limit bookkeeping and dependency (CLI) checks.
"""
from __future__ import annotations

import errno
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from collections.abc import Mapping
from pathlib import Path


# --- Console encoding ---

def configure_utf8_stdio() -> None:
    """Reconfigure stdout/stderr to UTF-8 with ``errors="replace"``.

    When stdout is redirected (e.g. the setup wizard launches the runner
    into a log file) Windows Python falls back to the ANSI code page
    (cp1252) and printing an arrow or emoji raises UnicodeEncodeError.
    Every entry point calls this first. Streams without ``reconfigure``
    (or ``None`` under pythonw) are left alone.
    """
    for name in ("stdout", "stderr"):
        stream = getattr(sys, name, None)
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass  # best effort -- never block startup over console setup


# --- Logging ---
# Colors disabled if not a terminal (matching bash: if [[ -t 1 ]])

def _use_color() -> bool:
    return hasattr(sys.stdout, "isatty") and sys.stdout.isatty()


def _emit(line: str, stream) -> None:
    """Print ``line`` to ``stream`` without ever raising on unencodable text."""
    try:
        print(line, file=stream)
    except UnicodeEncodeError:
        encoding = getattr(stream, "encoding", None) or "ascii"
        try:
            safe = line.encode(encoding, errors="replace").decode(encoding, errors="replace")
            print(safe, file=stream)
        except Exception:
            pass


RED = "\033[0;31m"
GREEN = "\033[0;32m"
YELLOW = "\033[1;33m"
BLUE = "\033[0;34m"
NC = "\033[0m"


# Per-thread log prefix used by parallel-card dispatch so worker output
# is attributable to the card it's processing. Sequential (non-parallel)
# code paths leave the prefix unset, preserving byte-for-byte log output.
_log_context = threading.local()


def set_log_context(prefix: str) -> None:
    """Set a log prefix for the current thread (e.g. ``"SF-41"``)."""
    _log_context.prefix = prefix


def clear_log_context() -> None:
    """Clear the log prefix for the current thread."""
    _log_context.prefix = ""


def _get_log_prefix() -> str:
    return getattr(_log_context, "prefix", "") or ""


def _format_msg(msg: str) -> str:
    prefix = _get_log_prefix()
    return f"[{prefix}] {msg}" if prefix else msg


def log_info(msg: str) -> None:
    """Print info message to stdout (green [INFO] prefix)."""
    msg = _format_msg(msg)
    if _use_color():
        _emit(f"{GREEN}[INFO]{NC} {msg}", sys.stdout)
    else:
        _emit(f"[INFO] {msg}", sys.stdout)


def log_warn(msg: str) -> None:
    """Print warning to stderr (yellow [WARN] prefix)."""
    msg = _format_msg(msg)
    if _use_color():
        _emit(f"{YELLOW}[WARN]{NC} {msg}", sys.stderr)
    else:
        _emit(f"[WARN] {msg}", sys.stderr)


def log_error(msg: str) -> None:
    """Print error to stderr (red [ERROR] prefix)."""
    msg = _format_msg(msg)
    if _use_color():
        _emit(f"{RED}[ERROR]{NC} {msg}", sys.stderr)
    else:
        _emit(f"[ERROR] {msg}", sys.stderr)


def log_step(msg: str) -> None:
    """Print step message to stdout (blue [STEP] prefix)."""
    msg = _format_msg(msg)
    if _use_color():
        _emit(f"{BLUE}[STEP]{NC} {msg}", sys.stdout)
    else:
        _emit(f"[STEP] {msg}", sys.stdout)


# --- Text Processing ---

def slugify(text: str, max_len: int = 40) -> str:
    """Convert text to branch-safe slug. Port of bash slugify().

    Lowercase, replace non-alphanumeric with hyphens, collapse consecutive hyphens,
    strip leading/trailing hyphens, truncate to max_len.
    """
    result = text.lower()
    result = re.sub(r"[^a-z0-9]", "-", result)
    result = re.sub(r"-+", "-", result)
    result = result.strip("-")
    return result[:max_len]


_PLACEHOLDER_RE = re.compile(r"\{\{(\w+)\}\}")


def render_template(template_path: Path, **kwargs: str) -> str:
    """Render a prompt template by replacing {{KEY}} placeholders.

    Port of bash render_template() -- but pure Python instead of Node.js.
    Substitution is a single pass over the template: placeholders that
    appear inside substituted values (e.g. a card description mentioning
    ``{{BRANCH_NAME}}``) are left verbatim, and unknown placeholders are
    kept as-is.
    """
    if not template_path.exists():
        raise FileNotFoundError(f"Template not found: {template_path}")
    return render_template_text(template_path.read_text(encoding="utf-8"), **kwargs)


def render_template_text(content: str, **kwargs: str) -> str:
    """Single-pass ``{{KEY}}`` substitution on an in-memory template string."""
    return _PLACEHOLDER_RE.sub(
        lambda m: str(kwargs[m.group(1)]) if m.group(1) in kwargs else m.group(0),
        content,
    )


def matches_type_filter(card_type: str, filter_str: str) -> bool:
    """Check if a card type matches a comma-separated filter (case-insensitive).

    Returns True if filter is empty (no filter = match all) or card_type is in
    the filter. Case is ignored so GitHub's lowercase ``bug`` label matches the
    default ``Bug`` triage filter. Port of bash matches_type_filter().
    """
    if not filter_str:
        return True
    wanted = (card_type or "").strip().casefold()
    types = [t.strip().casefold() for t in filter_str.split(",")]
    return wanted in types


_PR_URL_RE = re.compile(r"https://github\.com/[^/\s]+/[^/\s]+/pull/[0-9]+")

# Line prefixes of every card comment Sorta.Fit posts that carries a PR URL
# (see sortafit/runners/: code, documenter, review, bounce, merge). Only URLs
# on these bot-authored lines are trusted, so a human pasting a link to some
# other PR in the thread can never make the review runner review it or the
# merge runner merge it.
_SORTA_PR_LINE_PREFIXES: tuple[str, ...] = (
    "PR opened:",                                    # code: new PR
    "PR updated:",                                   # code: rework pushed
    "Rework pushed to branch",                       # code: rework, body edit failed
    "Docs PR opened:",                               # documenter
    "Code Review —",                            # review verdict (em dash)
    "Code Review --",                                # review verdict (plain dashes)
    "Sorta.Fit: PR has merge conflicts",             # review: conflicts
    "Merged by Sorta.Fit",                           # merge: success
    "Sorta.Fit merge failed",                        # merge: failure
    "Escalated by Sorta.Fit",                        # bounce: escalation
    "Conflict bounced by Sorta.Fit",                 # bounce: conflict rework
    "Conflict escalated by Sorta.Fit",               # bounce: conflict escalation
)


def extract_pr_url(text: str, last: bool = True) -> str:
    """Extract the card's PR URL from Sorta.Fit's own comments.

    Only lines that start with one of Sorta.Fit's bot comment prefixes are
    considered, and from each such line only its first PR URL (bot lines
    put the PR first; anything after -- e.g. merge error output -- is not
    trusted). URLs in human comments are ignored.

    Args:
        text: Comment thread text (as returned by ``get_card_comments``).
        last: If True, return the URL from the most recent bot line;
              if False, from the earliest one.
    """
    if not text:
        return ""
    found: list[str] = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped.startswith(_SORTA_PR_LINE_PREFIXES):
            continue
        match = _PR_URL_RE.search(stripped)
        if match:
            found.append(match.group(0))
    if not found:
        return ""
    return found[-1] if last else found[0]


# --- Lock Management ---

# A lock directory younger than this with no (or an unreadable) pid file is
# assumed to belong to a process that has done ``mkdir`` but not yet written
# its pid -- it is held, not stale.
LOCK_PID_GRACE_SECONDS = 30


def _posix_pid_alive(pid: int) -> bool:
    """POSIX liveness probe: signal 0 checks existence without signalling."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # EPERM: the process exists but belongs to another user
    except OSError as exc:
        return exc.errno == errno.EPERM
    return True


def _windows_pid_alive(pid: int) -> bool:
    """Windows liveness probe via OpenProcess + GetExitCodeProcess.

    ``os.kill(pid, 0)`` must never be used here: on Windows signal 0 is
    CTRL_C_EVENT, so it calls GenerateConsoleCtrlEvent -- which fails for a
    live process in another console (making it look dead) and can deliver
    Ctrl+C to a process group in ours.
    """
    import ctypes
    from ctypes import wintypes

    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    STILL_ACTIVE = 259
    ERROR_ACCESS_DENIED = 5

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    kernel32.GetExitCodeProcess.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        # Access denied means the process exists (e.g. elevated / other user);
        # anything else (ERROR_INVALID_PARAMETER) means no such process.
        return ctypes.get_last_error() == ERROR_ACCESS_DENIED
    try:
        exit_code = wintypes.DWORD()
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
            return True  # cannot tell -- err on the side of "held"
        return exit_code.value == STILL_ACTIVE
    finally:
        kernel32.CloseHandle(handle)


def _pid_alive(pid: int) -> bool:
    """Return True if a process with ``pid`` is currently running."""
    if pid <= 0:
        return False
    if os.name == "nt":
        return _windows_pid_alive(pid)
    return _posix_pid_alive(pid)


def _read_lock_pid(lock_dir: Path) -> int:
    """Return the pid recorded in ``lock_dir``, or 0 if missing/unreadable."""
    try:
        return int((lock_dir / "pid").read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return 0


def _write_lock_pid(lock_dir: Path) -> None:
    """Write our pid into ``lock_dir`` atomically (temp file + replace)."""
    tmp = lock_dir / f"pid.tmp-{os.getpid()}"
    tmp.write_text(str(os.getpid()), encoding="utf-8")
    os.replace(tmp, lock_dir / "pid")


def _try_create_lock(lock_dir: Path) -> bool:
    """Atomically create ``lock_dir`` and record our pid. False if it exists."""
    try:
        lock_dir.mkdir()
    except FileExistsError:
        return False
    try:
        _write_lock_pid(lock_dir)
    except BaseException:
        shutil.rmtree(lock_dir, ignore_errors=True)
        raise
    return True


def lock_acquire(lock_dir: Path) -> bool:
    """Acquire an atomic directory-based lock. Port of bash lock_acquire().

    Uses mkdir for atomicity and an atomically written pid file. An existing
    lock is only treated as stale when its recorded process is no longer
    running, or when it has no readable pid and is older than
    ``LOCK_PID_GRACE_SECONDS`` (a holder that crashed between mkdir and
    writing its pid).
    """
    if _try_create_lock(lock_dir):
        return True

    lock_pid = _read_lock_pid(lock_dir)
    if lock_pid == os.getpid():
        log_warn("Automation lock is already held by this process. Skipping.")
        return False
    if lock_pid:
        if _pid_alive(lock_pid):
            log_warn(f"Previous cycle (PID {lock_pid}) still running. Skipping.")
            return False
    else:
        try:
            age = time.time() - lock_dir.stat().st_mtime
        except OSError:
            age = 0.0  # vanished or unreadable -- let the retry below decide
        if age < LOCK_PID_GRACE_SECONDS:
            log_warn("Another runner is acquiring the automation lock. Skipping.")
            return False

    # Stale. Re-check just before removing so we never delete a lock that
    # another runner reclaimed in the meantime, then move it aside atomically
    # before deleting so a half-deleted directory is never mistaken for a lock.
    if _read_lock_pid(lock_dir) != lock_pid:
        return False
    log_warn(f"Stale lock (PID {lock_pid or 'unknown'}). Removing.")
    tombstone = lock_dir.with_name(f"{lock_dir.name}.stale-{os.getpid()}-{time.time_ns()}")
    try:
        os.replace(lock_dir, tombstone)
    except FileNotFoundError:
        pass  # someone else already cleared it
    except OSError:
        return False
    else:
        shutil.rmtree(tombstone, ignore_errors=True)
    return _try_create_lock(lock_dir)


def lock_release(lock_dir: Path) -> None:
    """Release a directory-based lock we own. Port of bash lock_release().

    Never removes a lock recorded under another process's pid.
    """
    if not lock_dir.exists():
        return
    owner = _read_lock_pid(lock_dir)
    if owner != os.getpid():
        log_warn(
            f"Not releasing automation lock owned by PID {owner or 'unknown'} "
            f"(this process is {os.getpid()})."
        )
        return
    shutil.rmtree(lock_dir, ignore_errors=True)


# --- Rate Limiting ---

def is_rate_limited(sorta_root: str) -> bool:
    """Check if we're currently rate limited.

    The .rate-limited file stores the Unix epoch when the limit resets.
    """
    rate_file = Path(sorta_root) / ".rate-limited"
    if not rate_file.exists():
        return False

    try:
        reset_epoch = int(rate_file.read_text().strip())
    except (ValueError, FileNotFoundError):
        return False

    now = int(time.time())
    if now < reset_epoch:
        remaining = reset_epoch - now
        log_warn(f"Rate limited. {remaining}s remaining before retry.")
        return True

    # Reset time has passed -- clear the flag
    rate_file.unlink(missing_ok=True)
    return False


def get_rate_limit_reset_epoch(sorta_root: str) -> int | None:
    """Read the reset epoch from the rate limit file, or None if not limited."""
    rate_file = Path(sorta_root) / ".rate-limited"
    if not rate_file.exists():
        return None
    try:
        return int(rate_file.read_text().strip())
    except (ValueError, FileNotFoundError):
        return None


_RATE_LIMIT_LOCK = threading.Lock()


def set_rate_limited(sorta_root: str, reset_epoch: int | None = None) -> None:
    """Set the rate limit flag with the epoch when the limit resets.

    If reset_epoch is None, defaults to 30 minutes from now.

    Idempotent across concurrent workers: if a future epoch is already
    recorded, only overwrites when the new epoch is later than the
    existing one. This avoids ping-pong overwrites when multiple
    parallel-card workers hit the rate limit simultaneously.
    """
    if reset_epoch is None:
        reset_epoch = int(time.time()) + 1800
    rate_file = Path(sorta_root) / ".rate-limited"
    with _RATE_LIMIT_LOCK:
        existing = None
        if rate_file.exists():
            try:
                existing = int(rate_file.read_text().strip())
            except (ValueError, FileNotFoundError):
                existing = None
        if existing is not None and existing >= reset_epoch:
            return
        rate_file.write_text(str(reset_epoch))


# --- Dependency Checking ---

GH_VERSION_TIMEOUT_SECONDS = 30


def _gh_fallback_paths(
    environ: Mapping[str, str] | None = None,
    windows: bool | None = None,
) -> list[Path]:
    """Standard Windows install locations of gh.exe, for when it's not on PATH.

    Built from ``%ProgramFiles%`` / ``%ProgramFiles(x86)%`` / ``%ProgramW6432%``
    (Windows Python cannot resolve Git-Bash style ``/c/...`` paths).
    Empty on other platforms.
    """
    if windows is None:
        windows = os.name == "nt"
    if not windows:
        return []
    env = os.environ if environ is None else environ
    paths: list[Path] = []
    for var in ("ProgramFiles", "ProgramW6432", "ProgramFiles(x86)"):
        base = (env.get(var) or "").strip()
        if not base:
            continue
        candidate = Path(base) / "GitHub CLI" / "gh.exe"
        if candidate not in paths:
            paths.append(candidate)
    return paths


def _first_existing_gh() -> str:
    """Return the first fallback gh.exe that exists, or ''."""
    for candidate in _gh_fallback_paths():
        try:
            if candidate.is_file():
                return str(candidate)
        except OSError:
            continue
    return ""


def require_command(cmd: str, install_hint: str = "") -> bool:
    """Check if a command exists. Port of bash require_command()."""
    if shutil.which(cmd):
        return True
    # Windows fallback for gh installed outside PATH
    if cmd == "gh" and _first_existing_gh():
        return True
    log_error(f"'{cmd}' is not installed.")
    if install_hint:
        _emit(f"  Install: {install_hint}", sys.stderr)
    return False


def find_gh() -> str:
    """Find the gh CLI command. Port of bash find_gh()."""
    if shutil.which("gh"):
        return "gh"
    return _first_existing_gh() or "gh"


def preflight_check() -> bool:
    """Verify all dependencies. Port of bash preflight_check()."""
    log_step("Checking dependencies...")
    failed = False

    if not require_command("claude", "https://claude.ai/code"):
        failed = True
    if not require_command("git", "https://git-scm.com/downloads"):
        failed = True

    gh_cmd = find_gh()
    gh_ok = False
    try:
        result = subprocess.run(
            [gh_cmd, "--version"], capture_output=True, text=True,
            encoding="utf-8", errors="replace",
            timeout=GH_VERSION_TIMEOUT_SECONDS,
        )
        gh_ok = result.returncode == 0
    except subprocess.TimeoutExpired:
        log_error(f"'gh --version' did not respond within {GH_VERSION_TIMEOUT_SECONDS}s.")
    except (OSError, subprocess.SubprocessError):
        pass  # not installed / not executable -- reported below
    if not gh_ok:
        log_error("'gh' (GitHub CLI) is not installed or not working.")
        _emit("  Install: https://cli.github.com", sys.stderr)
        failed = True

    if failed:
        log_error("Missing dependencies. Install them and try again.")
        return False

    log_info("All dependencies found.")
    return True
