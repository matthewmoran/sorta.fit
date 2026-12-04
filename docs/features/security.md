# Security Model

Sorta.Fit runs Claude Code unattended against your repository and holds credentials for your issue board, GitHub and, optionally, Anthropic, Slack, Microsoft Teams and a team server. This page describes what the code enforces, where it is enforced, and what is left to the operator. Every statement here refers to the Python implementation in `sortafit/`.

## Secrets

### Where they live

| Secret | Setting | Stored in |
|---|---|---|
| Board API token | `BOARD_API_TOKEN` | `.env` |
| Anthropic API key (BYOK) | `ANTHROPIC_API_KEY` | `.env` |
| Slack / Teams webhooks | `SLACK_WEBHOOK_URL`, `TEAMS_WEBHOOK_URL` | `.env` |
| Team server token (runner side) | `SORTA_TEAM_SERVER_TOKEN` | `.env` |
| Team server tokens (server side) | `TEAM_SERVER_TOKENS` / `TEAM_SERVER_TOKEN` | Environment of the team server process |
| GitHub App private key | `GH_APP_PRIVATE_KEY_PATH` (a path) | A `.pem` file you choose |

`.gitignore` excludes `.env`, `adapters/*.config.sh`, `*.pem`, `.sorta/`, `runner.log` and other `*.log` files, `.automation.lock`, `.worktrees/`, and everything under `.claude/` except `settings.local.json.example` and `agents/`.

### How the code handles them

