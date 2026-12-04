# Multi-Repo Routing

Sorta.Fit can drive work across multiple target repositories from a single instance. When a runner picks up a card, it reads the card's labels, matches a `repo:<name>` label against a configured repo registry, and resolves the card to a specific repo path. Each card runs inside an isolated per-repo worktree on a branch name that includes the resolved repo label, so concurrent work across repos can never collide on shared branch names or worktree paths. Cards without a `repo:` label fall back to a configurable default. Single-repo setups keep working unchanged.

Multi-repo routing is enabled by configuring `TARGET_REPOS`. When it is unset, every card resolves to `TARGET_REPO`, identical to historical single-repo behaviour.

## Overview

The feature has four moving parts:

1. **Config registry** (`TARGET_REPOS`, `DEFAULT_REPO`) — a label → absolute-path map and an optional default key. See [Multi-repo Registry](multi-repo-registry.md) for the parsing/validation details.
2. **Adapter labels** — `BoardAdapter.get_card_labels(issue_key)` returns a card's label names. All three built-in adapters (Jira, Linear, GitHub Issues) implement it.
3. **Resolver** — `resolve_repo_label_and_path(issue_key, adapter, config)` in `sortafit/runner_lib.py` reads the card's labels, matches a `repo:<key>` label against the registry, and returns the resolved `(repo_label, repo_path)` tuple. `resolve_repo_for_card(...)` is the legacy path-only wrapper that falls back to `config.target_repo` when the registry is empty.
4. **Per-repo isolation** — runners build their worktree under `<repo_root>/.worktrees/<ISSUE_KEY>` (inside the resolved target repo) and branch as `claude/<repo_label>/<ISSUE_KEY>-<slug>` (or `claude/<repo_label>/<ISSUE_KEY>-docs-<slug>` for the documenter). Every `git worktree` / `git fetch` / `gh pr …` call is scoped to the resolved repo via `git -C <repo_root>` or `cwd=<repo_root>`. When the registry is empty, the resolver short-circuits and runners fall back to the legacy single-repo branch and worktree conventions.

The four runners that operate on a target repo (`code`, `documenter`, `merge`, `release_notes`) use the resolved repo path per card instead of reading `config.target_repo` directly. `self._repo_root` and `self._repo_label` are assigned per-card inside `process_card` rather than once in `__init__`.

## Configuration

The registry can be configured either by hand (described below) or through the setup wizard's **Multi-Repo** step. The wizard validates labels and exposes a per-row "Test connectivity" button — see [Multi-Repo Registry → Setup Wizard](multi-repo-registry.md#setup-wizard).

Add the registry to your `.env`:

```bash
# Comma-separated list of label=path pairs. Paths must be absolute and
# point at git repositories.
TARGET_REPOS="frontend=/abs/path/to/frontend,backend=/abs/path/to/backend,shared=/abs/path/to/shared-lib"

# Optional. Registry key to use when a card has no repo: label. Must
# be one of the keys in TARGET_REPOS.
DEFAULT_REPO=frontend

# Single-repo fallback. Always required. Used when TARGET_REPOS is
# empty (single-repo mode), or when no repo: label is present and no
# DEFAULT_REPO is configured.
TARGET_REPO=/abs/path/to/frontend
```

### Validation

`TARGET_REPOS` is validated at startup:

- Each entry must match `label=path`. Empty labels, malformed entries, and duplicate labels are rejected with a clear `ConfigError`.
- Labels accept characters `A-Z a-z 0-9 . _ -`.
- `DEFAULT_REPO`, when set, must be a key in `TARGET_REPOS`. `DEFAULT_REPO` without `TARGET_REPOS` is rejected.
- At the end of `load_config()`, each path is resolved (Git-Bash → Windows conversion, where applicable), checked for absoluteness, existence, and confirmed to be a git repository.
- Once paths are validated, `_validate_base_branch_in_repos` confirms `GIT_BASE_BRANCH` exists in every registered repo. The branch is accepted if either `git rev-parse --verify <branch>` or `git rev-parse --verify origin/<branch>` succeeds, so a repo whose base branch only exists on the remote (no local checkout yet) does not falsely fail. Every offending repo is collected into a single `ConfigError` listing each `label (path)` so misconfigurations can be fixed in one pass instead of one repo at a time.

