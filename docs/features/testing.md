# Testing and Validation

## Overview

Sorta.Fit is tested with [pytest](https://docs.pytest.org/), [pytest-mock](https://pytest-mock.readthedocs.io/) (the `mocker` fixture) and [responses](https://github.com/getsentry/responses) (mocked HTTP for `requests`). All three come with the dev extra:

```bash
python -m pip install -e ".[dev]"
```

The suite follows test-driven development: tests are written or updated before the production code, a test change ships in the same commit as the code it covers, and `pytest` must pass before a pull request is opened. The source-to-test mapping is in [Contributing](../contributing.md#test-driven-development) and in `CLAUDE.md`.

Tests never call a real issue board, the GitHub API or the Claude Code CLI. HTTP is mocked with `responses` or `unittest.mock`, `gh` and `git` calls are patched or run against throwaway local repositories, and Claude runs are replaced by a stub or by a fake CLI script.

## Running tests

Run pytest from the repository root. `pyproject.toml` sets `testpaths = ["tests"]` and puts the repo root on `pythonpath`.

```bash
pytest                                       # whole suite
pytest tests/unit/                           # unit tests only
pytest tests/integration/                    # integration tests only
pytest tests/unit/test_runner_lib.py         # one file
pytest tests/unit/test_runner_lib.py::TestSetupWorktreeSafety   # one class
pytest -k worktree                           # tests whose names match
pytest -x --lf                               # rerun last failures, stop at the first
pytest tests/ -v                             # what CI runs
```

### Tests that skip

| Test | Skips when | How to run it |
|---|---|---|
| `TestPostgresRoundTrip` in `tests/unit/test_team_server_db.py` | `TEST_DATABASE_URL` is not set | Install the Postgres driver (`python -m pip install -e ".[dev,team-server-postgres]"`), point `TEST_DATABASE_URL` at a throwaway database, then run `pytest tests/unit/test_team_server_db.py::TestPostgresRoundTrip` |
| Wizard and dashboard JavaScript checks in `tests/unit/test_setup_server.py` and `tests/unit/test_dashboard_api.py` | `node` is not on PATH | Install Node.js |
| Git Bash path conversion test in `tests/integration/test_config_loading.py` | Not running on Windows | Run on Windows |

Set the database URL for the Postgres test like this (use a database you can throw away; the test writes rows):

```bash
# macOS/Linux
TEST_DATABASE_URL=postgresql://sortafit:test-password-do-not-use@localhost:5432/sortafit_test pytest tests/unit/test_team_server_db.py::TestPostgresRoundTrip
```

```powershell
# Windows PowerShell
$env:TEST_DATABASE_URL = "postgresql://sortafit:test-password-do-not-use@localhost:5432/sortafit_test"
pytest tests/unit/test_team_server_db.py::TestPostgresRoundTrip
```

CI (`.github/workflows/test.yml`) runs `pytest tests/ -v` on Python 3.12 for pushes and pull requests to `main` and `dev`. It does not set `TEST_DATABASE_URL`, so the Postgres test is always skipped there.

## Layout

```
tests/
  conftest.py      Shared fixtures (see below)
  unit/            test_*.py: one module, runner or handler in isolation
  integration/     test_*.py: several modules together (config loading pipeline,
                   adapters against mocked HTTP, validate mode, event logging,
                   approval-gate and dry-run cycles, the team server end to end)
```

Unit test files are named after the module they cover (`sortafit/claude.py` is tested in `tests/unit/test_claude.py`). Runner tests are `tests/unit/test_<name>_runner.py`, except `test_review.py` and `test_release_notes.py`. Adapter tests are integration tests because they exercise the full request, retry and parsing path: `test_adapter_validation.py` (Jira), `test_linear_adapter.py` and `test_github_issues_adapter.py`.

## Shared fixtures

`tests/conftest.py` defines three fixtures. Everything else comes from pytest itself (`tmp_path`, `monkeypatch`, `capsys`) or pytest-mock (`mocker`).

| Fixture | What it gives you |
|---|---|
| `test_env` | A fresh `tmp_path / "sorta"` directory with `core/`, `adapters/`, `runners/`, `prompts/` and `.sorta/` subdirectories. Use it as `sorta_root`. |
| `valid_env_file` | The same directory with a minimal valid `.env` (Jira adapter, `test.atlassian.net`, project `TEST`, token `test-token-do-not-use`). Returns the directory. |
| `test_git_repo` | A real git repository at `tmp_path / "test-repo"` with a configured identity, one commit and the branch forced to `main`, so base-branch validation passes on any git version. |

`tests/integration/test_config_loading.py` is the main user of `test_env` and `test_git_repo`: it writes a `.env` that points `TARGET_REPO` at the throwaway repo and calls `load_config(test_env / ".env", test_env)`.

## Patterns used in the suite

### Build a `Config` directly

Most tests do not load a `.env`. They construct the dataclass with only the fields they need, usually through a small `_make_config(tmp_path, **overrides)` helper:

```python
from sortafit.config import Config

config = Config(
    board_adapter="jira", board_domain="test.atlassian.net",
    board_project_key="TEST", target_repo=str(tmp_path),
    sorta_root=str(tmp_path),
)
```

See `tests/unit/test_gh_auth.py` and the `_make_config` helper in `tests/unit/test_refine_runner.py`. Because `log_event` writes under `config.sorta_root`, pointing it at `tmp_path` keeps event files out of the repository.

### Fake adapters

Runner tests use a `MagicMock` in place of a `BoardAdapter` and set return values for the calls the runner makes:

```python
def _make_adapter():
    adapter = MagicMock()
    adapter.get_card_title.return_value = "Raw card title"
    adapter.get_card_description.return_value = "Raw description"
    adapter.get_card_comments.return_value = "comment body"
    return adapter
```

That helper is from `tests/unit/test_refine_runner.py`. `tests/integration/test_code_runner_parallel.py` has a table-driven version (`_make_adapter(card_data)`) that serves several cards through `side_effect`. To test the abstract base class itself, `tests/unit/test_adapter_base.py` subclasses `BoardAdapter` directly.

### Comment threads with `format_thread`

Runners make decisions from the card's comment thread (has this card already been refined, is there a reply after the last review, which PR did Sorta.Fit open). `format_thread()` in `sortafit/comment_thread.py` produces text in exactly the `---` / `Author:` / `Date:` framing the real adapters return, and drops Sorta.Fit's own comments when `for_prompt=True`, as the adapters do. Tests wire it into the fake adapter:

```python
from sortafit.comment_thread import format_thread

adapter.get_card_comments.side_effect = (
    lambda key, for_prompt=False: format_thread(list(bodies), for_prompt=for_prompt)
)
```

Examples: `_thread_adapter` in `tests/unit/test_refine_runner.py`, and the thread helpers in `tests/unit/test_review.py`, `tests/unit/test_merge_runner.py`, `tests/unit/test_code_runner.py` and `tests/integration/test_approval_gate_cycle.py`. Use the marker constants from `sortafit/comment_thread.py` (for example `REWORK_PUSHED`) rather than retyping bot comment text.

### Stub Claude in runner tests

Runner tests patch the runner's Claude call and assert on what the runner does with the result:

```python
with patch.object(runner, "_render_and_run_claude", return_value=(0, "spec")) as mock_claude, \
     patch.object(runner, "_transition") as mock_transition:
    outcome = runner.process_card("TEST-1")
```

The return value is `(return_code, result_text)`, where 0 is success, 1 failure, 2 rate limited and 3 a non-progress abort. `tests/unit/test_prompt_placeholders.py` goes one step further: it keeps the real template rendering and replaces only the CLI call, so it can check that no `{{PLACEHOLDER}}` survives in any prompt.

### Mocked HTTP with `responses`

Adapter, webhook and API-key tests register expected requests with `responses` and assert on the parsed result or the raised error. See `tests/integration/test_adapter_validation.py` (Jira HTTP errors and HTML-instead-of-JSON responses), `tests/integration/test_linear_adapter.py`, `tests/integration/test_github_issues_adapter.py`, `tests/integration/test_slack_notifications.py` and `tests/unit/test_byok.py`. The adapter tests also patch `sortafit.adapters.base._sleep` in an autouse fixture (`no_retry_sleep`) so retry back-off never slows the suite.

### Real throwaway git repositories

Branch and worktree logic is tested against real git, because mocked command sequences miss the cases that matter (non-fast-forward pushes, conflicts, branches that only exist on the remote).

- `TestSetupWorktreeSyncsRemoteBranch` in `tests/unit/test_runner_lib.py` builds a bare `origin` plus two clones (`_origin_with_clones`): one plays Sorta.Fit, the other a teammate who pushes to the PR branch. It then checks that `setup_worktree()` picks up the teammate's commit.
- `TestConflictResolutionVerification` in `tests/unit/test_code_runner.py` creates a bare origin, diverging `main` and `feature` branches and a worktree, then checks that the code runner refuses to push a "resolved" conflict that still has conflict markers or no new commit.
- Faster code-runner tests use `FakeGit` (also in `tests/unit/test_code_runner.py`), which records every git command so a test can assert, for example, that exactly one push happened.

Real-repo tests configure `user.email` and `user.name` in each repo and force the branch name to `main`, so they do not depend on the developer's global git config.

### Real subprocess tests for `run_claude`

`TestRunClaudeRealSubprocess` in `tests/unit/test_claude.py` runs `run_claude()` against a real child process to catch pipe deadlocks, encoding crashes and timeout handling that mocked `Popen` tests cannot. `_use_fake_cli()` writes a small Python script that reads the prompt from stdin and prints stream-json events, then points `sortafit.claude._resolve_claude_cmd` at `[sys.executable, "-I", script]`. `_run_with_guard()` runs the call on a daemon thread and fails the test if it does not return in time, so a deadlock shows up as a failure instead of a hung suite. The real `claude` CLI is never started.

### Real HTTP servers

`tests/unit/test_setup_server.py` starts the real threaded setup server on an ephemeral port (`_start_server()` and the `server_address` fixture) and talks to it with `http.client`. That is how the Host-header check, the security headers, the request body limits and dashboard-only mode are tested. Secret masking and `.env` injection checks call the handler functions (`_handle_load_config`, `_handle_save_config`) directly. `tests/integration/test_team_server_e2e.py` does the same for the team server with two configured team tokens.

### JavaScript checks under node

The setup wizard (`setup/index.html`) and dashboard (`setup/dashboard.html`) are single HTML files with inline scripts. A few tests run that JavaScript with `node`:

- `_run_wizard_js()` in `tests/unit/test_setup_server.py` extracts named functions from `setup/index.html` (for example `buildSaveEnv`) and runs them under node. `TestWizardSavePayload` feeds the result to the real save and load handlers to prove every key the wizard sends survives a round trip and that saved secrets go back as the mask.
- `test_inline_scripts_are_valid_javascript` in the same file runs `node --check` on the inline scripts of both pages.
- `TestDashboardTabs` in `tests/unit/test_dashboard_api.py` loads the dashboard script with a minimal stub DOM (`_DOM_STUB`) and checks which `/api/...` endpoint each tab fetches when it is clicked.

These tests carry a `skipif` marker (`needs_node` or `_NODE is None`) and are skipped when node is not installed.

### Registry and global state

Tests that add a runner to `RUNNER_REGISTRY` snapshot and restore it (the `_clean_registries` fixture in `tests/integration/test_validate_mode.py`). Tests that set class attributes on `SetupHandler` reset them in teardown (`_stop_server()`). Follow the same approach for any module-level state you touch.

## Validate mode

`--validate` checks configuration and exits without starting the polling loop:

```bash
python -m sortafit --validate
```

It runs after `load_config()`, so any configuration error (missing or invalid `BOARD_*` values, a `TARGET_REPO` that is not an absolute path to a git repository, a `TARGET_REPOS` repository that has no `GIT_BASE_BRANCH` branch) exits with status 1 before validation starts. Then `validate_runners()` in `sortafit/loop.py`:

- fails if `adapters/<BOARD_ADAPTER>.config.sh` does not exist
- fails on any name in `RUNNERS_ENABLED` that is not a registered runner
- warns (without failing) when an enabled runner has no `RUNNER_<NAME>_FROM` lane
- reports the concurrency setting, the multi-repo registry and the Claude auth mode
- when `ANTHROPIC_API_KEY` is set, checks the key against the Anthropic API and fails only if the key is rejected
- exits `0` on success and `1` on failure

It does not run the preflight check for `claude` and `gh` and does not take `.automation.lock`, so it is safe to run while the loop is running. `tests/integration/test_validate_mode.py` covers it.
