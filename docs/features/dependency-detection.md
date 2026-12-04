# Dependency Detection & Branch Chaining

## Overview

Dependency detection prevents runners from starting work on cards whose prerequisites are still in-flight. When enabled, each card's issue links, parent/subtask relationships, and label-based dependency signals are checked before processing. Blocked cards are skipped with a log message and optional board comment, then retried on the next polling cycle.

**Branch chaining** extends dependency detection by letting child cards branch off a dependency's in-progress PR branch instead of `GIT_BASE_BRANCH`. This gives the child immediate access to the parent's changes and creates a stacked-PR workflow. When the parent PR merges, the merge runner automatically retargets the child PR to `GIT_BASE_BRANCH`.

```
Card picked up  -->  resolve_chain_base  -->  chain branch found?
                                                  |
                                            yes: branch off dep's PR branch
                                            no:  check_dependencies  -->  blocked?
                                                                           |
                                                                     yes: skip + log
                                                                     no:  proceed (branch from GIT_BASE_BRANCH)
```

Both features are **opt-in** — dependency detection defaults to `DEPS_CHECK_ENABLED=false` and branch chaining defaults to `DEPS_CHAIN_ENABLED=false`. Neither affects existing workflows until explicitly enabled.

## Usage

### Enabling Dependency Detection

Set these variables in `.env`:

```bash
# Enable the feature
DEPS_CHECK_ENABLED=true

# Status IDs that count as "done" (comma-separated)
# Cards blocking others are only unblocked when the blocker reaches one of these statuses
DEPS_DONE_STATUSES=10037,10038
```

If `DEPS_DONE_STATUSES` is missing or blank (the setup wizard writes `DEPS_DONE_STATUSES=` when you leave it empty), it falls back to the `RUNNER_MERGE_TO` value. If neither is configured, all dependencies are treated as blocking — a startup warning naming `DEPS_DONE_STATUSES` is logged when `DEPS_CHECK_ENABLED=true` and this misconfiguration is detected.

If the board API fails while reading a card's links, a warning (`Could not read dependency links for <KEY>: ...`) is logged and the card is treated as unblocked for that cycle — the check runs again next cycle.

### Enabling Branch Chaining

Branch chaining requires dependency detection to be enabled first:

```bash
DEPS_CHECK_ENABLED=true
DEPS_CHAIN_ENABLED=true
```

When both are enabled and a card's blocking dependencies all have open PRs, the code and documenter runners branch off the most recently updated dependency's PR branch instead of `GIT_BASE_BRANCH`. The child PR targets the dependency branch, creating a stacked chain.

### Re-running the Setup Wizard

After enabling dependency detection, run the setup wizard to discover your board's status IDs and configure `DEPS_DONE_STATUSES` with the correct values for your "Done" lanes.

### Configuration Variables

All configuration is set in `.env`.

