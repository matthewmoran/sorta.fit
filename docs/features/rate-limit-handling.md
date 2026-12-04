# Rate-Limit Handling

## Overview

When the Claude Code CLI returns a rate-limit error, Sorta.Fit pauses the polling loop until the limit resets and then resumes automatically. The flow has three pieces:

1. **Detection** — `sortafit/claude.py` recognises rate-limit signals in Claude's stderr/stdout (exit code `2`, or text patterns like `"rate limit"`, `"too many requests"`, `"hit your limit"`).
2. **Reset-time parsing** — `parse_rate_limit_reset()` extracts the wall-clock reset time and named timezone from messages like `"resets 1:30pm (America/Los_Angeles)"` and converts them to a Unix epoch.
3. **Sleep-until-reset** — the main loop persists the parsed epoch to `.rate-limited` and `_sleep_until_reset()` blocks the loop until the window expires, with a verify-loop that re-checks the wall clock so the next cycle never starts before the reset.

This document describes how the parser, the persistence file, and the sleep behave, and how rate-limit events propagate through the runners.

## Detection

`run_claude()` in `sortafit/claude.py` shells out to `claude -p --verbose --output-format stream-json` and inspects both the process exit code and the captured text:

- Exit code `0` — success.
- Exit code `1` — generic failure.
- Exit code `2` — rate limit (returned to the caller).

In addition to exit code `2`, `run_claude()` scans both stderr and the assistant's text output against `_RATE_LIMIT_RE`:

```
rate.limit | too.many.requests | usage.limit | capacity | throttl | hit your limit
```

If either stream matches, the call is reclassified as a rate limit (return code `2`) even if Claude exited with `1`. This catches messages Claude embeds in its conversational output rather than stderr.

When a rate limit is detected, `run_claude()` calls `parse_rate_limit_reset()` on the combined stderr+stdout text and stores the epoch in `_last_rate_limit_reset`, accessed via `get_rate_limit_reset()`.

## Reset-Time Parsing

`parse_rate_limit_reset(text)` extracts the reset epoch from a message in the form:

```
resets <hour>[:<minute>]<am|pm> (<timezone>)
```

Examples:

```
resets 1pm (America/Los_Angeles)
resets 1:30pm (UTC)
You've hit your limit · resets 9:00am (Europe/London)
```

It returns a Unix epoch (`int`) or `None` when the input does not match the expected `"resets <time> (<tz>)"` shape.

### Timezone resolution