Path and base-branch validation only run when `TARGET_REPOS` is non-empty; single-repo deployments are unchanged.

## Labelling Cards

Add a `repo:<key>` label to a card to route it to a specific repository. The key matches an entry in `TARGET_REPOS` case-insensitively — `repo:Frontend`, `repo:frontend`, and `repo:FRONTEND` all route to the `frontend` registry entry.

| Card has… | Resolved repo |
|-----------|---------------|
| `repo:frontend` and `frontend=/abs/path` is in registry | `/abs/path` |
| `repo:unknown` (key not in registry) | Falls back to `DEFAULT_REPO` (or `TARGET_REPO` if `DEFAULT_REPO` is unset). Logs a warning. |
| Two or more `repo:` labels (e.g. `repo:frontend` and `repo:backend`) | The **first** label in label order wins. Logs a warning. |
| No `repo:` label, `DEFAULT_REPO=frontend` | Path mapped by `frontend` |
| No `repo:` label, no `DEFAULT_REPO` | `config.target_repo` |
| Adapter raises while fetching labels | `config.target_repo`. Logs a warning. |
| `TARGET_REPOS` is empty (single-repo mode) | `config.target_repo` (the resolver short-circuits before calling the adapter — no API hit). |

### Label Conventions

- The prefix `repo:` is matched case-insensitively (`Repo:`, `REPO:`, `repo:` are all accepted).
- The key after the prefix is also matched case-insensitively against the registry.
- Empty values (`repo:` with nothing after the colon) are ignored.
- Non-string label values returned by an adapter are skipped defensively.

### Adapter Behaviour

`BoardAdapter.get_card_labels(issue_key) -> list[str]` is required on every adapter and returns the card's label names. All three built-in adapters return `[]` rather than `None` when the card has no labels.

| Adapter | Source | Notes |
|---------|--------|-------|
| Jira | `GET issue/{key}?fields=labels` → `fields.labels` | Returned values are coerced to `str`. |
| Linear | GraphQL `labels { nodes { name } }` | Filters out nodes missing `name`. |
| GitHub Issues | `GET /repos/{repo}/issues/{n}` → `data["labels"]` | Handles both dict-shaped (`{"name": "..."}`) and string-shaped label entries. |

## Per-Card Repo Resolution in Runners

Every runner that touches a target repo resolves both `self._repo_root` and `self._repo_label` inside `process_card`, not in `__init__`:

```python
self._repo_label, self._repo_root = resolve_repo_label_and_path(
    issue_key, self.adapter, self.config,
)
```

Downstream `git -C self._repo_root …` and `subprocess.run(..., cwd=self._repo_root)` calls then operate on the resolved repo. This applies to:

- **`code` runner** — fetch, branch creation, worktree setup, diff/log commands, `gh pr create`, `gh pr edit`, `gh pr list --head`, conflict resolution.
- **`documenter` runner** — same as `code`, including `gh pr create` for the docs PR.
- **`merge` runner** — `gh pr list` for retargeting child PRs after a merge. PR-URL-based commands (`gh pr merge URL`, `gh pr view URL`, `gh pr edit URL --base …`) correctly omit `cwd` because `gh` resolves the repo from the URL.
- **`release_notes`** — Standalone (no card to label-route against). Accepts an optional `repo_path` parameter; when omitted, falls back to `config.target_repo`. Multi-repo callers must pass the target repo explicitly.

### Per-Repo Worktrees

The `code` and `documenter` runners build the per-card worktree **under the resolved target repo** (so Claude and its tooling run from the target, not sorta.fit). The base `.worktrees/` is added to that repo's `.git/info/exclude` so it never pollutes the target's `git status`:

