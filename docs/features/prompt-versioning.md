# Prompt Versioning

## Overview

Sorta.Fit automatically snapshots prompt templates before each runner execution, storing versioned copies in `.sorta/prompt-versions/`. When a prompt template changes between runs, the system captures a timestamped copy with metadata (content hash, file size, source path) so operators can track prompt evolution over time and quickly revert to a known-good prompt when a change causes regressions.

Prompt versioning provides:

- **Automatic snapshots** -- every time a runner starts and its prompt has changed, a new version is saved
- **Content deduplication** -- SHA-256 hash comparison skips snapshots when the prompt hasn't changed
- **CLI commands** -- `sortafit prompt-history` and `sortafit prompt-rollback` for listing and restoring versions
- **Dashboard UI** -- a Prompt History section in the local dashboard for browsing and viewing stored versions
- **Rollback safety** -- rolling back always creates a backup of the current prompt first, so no version is ever lost
- **Event logging** -- `prompt_snapshot` and `prompt_rollback` events are recorded in the [event log](event-logging.md) for audit trails

Automatic snapshots are controlled by `PROMPT_VERSIONING` (default `true`). The CLI commands and dashboard panel always work against whatever versions have been stored.

## Usage

### Automatic Snapshots

No configuration is required: with `PROMPT_VERSIONING` on (the default), snapshots happen automatically at the start of each runner execution cycle. Set `PROMPT_VERSIONING=false` in `.env` to turn automatic snapshots off; previously stored versions stay browsable and restorable. The snapshot logic runs once per runner per cycle (not per card), so processing a batch of 5 cards triggers only one snapshot check.

The system:

1. Reads the runner's prompt template as resolved at runtime -- the [team prompt override](team-config-sync.md) at `.sorta/team-prompts/{runner}.md` when one is cached, otherwise `prompts/{runner}.md`. The manifest's `source_path` records which one was snapshotted.
2. Computes the SHA-256 hash of the file content
3. Compares against the last stored version in the runner's manifest
4. If the content has changed (or no prior version exists), saves a timestamped copy to `.sorta/prompt-versions/{runner_name}/{timestamp}.md`
5. Updates the runner's `manifest.json` with the new entry
6. Logs a `prompt_snapshot` event

If the content matches the latest stored version, no snapshot is created. This keeps storage minimal -- only actual changes are recorded.

Snapshot failures are non-fatal. The snapshot call in the runner base class is wrapped in a `try/except` that logs a warning and continues. Versioning issues never block runner execution.

### Storage Layout

Versioned prompts are stored under `<sorta_root>/.sorta/prompt-versions/`, organized by runner name:

```
.sorta/
  prompt-versions/
    refine/
      manifest.json
      20260410-143000.md
      20260410-160000.md
    code/
      manifest.json
      20260410-143500.md
    architect/
      manifest.json
      20260410-144000.md
```

Each runner has its own directory containing:

- **`manifest.json`** -- an ordered list of version entries with metadata
- **`{timestamp}.md`** -- the prompt content at that point in time

The `.sorta/prompt-versions/` directory is created on demand -- it does not need to exist at startup. Like the rest of `.sorta/`, it is git-ignored.

### Manifest Format

Each runner's `manifest.json` is a JSON array of version entries, ordered chronologically (oldest first):

```json
[
  {
    "timestamp": "20260410-143000",
    "hash": "a1b2c3d4e5f6789012345678901234567890abcdef1234567890abcdef123456",
    "size": 2048,
    "source_path": "/path/to/project/prompts/refine.md"
  },
  {
    "timestamp": "20260410-160000",
    "hash": "b2c3d4e5f6789012345678901234567890abcdef1234567890abcdef1234567",
    "size": 2150,
    "source_path": "/path/to/project/prompts/refine.md"
  }
]
```

| Field | Type | Description |
|-------|------|-------------|
| `timestamp` | string | UTC timestamp in `YYYYMMDD-HHMMSS` format (filesystem-safe, sortable) |
| `hash` | string | SHA-256 hex digest of the prompt content |
| `size` | number | File size in bytes |
| `source_path` | string | Absolute path to the original prompt template at snapshot time |

Timestamps use UTC (consistent with the [event logging](event-logging.md) system). If multiple snapshots occur within the same second, a counter suffix is appended (e.g., `20260410-143000-1`).

