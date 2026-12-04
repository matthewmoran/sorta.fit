# Sorta.Fit -- Runners

Runners are the individual automation steps that Sorta runs. Each runner is a Python class in `sortafit/runners/` that extends `BaseRunner` (`sortafit/runners/base.py`). It reads cards from one board lane, processes them (usually with Claude), and updates the board.

Runners are not run on their own. The polling loop (`sortafit/loop.py`, started with `python run.py`, `python -m sortafit`, or the `sortafit` entry point) creates every runner listed in `RUNNERS_ENABLED` and runs them in order on each cycle. The only stand-alone command is release notes: `sortafit release-notes <since>`.

## Overview

| Runner | Class / file | Reads from | Moves card to | What it does |
|--------|--------------|-----------|---------------|--------------|
| refine | `RefineRunner` / `refine.py` | `RUNNER_REFINE_FROM` | `RUNNER_REFINE_TO` | Replaces the description with a structured spec |
| architect | `ArchitectRunner` / `architect.py` | `RUNNER_ARCHITECT_FROM` | `RUNNER_ARCHITECT_TO` | Adds an implementation plan to the description |
| triage | `TriageRunner` / `triage.py` | `RUNNER_TRIAGE_FROM` | `RUNNER_TRIAGE_TO` | Adds a root-cause analysis to bug reports |
| code | `CodeRunner` / `code.py` | `RUNNER_CODE_FROM` | `RUNNER_CODE_TO` | Implements the card in a worktree, opens or updates the PR |
| review | `ReviewRunner` / `review.py` | `RUNNER_REVIEW_FROM` | `RUNNER_REVIEW_TO` (approved) / `RUNNER_REVIEW_TO_REJECTED` | Reviews the PR diff and posts a GitHub review |
| bounce | `BounceRunner` / `bounce.py` | `RUNNER_BOUNCE_FROM` (+ `RUNNER_MERGE_FROM` for conflicts) | `RUNNER_BOUNCE_TO` / `RUNNER_BOUNCE_TO_ARCHITECT` / `RUNNER_BOUNCE_ESCALATE` | Sends rejected or conflicting PRs back for rework |
| merge | `MergeRunner` / `merge.py` | `RUNNER_MERGE_FROM` | `RUNNER_MERGE_TO` | Merges approved PRs |
| documenter | `DocumenterRunner` / `documenter.py` | `RUNNER_DOCUMENTER_FROM` | `RUNNER_DOCUMENTER_TO` | Writes feature docs in a worktree and opens a docs PR |
| release notes | `release_notes()` / `release_notes.py` | git history | stdout / file | Generates release notes (CLI only, not in the loop) |

Lane values are board status IDs. `RUNNER_<NAME>_TO` empty (or without a `TRANSITION_TO_<id>` mapping in the adapter config) is allowed: the card is processed but stays in its lane. Each runner processes at most `MAX_CARDS_<NAME>` cards per batch; when no card in a batch succeeds (every card was skipped or failed) it fetches the next batch. `MAX_SKIP_RETRIES` caps the total number of batches a runner fetches per cycle.

### Shared behavior

