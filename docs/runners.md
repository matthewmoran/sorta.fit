# Sorta.Fit -- Runners

Runners are the individual automation steps that Sorta runs. Each runner reads cards from a specific board lane, processes them with Claude, and updates the board. The main loop (`core/loop.sh`) executes enabled runners in sequence on each polling cycle, but any runner can also be run standalone.

## Overview

| Runner | Reads From | Writes To | Moves Card | Description |
|--------|-----------|-----------|------------|-------------|
| refine | To Do | Refined | Yes | Generates structured spec from card title |
| architect | Refined | Architected | Yes | Enriches spec with implementation plan |
| code | Agent | QA | Yes | Implements card, creates branch and PR |
| review | QA | QA | No | Reviews PR, posts GitHub review |
| triage | To Do | Refined | Yes | Analyzes bug report, adds triage to description |
| bounce | QA | Agent | Yes | Moves rejected PRs back for rework |
| merge | QA | Done | Yes | Merges approved PRs |
| documenter | (configurable) | (configurable) | Yes | Generates/updates feature docs, opens PR |
| release-notes | (manual) | stdout | No | Generates changelog from git history |

### Reviewing failures

Every runner runs Claude **against the target repo** (its `CLAUDE.md`, `.claude/`, and agents), never sorta.fit's own directory. When a card fails, sorta.fit records it in two places under its own `.sorta/` dir so you can review and fix without opening the board:

- **`.sorta/events.jsonl`** — the structured `card_processed` event carries `outcome: failed`, a `failure_category` (`permissions`, `setup`, `nonprogress`, or a classified Claude error), and a truncated `failure_detail`. This is what the dashboard and team companion consume.
- **`.sorta/failures.log`** — a human-readable, greppable block per failure: timestamp, runner, card key, category, and the full reason (Claude's stderr, the non-progress blocker, or the setup error). Example:

  ```
  [2026-07-15T18:03:11Z] code COPA-4 (setup)
      Setup command failed (exit 1): cd frontend/copacati && npm ci
      npm error code ENOENT
  ```

Deterministic failures (`permissions`, `setup`, `nonprogress`) are additionally posted to the card and parked — not retried — until a human replies with a `---` note.

---

## refine

**File:** `runners/refine.sh`
**Prompt:** `prompts/refine.md`

### What It Does

Picks up cards in the To Do lane that have a title but lack a structured specification. For each card, it feeds the title, existing description, and comments to Claude along with access to the codebase. Claude produces a structured spec with acceptance criteria, technical context, testing requirements, and open questions. The spec replaces the card's description, a comment is added noting the refinement, and the card moves to Refined.

### Lane Flow

```
To Do --> [Claude refines] --> Refined
```

### Config Variables

| Variable | Default | Effect |
|----------|---------|--------|
| `MAX_CARDS_REFINE` | `5` | Maximum cards to process per cycle |
| `RUNNER_REFINE_FILTER_TYPE` | (empty) | Comma-separated issue types to process (empty = all) |

### Running Standalone

```bash
bash runners/refine.sh
```

### Customizing the Prompt

Edit `prompts/refine.md`. The template uses these placeholders:

| Placeholder | Value |
|-------------|-------|
| `{{CARD_KEY}}` | Issue key (e.g., PROJ-42) |
| `{{CARD_TITLE}}` | Card title / summary |
| `{{CARD_DESCRIPTION}}` | Current description text |
| `{{CARD_COMMENTS}}` | All comments on the card |

The output format is defined in the prompt template. Modify the headings and sections to match your team's spec format.

---

## architect

**File:** `runners/architect.sh`
**Prompt:** `prompts/architect.md`

### What It Does

Picks up cards in the Refined lane. For each card, it feeds the refined spec to Claude along with codebase access. Claude analyzes the project architecture and produces an implementation plan identifying relevant files, patterns to follow, and step-by-step approach. The plan is appended to the card's description under an "Architecture Plan" heading, and the card moves to the next lane.

When [dependency detection](features/dependency-detection.md) is enabled, the architect runner checks each card for unresolved blockers before generating a plan. This prevents architecture plans from being built on top of code that hasn't landed yet.

### Lane Flow

```
Refined --> [Claude plans] --> Architected
```

### Config Variables

| Variable | Default | Effect |
|----------|---------|--------|
| `MAX_CARDS_ARCHITECT` | `5` | Maximum cards to process per cycle |

### Running Standalone

```bash
bash runners/architect.sh
```

### Customizing the Prompt

Edit `prompts/architect.md`. The template uses these placeholders:

| Placeholder | Value |
|-------------|-------|
| `{{CARD_KEY}}` | Issue key |
| `{{CARD_TITLE}}` | Card title |
| `{{CARD_DESCRIPTION}}` | Full card description (the refined spec) |
| `{{CARD_COMMENTS}}` | All comments on the card |

---

## code

**File:** `runners/code.sh`
**Prompt:** `prompts/code.md`

### What It Does

Picks up cards in the Agent lane. For each card:

1. Verifies the target repo grants Claude `Write`/`Edit` for headless runs (see [Write-permission precheck](#write-permission-precheck)); fails the card loudly if not
2. Creates a feature branch named `claude/{ISSUE_KEY}-{slug}` from `origin/{GIT_BASE_BRANCH}`
3. Creates a git worktree in `{TARGET_REPO}/.worktrees/{ISSUE_KEY}` (never touches the main working tree; the base is added to the target's `.git/info/exclude`)
4. Copies the target repo's Claude permissions (`.claude/settings.local.json`) and agents (`.claude/agents/`) into the worktree, so a configured `--agent` resolves even when those files are gitignored (see [Custom agents](features/custom-agents.md))
5. Installs dependencies: runs `SETUP_CMD` if set, else `npm ci`/`npm install` when a root `package.json` exists (skipping cleanly otherwise). A hard install failure fails the card
6. Runs Claude Code with the implementation prompt, giving it the card spec, comments (which may include reviewer feedback from a previous attempt), and safety rules
7. If Claude produces commits, creates a PR via `gh pr create`
8. Adds a comment to the card with the PR URL
9. Moves the card to QA
10. Removes the worktree

If Claude stalls (repeats the same message with no file writes — e.g. pinned by a target-repo Stop hook it cannot satisfy), the run is aborted and the card is failed with Claude's own stated blocker rather than a misleading "No commits". Cards that fail for a **deterministic** reason (missing write permission, setup failure, non-progress) are parked and not retried until a human replies on the card with a line starting `---`.

### Lane Flow

```
Agent --> [worktree + Claude codes] --> branch pushed --> PR created --> QA
```

### Config Variables

| Variable | Default | Effect |
|----------|---------|--------|
| `MAX_CARDS_CODE` | `2` | Maximum cards to implement per cycle |
| `GIT_BASE_BRANCH` | `main` | Base branch for new feature branches |
| `SETUP_CMD` | _(empty)_ | Command run in the worktree to install the target's toolchain (see [Dependency setup](#dependency-setup)) |
| `PERMISSION_PRECHECK` | `true` | Fail a card loudly when the target repo grants no `Write`/`Edit` for headless runs |

### Write-permission precheck

Under `claude -p` there is no interactive approver, so any tool **not** on the target repo's settings allow-list is auto-denied. A repo whose `.claude/settings.local.json` lacks `Write`/`Edit` would let Claude read the spec but silently write nothing — the card would just report "No commits". The precheck (on by default) inspects the target's `.claude/settings.local.json`, `.claude/settings.json`, and the user-level `~/.claude/settings.json`; if none grants both `Write` and `Edit`, the card fails immediately with a comment telling the operator exactly what to add. Set `PERMISSION_PRECHECK=false` only when writes are granted by a source the precheck can't see (e.g. an enterprise-managed policy).

### Dependency setup

Before running Claude, the runner installs the target's toolchain in the worktree:

- **`SETUP_CMD` set** — the command runs through the shell with the worktree as its working directory. Use this when the package isn't at the repo root or the toolchain isn't npm, e.g. `SETUP_CMD=cd frontend/app && npm ci` or `SETUP_CMD=uv sync`. A non-zero exit fails the card.
- **`SETUP_CMD` unset** — `npm ci` (falling back to `npm install`) runs only if a root `package.json` exists; otherwise setup is skipped cleanly. A total install failure fails the card instead of being swallowed.

A failed setup posts an actionable comment and, being deterministic, parks the card until a human replies with a `---` note rather than retrying the same failure every cycle.

### Dependency Detection

When [dependency detection](features/dependency-detection.md) is enabled (`DEPS_CHECK_ENABLED=true`), the code runner checks each card for unresolved blockers before starting work. Blocked cards are skipped and retried on the next polling cycle. This prevents wasted worktree setup, Claude compute, and potential merge conflicts from implementing cards whose prerequisites are still in-flight.

### Parallel Card Processing

The code runner opts into [parallel card processing](features/parallel-card-processing.md). When `MAX_CONCURRENT_CARDS > 1`, the batch is dispatched to a worker pool and each card runs in its own isolated worktree. Cards predicted to touch overlapping files are serialized automatically; non-conflicting cards run in true parallel. When `MAX_CONCURRENT_CARDS == 1` (the default), behavior is byte-for-byte identical to the sequential loop.

### Safety Features

- Branches are always prefixed with `claude/` and named after the issue key.
- A protected-branch check prevents accidental work on `main`, `master`, `dev`, or `develop`.
- Work happens in isolated git worktrees under `{TARGET_REPO}/.worktrees/` (added to the target's `.git/info/exclude`), so the main working tree is never modified.
- If Claude produces zero commits, the card is not moved; a comment is added noting the failure. Deterministic failures (missing write permission, setup failure, non-progress) additionally park the card so it isn't retried until a human replies with a `---` note.
- No force pushes are ever used.

### Running Standalone

```bash
bash runners/code.sh
```

### Customizing the Prompt

Edit `prompts/code.md`. The template uses these placeholders:

| Placeholder | Value |
|-------------|-------|
| `{{CARD_KEY}}` | Issue key |
| `{{CARD_TITLE}}` | Card title |
| `{{CARD_DESCRIPTION}}` | Full card description (the refined spec) |
| `{{CARD_COMMENTS}}` | All comments (may include feedback from a prior attempt) |
| `{{BRANCH_NAME}}` | The feature branch name |

---

## review

**File:** `runners/review.sh`
**Prompt:** `prompts/review.md`

### What It Does

Picks up cards in the QA lane. For each card:

1. Reads the card's comments to find a GitHub PR URL
2. Skips if no PR URL is found or if the card has already been reviewed (checks for "Code Review" in comments)
3. Fetches the PR diff via `gh pr diff`
4. Truncates diffs larger than 100,000 characters
5. Runs Claude with the review prompt and the full diff
6. Determines review type from Claude's output: approve, request-changes, or comment
7. Posts the review to GitHub via `gh pr review`
8. Adds a summary comment to the card

The review runner intentionally does NOT move the card. The card stays in QA for a human to make the final call on whether to merge and move to Done.

### Lane Flow

```
QA --> [Claude reviews PR] --> QA (card stays)
```

### Config Variables

| Variable | Default | Effect |
|----------|---------|--------|
| `MAX_CARDS_REVIEW` | `10` | Maximum cards to review per cycle |

### Running Standalone

```bash
bash runners/review.sh
```

### Customizing the Prompt

Edit `prompts/review.md`. The template uses these placeholders:

| Placeholder | Value |
|-------------|-------|
| `{{CARD_KEY}}` | Issue key |
| `{{PR_URL}}` | Full GitHub PR URL |
| `{{PR_DIFF}}` | The complete diff (may be truncated for large PRs) |

---

## triage

**File:** `runners/triage.sh`
**Prompt:** `prompts/triage.md`

### What It Does

Picks up cards from the To Do lane that match the type filter (defaults to Bug). For each matching card:

1. Feeds the card title and description to Claude along with codebase access
2. Claude analyzes the bug report, searches for related code, and produces a triage report with severity, likely root cause, affected files, and suggested fix
3. The triage report is appended to the existing description (not replaced)
4. A comment is added noting the triage
5. The card moves to Refined

### Lane Flow

```
To Do --> [filter by type] --> [Claude triages] --> Refined
```

### Config Variables

| Variable | Default | Effect |
|----------|---------|--------|
| `MAX_CARDS_TRIAGE` | `5` | Maximum cards to check per cycle |
| `RUNNER_TRIAGE_FILTER_TYPE` | `Bug` | Comma-separated issue types to process |

### Running Standalone

```bash
bash runners/triage.sh
```

### Customizing the Prompt

Edit `prompts/triage.md`. The template uses these placeholders:

| Placeholder | Value |
|-------------|-------|
| `{{CARD_KEY}}` | Issue key |
| `{{CARD_TITLE}}` | Card title |
| `{{CARD_DESCRIPTION}}` | Current description (the bug report) |

---

## bounce

**File:** `sortafit/runners/bounce.py`

### What It Does

Picks up cards in the QA lane and checks if their PR has been rejected (changes requested). For each card:

1. Reads the card's comments to find a GitHub PR URL
2. Checks the PR review state via `gh pr view`
3. If changes are requested, classifies the failure type (style issue, logic error, test failure, etc.)
4. Routes the card based on failure category — logic failures can go to the architect lane for re-planning, while style and other failures go back to the code lane
5. Adds the reviewer feedback and failure classification as a comment on the card
6. Tracks bounce count — if a card has been bounced `MAX_BOUNCES` times, escalates for human review regardless of category

See [Failure Classification & Smart Retry](features/failure-classification.md) for details on how failures are categorized and routed.

### Lane Flow

```
QA --> [check PR review] --> classify failure --> Agent (style/syntax/test/timeout/unknown)
                                              --> Refined (logic, if architect routing configured)
                                              --> escalate (if max bounces hit)
```

### Config Variables

| Variable | Default | Effect |
|----------|---------|--------|
| `MAX_CARDS_BOUNCE` | `10` | Maximum cards to check per cycle |
| `MAX_BOUNCES` | `3` | Times a card can bounce before escalation |
| `RUNNER_BOUNCE_ESCALATE` | (empty) | Status ID to move escalated cards to |
| `RUNNER_BOUNCE_TO_ARCHITECT` | (empty) | Status ID to route logic-level failures for re-architecture (empty = all go to `RUNNER_BOUNCE_TO`) |

---

## merge

**File:** `runners/merge.sh`

### What It Does

Picks up cards in the QA lane and checks if their PR has been approved. For each card:

1. Reads the card's comments to find a GitHub PR URL
2. Checks the PR review decision via `gh pr view`
3. If approved, merges the PR using the configured strategy (merge, squash, or rebase)
4. Adds a comment to the card noting the merge
5. Moves the card to Done
6. If `GIT_RELEASE_BRANCH` is set, opens a promotion PR from base to release branch (if one doesn't already exist)

### Lane Flow

```
QA --> [check PR approved] --> merge PR --> Done
```

### Config Variables

| Variable | Default | Effect |
|----------|---------|--------|
| `MAX_CARDS_MERGE` | `10` | Maximum cards to check per cycle |
| `MERGE_STRATEGY` | `merge` | How to merge PRs: `merge`, `squash`, or `rebase` |
| `GIT_RELEASE_BRANCH` | (empty) | If set, opens promotion PRs to this branch |

### Running Standalone

```bash
bash runners/merge.sh
```

---

## documenter

**File:** `runners/documenter.sh`
**Prompt:** `prompts/documenter.md`

### What It Does

Picks up cards from a configurable lane (default: Done). For each card:

1. Verifies the target repo grants Claude `Write`/`Edit` for headless runs (see [Write-permission precheck](#write-permission-precheck)); fails the card loudly if not
2. Creates a feature branch named `claude/{ISSUE_KEY}-docs-{slug}` from `origin/{GIT_BASE_BRANCH}`
3. Creates a git worktree in `{TARGET_REPO}/.worktrees/{ISSUE_KEY}` (never touches the main working tree; the base is added to the target's `.git/info/exclude`)
4. Copies the target repo's Claude permissions (`.claude/settings.local.json`) and agents (`.claude/agents/`) into the worktree
5. Installs dependencies: runs `SETUP_CMD` if set, else `npm ci`/`npm install` when a root `package.json` exists (skipping cleanly otherwise). A hard install failure fails the card
6. Runs Claude Code with the documentation prompt, giving it the card spec, comments, and the target docs directory
7. Claude reads the card spec and relevant source code, then creates or updates markdown files in `{DOCS_DIR}/features/`
8. If Claude produces commits, pushes the branch and creates a PR via `gh pr create`
9. Adds a comment to the card with the PR URL
10. Transitions the card to the configured lane
11. Removes the worktree

Documentation is organized by **overall feature**, not by individual card. If an existing doc covers the feature, Claude updates it rather than creating a new file. Enhancements to existing features revise the existing document.

### Lane Flow

```
(configurable) --> [worktree + Claude writes docs] --> branch pushed --> PR created --> (configurable)
```

### Config Variables

| Variable | Default | Effect |
|----------|---------|--------|
| `MAX_CARDS_DOCUMENTER` | `5` | Maximum cards to process per cycle |
| `GIT_BASE_BRANCH` | `main` | Base branch for new feature branches |
| `DOCS_DIR` | `docs` | Target directory for generated documentation |
| `DOCS_ORGANIZE_BY` | `feature` | Organization strategy for doc files |

### Parallel Card Processing

Like the code runner, the documenter opts into [parallel card processing](features/parallel-card-processing.md). With `MAX_CONCURRENT_CARDS > 1`, multiple docs cards run concurrently in isolated worktrees within a single cycle, while cards whose architect plans predict overlapping files are serialized automatically.

### Safety Features

- Branches are always prefixed with `claude/` and include `-docs-` plus the issue key.
- A protected-branch check prevents accidental work on `main`, `master`, `dev`, or `develop`.
- Work happens in isolated git worktrees, so the main working tree is never modified.
- If Claude produces zero commits, the card is not moved; a comment is added noting no changes were needed.
- No force pushes are ever used.
- Sensitive data rules prevent documenting API keys, credentials, internal URLs, or .env values.

### Running Standalone

```bash
bash runners/documenter.sh
```

### Customizing the Prompt

Edit `prompts/documenter.md`. The template uses these placeholders:

| Placeholder | Value |
|-------------|-------|
| `{{CARD_KEY}}` | Issue key |
| `{{CARD_TITLE}}` | Card title |
| `{{CARD_DESCRIPTION}}` | Full card description (the spec) |
| `{{CARD_COMMENTS}}` | All comments on the card |
| `{{BRANCH_NAME}}` | The feature branch name |
| `{{BASE_BRANCH}}` | The base branch name |
| `{{DOCS_DIR}}` | Target docs directory |
| `{{DOCS_ORGANIZE_BY}}` | Organization strategy |

---

## release-notes

**File:** `runners/release-notes.sh`

### What It Does

A manual-run runner that generates user-facing release notes from git history. It:

1. Takes a `since` parameter (git tag, date, or commit SHA)
2. Collects all non-merge commits since that reference
3. Sends the commit list to Claude with instructions to group into: New Features, Improvements, Bug Fixes, Breaking Changes
4. Outputs the formatted release notes to stdout (or to a file if a second argument is provided)

This runner does not interact with the issue board at all. It only uses git history and Claude.

### Lane Flow

Not applicable. This runner is run manually and does not read or write board lanes.

### Running Standalone

```bash
# Output to terminal
bash runners/release-notes.sh v1.2.0

# Output to file
bash runners/release-notes.sh v1.2.0 RELEASE_NOTES.md

# Since a date
bash runners/release-notes.sh 2026-01-01
```

### Config Variables

No runner-specific config variables. The runner only needs a valid `.env` for Claude access.

---

## Adding a New Runner

To create a custom runner:

1. Create `runners/{name}.sh` with the standard shebang and strict mode:
   ```bash
   #!/usr/bin/env bash
   set -euo pipefail
   ```

2. Source the core modules and adapter:
   ```bash
   SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
   SORTA_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"

   source "$SORTA_ROOT/core/config.sh"
   source "$SORTA_ROOT/core/utils.sh"
   source "$SORTA_ROOT/adapters/${BOARD_ADAPTER}.sh"
   ```

3. Follow the pattern: get cards, render prompt, call Claude via `run_claude`, update board.

4. Create a prompt template in `prompts/{name}.md` with `{{PLACEHOLDER}}` syntax.

5. Add the runner name to `RUNNERS_ENABLED` in `.env` to include it in the polling loop, or run it standalone with `bash runners/{name}.sh`.

For a detailed walkthrough with annotated code, a skeleton template, and a full checklist, see [Writing New Runners](writing-runners.md).
