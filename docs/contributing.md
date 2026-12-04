# Contributing to Sorta.Fit

Sorta.Fit is a Python 3.10+ project licensed under AGPL-3.0 (see `LICENSE`). Contributions you submit are released under the same license. This guide covers the development setup, the test workflow, code conventions, and how changes get reviewed and merged.

[`CLAUDE.md`](../CLAUDE.md) at the repository root is the reference for architecture, module layout and safety rules. This page repeats the parts a contributor needs day to day.

## Development setup

You need Python 3.10 or newer and Git. The test suite does not call the GitHub CLI (`gh`) or the Claude Code CLI (`claude`), so you only need those to run Sorta.Fit against a real board. Node.js is optional: a handful of tests load the setup wizard and dashboard JavaScript under `node` and are skipped when it is not installed.

1. Fork the repository on GitHub and clone your fork:
   ```bash
   git clone https://github.com/<your-username>/sorta.fit.git
   cd sorta.fit
   ```
2. Create a virtual environment and install the package in editable mode with the dev extras (pytest, pytest-mock, responses):
   ```bash
   python -m venv .venv
   source .venv/bin/activate      # macOS/Linux
   .venv\Scripts\activate         # Windows (cmd or PowerShell)
   python -m pip install -e ".[dev]"
   ```
   The editable install also puts the `sortafit`, `sortafit-setup` and `sortafit-team-server` commands on your PATH. Add the `team-server-postgres` extra (`python -m pip install -e ".[dev,team-server-postgres]"`) only if you work on the Postgres backend of the team server.
3. Check that the install works:
   ```bash
   python -m sortafit --help
   pytest --collect-only -q
   ```

To try your change against a live board, copy `.env.example` to `.env` (or run `python setup_wizard.py`), point it at a test project, and run `python -m sortafit --validate` before starting the loop with `python -m sortafit`. `.env` holds real credentials and is gitignored; never commit it.

## Running tests

```bash
pytest                                   # whole suite
pytest tests/unit/                       # unit tests only
pytest tests/integration/                # integration tests only
pytest tests/unit/test_utils.py          # one file
pytest tests/unit/test_utils.py -k slugify   # tests whose name matches
pytest -x                                # stop at the first failure
```

pytest is configured in `pyproject.toml` (`testpaths = ["tests"]`, repo root on `pythonpath`), so run it from the repository root. A normal run skips a few tests on purpose: the Postgres round trip in `tests/unit/test_team_server_db.py` (needs `TEST_DATABASE_URL`), the node-based JavaScript checks when `node` is missing, and one Git Bash path test that only runs on Windows.

[Testing](features/testing.md) describes the suite layout, the fixtures in `tests/conftest.py`, and the patterns to copy when you write new tests.

## Test-driven development

Changes to modules under `sortafit/` follow TDD:

1. Write or update the test first. Before changing a function in `sortafit/`, change the matching test file in `tests/`.
2. Run the tests. `pytest` must pass before you open a pull request.
3. Keep tests current. When behavior changes, the test change goes in the same commit as the code change.

Test file mapping:

| Source | Tests |
|---|---|
| `sortafit/utils.py` | `tests/unit/test_utils.py`, `tests/unit/test_render_template.py` |
| `sortafit/config.py` | `tests/unit/test_config.py`, `tests/integration/test_config_loading.py` (loading pipeline) |
| `sortafit/runner_lib.py` | `tests/unit/test_runner_lib.py` |
| `sortafit/events.py` | `tests/unit/test_events.py`, `tests/integration/test_event_logging.py` |
| `sortafit/adapters/jira_adf.py` | `tests/unit/test_jira_adf.py` |
| `sortafit/gh_auth.py` | `tests/unit/test_gh_auth.py` |
| `sortafit/machine_id.py` | `tests/unit/test_machine_id.py` |
| `sortafit/queue.py` | `tests/unit/test_queue.py` |
| `sortafit/prompt_versioning.py` | `tests/unit/test_prompt_versioning.py`, `tests/integration/test_prompt_versioning.py` |
| `sortafit/approval_gate.py` / `sortafit/approval_store.py` | `tests/unit/test_approval_gate.py` / `tests/unit/test_approval_store.py` |
| `sortafit/team_server/` | `tests/unit/test_team_server_*.py`, `tests/integration/test_team_server_e2e.py` |
| `sortafit/setup/server.py` | `tests/unit/test_setup_server.py`, `tests/unit/test_dashboard_api.py` |
| `sortafit/adapters/jira.py` | `tests/integration/test_adapter_validation.py` |
| `sortafit/adapters/linear.py` | `tests/integration/test_linear_adapter.py` |
| `sortafit/adapters/linear_auth.py` | `tests/unit/test_linear_auth.py` |
| `sortafit/adapters/github_issues.py` | `tests/integration/test_github_issues_adapter.py` |
| `sortafit/runners/base.py` | `tests/unit/test_runner_base.py` |
| `sortafit/runners/<name>.py` | `tests/unit/test_<name>_runner.py` (`review.py` is tested in `tests/unit/test_review.py`, `release_notes.py` in `tests/unit/test_release_notes.py`) |
| `prompts/*.md` | `tests/unit/test_prompt_placeholders.py` (every `{{PLACEHOLDER}}` must be filled by its runner) |

Most other modules have a test file named after them (`sortafit/claude.py` and `tests/unit/test_claude.py`, `sortafit/loop.py` and `tests/unit/test_loop.py`, and so on).

## Code conventions

