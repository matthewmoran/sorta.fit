# Multi-repo Claude Code Context

## Overview

When the `code` and `documenter` runners create a worktree for a card, they preserve the **target repository's own** Claude Code context — `CLAUDE.md` and `.claude/settings.local.json` — inside the worktree. Each target repo gets to define its own conventions, allow-listed bash commands, and project instructions, and Claude Code runs against those when working on that repo's cards.

Sorta.Fit's own `CLAUDE.md` and `.claude/settings.local.json` (the ones that govern this orchestration project) are never copied into a target-repo worktree, even as a fallback. A repo without a `.claude/settings.local.json` is logged with a clear, path-specific warning so the operator can see exactly which repo is missing it.

This card builds on top of the multi-repo registry ([TEAM-1](multi-repo-registry.md)), card-to-repo routing ([TEAM-2](multi-repo-routing.md)), and per-repo worktree isolation (TEAM-3). When no multi-repo registry is configured (`TARGET_REPOS` unset), everything falls back to single-repo behavior and reads settings from `TARGET_REPO`.

## Why

Different target repos commonly have different working conventions:

- **`CLAUDE.md`** — project-specific instructions (test command, lint command, file conventions, "do not touch X" rules) checked into the repo's git history. The frontend and backend repos in a multi-repo setup often have very different test commands and code style rules.
- **`.claude/settings.local.json`** — local Claude Code permissions: which bash commands are allow-listed, which are denied. These vary by repo because each repo has a different toolchain (npm vs. cargo vs. pytest vs. gradle).
- **`.claude/agents/`** — role agent definitions a configured `--agent` resolves against. Because Claude runs in the target repo, these must live in the *target's* `.claude/agents/` (or `~/.claude/agents/`), not sorta.fit's. `setup_worktree` copies the target's `.claude/agents/` into the worktree alongside `settings.local.json`, so uncommitted, machine-local agents still reach the headless run. See [Custom agents](custom-agents.md).

If sorta.fit's own permissions or instructions leaked into a target-repo worktree, Claude would either be denied the commands the target repo actually needs, or run with the wrong project guidance. Per-repo Claude context keeps each repo's working environment intact.

## How It Works

`setup_worktree` (in `sortafit/runner_lib.py`) takes a `repo_root` argument that is the **resolved per-card target repo path**, supplied by `resolve_repo_label_and_path` in the runner. The function operates only on that path — it never reads from `config.sorta_root` for either `CLAUDE.md` or `.claude/settings.local.json`.

```
process_card(issue_key)
  -> resolve_repo_label_and_path(issue_key, adapter, config)   # routed repo
  -> setup_worktree(issue_key, branch_name, repo_root, ...)
        -> git worktree add <card_worktree> <branch_name>      # checks out
                                                                # target repo's
                                                                # CLAUDE.md as-is
        -> if exists, copy <repo_root>/.claude/settings.local.json
                              into <card_worktree>/.claude/
        -> else log warning identifying <repo_root>
```

### `CLAUDE.md`

`CLAUDE.md` is whatever is committed in the target repo's checked-out branch. The `git worktree add` step brings the file into the worktree as part of the normal git checkout — `setup_worktree` never copies, overwrites, or synthesizes a `CLAUDE.md`. If the target repo doesn't have a `CLAUDE.md` at all, Claude Code simply runs without one for that worktree.

### `.claude/settings.local.json`