| Mode | Worktree path |
|------|---------------|
| Multi-repo (`repo_label = "frontend"`) | `<frontend_repo>/.worktrees/<ISSUE_KEY>` |
| Single-repo (`repo_label = ""`) | `<target_repo>/.worktrees/<ISSUE_KEY>` |

Because the resolved repo root already scopes the path, no `<repo_label>` segment is needed for uniqueness; the label stays in the branch name so two repos never collide on a shared remote branch.

`setup_worktree` is invoked with the per-repo `worktree_dir` and the resolved `repo_root`, and `_remove_worktree` runs `git -C self._repo_root worktree remove …` so cleanup never crosses repo boundaries. Two cards routed to different repos can therefore process in parallel without colliding on a shared `.worktrees/<ISSUE_KEY>` path.

After the main batch loop, `CodeRunner.run()` and `DocumenterRunner.run()` walk every per-repo subdirectory under `.worktrees/`, removing each that ended up empty, then dropping the parent `.worktrees/` if it is empty. Operators never see stale shells from repos that finished their cards.

### Per-Repo Branch Names

Branch names include the resolved repo label so concurrent work on the same card key in two repos can never reuse the same branch on the remote:

| Runner | Multi-repo (`repo_label = "frontend"`) | Single-repo (legacy) |
|--------|----------------------------------------|----------------------|
| `code` | `claude/frontend/PROJ-123-add-checkout` | `claude/PROJ-123-add-checkout` |
| `documenter` | `claude/frontend/PROJ-123-docs-add-checkout` | `claude/PROJ-123-docs-add-checkout` |

Slashes are valid characters in git refs and do not change the protected-branch check. `setup_worktree` rejects branch names that exactly match `main`, `master`, `dev`, or `develop`; a prefixed name like `claude/frontend/main` does **not** match any protected name and is accepted normally. Bare `main` (or any of the other three) is still rejected as before.

When `repo_label` is empty (single-repo mode), the legacy `claude/<ISSUE_KEY>-<slug>` and `claude/<ISSUE_KEY>-docs-<slug>` patterns are emitted unchanged so existing deployments are byte-identical to pre-multi-repo behaviour.

### Per-Card Fetch Placement

In the `code` and `documenter` runners, `git fetch origin <base>` runs **inside `process_card`** after the dependency-gate checks, against the resolved `self._repo_root`. Three consequences:

- Cards skipped by dep gates do not pay for a fetch.
- The fetch always targets the resolved repo, so newly-routed repos see a fresh `origin/<base>` before `setup_worktree` branches off.
- A fetch failure on one repo only fails that card. Cards routed to other repos in the same cycle are unaffected — there is no shared pre-loop fetch that could abort the runner against unrelated repos.

### Dependency Chain Resolution

`resolve_chain_base(issue_key, adapter, config, repo_root, repo_label="")` and `resolve_dependency_branch(issue_key, adapter, config, repo_root=…, repo_label="")` (in `sortafit/deps.py`) accept the per-card resolved repo and label and use them for both the gh search and the cwd. The PR search prefix becomes `claude/<repo_label>/<dep_key>-` so dependency PRs from a different repo's branches are never picked up; gh and `git ls-remote` are run against the resolved repo. Both parameters default to single-repo behaviour (`config.target_repo` and the legacy `claude/<dep_key>-` pattern), so dependency chaining continues to work as before in single-repo mode.

Dependency chains are still single-repo only — a card in `frontend` chains to a `frontend` dependency PR; cross-repo dependencies are not detected.

## API

### `resolve_repo_label_and_path(issue_key, adapter, config) -> tuple[str, str]`

Located in `sortafit/runner_lib.py`. Resolves a card to a `(repo_label, repo_path)` pair. The label is the registry key the card matched (e.g., `"frontend"`) and is used by callers to disambiguate worktree directories (`.worktrees/<label>/<ISSUE_KEY>`) and branch names (`claude/<label>/<ISSUE_KEY>-<slug>`).

**Parameters:**