- **Claude runs against the target repo.** Refine, architect, triage, and review run Claude in the resolved target repo (`TARGET_REPO`, or the card's `repo:` label in [multi-repo mode](features/multi-repo-routing.md)) with file-writing tools disabled. Code and documenter run Claude in an isolated git worktree under `<target repo>/.worktrees/`.
- **Claude never pushes.** The prompts tell Claude to commit only. The code and documenter runners push the branch themselves, after their guardrails pass (protected paths, diff limits, approval gate).
- **Comment convention.** Lines starting with `---` in a card comment are direct messages from a human. They are passed to Claude and they re-open a card that a runner already finished (see "Already done" below).
- **Dry run.** With `DRY_RUN=true` no board write, push, PR, merge, or `gh pr update-branch` happens; each suppressed action is recorded in `.sorta/dry-run-report.jsonl`. See [Dry-Run Mode](features/dry-run-mode.md).

### Reviewing failures

When a card fails, sorta.fit records it in two places under its own `.sorta/` dir:

- **`.sorta/events.jsonl`** — one `card_processed` event with `outcome: failed`, a `failure_category`, and a truncated `failure_detail`. `BaseRunner` emits exactly one such event per failed card. This is what the dashboard and team server consume.
- **`.sorta/failures.log`** — a readable block per failure: timestamp, runner, card key, category, and the full reason. Example:

  ```
  [2026-07-15T18:03:11Z] code COPA-4 (setup)
      Setup command failed (exit 1): cd frontend/copacati && npm ci
      npm error code ENOENT
  ```

**Deterministic failures** would fail the same way on every retry, so they are posted to the card with a block marker and the card is parked until a human replies with a `---` note:

| Category | Runners | Cause |
|----------|---------|-------|
| `permissions` | code, documenter | Target repo grants Claude no `Write`/`Edit` in headless mode |
| `setup` | code, documenter | `SETUP_CMD` / `npm ci` failed |
| `branch_sync` | code, documenter | The card branch on origin has commits that conflict with the local branch (the error names what to resolve) |
| `nonprogress` | code, documenter | Claude repeated itself without writing files |
| `timeout` | code, documenter | Claude hit `CLAUDE_TIMEOUT_MINUTES` and was stopped; a retry would hit the same limit. Raise `CLAUDE_TIMEOUT_MINUTES` (or set `0` for no limit), then reply with a `---` line |
| `guardrail` | code, documenter | The branch touched a `GIT_PROTECTED_PATHS` entry or exceeded `MAX_DIFF_FILES` / `MAX_DIFF_LINES`; nothing was pushed. Also: an approval record naming a branch outside `claude/...` (the push is refused and the record discarded) |
| `no_new_commits` | code | A rework produced no new commit and the branch is already shipped (on origin, with an open PR) |

Status comments that would otherwise repeat every cycle — worktree creation failed, push failed, "PR has merge conflicts", "merge failed" — are posted once; Sorta does not post the same message again while its own latest comment on the card already says it.

### "Already done" guards (refine, architect, triage)

These runners mark their work with a comment (`Card refined by Sorta.Fit`, `Card architected by Sorta.Fit`, `Bug triaged by Sorta.Fit`). A card that already carries the runner's comment is skipped unless something new arrived after it:

| Runner | Done when | Runs again when |
|--------|-----------|-----------------|
| refine | its comment exists | a human (non-Sorta) comment was posted after it |
| architect | its comment exists **and** the description has `## Architecture Plan (Sorta)` | a human comment, or a `Bounced by Sorta.Fit` comment, was posted after it |
| triage | its comment exists **and** the description has `## Triage Analysis (Sorta)` | a human comment was posted after it |

This keeps a card whose `RUNNER_*_TO` is empty or unmapped — so it stays in the lane — from being re-processed (and its section re-appended) every cycle. To force a re-run, add a comment to the card, e.g. a `---` note with the new information. Editing the description alone does not re-open a card.

**A failed move is retried.** If a done card is still in the runner's lane while `RUNNER_*_TO` is set to a different lane *and* has a `TRANSITION_TO_<id>` mapping, the move failed after the description and comment were written (a transient board error). The runner retries just the transition — no Claude run — and the card counts as processed, or as failed if the move fails again (it is retried next cycle).

**Sorta sections are replaced in place.** Architect and triage write their output as `---` + `## Architecture Plan (Sorta)` / `## Triage Analysis (Sorta)` followed by Claude's report, with the report's own headings nested one level down (`### Relevant Files`, `### Severity`, ...). A section runs to the next `#` or `##` heading (or the end of the description), and a re-run replaces only that span: the other runner's section and human notes under their own `#`/`##` heading are kept, whichever order they appear in. Text added directly below a section without a heading of its own counts as part of that section. Sections written before sub-headings were nested (their first line is a `##` heading) run to the next Sorta section or `#` heading.

---

## refine

**File:** `sortafit/runners/refine.py` · **Prompt:** `prompts/refine.md`

Feeds the card title, description, and human comments to Claude, which explores the target repo and returns a structured spec (summary, acceptance criteria, technical context, testing requirements, and — only when something is genuinely ambiguous — "Needs Clarification"). The spec replaces the description, `Card refined by Sorta.Fit ...` is added as a comment, and the card moves to `RUNNER_REFINE_TO`. Already-refined cards are skipped (see above).

```
To Do --> [Claude refines] --> Refined
```

| Variable | Default | Effect |
|----------|---------|--------|
| `MAX_CARDS_REFINE` | `5` | Cards per batch |
| `RUNNER_REFINE_FILTER_TYPE` | (empty) | Comma-separated issue types to process (empty = all; case-insensitive) |

Prompt placeholders: `{{CARD_KEY}}`, `{{CARD_TITLE}}`, `{{CARD_DESCRIPTION}}`, `{{CARD_COMMENTS}}` (human comments only — Sorta's bookkeeping comments are stripped).

---

## architect

**File:** `sortafit/runners/architect.py` · **Prompt:** `prompts/architect.md` · **Feature doc:** [Architect Runner](features/architect-runner.md)

Feeds the refined spec to Claude, which returns an implementation plan (relevant files, patterns, steps). The plan is written to the description under `## Architecture Plan (Sorta)`; on a re-plan the previous Sorta plan section is replaced in place, not stacked, and a triage section or human notes below it are kept (see "Sorta sections are replaced in place" above). Cards with unresolved [dependencies](features/dependency-detection.md) are skipped.

When the bounce runner sends a card back here (`RUNNER_BOUNCE_TO_ARCHITECT`, used for logic-level review rejections), the latest code review is passed to Claude as `{{REVIEW_FEEDBACK}}` so the new plan addresses it.

```
Refined --> [Claude plans] --> Architected
```

| Variable | Default | Effect |
|----------|---------|--------|
| `MAX_CARDS_ARCHITECT` | `5` | Cards per batch |

Prompt placeholders: `{{CARD_KEY}}`, `{{CARD_TITLE}}`, `{{CARD_DESCRIPTION}}`, `{{CARD_COMMENTS}}`, `{{REVIEW_FEEDBACK}}` ("None ..." unless the card was bounced back from review).

---

## triage

**File:** `sortafit/runners/triage.py` · **Prompt:** `prompts/triage.md`

Picks up cards matching `RUNNER_TRIAGE_FILTER_TYPE` (case-insensitive). Claude gets the bug report and the human comments, searches the target repo, and returns severity, likely root cause, affected files, and a suggested fix. The report is written under `## Triage Analysis (Sorta)` (replacing an earlier Sorta triage section in place — an architecture plan or human notes after it are kept), `Bug triaged by Sorta.Fit ...` is added as a comment, and the card moves to `RUNNER_TRIAGE_TO`.

```
To Do --> [filter by type] --> [Claude triages] --> Refined
```

| Variable | Default | Effect |
|----------|---------|--------|
| `MAX_CARDS_TRIAGE` | `5` | Cards per batch |
| `RUNNER_TRIAGE_FILTER_TYPE` | `Bug` | Comma-separated issue types to process |

Prompt placeholders: `{{CARD_KEY}}`, `{{CARD_TITLE}}`, `{{CARD_DESCRIPTION}}`, `{{CARD_COMMENTS}}`.

Architect and triage still write the whole description back (the adapters only offer a whole-description update), but they re-read it immediately before writing so edits made while Claude was working are kept.

---

## code

**File:** `sortafit/runners/code.py` · **Prompts:** `prompts/code.md`, `prompts/code_retry_base.md` + `prompts/retry_sections/<category>.md`, `prompts/resolve_conflicts.md`

For each card:

1. Resolves the card's target repo (multi-repo: from its `repo:` label). All per-card state — repo, branch, worktree — is local to that card, so parallel workers never touch each other's repo.
2. Skips cards parked by a deterministic failure, fails loudly if the repo grants no `Write`/`Edit` (see [Write-permission precheck](#write-permission-precheck)), and skips cards blocked by [dependencies](features/dependency-detection.md).
3. If a `code:pre-pr` [approval gate](features/approval-gates.md) has a stored request, decides from it without running Claude (see below).
4. Fetches the base branch and creates the branch `claude/{ISSUE_KEY}-{slug}` (multi-repo: `claude/{repo}/{ISSUE_KEY}-{slug}`) and a worktree in `<target repo>/.worktrees/{ISSUE_KEY}`. Fetches and pushes are serialized per repository, so parallel workers on the same repo never collide on a ref update. The worktree gets the target's `.claude/settings.local.json` and `.claude/agents/`, then `SETUP_CMD` (or `npm ci`) runs.
5. Records the worktree `HEAD`, then runs Claude:
   - **First attempt:** `code.md` with the spec and human comments.
   - **Rework after a bounce:** the bounce comment's `<!-- sortafit-retry-category: X -->` marker selects `code_retry_base.md` + `retry_sections/X.md` (with `SMART_RETRY=true`, the default). The latest review feedback (the full `Code Review —` comment, plus the bounce note) goes in `{{REVIEW_FEEDBACK}}`, and human comments — including `---` answers — go in `{{CARD_COMMENTS}}`. With `SMART_RETRY=false` the same feedback goes into `code.md`. The marker and feedback are read from the unfiltered comment thread; a bounce that was already reworked (a later `PR opened:` / `PR updated:` comment) is ignored.
6. Requires **new** commits on top of the recorded `HEAD`. If Claude added none but the branch has earlier commits that never shipped — not on `origin/<branch>` yet (the push failed, Claude timed out after committing, a dry-run cycle), or pushed but with no open PR (PR creation failed) — those commits continue through steps 7–9 instead. A first attempt with no commits fails with a comment; a rework with no new commits on a branch that is already shipped (on origin, PR open) fails deterministically (`no_new_commits`). A run stopped by `CLAUDE_TIMEOUT_MINUTES` fails deterministically (`timeout`).
7. Runs the guardrails: protected paths (`GIT_PROTECTED_PATHS`) and [diff size limits](features/diff-size-limits.md). A violation is deterministic (`guardrail`); nothing is pushed.
8. Applies the `code:pre-pr` approval gate, if configured (nothing is pushed while approval is pending).
9. Pushes the branch, then opens a PR (`PR opened: <url> — Sorta.Fit <time>`) or updates the existing one (`PR updated: <url> — Rework pushed by Sorta.Fit <time>`). If no PR URL comes back, the card fails and stays in its lane (the next cycle ships the existing commits). A failed push is reported once, not every cycle.
10. If GitHub reports the PR as conflicting, merges the base branch in the worktree and runs `resolve_conflicts.md`. Claude only stages its resolution; the runner checks that no unmerged files and no conflict markers remain and commits the merge. The merge then goes through the protected-path and diff-size checks and, with `code:pre-pr` configured, its own approval before it is pushed (while that approval is pending the card stays in the code lane). A merge that fails a check is dropped and the card says to resolve the conflict by hand. Anything else is aborted and left for the bounce runner.
11. Moves the card to `RUNNER_CODE_TO`. The worktree is removed in every case, including unexpected errors.

```
Agent --> [worktree + Claude codes] --> guardrails --> (approval) --> push --> PR --> QA
```

**Approval gate fast path (`code:pre-pr`).** The request records the commit Claude produced (`head_sha`). While it is pending the card is skipped without re-running Claude. Once approved, the runner pushes exactly that commit and opens or updates the PR — Claude is not run again. If the branch has moved since the request, a fresh approval is requested for the new commit instead. If the push is rejected as non-fast-forward (someone pushed to the PR branch after the approval), the approval is discarded and the card takes the normal path in the same cycle: the worktree setup merges `origin/<branch>`, the guardrails run, and a fresh approval is requested for the synced commit. Other push failures keep the approval, fail the card, and are reported on the card once. The fast path only ever pushes `claude/...` branches; a record naming any other branch is refused and discarded (deterministic `guardrail` failure). The approval is cleared once the PR is open. A rejection fails the card on the cycle that posts the rejection notice; later cycles skip it (no Claude run, no repeated "picked up" notice) until a human replies on the card after the notice; the reply re-opens the card, Claude re-implements with that reply in `{{CARD_COMMENTS}}`, and a new approval is requested.

| Variable | Default | Effect |
|----------|---------|--------|
| `MAX_CARDS_CODE` | `2` | Cards per batch |
| `GIT_BASE_BRANCH` | `main` | Base branch for new feature branches |
| `SETUP_CMD` | (empty) | Command run in the worktree to install the toolchain (see [Dependency setup](#dependency-setup)) |
| `PERMISSION_PRECHECK` | `true` | Fail a card loudly when the target repo grants no `Write`/`Edit` |
| `SMART_RETRY` | `true` | Use the per-category retry prompt after a bounce |
| `GIT_PROTECTED_PATHS` | (empty) | Globs the branch may not touch |
| `MAX_DIFF_FILES` / `MAX_DIFF_LINES` | `0` (off) | Diff size limits |
| `MAX_CONCURRENT_CARDS` | `1` | Cards processed in parallel (see [Parallel Card Processing](features/parallel-card-processing.md)) |

`code.md` placeholders: `{{CARD_KEY}}`, `{{CARD_TITLE}}`, `{{CARD_DESCRIPTION}}`, `{{CARD_COMMENTS}}`, `{{REVIEW_FEEDBACK}}`, `{{BRANCH_NAME}}`, `{{BASE_BRANCH}}`.
`code_retry_base.md` placeholders: the same plus `{{WORKTREE}}` and `{{CATEGORY_SECTION}}` (filled with `retry_sections/<category>.md`). Retry section files are inserted verbatim, so they must not contain `{{...}}` placeholders of their own. One section exists for every failure category: `syntax_error`, `test_failure`, `review_rejection_style`, `review_rejection_logic`, `timeout`, `merge_conflict`, `unknown`.

### Write-permission precheck

Under `claude -p` there is no interactive approver, so any tool **not** on the target repo's settings allow-list is auto-denied. A repo whose `.claude/settings.local.json` lacks `Write`/`Edit` would let Claude read the spec but write nothing. The precheck (on by default) inspects the target's `.claude/settings.local.json`, `.claude/settings.json`, and the user-level `~/.claude/settings.json`; if none grants both `Write` and `Edit`, the card fails immediately with a comment telling the operator what to add. Set `PERMISSION_PRECHECK=false` only when writes are granted by a source the precheck can't see (e.g. an enterprise-managed policy).

### Dependency setup

Before running Claude, the runner installs the target's toolchain in the worktree:

- **`SETUP_CMD` set** — the command runs through the shell with the worktree as its working directory, e.g. `SETUP_CMD=cd frontend/app && npm ci` or `SETUP_CMD=uv sync`. A non-zero exit fails the card.
- **`SETUP_CMD` unset** — `npm ci` (falling back to `npm install`) runs only if a root `package.json` exists; otherwise setup is skipped.

A failed setup posts an actionable comment and parks the card until a human replies with a `---` note.

### Safety features

- Branches are always prefixed `claude/`; `main`, `master`, `dev`, and `develop` are never checked out.
- Work happens in worktrees under `<target repo>/.worktrees/` (excluded via `.git/info/exclude`); the main working tree is never modified.
- Claude is told not to push; the runner pushes only after the guardrails and the approval gate.
- No force pushes and no destructive git commands.

---

## review

**File:** `sortafit/runners/review.py` · **Prompt:** `prompts/review.md`

For each card:

1. Finds the PR URL on Sorta's own comments (`PR opened:` / `PR updated:` ...).
2. Skips the card if Sorta already reviewed it and no rework was pushed since (`Code Review —` comment newer than the last `Rework pushed by Sorta.Fit`).
3. If GitHub reports merge conflicts, posts `Sorta.Fit: PR has merge conflicts ...` once (not every cycle) and skips.
4. Fetches the diff with `gh pr diff`, drops noise files (lock files, minified assets, source maps, snapshots), and truncates by whole files to `REVIEW_MAX_DIFF_CHARS`.
5. Runs Claude with `review.md` in the target repo (read-only tools).
6. Reads the verdict line. `VERDICT: APPROVE` / `VERDICT: REQUEST_CHANGES` are accepted with common markdown decoration (`` `VERDICT: APPROVE` ``, `**VERDICT:** REQUEST_CHANGES`, `> Verdict: request changes`); the last verdict line wins. **If there is no verdict, nothing is posted** and the card fails, so the next cycle reviews it again.
7. Posts the review to GitHub (`gh pr review --approve` / `--request-changes`, using the GitHub App bot token when configured; falls back to a PR comment when a formal review isn't allowed).
8. Posts `Code Review — Approved|Changes Requested (<url>)` plus the full review on the card.
9. Approved: moves to `RUNNER_REVIEW_TO`. Changes requested: moves to `RUNNER_REVIEW_TO_REJECTED` if set, otherwise stays for the bounce runner.

| Variable | Default | Effect |
|----------|---------|--------|
| `MAX_CARDS_REVIEW` | `10` | Cards per batch |
| `REVIEW_MAX_DIFF_CHARS` | `100000` | Diff size handed to Claude |
| `RUNNER_REVIEW_TO_REJECTED` | (empty) | Lane for rejected PRs |

Prompt placeholders: `{{CARD_KEY}}`, `{{PR_URL}}`, `{{PR_DIFF}}`.

---

## bounce

**File:** `sortafit/runners/bounce.py` · **Feature doc:** [Failure Classification & Smart Retry](features/failure-classification.md)

**Review-rejection pass** (`RUNNER_BOUNCE_FROM`), per card:

1. Skips if rework was already pushed after the last review (PR commits newer than the last `CHANGES_REQUESTED` review, or a `Rework pushed by Sorta.Fit` comment after the last `Code Review —` comment).
2. Decides whether the PR is rejected: GitHub `CHANGES_REQUESTED`, or — when the bot could only comment — Sorta's own `Code Review — Changes Requested` card comment. **A PR that is not rejected is skipped**, even when the card has used all its bounces, so an approved last rework flows on to merge.
3. Only for a rejected PR: if the card already bounced `MAX_BOUNCES` times it is escalated (once; moved to `RUNNER_BOUNCE_ESCALATE` if set).
4. Otherwise classifies the rejection from the full review text (the GitHub review body, or the whole `Code Review —` comment), posts `Bounced by Sorta.Fit ... Review feedback: ...` with a `<!-- sortafit-retry-category: X -->` marker for the code runner, and routes the card: logic rejections to `RUNNER_BOUNCE_TO_ARCHITECT` when set, everything else to `RUNNER_BOUNCE_TO`.

**Merge-conflict pass** (`RUNNER_MERGE_FROM`): for PRs GitHub reports as `CONFLICTING`, tries `gh pr update-branch` once (skipped in dry run), then posts `Conflict bounced by Sorta.Fit ...` with a `merge_conflict` retry marker and sends the card to `RUNNER_BOUNCE_TO`; after `MAX_CONFLICT_BOUNCES` it escalates instead.

Every bounce and escalation clears the card's stored [approval gate](features/approval-gates.md) decisions (`pre-pr`, `pre-merge`): the code is about to change, so an earlier approval must not carry over.

```
QA --> [PR rejected?] --no--> skip
             |yes
             v
       bounces < MAX? --yes--> classify --> Agent (style/syntax/test/timeout/unknown)
             |no                        --> Architect lane (logic, if configured)
             v
          escalate
```

| Variable | Default | Effect |
|----------|---------|--------|
| `MAX_CARDS_BOUNCE` | `10` | Cards per batch |
| `MAX_BOUNCES` | `3` | Review bounces before escalation |
| `MAX_CONFLICT_BOUNCES` | `3` | Conflict bounces before escalation |
| `RUNNER_BOUNCE_ESCALATE` | (empty) | Lane for escalated cards |
| `RUNNER_BOUNCE_TO_ARCHITECT` | (empty) | Lane for logic-level rejections (empty = all go to `RUNNER_BOUNCE_TO`) |

---

## merge

**File:** `sortafit/runners/merge.py` · **Feature doc:** [Merge Runner](features/merge-runner.md)

For each card with an approved PR: applies the `merge:pre-merge` [approval gate](features/approval-gates.md) if configured, merges with `MERGE_STRATEGY`, comments `Merged by Sorta.Fit ...`, clears the card's stored approvals, moves the card to `RUNNER_MERGE_TO`, retargets child PRs in dependency chains, and opens a promotion PR to `GIT_RELEASE_BRANCH` when set. A failed merge is reported on the card once (not every cycle) and the card stays put. A rejected `pre-merge` approval fails the card once (the cycle that posts the rejection notice); after that the card is skipped until a human replies on the card or the rejection is overridden with `sortafit approve`.

| Variable | Default | Effect |
|----------|---------|--------|
| `MAX_CARDS_MERGE` | `10` | Cards per batch |
| `MERGE_STRATEGY` | `merge` | `merge`, `squash`, or `rebase` |
| `GIT_RELEASE_BRANCH` | (empty) | If set, opens promotion PRs to this branch |

---

## documenter

**File:** `sortafit/runners/documenter.py` · **Prompt:** `prompts/documenter.md`

For each card in `RUNNER_DOCUMENTER_FROM` that has not been documented yet:

1. Resolves the target repo, runs the same deterministic-failure guard, write-permission precheck, and dependency checks as the code runner.
2. Creates `claude/{ISSUE_KEY}-docs-{slug}` (multi-repo: `claude/{repo}/{ISSUE_KEY}-docs-{slug}`) and a worktree, installs dependencies.
3. Runs Claude with `documenter.md`; Claude creates or updates docs under `{DOCS_DIR}/features/` (organized by feature, not by card) and commits without pushing. A run stopped by `CLAUDE_TIMEOUT_MINUTES` fails deterministically (`timeout`).
4. No commits: comments `Sorta.Fit: no documentation changes needed ...` and moves the card.
5. Otherwise runs the guardrails (deterministic on violation), pushes, opens the docs PR (`Docs PR opened: <url> -- Sorta.Fit <time>`), and moves the card. If the PR cannot be opened the card fails and stays in its lane so the next cycle retries.
6. Removes the worktree in every case.

**Lanes where documented cards stay.** The default routing keeps cards in the same lane (`RUNNER_DOCUMENTER_FROM == RUNNER_DOCUMENTER_TO`), so documented cards pile up at the front of it. The runner therefore reads its lane through a filter that hides cards already documented (`Docs PR opened` or `no documentation changes needed` on the card). Those card IDs are remembered in `.sorta/documenter-done.json` so later cycles skip them without an API call. Entries are scoped as `<BOARD_ADAPTER>:<BOARD_PROJECT_KEY>:<issue id>`, so an id remembered for another board or project never hides a card; bare-id entries from older versions are ignored (each such card is re-checked once from its comments) and dropped on the next save. Up to 20 pages of `MAX_CARDS_DOCUMENTER` cards are scanned per cycle. Deleting the file is safe; it is rebuilt from the card comments.

| Variable | Default | Effect |
|----------|---------|--------|
| `MAX_CARDS_DOCUMENTER` | `5` | Cards per batch (and scan page size) |
| `GIT_BASE_BRANCH` | `main` | Base branch for docs branches |
| `DOCS_DIR` | `docs` | Target directory for generated documentation |
| `DOCS_ORGANIZE_BY` | `feature` | Organization strategy for doc files |

Prompt placeholders: `{{CARD_KEY}}`, `{{CARD_TITLE}}`, `{{CARD_DESCRIPTION}}`, `{{CARD_COMMENTS}}`, `{{BRANCH_NAME}}`, `{{BASE_BRANCH}}`, `{{DOCS_DIR}}`, `{{DOCS_ORGANIZE_BY}}`.

Like the code runner, the documenter supports [parallel card processing](features/parallel-card-processing.md) with per-card repo state.

---

## release notes

**File:** `sortafit/runners/release_notes.py` (function `release_notes(since, output_file="", config=None, repo_path="")`)

Not part of the polling loop and does not touch the board. It collects the non-merge commits since a tag, date, or SHA in the target repo (`git log` is bounded by a timeout), asks Claude to group them into New Features / Improvements / Bug Fixes / Breaking Changes, and prints the notes. Claude runs with the BYOK key (`ANTHROPIC_API_KEY`) when one is configured, and `RUNNER_RELEASE_NOTES_AGENT` (or `CLAUDE_AGENT`) as the agent. Because it runs in the real target repo (no worktree), it gets the same read-only restrictions as refine/architect/triage/review — no `Write`/`Edit`, no branch- or history-changing git commands — and the `CLAUDE_TIMEOUT_MINUTES` limit.

```bash
# Print to the terminal
sortafit release-notes v1.2.0

# Also write to a file
sortafit release-notes v1.2.0 --output RELEASE_NOTES.md

# Since a date, against a specific repo
python -m sortafit release-notes 2026-01-01 --repo /abs/path/to/repo
```

The command exits non-zero when no notes were generated.

---

## Adding a New Runner

1. Create `sortafit/runners/{name}.py` with a class extending `BaseRunner`; set `name = "{name}"` and implement `process_card(issue_key) -> "success" | "skipped" | "failed"`. Raise `ClaudeRateLimited` when Claude returns exit code 2.
2. Add `prompts/{name}.md` with `{{PLACEHOLDER}}` variables and render/run it with `self._render_and_run_claude("{name}.md", {...}, work_dir=..., card_key=issue_key)`. Pass a value for every placeholder the template uses (`tests/unit/test_prompt_placeholders.py` shows how to check this).
3. Register the class in `RUNNER_REGISTRY` (`sortafit/runners/__init__.py`), add `RUNNER_{NAME}_FROM` / `_TO` / `MAX_CARDS_{NAME}` to the config, and add the name to `RUNNERS_ENABLED`.
4. Keep per-card state in locals (not on `self`) if the runner sets `supports_parallel = True`.

For an annotated walkthrough and checklist, see [Writing New Runners](writing-runners.md).