The parser resolves the named timezone via `zoneinfo.ZoneInfo`. `zoneinfo` reads the system tz database, which is **not present on Windows by default** — the [`tzdata`](https://pypi.org/project/tzdata/) package is declared as a runtime dependency in `pyproject.toml` so `ZoneInfo("America/Los_Angeles")` resolves out of the box.

If resolution fails (e.g., an unknown name like `"Bogus/Zone"`, or a missing tz database in an exotic environment), the parser:

- Logs a warning via `log_warn` that includes the offending tz string and the underlying exception.
- Falls back to **UTC** — never to the operator's local time.

Falling back to UTC keeps the resulting epoch deterministic across machines and surfaces the misconfiguration in the logs. The previous behaviour silently swallowed the failure and treated the parsed clock time as local time, which produced large reset-epoch errors when the operator's local zone differed from the zone Claude reported.

### Day rollover

When the parsed wall-clock time is at or before "now" in the parsed timezone, the parser adds 24 hours so the returned epoch is in the future:

```
now      = 2:00 PM Pacific
parsed   = "resets 1:00pm (America/Los_Angeles)"
returned = tomorrow 1:00 PM Pacific (~23h in the future)
```

Both `now` and `reset_dt` carry the same `tzinfo`, so the comparison is timezone-correct.

### DST transitions

When the parsed wall-clock time falls inside a DST transition in the parsed timezone — the spring-forward gap (skipped time) or the fall-back overlap (ambiguous time) — `zoneinfo` resolves via `fold=0`. In the spring-forward gap this is the pre-transition offset; in the fall-back overlap it is the first occurrence. The reset epoch can therefore be off by at most one hour twice a year, which is acceptable for a rate-limit reset window.

## Persistence: the `.rate-limited` file

When a runner's call to Claude returns rate-limit (`rc == 2`), `BaseRunner._render_and_run_claude` writes the parsed epoch to `<sorta_root>/.rate-limited`:

```python
reset_epoch = get_rate_limit_reset()
set_rate_limited(self.config.sorta_root, reset_epoch)
```

If the parser returned `None` (no reset time found), `set_rate_limited` defaults to `now + 1800` seconds (30 minutes).

Helpers in `sortafit/utils.py`:

| Function | Purpose |
|---|---|
| `set_rate_limited(sorta_root, reset_epoch=None)` | Write the rate-limit file. Defaults to `now + 1800` when `reset_epoch` is `None`. |
| `is_rate_limited(sorta_root)` | Returns `True` if the file exists and the epoch is in the future; clears the file when the reset has passed. |
| `get_rate_limit_reset_epoch(sorta_root)` | Read the epoch from the file, or `None` if absent/unparseable. |

The file format is intentionally simple: a single line containing the Unix epoch. Display formatting (parsed-zone, local, UTC) is computed at log time from this single value.

## Sleep-Until-Reset

`_sleep_until_reset(config)` in `sortafit/loop.py` is the loop's pause primitive. It runs whenever the current cycle was rate-limited, or when the loop wakes up and `is_rate_limited()` reports `True`.

The function:

1. Reads `reset_epoch` from `.rate-limited`. If absent, falls through to the next poll interval without sleeping.
2. Formats the reset time in **both** the operator's local timezone and UTC so a timezone mismatch is visible to the operator before sleeping.
3. Logs an entry line: `"Rate-limited sleep starting. Reset epoch=<epoch> (local: HH:MM <local_tz> / HH:MM UTC). Sleeping <minutes>m."`
4. Enters a verify-loop: sleep, then re-check `time.time() >= reset_epoch`. If the wake-up came back early (clock skew, signal-interrupted sleep, short sleep on some platforms), it sleeps the remaining delta rather than racing the next cycle straight into another rate-limit hit.
5. Logs `"Rate limit window passed at HH:MM:SS. Resuming."` and removes `.rate-limited`.

Sample log output:

```
Rate-limited sleep starting. Reset epoch=1746388200 (local: 16:30 EDT / 20:30 UTC). Sleeping 47m.
Wake-up early by 3s — sleeping remainder.
Rate limit window passed at 16:30:01. Resuming.
```

If the parsed epoch is already in the past when `_sleep_until_reset()` is entered (e.g., Sorta.Fit was paused for longer than the rate window), the function logs that the window has already passed and clears the file without sleeping.

## Runner Flow

Every runner that invokes Claude flows through `BaseRunner._render_and_run_claude`, which in turn invokes `run_claude`. When Claude returns `rc == 2`:

1. `BaseRunner._render_and_run_claude` writes the rate-limit file via `set_rate_limited`.
2. Each runner's `process_card` (in `architect.py`, `code.py`, `documenter.py`, `refine.py`, `review.py`, `triage.py`) raises `ClaudeRateLimited` so the batch loop stops processing additional cards in this cycle.
3. The main loop (`run_loop` in `loop.py`) catches `ClaudeRateLimited`, marks the cycle as rate-limited, logs `cycle_completed` with `outcome="rate_limited"`, and stops invoking the remaining runners for the cycle.
4. On the next iteration of the loop, `_sleep_until_reset()` runs and the loop pauses until the reset.

Cards that were already in flight stay in their current lane; they are picked up again when the loop resumes.

## Configuration

| Variable | Default | Purpose |
|---|---|---|
| `POLL_INTERVAL_ACTIVE` | `300` | Seconds between cycles when work was found. Used by the loop's normal sleep, not by the rate-limit pause. |
| `POLL_INTERVAL_IDLE` | `900` | Seconds between cycles when no work was found. Same — not used during a rate-limit pause. |
| `POLL_INTERVAL` | `3600` | Legacy fallback used when `_sleep_until_reset()` is called with no parsed epoch on file. |

There are no env vars that control the rate-limit pause directly — the loop sleeps for exactly the window Claude reports, plus any verify-loop remainder.

### Runtime dependency

`pyproject.toml` declares `tzdata>=2024.1` as a runtime dependency so `zoneinfo.ZoneInfo("America/Los_Angeles")` resolves on Windows installs without extra setup. Linux and macOS already ship a system tz database; `tzdata` is a small no-op on those platforms.

## API

### `parse_rate_limit_reset(text: str) -> int | None`

Parse a Claude rate-limit message and return the reset epoch.

- Matches the pattern `resets <H>[:MM]<am|pm> (<tz>)` (case-insensitive). Returns `None` if no match.
- Resolves the named timezone via `zoneinfo.ZoneInfo`. On failure, logs a warning and falls back to UTC.
- Rolls forward by one day if the parsed wall-clock has already passed in the parsed timezone.
- DST gaps and overlaps are resolved via `fold=0`.

### `get_rate_limit_reset() -> int | None`

Module-level accessor for the most recent reset epoch parsed by `run_claude()`. Read by `BaseRunner._render_and_run_claude` to populate the rate-limit file.

### `set_rate_limited(sorta_root: str, reset_epoch: int | None = None) -> None`

Write the rate-limit file. If `reset_epoch` is `None`, defaults to `now + 1800` seconds.

### `is_rate_limited(sorta_root: str) -> bool`

Check the rate-limit file. Returns `True` while the epoch is in the future. Clears the file (returns `False`) once the epoch has passed. Logs the remaining seconds when limited.

### `get_rate_limit_reset_epoch(sorta_root: str) -> int | None`

Read the epoch from the rate-limit file. Returns `None` if the file is absent or unparseable.

### `_sleep_until_reset(config: Config) -> None`

Loop primitive that sleeps until the rate-limit window expires. Logs reset times in both local and UTC, runs a verify-loop on wake-up, and clears the rate-limit file at the end.

## Examples

### A typical rate-limit cycle

```
[10:42] Cycle starting at 2026-05-04 10:42:11
[10:42] [1/4] Running: refine
[10:42]   [CLAUDE] Bash: gh pr view ...
[10:43] Claude rate limit detected. Pausing further runs.
[10:43] Rate limited during 'refine' — stopping remaining runners.
[10:43] cycle_completed outcome=rate_limited
[10:43] Rate limited. 2807s remaining before retry.
[10:43] Rate-limited sleep starting. Reset epoch=1746391500 (local: 13:30 EDT / 17:30 UTC). Sleeping 46m.
[11:30] Rate limit window passed at 11:30:01. Resuming.
[11:30] Cycle starting at 2026-05-04 11:30:01
```

### Verifying the parser from a non-Pacific machine

```bash
python -c "
from sortafit.claude import parse_rate_limit_reset
from datetime import datetime
from zoneinfo import ZoneInfo

epoch = parse_rate_limit_reset('resets 1:30pm (America/Los_Angeles)')
print('epoch:', epoch)
print('Pacific:', datetime.fromtimestamp(epoch, tz=ZoneInfo('America/Los_Angeles')))
print('UTC:    ', datetime.fromtimestamp(epoch, tz=ZoneInfo('UTC')))
"
```

The Pacific timestamp prints `13:30:00-07:00` (or `-08:00` outside DST) regardless of the machine's local timezone.

### Inspecting the rate-limit file

```bash
# Show the reset time stored on disk
cat .rate-limited
# 1746391500

# Convert to local time
python -c "import time, datetime; print(datetime.datetime.fromtimestamp(int(open('.rate-limited').read())))"
```

### Forcing a fallback warning

If `tzdata` is somehow unavailable and Claude reports a non-UTC zone, the warning surfaces in the loop output:

```
[WARN] Could not resolve timezone 'America/Los_Angeles' (No tzdata for America/Los_Angeles); falling back to UTC. Install tzdata to fix.
```

After installing `tzdata` (`pip install tzdata`) and restarting the loop, the warning disappears and `parse_rate_limit_reset` resolves the zone correctly.

## Known Limitations

- **DST off-by-one** — when the parsed wall-clock falls inside a DST transition, `fold=0` means the reset epoch can be off by at most one hour twice a year. This is acceptable for rate-limit windows; sleep ends at most one hour late or early.
- **Single-format parser** — only `resets <time> (<timezone>)` is recognised. Other phrasings (e.g., `"try again at 13:30 PT"`) fall back to the 30-minute default in `set_rate_limited`.
- **No backoff scaling** — the loop sleeps exactly until the parsed reset; consecutive rate-limit hits do not increase the wait beyond what Claude reports.
- **File format is single-epoch** — `.rate-limited` stores only the epoch, not the originally parsed timezone. Display formatting at log time uses the operator's local timezone and UTC. Recovering the parsed zone after a restart is not supported.