| Parameter | Type | Description |
|-----------|------|-------------|
| `issue_key` | `str` | The card's human-readable key (e.g., `PROJ-123`). |
| `adapter` | `BoardAdapter` | The active board adapter. |
| `config` | `Config` | Loaded configuration with `target_repos`, `default_repo`, and `target_repo`. |

**Returns:** A `(label, path)` tuple. When the registry is empty (single-repo mode), returns `("", config.target_repo)` so callers naturally emit legacy branch and worktree paths without a repo segment.

**Behaviour:**

1. If `config.target_repos` is empty, returns `("", config.target_repo)` immediately (no adapter call).
2. Otherwise, calls `adapter.get_card_labels(issue_key)`. On exception, logs a warning and falls back to `("", config.target_repo)` via the default-repo path.
3. Filters labels to those starting with `repo:` (case-insensitive). Drops empty keys and non-strings.
4. If multiple `repo:` labels are present, logs a warning and uses the first.
5. If the first key resolves to a registry entry (case-insensitive lookup), returns the canonical label and path from the registry. The case-insensitive match preserves the original casing the operator used in `TARGET_REPOS`, so downstream branch and worktree segments match what was configured.
6. Otherwise (unknown key), logs a warning and falls through to `default_repo`.
7. If `default_repo` is set and resolves, returns its `(label, path)`. If `default_repo` is set but **not** in the registry, logs a warning.
8. If nothing else applies, returns `("", config.target_repo)`.

### `resolve_repo_for_card(issue_key, adapter, config) -> str`

Path-only wrapper around `resolve_repo_label_and_path` for callers that don't need the label segment. Equivalent to `resolve_repo_label_and_path(...)[1]`. Use this when you only need the resolved repo root (e.g. for git operations) and not the label.

### `BoardAdapter.get_card_labels(issue_key) -> list[str]`

Abstract method on `sortafit/adapters/base.py`. All three built-in adapters implement it. Returns `[]` for cards with no labels or when the labels field is missing/null.

### `Config` Fields

```python
config.target_repos   # dict[str, str] — label -> absolute path
config.default_repo   # str — registry key used when no repo: label is present
config.target_repo    # str — single-repo fallback, always required
```

`target_repos` is populated by `_parse_target_repos` during `load_config` and then validated by `_validate_target_repos` once the `Config` has been built.

### `sortafit.config._validate_base_branch_in_repos(repos, base_branch)`

Internal helper called by `load_config` after `_validate_target_repos` when the multi-repo registry is non-empty. For each `(label, path)` in `repos`, runs:

```
git -C <path> rev-parse --verify <base_branch>
git -C <path> rev-parse --verify origin/<base_branch>
```

The branch is accepted if either succeeds. Repos where neither succeeds are collected and reported in a single `ConfigError`:

```
Base branch 'main' not found in: backend (/abs/path/api), shared (/abs/path/lib).
Ensure the branch (or origin/main) exists in every TARGET_REPOS entry.
```

A no-op when the registry is empty, so single-repo deployments incur no additional git calls at startup.

### `resolve_chain_base(issue_key, adapter, config, repo_root, repo_label="")`

Located in `sortafit/runner_lib.py`. Forwards `repo_root` and `repo_label` to `resolve_dependency_branch` so the dependency search uses the per-card repo and the repo-segmented branch prefix. Empty `repo_label` keeps the legacy `claude/<dep_key>-` search prefix and `config.target_repo` cwd.

### `resolve_dependency_branch(issue_key, adapter, config, repo_root=None, repo_label="")`

Located in `sortafit/deps.py`. Builds a `gh pr list --search head:claude/<repo_label>/<dep_key>-` query when `repo_label` is non-empty, and runs both gh and the `git ls-remote --heads` verification with `cwd=repo_root` (defaulting to `config.target_repo`). Returns the dependency branch name or `None`.

## Examples

### Multi-Repo Setup

```bash
# .env
TARGET_REPO=/abs/path/to/frontend
TARGET_REPOS="frontend=/abs/path/to/frontend,backend=/abs/path/to/backend,shared=/abs/path/to/shared-lib"
DEFAULT_REPO=frontend
```

