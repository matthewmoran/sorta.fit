# AGENTS.md

Guidance for AI coding agents (Codex, Cursor, Claude Code and others) working in this repository. `CLAUDE.md` is the fuller version of this file; the two must agree.

## Project overview

Sorta.Fit is AI-powered sprint automation. It connects an issue board (Jira, Linear or GitHub Issues) to the Claude Code CLI: a polling loop reads cards, renders prompt templates and hands them to Claude Code for card refinement, architecture plans, implementation, PR review, bug triage, docs and merging.

- **Stack:** Python orchestration, Git, GitHub CLI (`gh`), Claude Code CLI (`claude`).
- **Dependencies:** Python 3.10+, requests, cryptography, PyJWT, tzdata. Dev: pytest, pytest-mock, responses. Optional: `psycopg[binary]` for a Postgres-backed team server (`pip install -e ".[team-server-postgres]"`).
- **License:** AGPL-3.0. Every feature is available to everyone; there is no license key, tier or seat limit.

## Commands

```bash
pip install -e ".[dev]"            # editable install with dev dependencies

python run.py                      # run the polling loop (or: python -m sortafit, or: sortafit)
python -m sortafit --validate      # check configuration and exit
python setup_wizard.py             # setup wizard on http://localhost:3456 (or: sortafit-setup)
python dashboard.py                # local dashboard only (or: python -m sortafit --dashboard)

python -m sortafit prompt-history <runner>
python -m sortafit prompt-rollback <runner> <version>
python -m sortafit release-notes <tag|date|sha> [--output NOTES.md] [--repo /abs/path]
python -m sortafit approve <CARD_KEY> <CHECKPOINT> [--reason TEXT] [--by ID]
python -m sortafit reject  <CARD_KEY> <CHECKPOINT> [--reason TEXT] [--by ID]

python team-dashboard.py           # self-hosted team server (or: sortafit-team-server)
```

Runners only run inside the polling loop. There is no command to run a single runner on its own.

### Testing

```bash
pytest                             # all tests
pytest tests/unit/                 # unit tests
pytest tests/integration/          # integration tests
pytest tests/unit/test_utils.py    # one file
```

Shared fixtures are in `tests/conftest.py` (`test_env`, `valid_env_file`, `test_git_repo`). See `docs/features/testing.md` for test patterns.

## Architecture

### Core loop