- Python 3.10+ with type hints throughout. Use `from __future__ import annotations` when you need forward references.
- PEP 8 style. CI does not run a linter, so check style locally.
- Use `dataclasses` for structured data (see `Config` in `sortafit/config.py`) and ABC/`abstractmethod` for interfaces (see `BoardAdapter` in `sortafit/adapters/base.py`).
- Log with `log_info`, `log_warn`, `log_error` and `log_step` from `sortafit/utils.py`, not bare `print()`. `log_warn` and `log_error` write to stderr; `log_info` and `log_step` write to stdout.
- UPPERCASE for environment variables, lowercase snake_case for Python names.
- No hardcoded values. Board URLs, status IDs and paths come from `.env` through the `Config` dataclass or from the adapter config files.
- Git commands in runners use `subprocess.run(["git", "-C", repo_root, ...])`, never a bare `git` in the current directory, because Sorta.Fit usually operates on a separate target repository.
- Never call `claude -p` through `subprocess` yourself. Runners go through `BaseRunner._render_and_run_claude()`, which wraps `run_claude()` in `sortafit/claude.py`; code outside a runner class uses `run_claude_safe()` from `sortafit/runner_lib.py`.
- Imports: standard library, then third-party, then `sortafit.*`.
- Every module starts with a docstring that says what it is for.
- In tests and examples, use obviously fake secrets such as `test-token-do-not-use`.

## Branches and pull requests

1. Create a branch in your fork for each change.
2. Keep the pull request focused: one runner, one adapter, one fix or one feature.
3. Run `pytest` and make sure it passes. Include the test changes in the same commits as the code they cover.
4. Update the docs that describe the behavior you changed (see [Docs and the website](#docs-and-the-website)).
5. Push the branch to your fork and open a pull request against `main`. Describe what changed and how you tested it.

Never commit `.env`, `adapters/*.config.sh`, `.claude/settings.local.json`, private keys (`*.pem`) or anything under `.sorta/`. All of them are gitignored because they hold credentials or local state.

The same git rules apply to people and to AI agents working on this repository, and they match what Sorta.Fit enforces on the repositories it automates:

- Never push to or rewrite `main`, `master`, `dev` or `develop`.
- No force pushes and no destructive commands (`git reset --hard`, `git push --force`, `git clean -f`).
- Branches created by Sorta.Fit are always named `claude/{ISSUE_KEY}-{slug}`, or `claude/{label}/{ISSUE_KEY}-{slug}` when a multi-repo registry is in use.

## Continuous integration

`.github/workflows/test.yml` runs on every push and pull request to `main` and `dev`. It checks out the code on `ubuntu-latest`, sets up Python 3.12, runs `pip install -e ".[dev]"` and then `pytest tests/ -v`. There is no lint step and no Postgres service, so the Postgres round-trip test is skipped in CI. A pull request should not be merged while this job is red.

## Adding a runner

A runner is a class in `sortafit/runners/{name}.py` that extends `BaseRunner` (`sortafit/runners/base.py`), sets `name`, and implements `process_card()`, returning `"success"`, `"skipped"` or `"failed"`. `BaseRunner.run()` already handles fetching cards from the source lane, skip-retry batching, parallel dispatch and the `runner_started`, `card_processed` and `runner_completed` events. To wire a new one in:

1. Write the tests first (`tests/unit/test_{name}_runner.py`).
2. Add the prompt template at `prompts/{name}.md`.
3. Add `runner_{name}_from`, `runner_{name}_to`, `runner_{name}_agent` and `max_cards_{name}` fields to `Config` and read them in `load_config()` (`sortafit/config.py`).
4. Register the class in `RUNNER_REGISTRY` in `sortafit/runners/__init__.py`. The loop (`sortafit/loop.py`) looks runners up there.
5. Add the routing defaults and the `.env` template entries to the setup wizard (`sortafit/setup/server.py` and `setup/index.html`), and document the runner in [`docs/runners.md`](runners.md).

[Writing New Runners](writing-runners.md) walks through a complete runner.

## Adding a board adapter

An adapter is a class in `sortafit/adapters/{name}.py` that implements every abstract method of `BoardAdapter` (`sortafit/adapters/base.py`). Register it in `ADAPTER_REGISTRY` in `sortafit/adapters/__init__.py` (the loop's `create_adapter()` reads that registry), add the name to the adapter check in `load_config()`, and add `adapters/{name}.config.sh.example` with placeholder `STATUS_<id>` and `TRANSITION_TO_<id>` entries. Test it with the `responses` library, following `tests/integration/test_linear_adapter.py`, and document it in [Board Adapters](adapters.md).

## Adding or changing a prompt template

Prompts live in `prompts/*.md` and use `{{KEY}}` placeholders that `render_template()` in `sortafit/utils.py` fills at runtime. Be explicit about the output format Claude must produce (exact headings and structure), because the runner parses that output. If you add a placeholder, make the runner pass it: `tests/unit/test_prompt_placeholders.py` renders every prompt through its runner and fails if any `{{...}}` survives.

## Docs and the website

- Feature and reference docs live in `docs/` and `docs/features/`. Update the page that covers the behavior you change, in the same pull request.
- `docs/index.html` is the sorta.fit website. GitHub Pages serves the `docs/` folder of `main` (with `docs/CNAME`), so a change to `docs/index.html` goes live when it merges to `main`.
- `CLAUDE.md` and `AGENTS.md` are read by AI coding agents. If you change architecture, conventions or safety rules, update both.
- `_bash/` holds the old Bash/Node implementation for reference only. Do not change it, and do not copy its commands into new docs.

[Security Model](features/security.md) describes the protections a change must not weaken: secret handling, Claude tool restrictions, git guardrails and the local web servers.