Add labels to your cards. Each card runs in its own repo's worktree subtree on a repo-prefixed branch:

| Card | Labels | Repo path | Worktree | Branch (code runner) |
|------|--------|-----------|----------|----------------------|
| PROJ-101 | `repo:frontend` | `/abs/path/to/frontend` | `/abs/path/to/frontend/.worktrees/PROJ-101` | `claude/frontend/PROJ-101-<slug>` |
| PROJ-102 | `repo:backend` | `/abs/path/to/backend` | `/abs/path/to/backend/.worktrees/PROJ-102` | `claude/backend/PROJ-102-<slug>` |
| PROJ-103 | `repo:shared` | `/abs/path/to/shared-lib` | `/abs/path/to/shared-lib/.worktrees/PROJ-103` | `claude/shared/PROJ-103-<slug>` |
| PROJ-104 | (no `repo:` label) | `/abs/path/to/frontend` (via `DEFAULT_REPO=frontend`) | `/abs/path/to/frontend/.worktrees/PROJ-104` | `claude/frontend/PROJ-104-<slug>` |
| PROJ-105 | `repo:legacy` (not in registry) | `/abs/path/to/frontend` (fallback) | `/abs/path/to/frontend/.worktrees/PROJ-105` | `claude/frontend/PROJ-105-<slug>` (logs a warning about the unknown key) |

The documenter runner uses `claude/<label>/<ISSUE_KEY>-docs-<slug>` and writes its branches into the same target repo's worktree subtree.

### Single-Repo Setup (No Change)

```bash
# .env
TARGET_REPO=/abs/path/to/repo
# TARGET_REPOS unset, DEFAULT_REPO unset
```

`resolve_repo_label_and_path` short-circuits on the empty registry and returns `("", config.target_repo)` for every card. Adapters never get a `get_card_labels` call. Branch names stay as `claude/<ISSUE_KEY>-<slug>` and worktrees are created under `<target_repo>/.worktrees/<ISSUE_KEY>`. Base-branch validation against multiple repos is also skipped.

### Multi-Repo Release Notes

`release_notes` runs standalone (CLI invocation, not inside the polling loop), so it has no card to label-route against. Pass the target repo explicitly:

```python
from sortafit.runners.release_notes import release_notes

release_notes(
    since="v1.2.0",
    repo_path="/abs/path/to/backend",
    config=config,
)
```

When `repo_path` is omitted, falls back to `config.target_repo`.

## Safety Notes

- All affected runners pass `self._repo_root` (the resolved path) as either `git -C <path>` or `cwd=<path>` to every git/`gh` invocation. There are no bare `git` calls and no lingering reads of `config.target_repo` after resolution.
- Worktrees live under `<repo_root>/.worktrees/<ISSUE_KEY>` inside each resolved target repo (added to that repo's `.git/info/exclude`). Two cards routed to different repos land under different repo roots, so they cannot reuse or stomp each other's worktree paths.
- Branch names follow `claude/<repo_label>/<ISSUE_KEY>-<slug>` (code) or `claude/<repo_label>/<ISSUE_KEY>-docs-<slug>` (documenter) in multi-repo mode, and the legacy `claude/<ISSUE_KEY>-<slug>` / `claude/<ISSUE_KEY>-docs-<slug>` patterns in single-repo mode.
- Protected branches (`main`, `master`, `dev`, `develop`) are still rejected by `setup_worktree`. The check is an exact match on the full branch name, so a prefixed branch like `claude/frontend/main` is allowed while a bare `main` is not.
- Per-card fetches isolate failure: a failed `git fetch origin <base>` for one card does not abort runners against unrelated repos in the same cycle.

## Related Features

- [Board Adapters](board-adapters.md) — the `BoardAdapter` interface that exposes `get_card_labels`.
- [Dependency Detection](dependency-detection.md) — `resolve_dependency_branch` accepts a per-card `repo_root` so chains resolve against the correct repository.
- [Merge Runner](merge-runner.md) — uses the resolved repo for child-PR retargeting after a merge.
