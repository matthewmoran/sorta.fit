# Sorta.Fit -- Setup Guide

This guide covers manual setup for technical users who prefer working from the terminal rather than the setup wizard.

## Prerequisites

| Tool | Version | Purpose | Install |
|------|---------|---------|---------|
| Python | 3.10+ | Runs Sorta.Fit | https://python.org |
| Git | recent | Branches, worktrees, commits | https://git-scm.com/downloads |
| Claude Code CLI | latest | Refines, plans, codes, and reviews (`claude -p`) | https://claude.ai/code |
| GitHub CLI (`gh`) | latest | Opens PRs, posts reviews, merges | https://cli.github.com |

Check everything is installed and signed in:

```bash
python --version      # python3 --version on macOS / Linux
git --version
claude --version
gh --version
gh auth status        # if you're not logged in, run: gh auth login
```

Claude Code must be signed in as well — run `claude` once and complete the login. Sorta.Fit uses your Claude subscription by default; see [BYOK](features/byok-api-key.md) to use an Anthropic API key instead.

## Install

```bash
git clone https://github.com/matthewmoran/sorta.fit.git
cd sorta.fit
```

**Windows** (Python from python.org):

```powershell
python -m pip install -e .
```

**macOS / Linux** — most system Pythons refuse a global `pip install` ("externally-managed-environment"), so use a virtual environment:

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e .
```

Activate the environment (`source .venv/bin/activate`) in every new terminal before running Sorta.Fit.

This installs the runtime dependencies (`requests`, `PyJWT`, `cryptography`, `tzdata`) and the `sortafit`, `sortafit-setup`, and `sortafit-team-server` commands. For development, install the test tools too: `python -m pip install -e ".[dev]"`.

## Directory Structure

```
sorta.fit/
  sortafit/                 # The Python package
    loop.py                 # Main polling loop
    config.py               # Loads and validates .env
    runner_lib.py           # Shared runner helpers (worktrees, transitions, Claude calls)
    adapters/               # Board adapters: jira.py, linear.py, github_issues.py
    runners/                # One module per runner: refine, architect, code, review, ...
    setup/server.py         # Setup wizard + local dashboard server (port 3456)
    team_server/            # Optional self-hosted team server
  adapters/                 # Your board's status/transition IDs (<board>.config.sh)
  prompts/                  # Prompt templates rendered for each runner
  setup/                    # Wizard and dashboard pages
  docs/                     # Documentation (and the sorta.fit site)
  run.py, run.bat, run.sh   # Start the runner
  setup_wizard.py, setup.bat, setup.sh   # Start the setup wizard
  .env.example              # Every configuration variable, documented
```

## Creating .env

Copy the example file and fill in your values:

```bash
cp .env.example .env
```

Open `.env` in your editor and configure the following variables.

Each line is `KEY=value`. Values may be wrapped in `"double"` or `'single'` quotes, and anything after ` #` (a space, then a hash) on an unquoted value is treated as a comment — so `POLL_INTERVAL_ACTIVE=300  # 5 minutes` works, and a value that itself contains ` #` must be quoted. A blank value (`KEY=`) means "use the default" — for example `GIT_BASE_BRANCH=` is `main` and `PERMISSION_PRECHECK=` stays on (the one exception is `QUEUE_PRIORITY_LABELS=`, which turns priority-label scoring off). Numeric settings must be whole numbers; anything else stops startup with a one-line error naming the setting. Files saved by Windows PowerShell (UTF-8 with BOM, CRLF line endings) are fine.

### Required Variables

| Variable | Description | Example |
|----------|-------------|---------|
| `BOARD_ADAPTER` | Which issue board adapter to use | `jira` |
| `BOARD_DOMAIN` | Your board's domain (no protocol) | `mycompany.atlassian.net` |
| `BOARD_API_TOKEN` | API token for authentication | `ATATTx...` (Jira API token) |
| `BOARD_PROJECT_KEY` | The project key on your board | `PROJ` |

### Optional Variables