The manifest is written using a write-to-temp-file + atomic rename pattern for crash safety. Corrupt or empty manifests are handled gracefully -- `_load_manifest` returns an empty list and the system creates a fresh manifest on the next snapshot.

### CLI Commands

#### `sortafit prompt-history <runner>`

Lists all stored versions for a runner with timestamps, truncated hashes, and file sizes.

```bash
sortafit prompt-history refine
```

Output:

```
Prompt versions for 'refine':
Timestamp            Hash           Size
------------------------------------------
20260410-160000      b2c3d4e5f678   2150
20260410-143000      a1b2c3d4e5f6   2048
```

Versions are listed newest first. The hash is truncated to the first 12 characters for readability.

If no versions exist for the runner, the command prints a message and exits:

```
No prompt versions found for runner 'refine'
```

#### `sortafit prompt-rollback <runner> <version>`

Restores a previous prompt version by copying the snapshot content back to `prompts/{runner}.md`.

```bash
sortafit prompt-rollback refine 20260410-143000
```

Output:

```
Restored prompt for 'refine' to version 20260410-143000
```

Before overwriting the current prompt, the system automatically creates a backup snapshot of the existing content (even when `PROMPT_VERSIONING=false`). This ensures the version being replaced is never lost -- you can always roll forward again.

**Team prompt overrides.** When [team config sync](team-config-sync.md) has cached an override at `.sorta/team-prompts/{runner}.md`, that file is what the runner loads, so restoring `prompts/{runner}.md` would have no effect -- and the override itself is rewritten by every sync. Rollback therefore refuses while an override for that runner exists, exits with code 1, and names the override path:

```
Cannot roll back 'refine': a team prompt override is active at .../.sorta/team-prompts/refine.md and takes precedence over prompts/refine.md at runtime. ...
```

Change the prompt on the team server instead, or remove the override (drop it from the team config so the next sync deletes it, or delete the file if team config sync is off -- a cycle with `TEAM_CONFIG_ENABLED=false` also clears the cache) and retry. A version that was snapshotted from a team override can still be restored once the override is gone -- it is written to `prompts/{runner}.md`, which is what the runner then resolves.

The command validates that both the runner and version exist before making any changes. If either is invalid, it prints an error and exits with code 1:

```
No version '20260410-999999' found for runner 'refine'
```

#### Backward Compatibility

The `--validate` flag continues to work at the top level (`sortafit --validate`) as well as under the `run` subcommand (`sortafit run --validate`). Running `sortafit` with no arguments starts the polling loop, preserving existing behavior.

### Dashboard UI

The [local dashboard](local-dashboard.md) includes a **Prompt History** section for browsing prompt versions visually. It appears below the runner log viewer on the dashboard page.

**Using the Prompt History panel:**

