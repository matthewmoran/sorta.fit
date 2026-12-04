# Dry-Run Mode

## Overview

Dry-run mode lets you execute the full Sorta.Fit automation pipeline -- fetching cards, rendering prompts, invoking Claude, creating local worktrees -- while suppressing all write side-effects that modify external state. Git pushes, PR creation, board transitions, comments, and description updates are all skipped. Each suppressed action is logged to a structured report file so you can review exactly what the system *would* have done before enabling live mode.

This is useful for:

- **Validating configuration** -- confirm that lane routing, adapter settings, and runner pipelines are wired up correctly before letting the system modify your board or repository
- **Testing prompt changes** -- see Claude's output on real cards without pushing branches or opening PRs
- **Onboarding** -- run the full pipeline against a live board with zero risk of unintended side-effects
- **Debugging** -- reproduce a runner's behavior against production data without modifying anything

## Usage

### Configuration

Set `DRY_RUN=true` in `.env`:

```bash
# Dry-run mode: run the full pipeline but suppress all write side-effects.
# Suppressed actions are logged to .sorta/dry-run-report.jsonl for review.
DRY_RUN=true
```

| Variable | Type | Default | Description |
|----------|------|---------|-------------|
| `DRY_RUN` | bool | `false` | Enable dry-run mode. Accepts `true` or `false` (case-insensitive) |

When enabled, the startup banner displays `DRY_RUN: ON`:

```
================================================
  Sorta.Fit
================================================
  Adapter:  jira
  Project:  PROJ
  Target:   /path/to/repo
  Runners:  refine,code,review,merge
  ...
  DRY_RUN:  ON
================================================
```

### What Runs Normally

These operations execute in dry-run mode because they are read-only or local-only:

| Operation | Why it runs |
|-----------|-------------|
| Card fetching from the board | Read-only API call |
| Prompt rendering | Local template substitution |
| Claude CLI invocation | Core pipeline behavior -- the AI reasoning is what you're testing |
| Worktree creation and cleanup | Local git operations only; branches are created but never pushed |
| `git fetch origin` | Read-only remote operation |
| Event logging | Observability should still work; events are tagged with `dry_run: "true"` |

### What Is Suppressed

All operations that modify external state are skipped and logged:

| Action | Runners affected | Report action type |
|--------|-----------------|-------------------|
| `adapter.update_description()` | refine, triage, architect | `update_description` |
| `adapter.add_comment()` | All runners | `add_comment` |
| `adapter.transition()` | All runners (via `runner_transition`) | `transition` |
| `git push -u origin` | code, documenter | `push` |
| `gh pr create` | code, documenter, merge (promotion) | `pr_create` |
| `gh pr edit` | code, merge (retarget) | `pr_edit` |
| `gh pr comment` | code | `pr_comment` |
| `gh pr review` | review | `pr_review` |
| `gh pr merge` | merge | `pr_merge` |
| Retarget child PRs | merge | `retarget_child_prs` |
| Create promotion PR | merge | `create_promotion_pr` |

Every suppressed action produces a `[DRY-RUN]` log line and a structured entry in the report file.

### Dry-Run Report

