# Sorta.Fit

Autonomous sprint execution powered by Claude Code. Sorta.Fit connects your issue board to Claude Code, polls for cards, and runs them through a configurable pipeline: spec refinement, implementation in isolated worktrees, PR creation, code review, and bug triage.

It runs in the background on your computer, so as long as the computer is on, your board keeps moving. Add human review gates where you want them, or let it handle everything.

```
     [To Do] --refine--> [Refined] --architect--> [Architected] --you--> [Agent] --code--> [QA] --review--> [QA] --you--> [Done]
```

## Why Sorta.Fit

- **Uses your Claude subscription.** Sorta.Fit drives the Claude Code CLI, so its runs count against your existing Claude plan instead of per-token API billing. (Prefer API billing? [Bring your own key](docs/features/byok-api-key.md).)
- **Works with free tools.** Jira's free plan covers up to 10 users, and GitHub's free tier has everything Sorta.Fit needs. There's nothing extra to buy.
- **Runs on your machine.** No cloud infrastructure, no CI minutes, no hosted agents. It uses your local environment.
- **Works with your board.** Sorta.Fit connects to the board you already use: Jira Cloud, Linear, or GitHub Issues.

## How It Works

Sorta.Fit can live anywhere on your machine. Point `TARGET_REPO` (or `TARGET_REPOS` for several repos) at the project it should work on; it reads your code, runs your tests, and commits to `claude/*` branches in isolated worktrees there.

1. **Loop** (`sortafit/loop.py`) starts a polling loop that runs every `POLL_INTERVAL_ACTIVE` seconds when there was work and every `POLL_INTERVAL_IDLE` seconds when there wasn't.
2. Each cycle, it runs the enabled **runners** in order.
3. Each runner queries your issue board for cards in its pickup lane using the **adapter** interface.
4. For each card, the runner renders a **prompt template** with the card's details and passes it to Claude Code CLI.
5. Claude's output is written back to the board (updated descriptions, comments, transitions) and/or to GitHub (branches, PRs, reviews).

The adapter layer means Sorta.Fit is not tied to any one board. Implement the `BoardAdapter` interface (`sortafit/adapters/base.py`) for your platform and everything else works unchanged. See [Board adapters](docs/adapters.md).

## Requirements