1. Select a runner from the dropdown (populated dynamically from the `/api/dashboard` endpoint's enabled runners list)
2. Click **Load** to fetch the version history
3. The table displays each version's timestamp, truncated hash, and file size
4. Click **View** on any version to open an overlay showing the full prompt content

The overlay renders the prompt in a scrollable `<pre>` block for readability, with the runner name and version timestamp in the title bar. Click the close button or the backdrop to dismiss the overlay.

If the API returns an error (for example, an invalid runner name), the panel displays the error message. When a runner has no stored versions, a "No prompt versions found" message is shown.

## API

### `snapshot_prompt`

Creates a versioned snapshot of a prompt template if its content has changed since the last stored version.

```python
from sortafit.prompt_versioning import snapshot_prompt

created = snapshot_prompt(
    sorta_root="/path/to/project",
    runner_name="refine",
    template_path=Path("/path/to/project/prompts/refine.md"),
    config=config,
    force=False,
)
```

**Parameters:**

| Parameter | Type | Description |
|-----------|------|-------------|
| `sorta_root` | `str` | Path to the Sorta.Fit root directory |
| `runner_name` | `str` | Runner name (e.g., `"refine"`, `"code"`) |
| `template_path` | `Path` | Path to the prompt template file |
| `config` | `Config` | Configuration instance (used for event logging and the `prompt_versioning` toggle) |
| `force` | `bool` | Snapshot even when `config.prompt_versioning` is off. Used by `rollback_prompt` so the overwritten version is always kept. Defaults to `False`. |

**Returns:** `True` if a new snapshot was created, `False` if the content was unchanged or automatic snapshots are turned off.

**Behavior:**

- Returns `False` silently when `config.prompt_versioning` is `False` and `force` is not set (no error)
- Returns `False` when the template file does not exist
- Returns `False` when the content hash matches the latest manifest entry (deduplication)
- Creates `.sorta/prompt-versions/{runner_name}/` on demand via `mkdir(parents=True, exist_ok=True)`
- Logs a `prompt_snapshot` event on success (see [Event Integration](#event-integration))

### `list_versions`

Returns all stored versions for a runner, sorted newest first.

```python
from sortafit.prompt_versioning import list_versions

versions = list_versions("/path/to/project", "refine")
# [{"timestamp": "20260410-160000", "hash": "...", "size": 2150, "source_path": "..."}, ...]
```

**Parameters:**

| Parameter | Type | Description |
|-----------|------|-------------|
| `sorta_root` | `str` | Path to the Sorta.Fit root directory |
| `runner_name` | `str` | Runner name |

**Returns:** List of manifest entry dicts, sorted by timestamp descending (newest first). Returns an empty list if no versions exist.

### `rollback_prompt`

Restores a previous prompt version by copying snapshot content back to the prompts directory.

```python
from sortafit.prompt_versioning import rollback_prompt

result = rollback_prompt(
    sorta_root="/path/to/project",
    runner_name="refine",
    version_timestamp="20260410-143000",
    config=config,
)
# result == {"timestamp": "20260410-143000", "hash": "...", "size": 2048, "source_path": "..."}
```

**Parameters:**

| Parameter | Type | Description |
|-----------|------|-------------|
| `sorta_root` | `str` | Path to the Sorta.Fit root directory |
| `runner_name` | `str` | Runner name |
| `version_timestamp` | `str` | Timestamp of the version to restore (`YYYYMMDD-HHMMSS`) |
| `config` | `Config` | Configuration instance (used for event logging and backup snapshot) |

**Returns:** Metadata dict of the restored version.

**Raises:** `ValueError` if the runner name or version timestamp is invalid, the runner has no versions, the target version doesn't exist in the manifest, the snapshot file is missing on disk, or a team prompt override (`.sorta/team-prompts/{runner_name}.md`) is active.

**Behavior:**

- Validates runner name and version timestamp against an allowlist pattern (`[a-zA-Z0-9_-]+`)
- Refuses (before writing anything) while a team prompt override for the runner exists
- Snapshots the current prompt before overwriting (backup)
- Writes the restored content to `prompts/{runner_name}.md` (or the manifest's `source_path` when it lies inside `prompts/`; a `source_path` inside `.sorta/team-prompts/` restores to `prompts/{runner_name}.md`)
- Validates that the target path is within the `prompts/` directory (path traversal protection)
- Logs a `prompt_rollback` event on success

### `get_version_content`

Reads the full content of a specific prompt version.

```python
from sortafit.prompt_versioning import get_version_content

content = get_version_content("/path/to/project", "refine", "20260410-143000")
```

**Parameters:**

| Parameter | Type | Description |
|-----------|------|-------------|
| `sorta_root` | `str` | Path to the Sorta.Fit root directory |
| `runner_name` | `str` | Runner name |
| `version_timestamp` | `str` | Timestamp of the version to read |

**Returns:** The prompt content as a string.

**Raises:** `ValueError` if the runner name or timestamp is invalid, or the snapshot file doesn't exist.

### Dashboard API Endpoints

The [local dashboard](local-dashboard.md) server exposes two API endpoints for prompt versioning:

#### `POST /api/prompt-history`

Lists prompt versions for a runner.

**Request body:**

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `runner` | string | Yes | Runner name (e.g., `"refine"`) |

**Response (200):**

```json
{
  "success": true,
  "versions": [
    {
      "timestamp": "20260410-160000",
      "hash": "b2c3d4...",
      "size": 2150,
      "source_path": "/path/to/project/prompts/refine.md"
    }
  ]
}
```

**Error responses:**

| Status | Condition |
|--------|-----------|
| 400 | Missing or invalid `runner` parameter |

#### `POST /api/prompt-version`

Returns the content of a specific prompt version.

**Request body:**

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `runner` | string | Yes | Runner name |
| `version` | string | Yes | Version timestamp |

**Response (200):**

```json
{
  "success": true,
  "content": "# Refine Runner Prompt\n\nYou are an AI assistant..."
}
```

**Error responses:**

| Status | Condition |
|--------|-----------|
| 400 | Missing or invalid `runner` / `version` parameter |
| 404 | Version not found |

Both endpoints require the `X-Session-Token` header (same as all dashboard API endpoints). Input parameters are validated against `[a-zA-Z0-9_-]+` at both the API handler level and within the versioning module for defense in depth.

## Event Integration

Prompt versioning emits two event types to `.sorta/events.jsonl`:

### `prompt_snapshot`

Logged when a new prompt version is saved.

```json
{
  "timestamp": "2026-04-10T14:30:00.123Z",
  "event": "prompt_snapshot",
  "runner": "refine",
  "data": {
    "runner_name": "refine",
    "hash": "a1b2c3d4e5f6...",
    "version": "20260410-143000"
  }
}
```

| Data field | Description |
|------------|-------------|
| `runner_name` | Runner whose prompt was snapshotted |
| `hash` | SHA-256 hex digest of the prompt content |
| `version` | Timestamp identifier of the new version |

### `prompt_rollback`

Logged when a prompt is rolled back to a previous version.

```json
{
  "timestamp": "2026-04-10T15:00:00.456Z",
  "event": "prompt_rollback",
  "runner": "refine",
  "data": {
    "runner_name": "refine",
    "version": "20260410-143000"
  }
}
```

| Data field | Description |
|------------|-------------|
| `runner_name` | Runner whose prompt was rolled back |
| `version` | Timestamp of the restored version |

See [Event Logging](event-logging.md) for the full event schema and how to query events.

## Examples

### Tracking a prompt change

After editing a prompt template, the next runner cycle automatically captures the new version:

```bash
# Edit a prompt
vi prompts/refine.md

# Run the loop (or wait for the next cycle)
python run.py

# Check what was captured
sortafit prompt-history refine
```

Output:

```
Prompt versions for 'refine':
Timestamp            Hash           Size
------------------------------------------
20260410-160000      b2c3d4e5f678   2150
20260410-143000      a1b2c3d4e5f6   2048
```

The newest version (160000) reflects the edit; the previous version (143000) is the original.

### Rolling back after a regression

If a prompt change causes poor Claude output, revert to the previous version:

```bash
# Check available versions
sortafit prompt-history refine

# Rollback to the known-good version
sortafit prompt-rollback refine 20260410-143000
```

The current (broken) prompt is automatically snapshotted before the rollback, so you can roll forward again if needed. The restored content is written back to `prompts/refine.md` and takes effect on the next runner cycle.

### Viewing version content in the dashboard

1. Open the dashboard at `http://127.0.0.1:3456/dashboard`
2. Scroll to the **Prompt History** section
3. Select `refine` from the runner dropdown and click **Load**
4. Click **View** on any version to see its full content in an overlay
5. Compare timestamps and hashes to identify when specific changes were introduced

### Correlating prompt changes with events

Use the event log to trace when prompt changes occurred and whether they affected outcomes:

```bash
# Find all prompt snapshot events
python -c "
import json
for line in open('.sorta/events.jsonl'):
    e = json.loads(line)
    if e['event'] == 'prompt_snapshot':
        print(f\"{e['timestamp']} {e['data']['runner_name']} -> {e['data']['version']}\")
"
```

Cross-reference snapshot timestamps with `card_processed` event outcomes to identify if a prompt change correlated with a change in success rates.

## Security

Prompt versioning includes several security measures:

- **Input validation** -- all runner names and version timestamps are validated against `^[a-zA-Z0-9_-]+$` to prevent path traversal. This validation is applied at both the API handler level and within the core versioning functions.
- **Path containment** -- during rollback, the target write path is validated to be within the `prompts/` directory using `Path.resolve().relative_to()`. This prevents a tampered manifest from directing writes outside the intended directory.
- **Crash-safe writes** -- the manifest is written using a write-to-temp + `os.replace()` atomic rename pattern. A crash during write leaves the previous manifest intact rather than corrupting it.
- **Defense in depth** -- the dashboard API handlers duplicate input validation before calling into the versioning module, providing a second layer of protection.

See [Security Model](security.md) for the project's broader security approach.
