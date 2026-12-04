# Diff Size Limits

## Overview

The code and documenter runners can enforce size limits on pull requests before they are pushed to the remote. After Claude commits changes but before the branch is pushed or a PR is opened, the runner measures the diff against the base branch. If the number of files changed or total lines changed exceeds the configured limits, the card fails with an explanatory comment posted to the board — preventing oversized PRs from being created.

This acts as an output guardrail: it catches cases where Claude produces an unexpectedly large changeset (broad refactors, accidental bulk edits, generated files) and rejects the PR early, prompting the user to break the card into smaller pieces.

Both limits are disabled by default (`0` = unlimited). The check is skipped entirely when both are zero, adding no overhead to existing workflows.

## Usage

### Configuration

Set either or both limits in `.env`:

```bash
# Maximum files changed in a PR (0 = unlimited)
MAX_DIFF_FILES=50

# Maximum lines changed — additions + deletions (0 = unlimited)
MAX_DIFF_LINES=2000
```

| Variable | Type | Default | Description |
|----------|------|---------|-------------|
| `MAX_DIFF_FILES` | int | `0` | Maximum number of files changed in a PR. `0` disables the check |
| `MAX_DIFF_LINES` | int | `0` | Maximum total lines changed (added + removed). `0` disables the check |

The limits apply to both the **code** and **documenter** runners. They share the same configuration — there are no per-runner overrides.

### How It Works

The check runs at a specific point in the runner pipeline:

```
Claude commits changes
  -> count commits (reject if zero)
  -> measure diff size against base branch     <-- here
  -> push branch to remote
  -> open/update PR
  -> transition card
```

When a limit is exceeded:

1. A comment is posted to the board card explaining the rejection:
   ```
   Sorta.Fit: PR too large — 72 files changed (limit: 50), 3400 lines changed (limit: 2000).
   Break this card into smaller pieces.
   ```
2. A `diff_size_exceeded` event is logged (see [Event Logging](event-logging.md))
3. The worktree is cleaned up
4. The card is returned as `"failed"` — it stays in its current lane for human review

The comment only reports whichever limits were actually exceeded. If only the file limit is exceeded, the line count is omitted from the message, and vice versa.

### Behavior Details

- **Both limits zero (default):** The check is skipped entirely. No `git diff` is run, no overhead added.
- **One limit set, one zero:** Only the non-zero limit is enforced. Setting `MAX_DIFF_FILES=50` with `MAX_DIFF_LINES=0` checks file count but ignores line count.
- **Binary files:** Counted as 1 file but 0 lines. A PR that adds 10 images and changes 5 source files counts as 15 files, but only the source file lines are counted.
- **Git failure:** If `git diff --numstat` fails (e.g., the base ref doesn't exist), the check fails closed: nothing is pushed, the card gets a `PR blocked` comment saying the diff could not be measured, and it is parked until a human replies with a `---` note.

## Protected Paths

A companion guardrail blocks PRs that touch files a human should own. Set `GIT_PROTECTED_PATHS` to a comma-separated list of globs:

```bash
# Runners may not modify these. Patterns match both the basename
# (".env" matches any .env file) and the full relative path.
GIT_PROTECTED_PATHS=.env,*.pem,credentials.json,terraform/production/**
```

The check (`enforce_protected_paths()` in `sortafit/runner_lib.py`) runs in the code and documenter runners right before the diff size check, against `git diff --name-only <base>...<branch>` (changes since the merge base, so commits that landed on the base branch do not count). When any changed file matches, the runner posts `Sorta.Fit: PR blocked — changes to protected paths are not allowed: <files>. A human must make these changes.` to the card, logs a `protected_paths_violated` event, removes the worktree, and returns `"failed"` without pushing. An empty list (the default) disables the check. A failing `git diff` fails closed, like the size check: the card gets a `PR blocked` comment saying the changed files could not be listed, and nothing is pushed.

## API

### `check_diff_size`

Measures the diff between two git refs using `git diff --numstat`.

```python
from sortafit.runner_lib import check_diff_size

files, lines = check_diff_size(
    repo_root="/path/to/repo",
    base_ref="origin/main",
    branch_name="claude/SF-42-add-feature",
    max_files=50,
    max_lines=2000,
)
```

**Parameters:**

| Parameter | Type | Description |
|-----------|------|-------------|
| `repo_root` | `str` | Absolute path to the git repository |
| `base_ref` | `str` | Fully qualified base ref (e.g., `origin/main`) |
| `branch_name` | `str` | Branch to measure against the base |
| `max_files` | `int` | File limit. When both this and `max_lines` are `0`, the function returns `(0, 0)` immediately without running git |
| `max_lines` | `int` | Line limit. Same early-return behavior as `max_files` |

**Returns:** `tuple[int, int]` — `(files_changed, lines_changed)`. Returns `(-1, -1)` if the git command fails.

### `enforce_diff_limits`

Higher-level function that checks diff size and handles the rejection flow (board comment, event logging) when limits are exceeded.

```python
from sortafit.runner_lib import enforce_diff_limits

too_large = enforce_diff_limits(
    repo_root="/path/to/repo",
    base_ref="origin/main",
    branch_name="claude/SF-42-add-feature",
    config=config,
    adapter=adapter,
    issue_key="SF-42",
    runner_name="code",
)
if too_large:
    # clean up and fail the card
    ...
```

**Parameters:**

| Parameter | Type | Description |
|-----------|------|-------------|
| `repo_root` | `str` | Absolute path to the git repository |
| `base_ref` | `str` | Fully qualified base ref |
| `branch_name` | `str` | Branch to measure |
| `config` | `Config` | Configuration object (reads `max_diff_files` and `max_diff_lines`) |
| `adapter` | board adapter | Board adapter instance (used to post the rejection comment) |
| `issue_key` | `str` | Card key for the comment and event log |
| `runner_name` | `str` | Runner name included in the event log |

**Returns:** `bool` — `True` if limits were exceeded (caller should fail the card). `False` if within limits, limits are disabled, or the git command failed.

**Side effects when returning `True`:**
- Posts a comment to the board card via `adapter.add_comment()`
- Logs a `diff_size_exceeded` event via `log_event()`

## Examples

### Limiting file count only

To reject PRs that touch more than 30 files but allow any number of line changes:

```bash
MAX_DIFF_FILES=30
MAX_DIFF_LINES=0
```

### Limiting both dimensions

A typical configuration for a team that wants PRs under 50 files and 2000 lines:

```bash
MAX_DIFF_FILES=50
MAX_DIFF_LINES=2000
```

### Disabling limits (default)

Both values default to `0`, which disables enforcement entirely:

```bash
MAX_DIFF_FILES=0
MAX_DIFF_LINES=0
```

### Related configuration

The review runner has a separate `REVIEW_MAX_DIFF_CHARS` setting that truncates large diffs sent to Claude for code review. That limit controls the *input* to the reviewer — how much context Claude sees. The diff size limits documented here control the *output* from the implementor — how large a PR can be before it is rejected. The two features are independent and serve different purposes.