- **Board adapters** send credentials in HTTP headers, never in URLs: HTTP Basic `Authorization` for Jira (`sortafit/adapters/jira.py`), the bare personal API key (or `Bearer` for an OAuth token) for Linear (`sortafit/adapters/linear.py`) and `Authorization: token` for GitHub Issues (`sortafit/adapters/github_issues.py`).
- **The Anthropic key** reaches the Claude CLI only through the child process environment. `run_claude()` in `sortafit/claude.py` never puts it in argv or a log line. When BYOK is not configured, `run_claude()` removes any `ANTHROPIC_API_KEY` inherited from your shell, so a stray exported key cannot switch you from your subscription to pay-per-token billing. The startup banner and `--validate` report only the auth mode.
- **Team server tokens** are never logged or echoed in error messages (`sortafit/team_server/auth.py`).
- **The approval-gate code** never appears on the card or in the event log (see [Approval gates](#approval-gates)).

### Secret masking in the setup wizard

`/api/load-config` never returns a saved secret to the browser. `_mask_secrets()` in `sortafit/setup/server.py` replaces every non-empty secret with the placeholder `SECRET_MASK` (`__SORTAFIT_SAVED_SECRET__`). A setting counts as secret when it is in `SECRET_ENV_KEYS` or its name contains `TOKEN`, `SECRET`, `PASSWORD`, `PASSWD`, `API_KEY` or `WEBHOOK`. Paths such as `GH_APP_PRIVATE_KEY_PATH` stay visible.

When the wizard sends the mask back (to `save-config`, `test-connection`, `discover-board` or `test-anthropic-key`), the server substitutes the value already saved in `.env`. The real secret therefore only travels from the browser to the server when you type a new one.

### What the code does not do

Sorta.Fit does not change file permissions. `.env`, `runner.log` (which can contain card text and approval codes) and the `.sorta/` directory are created with your system defaults. On macOS and Linux, restrict them yourself (see the [checklist](#operator-checklist)).

## Claude Code permissions

Claude runs headless (`claude -p`). Three layers limit what it can do.

### 1. The target repository's settings

Claude Code reads its permission rules from the repository it runs in. Copy `.claude/settings.local.json.example` from the sorta.fit folder to `.claude/settings.local.json` in your target repository and adjust it. The example:

- **allows** `Read`, `Write`, `Edit`, `Glob`, `Grep`, the git commands `status`, `add`, `commit`, `diff`, `log`, `branch`, `checkout` and `switch`, plus `npm`, `npx`, `node`, `python`, `python3`, `pip install`, `pytest`, `ls`, `mkdir`, `cp` and `cat`
- **denies** `git push`, `git reset --hard`, `git clean`, `rm -rf`, `rm -r /`, `curl`, `wget`, `chmod`, `sudo` and `eval`

Under `claude -p` there is no one to approve a prompt, so any tool not on the allow list is refused. `setup_worktree()` in `sortafit/runner_lib.py` copies the target's `.claude/settings.local.json` and `.claude/agents/` into each worktree. Before the code and documenter runners start Claude, `missing_write_permissions()` checks the target's `.claude/settings.local.json`, `.claude/settings.json` and your user-level `~/.claude/settings.json`; if none grants `Write` and `Edit`, the card fails with a comment that explains the fix instead of producing an empty run. Set `PERMISSION_PRECHECK=false` to skip that check when permissions come from a source it cannot see.

### 2. `--disallowedTools` set by the runner

`sortafit/runners/base.py` adds `--disallowedTools` to every Claude run, whatever the target's settings allow:

- **Read-only runners** (`READ_ONLY_RUNNERS`: refine, architect, triage, review) run in the target repository's own working tree, with no worktree. They get `READ_ONLY_DISALLOWED_TOOLS`: `Write`, `Edit`, `MultiEdit`, `NotebookEdit`, and the git subcommands `add`, `commit`, `push`, `pull`, `checkout`, `switch`, `restore`, `reset`, `stash`, `merge`, `rebase`, `clean` and `worktree`. `sortafit release-notes` (`sortafit/runners/release_notes.py`) uses the same list.
- **Writing runners** (code, documenter) get `NO_PUSH_DISALLOWED_TOOLS` (`Bash(git push:*)`). Claude can commit in its worktree but cannot push. The prompts (`prompts/code.md`, `prompts/documenter.md`, `prompts/resolve_conflicts.md`) say the same thing.

These rules block file-editing tools and git commands that change branches or history. Other shell commands are still governed by the target repository's allow list, so keep that list short.

### 3. Time limit

`CLAUDE_TIMEOUT_MINUTES` (default 60, `0` disables it) caps each run. On expiry `run_claude()` kills the whole process tree and the card fails.

## Git safety

### Worktrees

The code and documenter runners never touch your checkout. Each card gets its own worktree at `<target repo>/.worktrees/<ISSUE_KEY>`, and `setup_worktree()` adds `/.worktrees/` to the target's `.git/info/exclude` so it never shows up in `git status`. Read-only runners work in the target repository itself but cannot edit files or change branches (see above).

When a worktree is created, `setup_worktree()` runs `SETUP_CMD` through the shell if it is set, or `npm ci` (falling back to `npm install`) if the worktree has a root `package.json`. That executes the target repository's install scripts. Anyone who can edit `.env` can set `SETUP_CMD`, so treat `.env` as code.

### Branches

- Branches are always named `claude/{ISSUE_KEY}-{slug}`, or `claude/{label}/{ISSUE_KEY}-{slug}` with a multi-repo registry (`sortafit/runners/code.py`).
- `setup_worktree()` refuses to work on `main`, `master`, `dev` or `develop`.
- When the code runner ships a previously approved commit, it first checks the recorded branch with `is_claude_branch()` and refuses to push anything that is not a well-formed `claude/...` branch.
- There is no force push anywhere in `sortafit/`. Every push is an ordinary `git push` to `origin`, so the remote rejects a push that would overwrite commits someone else added to the branch.

### Pre-push guardrails

Only the runner pushes. Before the code runner pushes an implementation, it runs, in order:

1. **Protected paths.** `enforce_protected_paths()` in `sortafit/runner_lib.py` fails the card if the branch changes any file matching `GIT_PROTECTED_PATHS` (comma-separated globs, matched against the full path and the file name). Default: empty, so off.
2. **Diff size.** `enforce_diff_limits()` fails the card if the branch changes more than `MAX_DIFF_FILES` files or `MAX_DIFF_LINES` lines. Default: `0` (off). See [Diff Size Limits](diff-size-limits.md).
3. **Dry run.** With `DRY_RUN=true` nothing is pushed and no PR is opened; the actions are recorded instead. See [Dry-Run Mode](dry-run-mode.md).
4. **Approval gate.** If `code:pre-pr` is configured, nothing is pushed until a human approves that exact commit.

A guardrail failure parks the card with a comment that tells a human what to fix. Both checks fail closed: when a check is enabled and the `git diff` it runs fails, nothing is pushed and the card is parked the same way. The documenter runner runs the same two checks before it pushes.

After the PR is open, the code runner checks whether it conflicts with the base branch and, if so, asks Claude to resolve the conflict. Before that merge commit is pushed it must leave no unmerged files or conflict markers, pass the protected-path and diff-size checks, and, with `code:pre-pr` configured, get its own approval. If a check fails, the merge commit is dropped from the local branch and the card says to resolve the conflict by hand; the card still moves on, because the PR is already open. While the approval is pending the card stays in the code lane, and the approved merge is pushed on a later cycle.

### Which PRs get reviewed and merged

The review and merge runners find the card's PR with `extract_pr_url()` in `sortafit/utils.py`, which reads only lines that start with one of Sorta.Fit's own comment prefixes (`PR opened:`, `PR updated:` and so on). A PR link mentioned in ordinary discussion is ignored. The check is on the text of the line, not on who wrote it, so anyone who can comment on the card in that exact format can point the runners at a different PR. The merge runner still requires the PR's review decision to be `APPROVED` (`check_pr_review_state()` in `sortafit/runner_lib.py`) and merges with the strategy in `MERGE_STRATEGY` (`merge`, `squash` or `rebase`).

### Card content is untrusted input

Card titles, descriptions and comments become part of Claude's prompt. Anyone who can edit a card can try to steer what Claude does within the limits above, and a reply that starts with `---` is treated as a direct instruction from the user (it also un-parks a card blocked by a guardrail). Limit who can comment on boards that Sorta.Fit watches, and use approval gates where outside contributors can write to the board.

## Approval gates

`sortafit/approval_gate.py` can pause the code runner before it pushes (`code:pre-pr`) and the merge runner before it merges (`merge:pre-merge`). When a gate is first reached:

- A public request id (the correlation id) and a secret 64-bit approval code (`secrets.token_hex(8)`) are generated.
- The request, with the code, is posted to the configured Slack or Teams channel and printed in the runner log.
- The card gets a notice with the request id and instructions, but never the code. The `approval_requested` event also leaves the code out.
- The pending request, including the code and the commit SHA it covers, is stored in `.sorta/approvals/` by `sortafit/approval_store.py`.

A request is approved or rejected either from the CLI on the machine running Sorta.Fit (`python -m sortafit approve <CARD_KEY> <CHECKPOINT>` / `reject`), or by a card reply of the form `Sorta.Fit-Approve: <code>` or `Sorta.Fit-Reject: <code> <reason>`. Codes are compared with `hmac.compare_digest`. Because the code is not on the card, being able to comment on the card is not enough to approve. A `code:pre-pr` approval covers one commit: if the branch moves, a fresh approval is requested. If no chat channel accepts the request, the code exists only in the runner log, so the decision has to come from someone with access to the machine running Sorta.Fit. See [Approval Gates](approval-gates.md).

## Setup wizard and local dashboard

`sortafit/setup/server.py` serves the setup wizard (`python setup_wizard.py`) and the local dashboard (`python dashboard.py` or `python -m sortafit --dashboard`) on port 3456 (`SETUP_PORT`). It can read and write `.env` and start the runner, so it is locked down:

- **Loopback only.** The server binds to `127.0.0.1`.
- **Session token.** Each start generates a new 256-bit token (`secrets.token_hex(32)`). It is injected into the served page (and printed in the terminal when the wizard starts) and never written to disk. Every `/api/*` call is a `POST` and must send it in `X-Session-Token`; the server compares it with `secrets.compare_digest` and answers `401` otherwise. `GET` requests to `/api/*` get `405`. Preflight `OPTIONS` requests get no CORS headers, so other origins cannot call the API.
- **Host header check (DNS rebinding).** `_host_header_allowed()` accepts only `localhost`, `127.0.0.1` or `[::1]`, with no port or with the server's own port, and exactly one `Host` header. Anything else gets `403` before any page or API runs, so a malicious site whose domain resolves to `127.0.0.1` cannot read the token page or call the API.
- **Page headers.** Pages that carry the token are sent with `Content-Security-Policy` (`default-src 'self'`, `connect-src 'self'`, `object-src 'none'`, `base-uri 'none'`, `form-action 'self'`, `frame-ancestors 'none'`), `X-Frame-Options: DENY`, `Referrer-Policy: no-referrer`, `X-Content-Type-Options: nosniff` and `Cache-Control: no-store`.
- **Request bodies.** Bodies need a numeric `Content-Length` (`400` otherwise) and may not be chunked (`411`). Bodies over 1 MiB (`MAX_REQUEST_BODY_BYTES`) get `413`. The body must be a JSON object. A stalled client is dropped after 60 seconds.
- **Static files.** Any path with a `..` segment (plain or percent-encoded, with `/` or `\`) is refused, and resolved paths must stay inside `setup/`.
- **`.env` validation.** `_handle_save_config()` validates the whole payload before writing anything: setting names must match `[A-Z][A-Z0-9_]*`; values may not contain a line break or NUL, so a payload cannot inject an extra line such as `SETUP_CMD=...`; numeric settings must be numbers; values are quoted so they read back unchanged; the adapter name must match `[a-z][a-z0-9-]*` before it becomes part of a file path; adapter config keys must be `STATUS_<id>` or `TRANSITION_TO_<id>`; `TARGET_REPOS` labels must match `[A-Za-z0-9._-]+` and paths must be absolute, without `..` or shell metacharacters. Only settings the wizard manages are written from the payload (others are reported back as ignored). Settings you added to `.env` by hand are kept.
- **Dashboard-only mode.** `--dashboard` registers only the read-only dashboard endpoints: no config, connection-test or runner-control routes. `DASHBOARD_ENABLED=false` stops it from starting at all.

"Start Runner" launches `python -m sortafit` as a child process with the server's environment, writing its output to `runner.log`.

## Team server

The self-hosted team server (`sortafit/team_server/`, `python team-dashboard.py` or `sortafit-team-server`) collects events from several machines.

- **Shared bearer tokens.** Tokens are configured with `TEAM_SERVER_TOKENS=team_id:token[,team_id:token...]`, `TEAM_SERVER_TOKEN=<token>` (team `default`) or the `--tokens` flag. Runners send `SORTA_TEAM_SERVER_TOKEN` as `Authorization: Bearer <token>`; dashboard users paste the same token into the sign-in form. The matching token decides the team, and every read and write is scoped to that team.
- **Fails closed.** `main()` in `sortafit/team_server/server.py` refuses to start when no token is configured or the configuration is malformed (duplicate team ids, an empty token, or two teams sharing a token). `authenticate()` answers `401` for a missing, malformed or unknown token.
- **Constant-time comparison.** Both sides are hashed with SHA-256 and compared with `secrets.compare_digest`, against every configured token with no early exit.
- **Network exposure.** The server binds to `127.0.0.1` unless `TEAM_SERVER_HOST` or `--host` says otherwise. The Docker, docker-compose and Fly configurations in `deploy/team-server/` set `0.0.0.0`; put TLS in front of any server reachable from other machines, because tokens travel in a header.
- **Limits and headers.** Request bodies are capped at 1 MB. The dashboard page is sent with a CSP that includes `frame-ancestors 'none'`, plus `X-Content-Type-Options: nosniff` and `Referrer-Policy: no-referrer`. The browser keeps the token in `sessionStorage`, or in `localStorage` only if the user ticks "Remember on this device".

Generate a token with `python -c "import secrets; print(secrets.token_urlsafe(32))"` and give every team its own. See [Team Dashboard](team-dashboard.md).

## Configuration checks

`load_config()` in `sortafit/config.py` rejects bad input before anything runs:

- `BOARD_ADAPTER` must be `jira`, `linear` or `github-issues`.
- `BOARD_DOMAIN` must match `^[a-zA-Z0-9][a-zA-Z0-9.-]+[a-zA-Z0-9]$`, so only letters, digits, dots and hyphens reach the API URLs built from it (no `/`, `@`, `:`, spaces or shell metacharacters).
- `TARGET_REPO` must be an absolute path to an existing git repository.

The Jira adapter checks every response: an HTTP error status or an HTML body (a login page, for example) raises a clear error instead of being parsed as JSON.

## The automation lock

`run_loop()` in `sortafit/loop.py` holds `.automation.lock` (in the sorta.fit folder) for each polling cycle, so two loops started from the same folder never run cycles at the same time. `lock_acquire()` in `sortafit/utils.py` creates the lock directory with `mkdir`, which is atomic, and writes the owner's PID into it atomically (temporary file plus rename). A lock is treated as stale only when its PID is no longer running (checked with `OpenProcess` on Windows and signal 0 on POSIX) or when it has no readable PID and is older than 30 seconds. A stale lock is renamed out of the way before it is deleted, and `lock_release()` only removes a lock recorded under the current process's PID.

The lock is per sorta.fit folder. Two separate sorta.fit installs pointed at the same target repository are not coordinated with each other.

## Operator checklist

- [ ] Keep `.env` out of version control (it is gitignored by default) and, on macOS/Linux, run `chmod 600 .env`.
- [ ] Store the GitHub App `.pem` outside the repository or rely on the `*.pem` ignore rule, and `chmod 600` it.
- [ ] Restrict `runner.log` and `.sorta/` to your user; they can contain card text and approval codes.
- [ ] Review `.claude/settings.local.json` in each target repository. Keep the allow list short and keep `git push`, `curl`, `wget`, `sudo` and `rm -rf` denied.
- [ ] Turn on `GIT_PROTECTED_PATHS`, `MAX_DIFF_FILES` and `MAX_DIFF_LINES` for repositories with sensitive files.
- [ ] Use approval gates (`code:pre-pr`, `merge:pre-merge`) where people outside your team can write to the board.
- [ ] Put TLS in front of a team server that listens on anything other than `127.0.0.1`, and give each team its own token.
- [ ] Before making a repository public, check its history for committed secrets (`git log --all -p -- .env`) and rotate anything you find.
- [ ] Rotate board tokens, API keys and team tokens periodically.