The settings file is **not** typically committed to git (it's developer-local), so `setup_worktree` copies it explicitly from the target repo's working tree:

```python
settings_src = os.path.join(repo_root, ".claude", "settings.local.json")
if os.path.isfile(settings_src):
    settings_dst_dir = os.path.join(card_worktree, ".claude")
    os.makedirs(settings_dst_dir, exist_ok=True)
    shutil.copy2(settings_src, os.path.join(settings_dst_dir, "settings.local.json"))
else:
    log_warn(
        f"Missing .claude/settings.local.json in {repo_root} — "
        f"Claude Code will rely on other settings sources for permissions "
        f"(see the write-permission precheck)."
    )
```

`shutil.copy2` is byte-faithful and preserves modification time, so the copied file is identical to the source. If the repo happens to have a committed `.claude/settings.local.json` (unusual but allowed), the explicit copy step overwrites the worktree file with the same bytes — a no-op in practice.

Whether the target grants Claude write access is enforced separately by the **write-permission precheck** (see [Runners → Write-permission precheck](../runners.md#write-permission-precheck)): a missing local file is only a soft warning here, but a target that grants `Write`/`Edit` from *no* settings source at all fails the card loudly before setup.

### Missing Settings — Path-specific Warning

If the routed target repo has no `.claude/settings.local.json`, the runner logs a warning that names the offending repo path:

```
Missing .claude/settings.local.json in /abs/path/to/frontend — Claude Code will rely on other settings sources for permissions (see the write-permission precheck).
```

This is the only thing that happens. The runner does not abort, and it does **not** fall back to copying sorta.fit's own settings. The card continues, but Claude Code runs without any local permissions allowlist for that worktree — meaning the user will be prompted on each tool invocation.

The warning identifies `repo_root` explicitly so an operator running multiple repos can see which one is mis-configured at a glance.

### Sorta.Fit's Own Files Are Never Copied

`setup_worktree` reads strictly from the parameterized `repo_root`. There is no code path that reads `config.sorta_root` for either `CLAUDE.md` or `.claude/settings.local.json`. This is invariant — even when the target repo's settings file is missing, the function does not silently substitute sorta.fit's own settings. The unit test suite locks this behavior in.

## Single-repo Fallback

Multi-repo support — including per-repo Claude Code context — is enabled simply by configuring `TARGET_REPOS`. When it is unset, `config.target_repos` is `{}` and `resolve_repo_label_and_path` short-circuits and returns `("", config.target_repo)`, so every card resolves to the single `TARGET_REPO`. `setup_worktree` then operates against that single repo exactly as before — including the `.claude/settings.local.json` copy step, which reads from `TARGET_REPO` instead of any per-card routed path.

In other words: without a registry, single-repo mode is identical to the historical behavior. With a registry, the runners use the per-card routed repo's Claude context.

## Usage

### Per-repo Setup

For each target repo registered in `TARGET_REPOS`, you may add:

- **`CLAUDE.md`** at the repo root — project instructions for Claude Code. Commit it to git so the worktree checkout picks it up automatically. See [Claude Code documentation](https://docs.claude.com/en/docs/claude-code/memory) for the file format.
- **`.claude/settings.local.json`** at the repo root — Claude Code permissions (allow-listed bash commands, denied commands, etc.). Typically not committed to git; lives only in the developer's working tree on the runner host.

Example layout for a two-repo setup:

```
/abs/path/to/frontend/
├── .claude/
│   └── settings.local.json    # frontend's Claude permissions (npm, vitest, ...)
├── CLAUDE.md                   # frontend's project instructions
└── ...

/abs/path/to/backend/
├── .claude/
│   └── settings.local.json    # backend's Claude permissions (uv, pytest, ...)
├── CLAUDE.md                   # backend's project instructions
└── ...
```

Cards labeled `repo:frontend` will get the frontend's `CLAUDE.md` in their worktree and the frontend's `settings.local.json` copied into the worktree's `.claude/` directory. Cards labeled `repo:backend` will get the backend's. See [Multi-repo Routing](multi-repo-routing.md) for how cards resolve to repos.

### What to Put in Each `CLAUDE.md`

Per-repo `CLAUDE.md` should describe **that repo's** conventions:

- Test command (`pytest`, `npm test`, `cargo test`)
- Lint / format commands
- Architecture notes specific to that repo
- Code style rules
- Files / directories that are off-limits

The sorta.fit project's own `CLAUDE.md` (orchestration rules, polling loop semantics, runner conventions) should never be duplicated into a target repo — Claude Code only reads the `CLAUDE.md` in its current working directory, which inside the worktree is the target repo's, not sorta.fit's.

### What to Put in Each `.claude/settings.local.json`

Per-repo settings should grant Claude Code the permissions it needs to do work in that specific repo:

- Allow-list common bash commands the repo's tests / build needs (`npm *`, `pytest`, `cargo build`, etc.)
- Deny destructive commands explicitly if the repo has unusual layouts that need extra protection
- Set MCP server connections specific to that repo

A minimal example (placeholders only — adapt to your project):

```json
{
  "permissions": {
    "allow": [
      "Bash(npm test)",
      "Bash(npm run lint)",
      "Bash(git diff*)"
    ],
    "deny": [
      "Bash(rm -rf*)",
      "Bash(git push --force*)"
    ]
  }
}
```

## Behavior Details

- **Resolved repo flows through `repo_root`.** `setup_worktree`'s signature is unchanged; the runners pass the per-card resolved repo via `resolve_repo_label_and_path`. The settings-copy step is automatically per-repo as a result.
- **No fallback to sorta.fit's settings.** When a target repo is missing `.claude/settings.local.json`, the runner logs a warning and proceeds without any copy. Sorta.fit's own settings are never used.
- **`CLAUDE.md` is always whatever git checks out.** The worktree command reads the file from the target repo's branch — sorta.fit never overwrites it.
- **Single-repo mode unchanged.** When `TARGET_REPOS` is unset, `repo_root` is `config.target_repo`, and the settings copy reads from there. Existing single-repo setups see no change.
- **Missing `.claude/` directory does not raise.** A target repo with neither `.claude/` nor a `settings.local.json` simply produces the warning and continues; no exception, no aborted card.
- **Committed `.claude/settings.local.json`.** If a repo unusually has the file committed, `git worktree add` brings it in, then the explicit `shutil.copy2` overwrites it with the same bytes. Net effect: a no-op.
- **Symlinks vs. copies.** Settings are **copied**, not symlinked. This keeps the worktree self-contained — if the operator edits the source file mid-cycle, the worktree's permissions don't shift under Claude's feet.
- **One code path.** With or without a registry, the same `setup_worktree` code path runs; only the `repo_root` input differs.

## Examples

### Multi-repo with per-repo Claude Code context

```bash
# .env
TARGET_REPO=/abs/path/to/frontend
TARGET_REPOS="frontend=/abs/path/to/frontend,backend=/abs/path/to/backend"
DEFAULT_REPO=frontend
```

```
/abs/path/to/frontend/CLAUDE.md                   # "Run npm test before committing."
/abs/path/to/frontend/.claude/settings.local.json # allow npm, vitest, eslint

/abs/path/to/backend/CLAUDE.md                    # "Run pytest -q before committing."
/abs/path/to/backend/.claude/settings.local.json  # allow uv, pytest, ruff
```

When card `PROJ-101` (labeled `repo:frontend`) runs through the code runner:

1. `resolve_repo_label_and_path` returns `("frontend", "/abs/path/to/frontend")`.
2. `setup_worktree` checks out the frontend's branch into `/abs/path/to/frontend/.worktrees/PROJ-101` — under the **target repo**, so Claude and its tooling run from the frontend, not sorta.fit. The base `.worktrees/` is added to the frontend's `.git/info/exclude` so it never shows up in the frontend's `git status`. The worktree contains the frontend's `CLAUDE.md`.
3. `/abs/path/to/frontend/.worktrees/PROJ-101/.claude/settings.local.json` is copied from `/abs/path/to/frontend/.claude/settings.local.json`.
4. Claude Code runs in the worktree with the frontend's project instructions and permissions.

When card `PROJ-102` (labeled `repo:backend`) runs, the same sequence resolves to the backend's repo and the backend's Claude context. Because each worktree lives under its own target repo, the two repos can never collide on a shared worktree path.

### Target repo that grants no write permission

Under `claude -p` there is no interactive approver, so a repo that grants Claude neither `Write` nor `Edit` (e.g. one with no `.claude/settings.local.json`, or one whose allow-list has only `Bash(...)` entries) would let Claude read the spec but silently write nothing. The runner runs a **write-permission precheck** before setup:

```
Sorta.Fit: Claude Code has no Write/Edit permission for /abs/path/to/backend in headless mode ...
```

The card fails immediately with an actionable comment instead of a silent zero-commit run, and is parked (not retried) until a human replies with a `---` note. The precheck inspects the target's `.claude/settings.local.json`, `.claude/settings.json`, and the user-level `~/.claude/settings.json`; if writes are granted by a source it can't see (e.g. a managed policy), set `PERMISSION_PRECHECK=false`. Sorta.fit's own `.claude/settings.local.json` is **never** copied or consulted as a fallback.

### Single-repo mode

```bash
TARGET_REPO=/abs/path/to/repo
# TARGET_REPOS unset
```

Every card resolves to `TARGET_REPO=/abs/path/to/repo`. `setup_worktree` copies `/abs/path/to/repo/.claude/settings.local.json` into each worktree. Behavior is identical to historical single-repo operation.

## Related Features

- [Multi-repo Registry](multi-repo-registry.md) — `TARGET_REPOS` config foundation.
- [Multi-repo Routing](multi-repo-routing.md) — card-to-repo resolution via `repo:<key>` labels.
- [Custom Agents](custom-agents.md) — agent definitions in target repo `.claude/agents/`.
- [Security](security.md) — broader sandboxing and permission notes.