| Variable | Default | Description |
|----------|---------|-------------|
| `GIT_BASE_BRANCH` | `main` | The base branch for new feature branches |
| `POLL_INTERVAL_ACTIVE` | `300` | Seconds between cycle starts after a cycle that found work (the cycle's own runtime is subtracted) |
| `POLL_INTERVAL_IDLE` | `900` | Seconds between cycle starts after a cycle that found nothing; also the wait after a rate limit with no known reset time |
| `POLL_INTERVAL` | (empty) | Legacy single interval; used for both of the above when they are unset, blank, or `0` |
| `CLAUDE_TIMEOUT_MINUTES` | `60` | Maximum minutes for one Claude Code run before it is stopped and the card fails; `0` = no limit |
| `MAX_CARDS_REFINE` | `5` | Maximum cards to refine per cycle |
| `MAX_CARDS_CODE` | `2` | Maximum cards to implement per cycle |
| `RUNNERS_ENABLED` | `refine,code` | Comma-separated list of runners to run |
| `TARGET_REPO` | (current git root) | Absolute path to the repository sorta.fit operates on. Always required. Used as the single-repo fallback when `TARGET_REPOS` is empty |
| `TARGET_REPOS` | (empty) | Multi-repo registry: comma-separated `label=path` pairs (e.g. `frontend=/abs/path,backend=/abs/path`). Labels use letters, digits, `.`, `_` and `-`. See [Multi-Repo Routing](features/multi-repo-routing.md) |
| `DEFAULT_REPO` | (empty) | Registry key used when a card has no `repo:` label. Must match a key in `TARGET_REPOS` |
| `MERGE_STRATEGY` | `merge` | How to merge PRs: `merge`, `squash`, or `rebase` |
| `GIT_RELEASE_BRANCH` | (empty) | Release branch for promotion PRs after merge |
| `MAX_SKIP_RETRIES` | `3` | Most batches a runner fetches per cycle while no card in a batch succeeds |
| `MAX_CARDS_ARCHITECT` | `5` | Maximum cards to architect per cycle |
| `MAX_CARDS_BOUNCE` | `10` | Maximum cards to check for bounces per cycle |
| `MAX_CARDS_MERGE` | `10` | Maximum cards to check for merge per cycle |
| `MAX_CARDS_DOCUMENTER` | `5` | Maximum cards to document per cycle |
| `DOCS_DIR` | `docs` | Target directory for generated documentation |
| `DOCS_ORGANIZE_BY` | `feature` | How to organize generated doc files |
| `BOARD_EMAIL` | (empty) | Your board account email (required for Jira) |
| `DEPS_CHECK_ENABLED` | `false` | Enable [dependency detection](features/dependency-detection.md) for code and architect runners |
| `DEPS_DONE_STATUSES` | (falls back to `RUNNER_MERGE_TO` when missing or blank) | Comma-separated status IDs considered "done" for dependency resolution |
| `DEPS_COMMENT_MODE` | `first` | Board comment behavior for blocked cards: `first`, `always`, or `never` |
| `DEPS_CHECK_PARENTS` | `false` | Whether parent links are treated as blocking dependencies |
| `DASHBOARD_ENABLED` | `true` | Set to `false` to stop the [local dashboard](features/local-dashboard.md) (`sortafit --dashboard`) from starting |
| `PROMPT_VERSIONING` | `true` | Snapshot each runner's prompt when it changes so it can be [rolled back](features/prompt-versioning.md) |
| `SMART_RETRY` | `true` | After a bounce, rework the card with the per-category retry prompt |

### Jira-Specific Notes

For Jira Cloud, `BOARD_API_TOKEN` is an API token generated at https://id.atlassian.com/manage-profile/security/api-tokens. The `BOARD_EMAIL` variable is required for Jira because authentication uses `email:token` as basic auth credentials.

## Setting Up Adapter Config

Each adapter needs a config file containing your board's status IDs and transition IDs. These are unique to your project's workflow.

### Step 1: Discover Your IDs

The easiest way is the setup wizard's **Connect Board** step, which discovers your statuses and transitions and writes the adapter config for you.

From the terminal, once `.env` has your board settings:

```bash
python -c "from sortafit.config import load_config; from sortafit.loop import create_adapter; print(create_adapter(load_config()).discover())"
```

This will output something like:

```
=== Statuses ===
10000 - To Do
10070 - Refined
10069 - Agent
10001 - In Progress
10036 - QA
10002 - Done

=== Transitions (from first issue) ===
11 - To Do -> To Do
5 - Refine -> Refined
4 - Agent -> Agent
21 - In Progress -> In Progress
3 - QA -> QA
31 - Done -> Done
```

### Step 2: Create the Adapter Config

Copy the example and fill in the IDs from the discovery output:

```bash
cp adapters/jira.config.sh.example adapters/jira.config.sh
```

Edit `adapters/jira.config.sh` with the status and transition IDs matching your project. The file contains `STATUS_*` variables (used to query cards in each lane) and `TRANSITION_*` variables (used to move cards between lanes). It uses the same syntax as `.env`: an optional `export ` prefix, single or double quotes, and ` # comments` are all accepted.

## Platform-Specific Notes

### Windows

- Use Python from python.org. If `python` opens the Microsoft Store, the Store alias is shadowing it: turn it off under *Settings → Apps → Advanced app settings → App execution aliases*.
- PowerShell and Command Prompt both work; Git Bash is not required by Sorta.Fit itself. Claude Code on Windows needs Git for Windows installed.
- The `.bat` launchers (`setup.bat`, `run.bat`, `dashboard.bat`) call the `python` on your PATH, so install the dependencies into that Python.

### macOS / Linux

- Activate your virtual environment before `bash setup.sh` or `bash run.sh`; both launchers use the `python3` on your PATH.

## Running

```bash
python -m sortafit --validate   # check config, adapter file, and BYOK key, then exit (also: python -m sortafit run --validate)
python run.py                   # start the polling loop (same as: python -m sortafit, run.bat, bash run.sh)
python dashboard.py             # local dashboard only, at http://localhost:3456
```

A configuration problem (for example a non-numeric `MAX_CARDS_CODE`) stops startup with a single `[ERROR] Configuration error: ...` line naming the setting. With BYOK, only a definite key rejection (HTTP 401/403) stops startup; if the key can't be checked (network error, rate limit, API overload) a warning is logged and the runner continues.

Before the first cycle the loop checks that `claude`, `git`, and `gh` are available (preflight). Then each cycle it:
1. Takes the `.automation.lock` so cycles never overlap — on every platform it checks whether the process that holds the lock is still running, and it never removes a lock owned by another live runner
2. Runs each runner in `RUNNERS_ENABLED`, in order
3. Sleeps `POLL_INTERVAL_ACTIVE` seconds if any card was processed, `POLL_INTERVAL_IDLE` if not (minus the time the cycle took)

Press Ctrl+C to stop. Runners are not started individually — to run just one, list only it in `RUNNERS_ENABLED`.

## Troubleshooting

### Missing Python Packages

```
ModuleNotFoundError: No module named 'requests'
```

The dependencies aren't installed in the Python you launched. Run `python -m pip install -e .` with that same Python — on macOS / Linux, activate your virtual environment first. If the runner was started from the setup wizard, check `runner.log`; the wizard starts the runner with the same Python the wizard itself is running under.

### Missing Tools

```
[ERROR] 'claude' is not installed.
```

The preflight check (`preflight_check` in `sortafit/utils.py`) makes sure `claude`, `git`, and `gh` are on your PATH when the loop starts. On Windows, `gh` is also found in its standard install folder (`%ProgramFiles%\GitHub CLI\gh.exe`) even if that folder isn't on PATH. Install whichever tool is reported missing using the URL shown in the error message.

### API Token Issues (Jira)

```
{"errorMessages":["Issue does not exist or you do not have permission"]}
```

Common causes:
- `BOARD_API_TOKEN` has expired or been revoked. Generate a new one.
- `BOARD_EMAIL` does not match the email associated with the API token.
- The token does not have permission to access the project specified in `BOARD_PROJECT_KEY`.
- `BOARD_DOMAIN` is wrong (it should be just the domain, e.g., `mycompany.atlassian.net`, not a full URL).

### Stale Lock File

```
[WARN] Previous cycle (PID 12345) still running. Skipping.
```

This means another Sorta.Fit runner (possibly in a different terminal or started by the setup wizard) is mid-cycle; only one runner can work the board at a time. The loop clears a lock left by a process that is no longer running on its own. If a lock still won't clear, make sure no other Sorta.Fit runner is running, then delete the `.automation.lock` folder in the sorta.fit directory.

### No Cards Found

If runners report "No cards in [lane]" but you see cards on your board:
- Verify the `RUNNER_*_FROM` status IDs in `.env` and the IDs in your adapter config.
- Re-run discovery (the wizard's Connect Board step, or the command in [Step 1](#step-1-discover-your-ids)) to confirm the correct status IDs.
- Ensure the cards are in the correct project (`BOARD_PROJECT_KEY`).

### Claude Failures

If Claude returns empty results or errors:
- Check that `claude --version` works from the terminal.
- Ensure you are authenticated with Claude Code (`claude` should open an interactive session).
- Large card descriptions may exceed context limits. Check the prompt template output for truncation.