Suppressed actions are written to `.sorta/dry-run-report.jsonl` in [JSON Lines](https://jsonlines.org/) format. The report is **cleared at the start of each polling cycle**, so it only reflects the most recent run.

```bash
# View the report
cat .sorta/dry-run-report.jsonl

# Pretty-print all entries
cat .sorta/dry-run-report.jsonl | python -m json.tool --json-lines

# Filter by runner
python -c "
import json, sys
for line in open('.sorta/dry-run-report.jsonl'):
    entry = json.loads(line)
    if entry['runner'] == 'code':
        print(json.dumps(entry, indent=2))
"
```

Each line is a JSON object with this structure:

```json
{
  "timestamp": "2026-04-11T14:30:45Z",
  "runner": "code",
  "card_key": "PROJ-123",
  "action": "push",
  "details": {
    "branch": "claude/PROJ-123-add-feature"
  }
}
```

| Field | Type | Description |
|-------|------|-------------|
| `timestamp` | string | ISO 8601 UTC timestamp |
| `runner` | string | Runner that would have performed the action (`refine`, `code`, `review`, `merge`, `documenter`, `bounce`, `triage`, `architect`, or `runner_lib` for shared infrastructure) |
| `card_key` | string | Card identifier (e.g., `PROJ-123`) |
| `action` | string | Suppressed action type (see table above) |
| `details` | object | Action-specific key-value pairs describing what would have been passed to the suppressed call |

The report file lives in `.sorta/` alongside `events.jsonl` and is git-ignored.

### Event Log Integration

When dry-run mode is active, all events written to `.sorta/events.jsonl` automatically include a `dry_run: "true"` field in their data object. This lets downstream consumers (dashboards, alerts, monitoring) distinguish dry-run events from real ones:

```json
{
  "timestamp": "2026-04-11T14:30:45Z",
  "event": "card_transitioned",
  "runner": "refine",
  "cycle_id": "12345-1712678400",
  "data": {
    "card_key": "PROJ-123",
    "target_status": "10002",
    "transition_configured": "true",
    "dry_run": "true"
  }
}
```

See [Event Logging](event-logging.md) for the full event schema.

## API

### `dry_run_log`

Writes a single suppressed-action entry to the dry-run report file. Located in `sortafit/runner_lib.py`.

```python
from sortafit.runner_lib import dry_run_log

dry_run_log(
    config=config,
    runner_name="code",
    card_key="PROJ-123",
    action="push",
    branch="claude/PROJ-123-add-feature",
)
```

**Parameters:**

| Parameter | Type | Description |
|-----------|------|-------------|
| `config` | `Config` | Configuration object (reads `sorta_root` for report file location) |
| `runner_name` | `str` | Name of the runner logging the action |
| `card_key` | `str` | Card identifier |
| `action` | `str` | Action type being suppressed (e.g., `push`, `pr_create`, `transition`) |
| `**details` | `str` | Keyword arguments included in the `details` object of the report entry |

**Behavior:**

- Creates `.sorta/` directory if it does not exist
- Appends a single JSON line to `.sorta/dry-run-report.jsonl`
- Failure-tolerant -- exceptions are silently caught so a report write failure never interrupts a runner
- All detail values are coerced to strings

### `BaseRunner._dry_run_log`

Convenience method on `BaseRunner` that delegates to `dry_run_log` with the runner's name and config pre-filled.

```python
# Inside a runner's process_card() method:
self._dry_run_log(issue_key, "update_description", content_length=str(len(result)))
```

**Parameters:**

| Parameter | Type | Description |
|-----------|------|-------------|
| `card_key` | `str` | Card identifier |
| `action` | `str` | Action type being suppressed |
| `**details` | `str` | Additional key-value pairs for the report entry |

## Examples

### First-time setup validation

Enable dry-run mode to validate your configuration before going live:

```bash
# In .env
DRY_RUN=true
RUNNERS_ENABLED=refine,code,review,merge

# Run one cycle
python run.py
```

After the cycle completes, inspect the report to confirm the system found cards, rendered prompts, and would have taken the expected actions:

```bash
cat .sorta/dry-run-report.jsonl | python -m json.tool --json-lines
```

### Verifying a prompt change

After editing a prompt template in `prompts/`, run a dry-run cycle to see Claude's output without modifying the board or repository:

```bash
# Edit prompts/refine.md
# ...

# Run with dry-run
DRY_RUN=true python run.py
```

Claude is still invoked and its output is written to the local worktree, but no description updates or comments are posted to the board. Check the worktree to review Claude's output, and the report to see what board writes would have happened.

### Reviewing suppressed transitions

Filter the report to see which cards would have been moved between lanes:

```bash
python -c "
import json
for line in open('.sorta/dry-run-report.jsonl'):
    entry = json.loads(line)
    if entry['action'] == 'transition':
        d = entry['details']
        print(f\"{entry['card_key']}: {d.get('verb', '')} -> status {d.get('target_status', '')}\")
"
```

### Multi-cycle behavior

The dry-run report is reset at the start of each polling cycle. If you run multiple cycles (e.g., with a short `POLL_INTERVAL_ACTIVE`), only the last cycle's suppressed actions are preserved in the report. For persistent history across cycles, use the [event log](event-logging.md) -- all events include the `dry_run: "true"` flag and are never truncated.