| Variable | Default | Description |
|----------|---------|-------------|
| `DEPS_CHECK_ENABLED` | `false` | Master toggle. Set to `true` to enable dependency checking |
| `DEPS_CHAIN_ENABLED` | `false` | Enable branch chaining. When `true` and a dependency has an open PR, runners branch off the dependency's branch instead of `GIT_BASE_BRANCH`. Requires `DEPS_CHECK_ENABLED=true` |
| `DEPS_DONE_STATUSES` | (falls back to `RUNNER_MERGE_TO` when missing or blank) | Comma-separated status IDs considered "resolved". A blocking card must be in one of these statuses to be considered done |
| `DEPS_COMMENT_MODE` | `first` | How to comment on blocked cards: `first` (only on first detection), `always` (every cycle), or `never` |
| `DEPS_CHECK_PARENTS` | `false` | Whether parent links (e.g., epic to story) are treated as blocking. See [Parent Links](#parent-links) |

### Which Runners Check Dependencies

The **code** and **architect** runners check dependencies before processing each card. Other runners (refine, review, triage, bounce, merge, release_notes) do not — they either operate on cards that haven't reached the implementation stage or handle post-implementation workflow.

The **documenter** runner supports branch chaining — when chaining is enabled and a dependency has an open PR, the documenter branches off the dependency's branch, giving it access to the parent's code changes for generating documentation.

The **merge** runner participates in the chaining lifecycle by retargeting child PRs after a dependency PR merges (see [Retargeting After Merge](#retargeting-after-merge)).

The dependency check runs after fetching the card's key and title but **before** fetching the description and comments, so blocked cards avoid unnecessary API calls.

## How It Works

### Dependency Sources

The system detects dependencies from three sources on each card:

**1. Issue Links (Jira "Blocks" / "Depends" links)**

Jira issue links with type names containing "block" or "depend" are checked. Only **inward** links are treated as blockers — meaning the linked card is blocking the current card. Outward links (cards that the current card blocks) are ignored.

```
TEST-5  --blocks-->  TEST-10
         (inward)

TEST-10 is blocked by TEST-5
```

**2. Parent / Subtask Relationships**

- **Parent links** are checked only when `DEPS_CHECK_PARENTS=true`. Most Jira workflows keep epics "In Progress" until all children are done, so parent blocking is opt-in to avoid unintended deadlocks.
- **Subtask links** are always skipped — a card is not blocked by its own subtasks.

**3. Label-Based Dependencies**

When explicit issue links are absent, Jira labels can signal dependencies:

- `depends-on:PROJ-99` — treated as a dependency on card PROJ-99
- `blocked` — treated as a generic blocker (no specific linked card)

Label-based dependencies with a linked key (e.g., `depends-on:PROJ-99`) trigger a follow-up API call to check the linked card's status. If the status lookup fails, the dependency is treated as blocking (fail-safe).

### Resolution Logic

A dependency is considered **resolved** (not blocking) when:

- The linked card's status ID appears in the `DEPS_DONE_STATUSES` list
- The link is a cross-project reference (different project key) — these are treated as unblocked with a warning log, since cross-project status resolution requires separate API configuration

A dependency is considered **blocking** when:

- The linked card is in a status that is not in the done list
- The linked card's status cannot be determined (fail-safe: treat as blocking)
- A `blocked` label is present with no linked card

### Branch Chaining

When `DEPS_CHAIN_ENABLED=true`, cards with blocking dependencies can proceed if **all** of their standard blocking dependencies have open PRs. Instead of branching from `GIT_BASE_BRANCH`, the child card branches off the dependency's PR branch.

**How resolution works:**

1. `resolve_dependency_branch()` retrieves the card's dependency links
2. For each blocking dependency, it searches for open PRs whose branch matches `claude/{DEP_KEY}-*` using `gh pr list`
3. If **every** blocking dependency has an open PR, the most recently updated branch is selected
4. The branch is verified on the remote via `git ls-remote` — if it no longer exists, the system falls back to `GIT_BASE_BRANCH`
5. If **any** blocking dependency lacks an open PR, chaining does not apply — the card remains blocked

**Two-layer dependency check:**

When chaining resolves a branch, the runner still checks for label-based blockers separately using `has_label_blockers()`. This is because `_iter_blocking_deps()` (used by chaining) intentionally skips label-type links — labels represent a different kind of dependency (manual blocking signals, `depends-on:` references) that branch chaining cannot resolve.

```
resolve_chain_base()  -->  branch found?
                              |
                        yes: check label blockers only
                              |
                              label blocked? --> skip card
                              clear?         --> proceed with chain branch
                        no:  full dependency check (all types)
                              |
                              blocked? --> skip card
                              clear?   --> proceed with GIT_BASE_BRANCH
```

**What the runners do when chaining is active:**

- **Branch creation:** `setup_worktree()` receives `base_ref=origin/{dep_branch}` and creates the card's branch from there instead of `origin/{GIT_BASE_BRANCH}`
- **PR creation:** The child PR is opened with `--base {dep_branch}` instead of `--base {GIT_BASE_BRANCH}`, creating a stacked PR that targets the dependency's branch
- **Template variable:** `BASE_BRANCH` in the prompt template reflects the actual base (the dependency branch), so Claude knows the correct branch context
- **Commit count:** The `git log` check for empty branches uses the dependency branch as the base ref, not `GIT_BASE_BRANCH`

**Board comments:**

A comment is posted on the child card when chaining activates:

> Sorta.Fit: branched off claude/PARENT-123-feature — dependency chain active

This comment is deduplicated — if the card is retried and `resolve_chain_base()` runs again, it checks for an existing "dependency chain active" comment before posting.

**Multiple dependencies:**

If a card has multiple blocking dependencies with open PRs, the system picks the most recently updated dependency branch. A warning is logged:

> Multiple dependency branches found for TEST-5. Using most recent: claude/TEST-2-feature

If a card has multiple dependencies and **any** of them lacks an open PR, the entire card remains blocked — chaining is all-or-nothing.

**Chain depth:**

Chains of depth greater than 2 are supported naturally. If card C depends on B and B depends on A, then C branches off B's branch (which itself was branched off A's branch). Each level resolves only its direct dependencies.

### Retargeting After Merge

When the merge runner merges a PR and `DEPS_CHAIN_ENABLED=true`, it automatically retargets any child PRs that were based on the merged branch:

1. After merging, the runner retrieves the merged PR's head branch name
2. It searches for open PRs that target the merged branch (`gh pr list --base {merged_branch}`)
3. For each child PR found, it retargets the PR to `GIT_BASE_BRANCH` (`gh pr edit {url} --base {GIT_BASE_BRANCH}`)
4. A board comment is posted on the child card:

> Sorta.Fit: PR retargeted to dev after dependency merged. A rebase onto dev may be beneficial.

5. A `dep_chain_retargeted` event is logged

Retarget failures are non-fatal — they are logged as warnings but do not prevent the parent card from transitioning to Done.

**Unstarted child cards:** If a dependency PR merges before the child card starts (the child is still in the code runner's source lane), no retarget is needed. When the child card is eventually picked up, `resolve_dependency_branch()` finds no open PR on the dependency (since it's been merged and its changes are now in `GIT_BASE_BRANCH`), returns `None`, and the child branches from `GIT_BASE_BRANCH` normally.

### Board Comments

Based on `DEPS_COMMENT_MODE`, the system posts comments to blocked cards:

| Mode | Behavior |
|------|----------|
| `first` | Posts a "blocked by" comment only on first detection. Checks existing comments for `Sorta.Fit: blocked by` before posting to avoid duplicates |
| `always` | Posts a comment every time the card is found to be blocked |
| `never` | No comments are posted |

When a previously-blocked card becomes unblocked, a "dependencies resolved" comment is posted (unless `DEPS_COMMENT_MODE=never`). This comment is also deduplicated — it is only posted once.

Branch chaining adds two additional comment types (always deduplicated, not affected by `DEPS_COMMENT_MODE`):

| Comment | When |
|---------|------|
| `Sorta.Fit: branched off {branch} — dependency chain active` | Child card branches off a dependency's PR branch |
| `Sorta.Fit: PR retargeted to {base} after dependency merged` | Merge runner retargets a child PR after the parent merges |

### Event Logging

Dependency events are logged through the structured event system (see [Event Logging](event-logging.md)):

| Event | Data Fields | Description |
|-------|-------------|-------------|
| `dep_blocked` | `card_key`, `blocked_by`, `blocker_status`, `blocker_status_id` | Emitted for each blocking dependency found |
| `dep_resolved` | `card_key` | Emitted when a previously-blocked card is now clear |
| `dep_chain_branched` | `card_key`, `dep_branch` | Emitted when a child card branches off a dependency's PR branch |
| `dep_chain_retargeted` | `child_pr`, `old_base`, `new_base` | Emitted when a child PR is retargeted after the dependency merges |

Events appear in `.sorta/events.jsonl` alongside other runner events, correlated by `CYCLE_ID`.

## API

### `sortafit/deps.py`

The dependency detection module. Imported by runners and the shared runner library.

#### `check_dependencies(issue_key, adapter, config) -> bool`

The primary entry point for runners. Checks whether a card should be skipped due to unresolved dependencies.

- **Returns `True`** if the card is blocked (runner should skip)
- **Returns `False`** if the card is clear to proceed
- Respects `DEPS_CHECK_ENABLED` — returns `False` immediately if disabled
- Manages board comments based on `DEPS_COMMENT_MODE`
- Posts a "resolved" comment when a previously-blocked card becomes unblocked

```python
if self._check_dependencies(issue_key):
    log_info(f"Skipping {issue_key}: blocked by unresolved dependencies.")
    return "skipped"
```

#### `is_card_blocked(issue_key, adapter, config) -> tuple[bool, str]`

Lower-level function that checks dependency links for a single card.

- Returns `(True, blockers_description)` if blocked
- Returns `(False, "")` if not blocked
- Does not check `DEPS_CHECK_ENABLED` — that is handled by `check_dependencies`
- Does not manage comments

#### `resolve_dependency_branch(issue_key, adapter, config) -> str | None`

Resolves a dependency branch for branch chaining. When chaining is enabled and **all** of a card's blocking dependencies have open PRs, returns the most recently updated dependency's branch name.

- Returns the branch name (e.g., `claude/TEST-1-feature`) or `None`
- Returns `None` if `deps_chain_enabled` or `deps_check_enabled` is `False`
- Returns `None` if any blocking dependency lacks an open PR (all-or-nothing)
- Verifies the branch exists on remote via `git ls-remote`
- Logs a `dep_chain_branched` event on success
- Logs a warning if multiple dependency branches are found

#### `has_label_blockers(issue_key, adapter, config) -> bool`

Checks specifically for label-based blocking dependencies. Used by runners after `resolve_chain_base()` returns a branch, since label blockers are not covered by branch chaining.

- Returns `True` if any unresolved label-based blocker is found
- Returns `False` if no label blockers exist or all are resolved

#### `_iter_blocking_deps(links_text, config, issue_key) -> list[tuple]`

Internal helper that extracts standard blocking dependencies from link text. Shared by both `is_card_blocked()` and `resolve_dependency_branch()` to avoid duplicating link-parsing logic.

Applies all standard filters: direction, type (skips labels and subtasks), cross-project, and done-status checks. Returns a list of `(linked_key, linked_status, linked_status_id, link_type)` tuples.

#### `build_dependency_graph(keys, adapter, config) -> list[str]`

Builds a dependency graph for one or more cards. Returns one line per dependency link:

```
CARD_KEY|DEP_KEY|TYPE|DEP_STATUS_NAME|DEP_STATUS_ID
```

Tracks visited keys to detect and skip circular dependencies. Currently used for reporting/dashboard purposes — not called by runners.

#### `parse_done_statuses(config) -> list[str]`

Parses `config.deps_done_statuses` into a list of status IDs, trimming whitespace. The `RUNNER_MERGE_TO` fallback for a missing or blank `DEPS_DONE_STATUSES` is applied earlier, by `load_config()`.

#### `is_status_done(status_id, config) -> bool`

Checks if a status ID is in the done list (`DEPS_DONE_STATUSES`). Returns `True` if done, `False` otherwise.

### `sortafit/runner_lib.py`

#### `resolve_chain_base(issue_key, adapter, config, repo_root) -> str | None`

High-level helper that resolves a dependency branch, fetches it from the remote, and posts a board comment. This is the function runners call directly.

- Returns the dependency branch name on success, `None` if no chaining should occur
- Fetches the branch from remote (`git fetch origin {branch}`)
- Posts a deduplicated "dependency chain active" comment on the card
- Falls back to `None` (no chaining) if the fetch fails

Callers derive three values from the returned branch:

```python
chain_branch = resolve_chain_base(issue_key, adapter, config, repo_root)

effective_base = chain_branch or config.git_base_branch  # for template variable
pr_base = chain_branch or config.git_base_branch         # for --base in PR creation
base_ref = f"origin/{chain_branch}" if chain_branch else None  # for setup_worktree()
```

#### `setup_worktree(issue_key, branch_name, repo_root, worktree_dir, config, base_ref=None) -> str | None`

Sets up a git worktree for a card. The optional `base_ref` parameter controls which ref the branch is created from.

- When `base_ref` is `None` (default), creates the branch from `origin/{GIT_BASE_BRANCH}` — preserving existing behavior
- When `base_ref` is provided (e.g., `origin/claude/PARENT-123-feature`), creates the branch from that ref — enabling branch chaining

### Adapter Interface: `get_card_links(issue_key)`

Returns structured link data for a card. Each adapter implements this method.

**Output format** — one pipe-delimited line per link:

```
TYPE|DIRECTION|LINKED_KEY|LINKED_STATUS_NAME|LINKED_STATUS_ID
```

| Field | Values | Description |
|-------|--------|-------------|
| `TYPE` | `blocks`, `parent`, `subtask`, `label` | The relationship type |
| `DIRECTION` | `inward`, `outward` | Whether the link points to or from the card |
| `LINKED_KEY` | e.g., `PROJ-42` | The linked issue's key (may be empty for `blocked` labels) |
| `LINKED_STATUS_NAME` | e.g., `In Progress` | Human-readable status of the linked issue |
| `LINKED_STATUS_ID` | e.g., `10000` | Numeric status ID of the linked issue (may be empty for labels) |

### Adapter Interface: `get_card_status(issue_key)`

Returns the current status of a card. Used by `is_card_blocked` to resolve label-based dependency statuses.

**Output format:** `STATUS_NAME|STATUS_ID` (e.g., `In Progress|10000`)

## Examples

### Basic Dependency Detection

Enable dependency detection with a single "Done" status:

```bash
DEPS_CHECK_ENABLED=true
DEPS_DONE_STATUSES=10037
```

### Multiple Done Statuses

If your workflow has several terminal states (e.g., Done, Closed, Released):

```bash
DEPS_DONE_STATUSES=10037,10038,10042
```

### Fallback to Merge Runner's Target

If you use the merge runner and don't want to duplicate configuration:

```bash
RUNNER_MERGE_TO=10037
DEPS_DONE_STATUSES=   # blank (or absent) — automatically uses RUNNER_MERGE_TO
```

### Silent Mode (No Board Comments)

Skip cards quietly without posting comments:

```bash
DEPS_COMMENT_MODE=never
```

### Enable Parent Blocking

If your workflow requires parent cards (epics) to be done before children are processed:

```bash
DEPS_CHECK_PARENTS=true
```

Be aware that in most Jira workflows, epics stay "In Progress" until all children finish. Enabling this without careful status configuration can create deadlocks where children wait for the epic, and the epic waits for the children.

### Enable Branch Chaining

Enable stacked PRs for dependent cards:

```bash
DEPS_CHECK_ENABLED=true
DEPS_CHAIN_ENABLED=true
DEPS_DONE_STATUSES=10037
```

With this configuration, when card TEST-5 depends on TEST-3 and TEST-3 has an open PR on branch `claude/TEST-3-api-redesign`:

1. The code runner picks up TEST-5
2. `resolve_chain_base()` finds TEST-3's open PR and resolves its branch
3. TEST-5 is branched from `origin/claude/TEST-3-api-redesign` instead of `origin/dev`
4. TEST-5's PR is opened targeting `claude/TEST-3-api-redesign` (not `dev`)
5. A comment is posted: "branched off claude/TEST-3-api-redesign — dependency chain active"

When TEST-3's PR is later merged:

6. The merge runner retargets TEST-5's PR from `claude/TEST-3-api-redesign` to `dev`
7. A comment is posted on TEST-5: "PR retargeted to dev after dependency merged"

### Chain of Three Cards

For a chain A → B → C where C depends on B and B depends on A:

```
A (PR open on claude/A-123-feature)
  └── B branches off A's branch, PR targets claude/A-123-feature
        └── C branches off B's branch, PR targets claude/B-456-widget
```

When A merges → B's PR is retargeted to `dev`. When B merges → C's PR is retargeted to `dev`.

### Typical Event Log Output

When a card is blocked, events appear in `.sorta/events.jsonl`:

```json
{"timestamp":"2026-04-09T14:00:01.000Z","event":"dep_blocked","runner":"code","cycle_id":"abc-123","data":{"card_key":"SF-18","blocked_by":"SF-17","blocker_status":"In Progress","blocker_status_id":"10001"}}
```

When a card chains off a dependency's branch:

```json
{"timestamp":"2026-04-09T14:00:02.000Z","event":"dep_chain_branched","runner":"code","cycle_id":"abc-123","data":{"card_key":"SF-18","dep_branch":"claude/SF-17-api-redesign"}}
```

When the dependency merges and the child PR is retargeted:

```json
{"timestamp":"2026-04-09T15:00:01.000Z","event":"dep_chain_retargeted","runner":"merge","cycle_id":"abc-456","data":{"child_pr":"https://github.com/org/repo/pull/7","old_base":"claude/SF-17-api-redesign","new_base":"dev"}}
```

## Known Limitations

- **Cross-project dependencies** are treated as unblocked with a warning. Checking status across Jira projects would require additional API configuration that is not yet supported.
- **Label-based dependencies** (`depends-on:KEY`) trigger a status lookup for same-project keys. If the API call fails, the dependency is treated as blocking until the lookup succeeds.
- **Link type filtering** only matches Jira link types containing "block" or "depend" in their name. Custom link types with different names (e.g., "Required by", "Precedes") are not detected.
- **Circular dependencies** are detected and skipped by `build_dependency_graph` (with a warning log), but `is_card_blocked` only checks direct (one-level-deep) dependencies — it does not traverse the full dependency chain. Branch chaining also only resolves direct dependencies.
- **Branch chaining is all-or-nothing** — if a card has multiple blocking dependencies and any one of them lacks an open PR, the card remains blocked and no chaining occurs. Partial chaining (branching off one dep while waiting for another) is not supported.
- **Label blockers are not chainable** — label-based dependencies (`blocked`, `depends-on:KEY`) cannot be resolved by branch chaining. Even when standard link-based deps are all resolved via chaining, label blockers still block the card.
- **GitHub search eventual consistency** — `resolve_dependency_branch()` uses `gh pr list --search` to find dependency PRs. GitHub's search API is eventually consistent, so very recently created PRs may not appear immediately. The system handles this gracefully by returning `None` (no chaining), meaning the card waits until the next polling cycle.
- **No automatic rebase after retarget** — when the merge runner retargets a child PR from a dependency branch to `GIT_BASE_BRANCH`, the child branch still contains the parent's commits (now duplicated in the base branch). The retarget comment notes that a rebase may be beneficial, but the system does not perform an automatic rebase to avoid introducing merge conflicts.
