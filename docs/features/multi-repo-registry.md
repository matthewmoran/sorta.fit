# Multi-repo Registry

## Overview

A single Sorta.Fit installation can resolve to one of several target repositories instead of just one. The registry maps human-readable labels to absolute repo paths, with a fallback label for cards that don't carry a repo hint. This is the configuration foundation that future card-to-repo routing, per-repo worktrees, and per-repo `CLAUDE.md` features build on top of.

The registry is opt-in: when `TARGET_REPOS` is unset the system operates against the single `TARGET_REPO` exactly as before. `TARGET_REPO` remains the single-repo fallback in every configuration.

This card (TEAM-1) lays the registry foundation. Card-to-repo routing and per-repo worktree isolation are described in [Multi-Repo Routing](multi-repo-routing.md); per-repo agent context in [Multi-repo Claude Code Context](multi-repo-claude-context.md).

## Usage

### Configuration

Two new variables in `.env`:

```bash
# Map of label → absolute repo path. Comma-separated label=path pairs.
# Each path is validated the same way TARGET_REPO is (absolute, exists, git repo).
TARGET_REPOS=frontend=/abs/path/web,backend=/abs/path/api,shared=/abs/path/lib

# Default label used when a card carries no routing label.
# Must be a key in TARGET_REPOS.
DEFAULT_REPO=frontend
```

| Variable | Type | Default | Description |
|----------|------|---------|-------------|
| `TARGET_REPOS` | string | `""` (empty) | Comma-separated `label=path` pairs. Paths must be absolute and point to a git repository. Labels are restricted to `A-Z`, `a-z`, `0-9`, `.`, `_`, and `-`. |
| `DEFAULT_REPO` | string | `""` (empty) | Label that cards without an explicit repo hint will resolve to. Must be a key in `TARGET_REPOS`. |
| `TARGET_REPO` | string | (current git root) | Single-repo fallback. Continues to work unchanged when `TARGET_REPOS` is empty. |

When `TARGET_REPOS` is empty, the registry is `{}` and the system behaves identically to the single-repo configuration that's been in place from day one.

### Path Validation Order

`load_config()` splits the work in two steps:

1. **Structural parse** runs unconditionally. Catches malformed entries, empty labels, illegal label characters, duplicate labels, an empty path, and a `DEFAULT_REPO` that isn't in the registry. These are user typos and surface a clear `ConfigError`.
2. **Filesystem validation** runs only when the registry is non-empty, after the `Config` has been built. Each path is converted from Git Bash style (`/c/Repos/foo`) to Windows style (`C:/Repos/foo`) where applicable, then checked for absolute path, existence, and a `.git` entry. The cheap `(repo / ".git").exists()` test handles regular checkouts and worktree pointer files; only unusual layouts (e.g. bare repos) fall through to `git rev-parse --git-dir`. `GIT_BASE_BRANCH` is then verified in every registered repo (see [Multi-Repo Routing → Validation](multi-repo-routing.md#validation)).

Single-repo setups (empty `TARGET_REPOS`) skip the filesystem step entirely.

### Validation Output

When the registry is active, both the startup banner and `--validate` mode surface it:

Startup banner:

```
================================================
  Sorta.Fit
================================================
  Adapter:  jira
  Project:  PROJ
  Target:   /path/to/primary
  Repos:    3 (default: frontend)
  ...
================================================
```

`python -m sortafit --validate` prints a matching line:

```
Multi-repo registry: 3 repos (default: frontend)
```

The `Repos:` / `Multi-repo registry:` line only appears when `target_repos` is non-empty, so single-repo setups see no extra output.

### Setup Wizard

The setup wizard (`python setup_wizard.py` → `http://127.0.0.1:3456`) includes a dedicated **Multi-Repo** step between Git Settings and the Review/Save step.

#### What the step does

| Action | Behavior |
|--------|----------|
| **Add repo** | Appends an empty `{label, path, default}` row. The first added row is automatically marked as the default. |
| **Edit label / path** | Labels are normalized to lowercase on input; whitespace is stripped from both fields. Editing a row clears its previous connectivity-test result. |
| **Mark default** | Radio button — exactly one row may be the default. Removing the current default re-promotes the first remaining row. |
| **Test connectivity** | Calls `POST /api/test-repo-connectivity` for that row's `path` and the configured `GIT_BASE_BRANCH`. Renders pass/fail per check inline. |
| **Remove** | Drops the row. The wizard re-renders so the remaining rows pick up an updated default. |
| **Next** | Client-side validates labels (`^[a-z0-9_-]+$`), uniqueness, non-empty path, and exactly one default. Validation errors are shown in an inline message and block navigation. |

The Review step renders a read-only summary table (label, path, default, last-test result) when the registry is non-empty. Empty registries are omitted entirely so single-repo users see no extra section.

#### Save and load round-trip

- **Save** — `POST /api/save-config` re-runs every validation check (labels, uniqueness, paths, default-membership) before writing `.env`, returning `400` with a descriptive message on the first failure. The keys are emitted through the same `KEY=value` / `# KEY=` placeholder pattern as `TARGET_REPO`, so an empty registry produces commented-out placeholders rather than leaving stale values behind.
- **Load** — `POST /api/load-config` returns the parsed `.env` (including the raw `TARGET_REPOS` / `DEFAULT_REPO` strings); the SPA parses them into `{label, path, default, lastTest: null}` rows and seeds the wizard state. If `DEFAULT_REPO` is unset or doesn't match any label, the first parsed row is promoted so the form always has a valid default.

#### Connectivity test

`POST /api/test-repo-connectivity` runs three checks against a candidate path before any `.env` write:

| Check | Command | Pass condition |
|-------|---------|----------------|
| `path_exists` | `Path(path).is_dir()` | The path resolves to an accessible directory. |
| `has_remote` | `git -C <path> remote get-url origin` | Returns exit code 0 and a non-empty URL. |
| `has_base_branch` | `git -C <path> rev-parse --verify <base>`, falling back to `git -C <path> rev-parse --verify origin/<base>` | Either the local branch or the remote-tracking ref resolves. |

The handler short-circuits when `path_exists` fails — the remaining checks would emit duplicate "directory missing" errors and aren't actionable. Every subprocess call uses `["git", "-C", path, ...]` (never bare `git`, never `shell=True`) and a 10-second timeout, so a candidate path on a slow network mount can't hang the wizard.

#### Path validation

Both `_validate_repo_path` (used by the connectivity endpoint) and the save-config handler reject paths that:

- Are empty.
- Contain shell metacharacters (`;`, `&`, `|`, `$`, `` ` ``, `<`, `>`, `\n`, `\r`, `\x00`, `*`, `?`).
- Contain a `..` segment (path traversal).
- Are not absolute. Absoluteness is checked manually rather than via `Path.is_absolute()` so the same registry edits cleanly across platforms — a leading `/` (POSIX, including Git-Bash style `/c/Repos/...`), a drive-letter prefix (`C:\…` or `C:/…`), or a UNC path (`\\server\share`) all qualify. Filesystem and Git Bash → Windows conversion happen later, in `load_config()`.

## How It Works

```
load_config()
  -> _resolve_target_repo(TARGET_REPO)     # single-repo fallback (unchanged)
  -> _parse_target_repos(TARGET_REPOS,     # structural validation only:
                         DEFAULT_REPO)       labels, characters, duplicates,
                                             malformed entries, default-in-set
  -> Config(...) constructed
  -> _validate_target_repos(...)           # filesystem + git checks, only if
                                             the registry is non-empty
  -> _validate_base_branch_in_repos(...)   # GIT_BASE_BRANCH in every repo
```

### Behavior Details

- **Single-repo behavior preserved.** When `TARGET_REPOS` is empty, `target_repos == {}` and runners continue to read `config.target_repo`. There is no measurable overhead for single-repo users.
- **Whitespace tolerated.** Whitespace around labels, paths, and separators is stripped. `frontend = /a , backend = /b` parses identically to `frontend=/a,backend=/b`.
- **Quoting.** `parse_env_file` already strips a single layer of surrounding double quotes from `.env` values, so `TARGET_REPOS="frontend=/a,backend=/b"` is equivalent to the unquoted form.
- **Comma is the only separator.** Repo paths must not contain commas.
- **Label whitelist.** Labels accept only `A-Z`, `a-z`, `0-9`, `.`, `_`, and `-`. This catches typos like a stray space inside a label early, with a clear `ConfigError`, rather than producing a registry whose key never matches a real card label at runtime.
- **Duplicate labels rejected.** The same label appearing twice is a `ConfigError`, naming the duplicate.
- **`DEFAULT_REPO` cross-check.** When `DEFAULT_REPO` is set but not a key in `TARGET_REPOS`, parsing fails with `DEFAULT_REPO 'X' is not a key in TARGET_REPOS`. When `DEFAULT_REPO` is set but `TARGET_REPOS` is empty, the error is `DEFAULT_REPO 'X' is set but TARGET_REPOS is empty`. These checks run during the structural parse, before any filesystem access — fix the typo or remove `DEFAULT_REPO`.
- **Git Bash path conversion.** Paths beginning `/c/...`, `/d/...`, etc. are converted to `C:/...`, `D:/...`, etc. on Windows, matching the existing `TARGET_REPO` behavior. Error messages preserve the original raw path when it differs from the converted one (`got: /c/foo -> C:/foo`) so users can see what they typed.

## API

### `Config.target_repos`

```python
config.target_repos: dict[str, str]
```

Resolved registry mapping label → absolute repo path. Empty `{}` when `TARGET_REPOS` is unset. Read after `load_config()` returns to know the effective registry.

### `Config.default_repo`

```python
config.default_repo: str
```

Default label resolved from `DEFAULT_REPO`. Empty `""` when no default was configured. When non-empty, `config.default_repo in config.target_repos` always holds.

### `sortafit.config._parse_target_repos(raw, default_label)`

Internal helper. Performs structural validation only — does not touch the filesystem.

```python
from sortafit.config import _parse_target_repos

repos, default = _parse_target_repos(
    "frontend=/abs/web,backend=/abs/api",
    "frontend",
)
# repos == {"frontend": "/abs/web", "backend": "/abs/api"}
# default == "frontend"
```

**Parameters:**

| Parameter | Type | Description |
|-----------|------|-------------|
| `raw` | `str` | Raw `TARGET_REPOS` string from `.env`. Empty string returns `({}, "")` (or raises if `default_label` is non-empty). |
| `default_label` | `str` | Raw `DEFAULT_REPO` value. Whitespace is stripped. |

**Returns:** `tuple[dict[str, str], str]` — the parsed `(repos, default_label)` pair. Raises `ConfigError` for malformed entries, empty labels, illegal label characters, duplicate labels, empty paths, or a `DEFAULT_REPO` that isn't a key in the registry (or is set with an empty registry).

### `sortafit.config._validate_target_repos(repos)`

Internal helper. Validates that every path in the registry is absolute, exists, and is a git repository. Applies Git Bash → Windows path conversion. Called by `load_config()` only when the registry is non-empty, so single-repo setups never reach this step.

```python
from sortafit.config import _validate_target_repos

validated = _validate_target_repos({"frontend": "/c/Repos/web"})
# validated == {"frontend": "C:/Repos/web"}  on Windows
```

**Returns:** A new dict with the same labels and converted paths. Raises `ConfigError` naming the offending label on validation failure.

### `POST /api/test-repo-connectivity`

Setup wizard endpoint. Runs three git-based checks against a candidate repo path before the user commits the registry to `.env`.

**Request body:**

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `path` | string | (required) | Absolute path to the candidate repository. Validated against the same denylist used at save time. |
| `base_branch` | string | `"main"` | Base branch to verify. Falls back to `"main"` when omitted or empty. |

**Response:**

```json
{
  "success": true,
  "checks": [
    {"name": "path_exists",     "ok": true,  "message": "Directory exists"},
    {"name": "has_remote",      "ok": true,  "message": "origin -> <remote URL>"},
    {"name": "has_base_branch", "ok": true,  "message": "Base branch 'main' is reachable"}
  ]
}
```

| Field | Type | Description |
|-------|------|-------------|
| `success` | boolean | True iff every check passed. |
| `checks` | array | Per-check results. Each entry has `name`, `ok`, and a human-readable `message`. |

**Status codes:**

- `400` — `path` is missing, not absolute, contains a forbidden character, or contains `..`. The body is `{"success": false, "message": "<reason>"}`.
- `200` with `success: false` — validation passed but one or more checks failed (e.g. directory missing, no `origin`, base branch absent). The `checks` array describes which.

The handler short-circuits after `path_exists` fails so the remaining checks aren't reported with duplicate "directory missing" errors.

## Examples

### Two-repo split

```bash
TARGET_REPOS=frontend=/Users/alice/code/web,backend=/Users/alice/code/api
DEFAULT_REPO=frontend
```

Both repos are validated at startup. `--validate` reports `Multi-repo registry: 2 repos (default: frontend)`. Cards are then routed per [Multi-Repo Routing](multi-repo-routing.md).

### Three repos with a shared library

```bash
TARGET_REPOS=web=/abs/web,api=/abs/api,lib=/abs/lib
DEFAULT_REPO=web
```

Cards without an explicit repo hint route to `web`; cards labeled `repo:api` or `repo:lib` route to those.

### Stale registry pointing at missing directories

```bash
TARGET_REPOS=frontend=/no/longer/exists,backend=/also/gone
DEFAULT_REPO=frontend
```

Filesystem validation raises a `ConfigError` naming the first offending label, so startup stops with a clear message. Fix the paths, or comment out `TARGET_REPOS` / `DEFAULT_REPO` to return to single-repo mode against `TARGET_REPO`.

### Structural misconfiguration

```bash
TARGET_REPOS=frontend=/abs/web
DEFAULT_REPO=backend
```

`_parse_target_repos` raises `ConfigError: DEFAULT_REPO 'backend' is not a key in TARGET_REPOS` during the structural parse, before any path is touched — fix the typo or remove `DEFAULT_REPO`.

```bash
TARGET_REPOS=front end=/abs/web
```

Raises `TARGET_REPOS label 'front end' is invalid (allowed characters: A-Z a-z 0-9 . _ -)`. The whitelist catches typos that would otherwise produce a registry whose key never matches a real card label.

## Related Configuration

| Variable | Default | See |
|----------|---------|-----|
| `TARGET_REPO` | (current git root) | Single-repo fallback; always honored. Continues to work unchanged. |
| `MAX_CONCURRENT_CARDS` | `1` | Parallel worker pool size; see [Parallel Card Processing](parallel-card-processing.md). |

## Related Features

- [Multi-Repo Routing](multi-repo-routing.md) — resolves each card to a registry entry via `repo:<label>` labels.
- [Multi-repo Claude Code Context](multi-repo-claude-context.md) — per-repo `CLAUDE.md` and `.claude/settings.local.json` in worktrees.
- [Parallel Card Processing](parallel-card-processing.md) — concurrent processing across cards, including cards routed to different repos.