- **Python 3.10+** ([python.org](https://python.org))
- **Git** ([git-scm.com](https://git-scm.com/downloads); on Windows, Git for Windows)
- **Claude Code CLI** ([claude.ai/code](https://claude.ai/code)), signed in (run `claude` once to log in)
- **GitHub CLI** ([cli.github.com](https://cli.github.com)), signed in with `gh auth login`

The runner checks for `git`, `claude`, and `gh` every time it starts.

### Claude Code Permissions

Sorta.Fit runs Claude Code in isolated worktrees to implement cards. Claude Code runs **headless** (`claude -p`) with no interactive approver, so it needs the **target repo** to grant `Write`/`Edit` (and the bash commands it uses) via `.claude/settings.local.json`. Without those grants Claude reads the spec but can't write any code, so the `code` and `documenter` runners run a **write-permission precheck** and fail the card with instructions instead of producing a silent zero-commit run. (Set `PERMISSION_PRECHECK=false` only if writes are granted by a source the precheck can't see, e.g. a managed policy.)

Copy the example file into **each target repo** to get started:

```bash
cp .claude/settings.local.json.example .claude/settings.local.json
```

This file is gitignored (it's user-specific) so each developer needs their own copy. See [Runners → Write-permission precheck](docs/runners.md#write-permission-precheck) and [`SETUP_CMD`](docs/runners.md#dependency-setup) for how the runner installs the target's toolchain (e.g. when the JS project isn't at the repo root).

Everything Claude loads comes from the **target repo**, not sorta.fit: its `CLAUDE.md`, `.claude/settings.local.json`, and `.claude/agents/`. If you configure `CLAUDE_AGENT`/`RUNNER_*_AGENT`, put the agent files in the target repo's `.claude/agents/` (or `~/.claude/agents/`); see [Custom agents](docs/features/custom-agents.md). When a card fails, the reason is recorded in `.sorta/failures.log` (and `.sorta/events.jsonl`), so you can review it without opening the board. See [Reviewing failures](docs/runners.md#reviewing-failures).

## Quick Start

```bash
git clone https://github.com/matthewmoran/sorta.fit.git
cd sorta.fit
```

### 1. Install the Python dependencies

**Windows** (Python from python.org):

```powershell
python -m pip install -e .
```

**macOS / Linux:** most system Pythons refuse a global `pip install`, so use a virtual environment:

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e .
```

Run `source .venv/bin/activate` again in any new terminal before starting Sorta.Fit. The setup wizard starts the runner with the same Python it was launched with, so start the wizard from the environment you installed into.

### 2. Run the setup wizard (recommended)

**Windows:** double-click `setup.bat` (or run `python setup_wizard.py`)

**macOS / Linux:**
```bash
bash setup.sh
```

The wizard opens at http://localhost:3456 and walks you through:
1. Checking dependencies
2. Connecting to your board and discovering statuses/transitions
3. Selecting which runners to enable and configuring their pickup and result lanes
4. Git settings: the target repo, base branch, and polling options
5. An optional multi-repo registry
6. Reviewing and saving your `.env` and adapter config
7. A runner dashboard that shows the `.claude/settings.local.json` your target repo needs and starts or stops the runner

### Or set it up by hand

1. Copy `.env.example` to `.env` and fill in your values.
2. Copy `adapters/<board>.config.sh.example` (e.g. `adapters/jira.config.sh.example`) to `adapters/<board>.config.sh` and fill in your status and transition IDs. The setup wizard's board-discovery step finds these IDs for you.
3. Check the configuration, then start the runner:

```bash
python -m sortafit --validate
python run.py
```

**Windows:** you can also double-click `run.bat`. **macOS / Linux:** `bash run.sh` does the same.

For a complete reference of every configuration variable, see the [Setup Guide](docs/setup-guide.md).

## Runners

| Runner | What It Does | Default Flow |
|--------|-------------|-------------|
| `refine` | Generates structured spec from card | To Do --> Refined |
| `architect` | Analyzes codebase, enriches spec with implementation plan | Refined --> Architected |
| `code` | Implements card, creates branch and PR | Agent --> QA |
| `review` | Reviews PR diff, posts GitHub review | QA --> QA (stays) |
| `triage` | Analyzes bug report, writes triage to card | To Do --> Refined |
| `bounce` | Moves rejected PRs back for rework | QA --> Agent |
| `merge` | Merges approved PRs, transitions card to done | QA --> Done |
| `documenter` | Generates docs from card spec, opens PR | (configurable) |
| `release-notes` | Generates grouped changelog from git history | Manual run |

Each runner's pickup and result lanes are configurable. The defaults above match the suggested human-gates workflow.

Full documentation: [docs/runners.md](docs/runners.md)

## Features

Most features are opt-in through `.env`, and each page lists its settings.

- **[Local dashboard](docs/features/local-dashboard.md)**: live runner status, event log, analytics, and raw logs at `http://127.0.0.1:3456/dashboard`.
- **[Smart retry & failure classification](docs/features/failure-classification.md)**: classifies why a card failed and picks the retry strategy most likely to fix it.
- **[Dry-run mode](docs/features/dry-run-mode.md)**: run the full pipeline with every push, PR, and board write suppressed and recorded to a report.
- **[Prompt versioning & rollback](docs/features/prompt-versioning.md)**: automatic prompt snapshots plus `sortafit prompt-history` / `prompt-rollback`.
- **[Diff-size limits & protected paths](docs/features/diff-size-limits.md)**: reject oversized PRs and changes to files a human should own.
- **[Dependency detection](docs/features/dependency-detection.md)**: skip cards whose blockers are still open, with optional stacked-branch chaining.
- **[Parallel card processing](docs/features/parallel-card-processing.md)**: work several cards at once in isolated worktrees, with [conflict detection](docs/features/implicit-conflict-detection.md) serializing cards that touch the same files.
- **[Priority queue](docs/features/parallel-queue.md)**: order each batch by priority labels, board priority, age, and bounce count.
- **[Multi-repo routing](docs/features/multi-repo-routing.md)**: drive several repositories from one board using `repo:<name>` labels.
- **[BYOK](docs/features/byok-api-key.md) with [usage & budget tracking](docs/features/byok-usage-tracking.md)**: use your own Anthropic API key and track per-card cost against a monthly budget.
- **[Slack](docs/features/slack-notifications.md) & [Teams](docs/features/teams-notifications.md) notifications**: post card pickups, PRs, reviews, bounces, and errors to chat.
- **[Approval gates](docs/features/approval-gates.md)**: hold pushes and merges until a human approves.
- **[Self-hosted team server](docs/features/team-dashboard.md)**: aggregate events from multiple machines into one shared team dashboard.
- **[Team analytics](docs/features/team-analytics.md)**: sprint-level KPIs (throughput, cycle time, bounce rate, cost per sprint) in the dashboard.

## Workflow Options

### Human Gates (recommended)

You review specs before implementation starts, and review PRs before merging. The automated pipeline handles everything in between.

```
[To Do] --refine--> [Refined] --you--> [Agent] --code--> [QA] --review--> [QA] --you--> [Done]
```

### Fully Autonomous

Everything automated end-to-end. The merge runner closes the loop by merging approved PRs and transitioning cards to Done.

```
[To Do] --refine--> [Refined] --architect--> [Agent] --code--> [QA] --review--> [QA] --merge--> [Done]
```

## Supported Boards

| Board | Status |
|-------|--------|
| Jira Cloud | Ready |
| Linear | Ready |
| GitHub Issues | Ready |

Adapter documentation and how to write your own: [docs/adapters.md](docs/adapters.md)

## Safety

- **Worktrees.** The `code` and `documenter` runners work in isolated git worktrees, so your own checkout is never modified.
- **Protected branches.** Sorta.Fit never checks out or pushes to branches named `main`, `master`, `dev`, or `develop`.
- **Pre-push checks.** Before anything is pushed, the runner can block changes to protected paths and oversized diffs, and wait for an approval. Claude itself cannot push.
- **Lock file.** A new cycle never starts while the previous one is still running.
- **No force push.** Sorta.Fit never runs `git push --force` or other destructive git commands.
- **Branch naming.** Every branch Sorta.Fit creates starts with `claude/` and includes the issue key.

## Contributing

Contributions are welcome. See [docs/contributing.md](docs/contributing.md) for the fork-branch-PR workflow, code style guide, and instructions for adding runners and adapters.

## License

AGPL-3.0. See [LICENSE](LICENSE).

---

*Dedicated to Becky, my favorite runner.*