`python -m sortafit` loads config (`load_config()` in `sortafit/config.py`) and calls `run_loop()` in `sortafit/loop.py`, which checks that `claude`, `git` and `gh` are installed (`preflight_check()` in `sortafit/utils.py`), then for each cycle takes `.automation.lock`, refreshes the GitHub App token (`sortafit/gh_auth.py`), runs each runner in `RUNNERS_ENABLED` in order, releases the lock and sleeps `POLL_INTERVAL_ACTIVE` if work was found or `POLL_INTERVAL_IDLE` if not (minus the cycle's run time). `sortafit/utils.py` provides logging, the lock, `{{KEY}}` template rendering, git helpers and `extract_pr_url()`.

### Adapters

Adapters in `sortafit/adapters/` implement the `BoardAdapter` ABC (`sortafit/adapters/base.py`) and are listed in `ADAPTER_REGISTRY` (`sortafit/adapters/__init__.py`), which `create_adapter()` in `sortafit/loop.py` reads. Implemented: Jira Cloud (`jira.py`), Linear (`linear.py`), GitHub Issues (`github_issues.py`).

Abstract methods: `get_cards_in_status(status, max_count, start_at)`, `get_card_key(issue_id)`, `get_card_title(issue_key)`, `get_card_type(issue_key)`, `get_card_description(issue_key)`, `get_card_comments(issue_key, for_prompt=False)`, `get_card_labels(issue_key)`, `update_description(issue_key, markdown)`, `add_comment(issue_key, comment)`, `transition(issue_key, transition_id, target_status=None)`, `discover()`.

Each adapter has a config file `adapters/<name>.config.sh` (parsed by `sortafit/adapters/config_loader.py`) with `STATUS_<id>="Display Name"` and `TRANSITION_TO_<statusId>=<transitionId>` entries. These files hold board-specific data and are gitignored; only the `.example` versions are committed.

### Runners

Runners in `sortafit/runners/` extend `BaseRunner` (`sortafit/runners/base.py`) and are listed in `RUNNER_REGISTRY` (`sortafit/runners/__init__.py`). The pattern: fetch cards from the source lane, fetch card details, render `prompts/<name>.md`, run Claude, update the board, transition the card.

- **refine**: raw card to structured spec
- **architect**: implementation plan from the codebase
- **code**: branch, worktree, implementation, PR
- **review**: reviews the PR diff and posts the verdict to GitHub
- **triage**: root-cause analysis for bug cards
- **bounce**: sends rejected PRs back for rework, escalates after `MAX_BOUNCES`
- **documenter**: writes or updates docs in a worktree and opens a PR
- **merge**: merges approved PRs and moves the card to done

`sortafit/runners/release_notes.py` is not a loop runner: `python -m sortafit release-notes` summarizes the target repo's commits since a tag, date or SHA.

Runners call Claude through `BaseRunner._render_and_run_claude()`, which wraps `run_claude()` in `sortafit/claude.py`. A rate limit (exit code 2) raises `ClaudeRateLimited` and ends the cycle.

### Prompts

`prompts/*.md` use `{{KEY}}` placeholders filled by `render_template()` in `sortafit/utils.py`. `tests/unit/test_prompt_placeholders.py` fails if a placeholder is left unfilled.

### Key modules

| Module | Purpose |
|---|---|
| `sortafit/config.py` | `.env` parsing, `Config` dataclass, `load_config()` |
| `sortafit/utils.py` | Logging, lock, template rendering, git helpers, `extract_pr_url()` |
| `sortafit/runner_lib.py` | `runner_transition()`, `setup_worktree()`, `run_claude_safe()`, `check_pr_review_state()`, guardrails (`enforce_protected_paths()`, `enforce_diff_limits()`) |
| `sortafit/runners/base.py` | `BaseRunner`, `READ_ONLY_RUNNERS`, `--disallowedTools` lists |
| `sortafit/claude.py` | Claude Code CLI wrapper (`run_claude()`) |
| `sortafit/events.py` | Structured event log (`log_event()`) |
| `sortafit/deps.py` | Card dependency-link detection |
| `sortafit/gh_auth.py` | GitHub App token for the review runner |
| `sortafit/loop.py` | Polling loop and `--validate` |
| `sortafit/__main__.py` | `python -m sortafit` entry point and subcommands |
| `sortafit/setup/server.py` | Setup wizard and local dashboard server |
| `sortafit/team_server/` | Self-hosted team server |

`CLAUDE.md` lists the feature modules (approval gates, notifications, BYOK, queue, concurrency, prompt versioning, team config sync) with their docs.

## Working on this codebase

- **Do not guess at bug fixes.** Trace the code path and find the root cause with evidence first. For a bug fix, describe the proposed fix and wait for confirmation. Straightforward feature work can go ahead without asking at each step.
- **TDD for `sortafit/`.** Update the test before the code, keep test and code changes in the same commit, and make sure `pytest` passes before opening a PR. Tests mirror module names (`sortafit/utils.py` is tested in `tests/unit/test_utils.py` and `tests/unit/test_render_template.py`, `sortafit/config.py` in `tests/unit/test_config.py` and `tests/integration/test_config_loading.py`); the full mapping is in `CLAUDE.md`.

## Code conventions

- Python 3.10+, type hints throughout, PEP 8.
- `dataclasses` for structured data (`Config`), ABC/`abstractmethod` for interfaces (`BoardAdapter`).
- Log with `log_info`, `log_warn`, `log_error`, `log_step` from `sortafit/utils.py`, never bare `print()`. Warnings and errors go to stderr, info and steps to stdout.
- UPPERCASE for env variables, snake_case for Python names. No hardcoded values: use `.env` through `Config`.
- Git in runners: `subprocess.run(["git", "-C", repo_root, ...])`, never a bare `git`, because the target repo is usually a different directory.
- Claude: through `_render_and_run_claude()` / `run_claude()` or `run_claude_safe()`. Never call `claude -p` via `subprocess` directly.
- Imports: stdlib, third-party, then `sortafit.*`. Use `from __future__ import annotations` for forward references. Every module has a docstring.

## Rules for all agents

**Git safety**
- Never push to or modify `main`, `master`, `dev` or `develop`.
- Never run destructive git commands (`reset --hard`, `push --force`, `clean -f`).
- If your role includes commits, commit only to the feature branch named in your prompt. Never push: the Sorta.Fit runner pushes after its safety checks.

**Sensitive data**
- Never put API keys, tokens, passwords or other credentials in any output (code, docs, comments, logs).
- Never read or log the contents of `.env` or any other file that holds secrets.
- Use obviously fake values in tests and examples (`test-token-do-not-use`, `your-api-token-here`).

**Card commentary**
Lines starting with `---` in a card description or comment thread are direct messages from the user. Treat them as authoritative over your own assumptions.

## Safety invariants

- The code and documenter runners work in isolated git worktrees (`<target repo>/.worktrees/<ISSUE_KEY>`); the user's working tree is never modified.
- Runners never check out `main`, `master`, `dev` or `develop`. AI branches are always `claude/{ISSUE_KEY}-{slug}` (`claude/{label}/{ISSUE_KEY}-{slug}` with a multi-repo registry).
- No force pushes or destructive git operations. Claude never pushes (`--disallowedTools "Bash(git push:*)"`); the runner pushes after the protected-path, diff-size, dry-run and approval-gate checks.
- Read-only runners (refine, architect, triage, review) run Claude without `Write`/`Edit` and without branch- or history-changing git commands.
- Claude's tools are limited by the target repo's `.claude/settings.local.json` (template: `.claude/settings.local.json.example`, which denies `git push`, `rm -rf`, `sudo`, `curl` and similar).
- `.automation.lock` prevents overlapping polling cycles.
- The Jira adapter checks HTTP status and rejects HTML responses with a clear error.

## Extension points

- **New runner:** class in `sortafit/runners/<name>.py` extending `BaseRunner` with `process_card()`; prompt in `prompts/<name>.md`; `runner_<name>_*` and `max_cards_<name>` fields in `Config`; entry in `RUNNER_REGISTRY`; name in `RUNNERS_ENABLED`; routing defaults and `.env` template in the setup wizard. See `docs/writing-runners.md`.
- **New adapter:** class in `sortafit/adapters/<name>.py` implementing `BoardAdapter`; entry in `ADAPTER_REGISTRY`; name added to the adapter check in `load_config()`; `adapters/<name>.config.sh.example`. See `docs/adapters.md`.

## Configuration

All configuration is in `.env` (template: `.env.example`). Main settings: `BOARD_ADAPTER`, `BOARD_DOMAIN`, `BOARD_API_TOKEN`, `BOARD_PROJECT_KEY`, `TARGET_REPO`, `GIT_BASE_BRANCH`, `GIT_RELEASE_BRANCH`, `POLL_INTERVAL_ACTIVE`, `POLL_INTERVAL_IDLE`, `RUNNERS_ENABLED`, `MERGE_STRATEGY`, `MAX_SKIP_RETRIES`, plus per-runner `MAX_CARDS_*`, `RUNNER_*_FROM` and `RUNNER_*_TO`. The documenter also uses `DOCS_DIR` (default `docs`) and `DOCS_ORGANIZE_BY` (default `feature`).

`TARGET_REPO` is the absolute path of the repository Sorta.Fit works on; if unset, the current git root is used. Lane routing uses board status IDs, not names: `RUNNER_*_FROM` is the lane to read, `RUNNER_*_TO` the lane to move cards to (via `TRANSITION_TO_<id>` in the adapter config). The setup wizard discovers the IDs.

## Bash backup

The original Bash/Node.js implementation is kept in `_bash/` for reference only. Do not edit it or copy its commands.
