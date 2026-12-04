# Writing New Runners

This guide shows how to add a runner to Sorta.Fit. A runner is a Python class in `sortafit/runners/` that extends `BaseRunner` (`sortafit/runners/base.py`). It reads cards from one board lane, usually runs Claude Code on each card, writes the result back to the board, and moves the card to the next lane.

Read [Runners](runners.md) first for what the built-in runners do. Good models in the code:

- `sortafit/runners/refine.py`: the simplest runner. Read the card, run Claude, replace the description, comment, transition.
- `sortafit/runners/triage.py`: type filter plus a section appended to the description.
- `sortafit/runners/documenter.py` and `sortafit/runners/code.py`: worktree runners that let Claude change files, then push and open a PR.

---

## How a runner fits into the loop

On every cycle the polling loop (`run_loop()` in `sortafit/loop.py`) walks `RUNNERS_ENABLED` in order. For each name it looks the class up in `RUNNER_REGISTRY` (`sortafit/runners/__init__.py`), creates it with `cls(config, adapter)`, and calls `run()`. All runners share one `Config` and one board adapter for the life of the process.

- If `run()` raises `ClaudeRateLimited`, the loop skips the remaining runners and sleeps until the rate limit resets.
- Any other exception from `run()` is logged as a warning (`Runner '<name>' encountered an error`), sent as a `runner_error` notification, and the loop moves on to the next runner.
- The number `run()` returns (cards processed successfully) decides the sleep: `POLL_INTERVAL_ACTIVE` when any runner did work, `POLL_INTERVAL_IDLE` otherwise.

Runners are not started on their own. To try one, enable it in `RUNNERS_ENABLED` and run the loop (see [Verify it](#verify-it)).

---

## The BaseRunner contract

### What `run()` does for you

You normally leave `run()` alone. (Code, documenter and bounce override it to add work before or after the batch loop, and still call `super().run()`.) It:

1. Logs `<Name>: checking <lane> lane...` and a `runner_started` event.
2. Calls `adapter.clear_cache()` so the cycle starts from fresh board data.
3. Snapshots `prompts/<name>.md` for [prompt versioning](features/prompt-versioning.md).
4. Fetches a batch: `adapter.get_cards_in_status(self.from_status, self.max_cards, start_at)`.
5. Reorders the batch with the priority queue when `PARALLEL_QUEUE_ENABLED=true` (see [Parallel Queue](features/parallel-queue.md)); otherwise keeps the board's order.
6. Dispatches the batch. Cards run one after another, unless the class sets `supports_parallel = True` and `MAX_CONCURRENT_CARDS` is above 1; then they run on worker threads (see [Parallel Card Processing](features/parallel-card-processing.md)).
7. For each card: resolves the issue ID to a key with `adapter.get_card_key()` (a failure skips the card with a warning), calls your `process_card(issue_key)`, logs a `card_processed` event with the outcome, and finally calls `adapter.clear_cache(issue_key)`.
8. Skip-retry: if no card in the batch succeeded (all skipped or failed), it fetches the next batch at `start_at + MAX_CARDS_<NAME>`. It stops when a batch has a success, when the lane runs out, or after `MAX_SKIP_RETRIES` batches in a row without a success (one batch is always read). So at most one successful batch is processed per cycle.
9. Logs `runner_completed` with `cards_processed` and returns that count.

If `process_card` raises anything other than `ClaudeRateLimited`, `run()` logs `Unexpected error processing <KEY>`, records the card as failed (with the exception text as the failure detail), sends a `runner_error` notification, and continues with the next card. `ClaudeRateLimited` is re-raised and ends the run.

### What you implement

| Member | Required | Purpose |
|---|---|---|
| `name: str` | yes | Lowercase runner name, e.g. `"estimate"`. It is the registry key and it builds the config attribute names (`runner_<name>_from`) and the prompt name (`<name>.md`). Use letters and underscores only. |
| `process_card(self, issue_key: str) -> str` | yes | Handle one card. Return exactly `"success"`, `"skipped"` or `"failed"`. |
| `supports_parallel: bool` | no | Default `False`. Set `True` only when every card works in its own git worktree (code, documenter). |

The three outcomes:

| Return | Meaning | Effect |
|---|---|---|
| `"success"` | The card was worked | Counted in the return value; `card_processed` event with `outcome: success` |
| `"skipped"` | Nothing to do (type filter, already done, blocked by a dependency, waiting for a human) | `card_processed` with `outcome: skipped`; no pickup notification |
| `"failed"` | The work failed | `card_processed` with `outcome: failed` plus `failure_category` / `failure_detail`, and a block in `.sorta/failures.log` |

Return one of these three strings and nothing else: the sequential path counts any other value as a success, the parallel path does not.

Raise `ClaudeRateLimited()` (from `sortafit.runners.base`) when Claude returns exit code 2.

There is no `fetch_card_data` method to override. The `BaseRunner` docstring and some older notes mention one, but that name only exists as the `fetch_card_data` callback parameter of `sortafit.concurrency.dispatch_cards`, which `BaseRunner` fills in itself. The parallel path's only overridable hook is `_predict_files(issue_key, description, comments)`, which returns the set of files a card is expected to touch (or `None` for unknown).

### Helpers on `BaseRunner`

| Helper | What it gives you |
|---|---|
| `self.config`, `self.adapter` | The loaded `Config` and the board adapter (see [Adapters](adapters.md)) |
| `self.from_status` / `self.to_status` | `config.runner_<name>_from` / `config.runner_<name>_to` (`""` when the field does not exist) |
| `self.max_cards` | `config.max_cards_<name>` (5 when the field does not exist) |
| `self.agent` | `config.runner_<name>_agent`, falling back to `CLAUDE_AGENT` (see [Custom Agents](features/custom-agents.md)) |
| `self._render_and_run_claude(template_name, extra_vars, work_dir="", card_key="")` | Render a prompt and run Claude; returns `(rc, result_text)`. See [Running Claude](#running-claude) |
| `self._resolve_work_dir(issue_key)` | The target repo for this card: `TARGET_REPO`, or the repo named by the card's `repo:` label in [multi-repo mode](features/multi-repo-routing.md) |
| `self._transition(issue_key, verb)` | Move the card to `self.to_status` (see [Lane routing](#lane-routing)) |
| `self._check_dependencies(issue_key)` | `True` when the card is blocked by unresolved [dependencies](features/dependency-detection.md) |
| `self._fail_deterministic(issue_key, message)` | Post a "parked until a human replies" comment (see [Failures](#failures)) |
| `self._dry_run_log(issue_key, action, **details)` | Record a suppressed write in `.sorta/dry-run-report.jsonl` |
| `self._mark_card_started(issue_key)` | Send the one-per-card `card_picked_up` notification |
| `self._get_card_description(key)` / `self._get_card_comments(key, for_prompt=False)` | Same as the adapter calls, but reuse data the parallel dispatcher already fetched |
| `self._check_approval_gate(issue_key, checkpoint, context_url="")` | `"approved"`, `"rejected"`, `"pending"` or `"disabled"` for a configured [approval gate](features/approval-gates.md) |
| `self._last_failure_category` / `self._last_failure_detail` | Set these before returning `"failed"`; they end up in the event and `failures.log` |
| `self._timestamp()` | `YYYY-MM-DD HH:MM`, the format the built-in runners put in their comments |

---

## Example: an estimate runner

This runner reads cards from its lane, asks Claude to size each one, posts the estimate as a card comment, and moves the card on (or leaves it in place when `RUNNER_ESTIMATE_TO` is empty). It runs Claude read-only in the target repo, like refine.

### `sortafit/runners/estimate.py`

```python
"""Sorta.Fit estimate runner -- asks Claude to size a card and posts the estimate."""
from __future__ import annotations

from sortafit.comment_thread import already_done
from sortafit.runners.architect import retry_stranded_transition
from sortafit.runners.base import BaseRunner, ClaudeRateLimited
from sortafit.utils import log_error, log_info, log_step, log_warn

# Starts with "Sorta.Fit", so adapters.base.is_bot_comment() treats it as
# Sorta's own comment: it is left out of prompt views and a later estimate
# comment never counts as "new human input".
ESTIMATED_MARKER = "Sorta.Fit estimate"


class EstimateRunner(BaseRunner):
    name = "estimate"

    def process_card(self, issue_key: str) -> str:
        try:
            title = self.adapter.get_card_title(issue_key)
            description = self.adapter.get_card_description(issue_key)
            full_comments = self.adapter.get_card_comments(issue_key)
            comments = self.adapter.get_card_comments(issue_key, for_prompt=True)
        except Exception as exc:
            log_warn(f"Could not read {issue_key} ({exc}). Skipping.")
            return "skipped"

        if already_done(full_comments, ESTIMATED_MARKER):
            # Estimated on an earlier cycle. If the move to RUNNER_ESTIMATE_TO
            # failed back then, retry only the move; otherwise skip.
            outcome = retry_stranded_transition(self, issue_key, "estimated")
            if outcome == "skipped":
                log_info(f"Skipping {issue_key}: already estimated, nothing new since.")
            return outcome

        log_step(f"Estimating: {issue_key} -- {title}")
        rc, estimate = self._render_and_run_claude("estimate.md", {
            "CARD_KEY": issue_key,
            "CARD_TITLE": title,
            "CARD_DESCRIPTION": description,
            "CARD_COMMENTS": comments,
        }, work_dir=self._resolve_work_dir(issue_key), card_key=issue_key)

        if rc == 2:
            raise ClaudeRateLimited()
        if rc != 0 or not estimate.strip():
            log_error(f"No estimate for {issue_key} (Claude exit code {rc}).")
            self._last_failure_detail = f"Claude exit code {rc}" if rc else "empty response"
            return "failed"

        comment = f"{ESTIMATED_MARKER} ({self._timestamp()}):\n\n{estimate.strip()}"
        if self.config.dry_run:
            self._dry_run_log(issue_key, "add_comment", comment=ESTIMATED_MARKER)
        else:
            self.adapter.add_comment(issue_key, comment)

        self._transition(issue_key, "estimated")
        return "success"
```

Points worth copying:

- Board reads that fail return `"skipped"`, so a flaky API call does not count as a failed card.
- `already_done()` (from `sortafit/comment_thread.py`) finds the runner's own marker comment and returns `True` unless a human commented after it. Any later human comment, such as a `---` answer, re-opens the card. `retry_stranded_transition()` (from `sortafit/runners/architect.py`, also used by refine and triage) retries a move that failed after the comment was written, without running Claude again.
- The prompt gets the `for_prompt=True` view of the comments; the guard reads the full thread, because the prompt view drops Sorta's own comments.
- The estimate is a bot comment, so later runners' prompts will not see it (the prompt view drops it). If downstream runners should read your output, write it into the description instead, as architect and triage do with `with_sorta_section()`.

### `prompts/estimate.md`

```markdown
You are estimating the size of issue {{CARD_KEY}}. Read the codebase as needed. Do not change any files.

## Card

**Title:** {{CARD_TITLE}}

**Description:**
{{CARD_DESCRIPTION}}

**Comments:**
{{CARD_COMMENTS}}

Lines in the comments that start with `---` are direct answers from the team. Treat them as authoritative.

## Output

Return ONLY these two sections, with no preamble:

## Size
One of: XS, S, M, L, XL

## Reasoning
Two to five bullet points naming the files or modules the change touches.
```

### Wiring it up

`sortafit/config.py`, in the `Config` dataclass next to the other runners:

```python
    runner_estimate_from: str = ""
    runner_estimate_to: str = ""
    runner_estimate_agent: str = ""
    max_cards_estimate: int = 5
```

and in the `Config(...)` call at the end of `load_config()`:

```python
        runner_estimate_from=env.get("RUNNER_ESTIMATE_FROM", ""),
        runner_estimate_to=env.get("RUNNER_ESTIMATE_TO", ""),
        runner_estimate_agent=env.get("RUNNER_ESTIMATE_AGENT", ""),
        max_cards_estimate=_parse_int(env, "MAX_CARDS_ESTIMATE", 5, minimum=0),
```

Without these fields `BaseRunner` reads an empty lane: every adapter logs `No status ID configured for this runner` and returns no cards.

`sortafit/runners/base.py`, because this runner must not let Claude write files (see [Read-only runners](#read-only-runners)):

```python
READ_ONLY_RUNNERS = frozenset({"refine", "architect", "triage", "review", "estimate"})
```

`sortafit/runners/__init__.py`: import the class, add `"estimate": EstimateRunner` to `RUNNER_REGISTRY`, and add `"EstimateRunner"` to `__all__`.

`.env`:

```bash
RUNNERS_ENABLED=refine,estimate,code
RUNNER_ESTIMATE_FROM=10070
# Empty: estimated cards stay in their lane; the already-done guard skips them.
RUNNER_ESTIMATE_TO=
MAX_CARDS_ESTIMATE=5
# RUNNER_ESTIMATE_AGENT=
```

The full list of places to touch is in the [checklist](#checklist-adding-a-runner).

---

## Reading the card

Everything comes from the adapter, so the runner works the same on Jira, Linear and GitHub Issues. The methods and their return formats are listed in [Adapters](adapters.md#the-boardadapter-interface). The ones runners use most:

| Call | Returns |
|---|---|
| `get_card_title(key)` | Title text |
| `get_card_type(key)` | Issue type, e.g. `Bug`, `Story`, `Feature` (`Issue` when the board has none) |
| `get_card_description(key)` | Description as markdown |
| `get_card_comments(key)` | Every comment, oldest first, each framed as `---` / `Author: <name>` / `Date: <timestamp>` / body; `No comments` when there are none |
| `get_card_comments(key, for_prompt=True)` | Same, without the `Date:` lines and without Sorta's own bookkeeping comments |
| `get_card_labels(key)` | List of label names |

`sortafit/comment_thread.py` turns the comment text back into data so you do not parse it yourself: `split_comments()` (bodies, oldest first), `already_done()`, `human_comment_after()`, `last_bot_comment_matches()` (avoid re-posting the same status comment every cycle), `pending_bounce_comment()` and `latest_review_feedback()`.

A comment counts as Sorta's own when `is_bot_comment()` (in `sortafit/adapters/base.py`) recognizes its first characters. Any comment that starts with `Sorta.Fit` qualifies. If your marker does not, add its prefix to `_BOT_COMMENT_PREFIXES` in the same file. Otherwise your comments count as human input: they appear in every runner's prompt and re-open cards that refine, architect or triage already finished.

To filter by issue type, follow refine and triage: add a `runner_<name>_filter_type` field and `RUNNER_<NAME>_FILTER_TYPE` setting, and test the card with `matches_type_filter(card_type, filter_str)` from `sortafit.utils` (comma-separated, case-insensitive, empty matches everything).

---

## Lane routing

Each runner reads from `RUNNER_<NAME>_FROM` and moves cards to `RUNNER_<NAME>_TO`. Both hold board status IDs, not names:

| Board | Lane value | Example |
|---|---|---|
| Jira | Numeric status ID | `10070` |
| Linear | Workflow state UUID | `f2b1c3d4-5678-9abc-def0-1234567890ab` |
| GitHub Issues | Status label | `status:refined` |

Call `self._transition(issue_key, verb)` after the card's work is written. It calls `runner_transition()` in `sortafit/runner_lib.py`, which:

- does nothing but log `Done: <KEY> <verb> (no transition configured)` when `RUNNER_<NAME>_TO` is empty, so the card stays in its lane;
- replaces every character of the target status outside `[A-Za-z0-9_]` with `_`, looks up `TRANSITION_TO_<that>` in the adapter config, and calls `adapter.transition(issue_key, transition_id, target_status=<raw status id>)`;
- logs a warning and leaves the card in place when there is no `TRANSITION_TO_<id>` mapping;
- in dry-run mode, records the move in the dry-run report instead of making it;
- logs a `card_transitioned` event on success. When the board rejects the move it logs a `card_transition_failed` event and re-raises, so `run()` records the card as failed.

The verb only appears in the log line (`Done: TEST-1 estimated and moved to 10071`).

To find the IDs, use the setup wizard's **Connect Board** step, or run discovery from the terminal:

```bash
python -c "from sortafit.config import load_config; from sortafit.loop import create_adapter; print(create_adapter(load_config()).discover())"
```

See [Adapters](adapters.md#adapter-config-files) for the config file format.

---

## Prompt templates

Each runner has a Markdown template in `prompts/`. Name it `<runner name>.md`: that is the file `run()` snapshots for prompt versioning and the name `python -m sortafit prompt-history <runner>` looks up.

`_render_and_run_claude()` resolves the template through `_resolve_prompt_path()`: a team override in `.sorta/team-prompts/<name>.md` (written by [team config sync](features/team-config-sync.md)) wins over `prompts/<name>.md`. It then renders it with `render_template()` from `sortafit/utils.py`:

- Every `{{KEY}}` whose key is in `extra_vars` is replaced with `str(value)`.
- Substitution is a single pass. A card description that happens to contain `{{BRANCH_NAME}}` is inserted as-is and never expanded.
- A placeholder you did not pass stays in the prompt verbatim. `tests/unit/test_prompt_placeholders.py` fails when a built-in prompt keeps a `{{...}}` after rendering; add your runner there.
- A missing template raises `FileNotFoundError`, which `run()` records as a failed card.

Placeholders the built-in runners pass:

| Placeholder | Source | Used by |
|---|---|---|
| `{{CARD_KEY}}` | the issue key | all |
| `{{CARD_TITLE}}` | `get_card_title` | refine, architect, triage, code, documenter |
| `{{CARD_DESCRIPTION}}` | `get_card_description` | refine, architect, triage, code, documenter |
| `{{CARD_COMMENTS}}` | `get_card_comments(..., for_prompt=True)` | refine, architect, triage, code, documenter |
| `{{REVIEW_FEEDBACK}}` | `latest_review_feedback()` | architect, code |
| `{{BRANCH_NAME}}`, `{{BASE_BRANCH}}` | branch the runner created / base branch | code, documenter, resolve_conflicts |
| `{{DOCS_DIR}}`, `{{DOCS_ORGANIZE_BY}}` | `DOCS_DIR`, `DOCS_ORGANIZE_BY` | documenter |
| `{{PR_URL}}`, `{{PR_DIFF}}` | the card's PR and its diff | review |

The code runner's rework prompt (`prompts/code_retry_base.md`, rendered by `sortafit/retry.py`) also uses `{{WORKTREE}}` and `{{CATEGORY_SECTION}}`.

Tips:

- State the output format exactly, with the headings you expect, and end with an instruction such as "Return ONLY these sections, with no preamble."
- Say in the prompt that comment lines starting with `---` are authoritative answers from a human. Claude runs in the target repo and loads that repo's `CLAUDE.md`, not Sorta.Fit's, so the prompt is the place to say it.
- For read-only runners, tell Claude not to change files. The tool restrictions enforce it anyway.

---

## Running Claude

### `_render_and_run_claude`

```python
rc, text = self._render_and_run_claude(
    "estimate.md", {"CARD_KEY": issue_key, ...},
    work_dir=self._resolve_work_dir(issue_key), card_key=issue_key,
)
```

It renders the template, writes it to a temp file, and calls `run_claude()` from `sortafit/claude.py` with:

- `work_dir` as Claude's working directory. Always pass one. Read-only runners pass `self._resolve_work_dir(issue_key)` so Claude loads the target repo's `CLAUDE.md`, `.claude` settings and agents; worktree runners pass the worktree path. An empty `work_dir` runs Claude in the Sorta.Fit process's current directory.
- `self.agent` as `--agent` when set.
- the BYOK key from `ANTHROPIC_API_KEY` in `.env`, if configured (see [BYOK](features/byok-api-key.md)).
- `timeout_seconds` from `CLAUDE_TIMEOUT_MINUTES` (default 60; `0` means no limit).
- `disallowed_tools` from `self._claude_disallowed_tools()`, passed as `--disallowedTools`.

It also sends the `card_picked_up` notification (once per card), logs `claude_started` and `claude_completed` events, and on success logs a `claude_usage` event when BYOK usage tracking is on. Temp files are always removed.

| `rc` | Meaning | What to do |
|---|---|---|
| `0` | Success; `text` is Claude's final result (may be empty) | Use it; treat empty as a failure |
| `1` | Failure: CLI error, error result, missing `claude`, or the timeout killed it | Return `"failed"`; `sortafit.claude.get_last_stderr()` has the reason |
| `2` | Rate limited; the `.rate-limited` reset file is already written | `raise ClaudeRateLimited()` |
| `3` (`CLAUDE_NONPROGRESS` in `sortafit.claude`) | Claude repeated the same message with no tool use and was stopped | Return `"failed"`; for write runners, park the card (see [Failures](#failures)); `get_last_blocker()` has Claude's last message |

### Read-only runners

`READ_ONLY_RUNNERS` in `sortafit/runners/base.py` lists the runners whose Claude run only returns text (refine, architect, triage, review). They run in the user's real checkout of the target repo, so Claude gets `READ_ONLY_DISALLOWED_TOOLS`: `Write`, `Edit`, `MultiEdit`, `NotebookEdit`, and `git add`, `commit`, `push`, `pull`, `checkout`, `switch`, `restore`, `reset`, `stash`, `merge`, `rebase`, `clean` and `worktree`.

Every runner not in that set gets only `NO_PUSH_DISALLOWED_TOOLS` (`Bash(git push:*)`) and can write files. **A new runner that runs in the target repo without a worktree must be added to `READ_ONLY_RUNNERS`.** Otherwise Claude can edit the user's working tree whenever the target repo's Claude settings allow `Write`/`Edit`, which they usually do because the code runner needs it.

### Worktree runners

A runner that lets Claude change code works in an isolated git worktree and never lets Claude push. Follow `DocumenterRunner.process_card()` in `sortafit/runners/documenter.py`, which does this in order:

1. Read the full comment thread and return `"skipped"` when `is_deterministically_blocked(comments)` (from `sortafit.runner_lib`) is true.
2. Resolve the repo with `resolve_repo_label_and_path(issue_key, self.adapter, self.config)`.
3. Check `missing_write_permissions(repo_root, self.config)`. If Claude has no `Write`/`Edit` permission in headless mode, set `_last_failure_category = "permissions"`, post `write_permission_error_message(repo_root, missing)` with `_fail_deterministic()`, and return `"failed"`.
4. Check dependencies if the runner honors them (the documenter uses `resolve_chain_base()` and `self._check_dependencies()`), then fetch the base branch with `fetch_base_branch(repo_root, self.config.git_base_branch)`.
5. Name the branch `claude/<ISSUE_KEY>-<slug>` (in multi-repo mode `claude/<label>/<ISSUE_KEY>-<slug>`), with `slugify(title)` from `sortafit.utils`.
6. Create the worktree:

   ```python
   card_worktree = setup_worktree(
       issue_key, branch_name, repo_root,
       str(Path(repo_root) / ".worktrees"), self.config,
       base_ref=None,
   )
   ```

   It refuses `main`, `master`, `dev` and `develop`; reuses the branch if it exists (merging in `origin/<branch>` and the base branch), continues from `origin/<branch>` if only the remote has it, or creates it from `base_ref` / `origin/<GIT_BASE_BRANCH>`; copies the target repo's `.claude/settings.local.json` and `.claude/agents/` into the worktree; and runs `SETUP_CMD` (or `npm ci`, falling back to `npm install`, when the worktree has a root `package.json`). It returns the worktree path, or `None` on failure. It raises `WorktreeSetupError` subclasses (`SetupCommandError`, `BranchSyncError`) with a message meant for the card; pass those to `fail_worktree_setup(self, issue_key, exc)` from `sortafit.runners.code`.
7. Run Claude with `work_dir=card_worktree`. Handle `rc == 2`, `rc == CLAUDE_NONPROGRESS`, and timeouts (`claude_timed_out(rc, get_last_stderr())` and `fail_claude_timeout(self, issue_key, stderr)` from `sortafit.runners.code`).
8. Count the new commits with `git -C <repo_root> log origin/<base>..<branch> --oneline`.
9. In dry-run mode, log the push and PR with `_dry_run_log()` and stop there.
10. Run the guardrails: `enforce_protected_paths()` and `enforce_diff_limits()` from `sortafit.runner_lib`. Wrap the adapter in `CommentCollector` (from `sortafit.comment_thread`) so their comments can be posted once through `_fail_deterministic()`.
11. Push the branch yourself, holding the per-repo lock: `with repo_git_lock(repo_root): subprocess.run(["git", "-C", worktree, "push", "-u", "origin", branch_name], ...)`.
12. Open the PR with `gh pr create` (`find_gh()` from `sortafit.utils` locates `gh`), comment on the card, then `self._transition(...)`.
13. Remove the worktree in a `finally` block: `git -C <repo_root> worktree remove <path> --force`.

Code and documenter also override `run()`: after `super().run()` returns they delete empty `.worktrees` directories under every repo in `self._candidate_repo_roots()`.

Claude never pushes. Its `--disallowedTools` contains `Bash(git push:*)`, and the push happens in step 11, only after the dry-run check, the guardrails and (for code) the approval gate. Run every git command as `["git", "-C", <path>, ...]` so Sorta.Fit can operate on a repository other than its own.

Worktree runners can set `supports_parallel = True`. Keep all per-card state (repo, branch, worktree path) in local variables or pass it explicitly, never on `self`, because several cards can be in `process_card` at once. Read the description and comments through `self._get_card_description()` and `self._get_card_comments()` so the parallel path reuses what it already fetched.

### Other ways to call Claude

If a prompt is not a single template file, render it yourself and call `run_claude()` with the same arguments `_render_and_run_claude()` uses. `CodeRunner._render_and_run_claude_retry()` in `sortafit/runners/code.py` is the model: call `self._mark_card_started(card_key)` first, pass `timeout_seconds=claude_timeout_seconds(self.config)` and `disallowed_tools=self._claude_disallowed_tools()`, and on `rc == 2` call `set_rate_limited(self.config.sorta_root, get_rate_limit_reset())` before returning.

`run_claude_safe()` in `sortafit/runner_lib.py` is for code outside `BaseRunner`. Its signature is `run_claude_safe(prompt_file, result_file, work_dir="", agent="", config=None, runner_name="", api_key="", card_key="", *, timeout_seconds=None, disallowed_tools=None)`. It logs the Claude events, applies the configured timeout and deletes both files when Claude fails, but it does not render the prompt, choose disallowed tools or write the rate-limit file.

Never run `claude -p` through `subprocess` yourself.

---

## Failures

When you return `"failed"`, set `self._last_failure_category` (a short word such as `transition`, `permissions`, `setup`, `nonprogress`, `timeout`, `guardrail`) and `self._last_failure_detail` (the reason) first. `run()` puts both in the `card_processed` event (detail truncated to 500 characters) and appends a readable block to `.sorta/failures.log`. Both values are thread-local, so parallel workers do not overwrite each other's.

### Deterministic failures and the `---` reply convention

Some failures repeat identically on every cycle: missing permissions, a setup command that fails, Claude stalling, a timeout, a guardrail violation. Running Claude again would only burn tokens. For these:

1. Call `self._fail_deterministic(issue_key, message)`. It posts `message` as a card comment with the `DETERMINISTIC_BLOCK_MARKER` text (from `sortafit/runner_lib.py`) appended, or records it in the dry-run report in dry-run mode. Start the message with `Sorta.Fit:` and say what the human should fix.
2. At the top of `process_card`, return `"skipped"` while `is_deterministically_blocked(full_comments)` is true.

The card stays parked until a person replies on the card with a comment containing a line that starts with `---` (for example `--- raised the timeout, try again`). This is Sorta.Fit's general reply convention: lines starting with `---` in a card description or comment are direct messages from a human and take priority over anything Claude would otherwise assume. Such comments reach Claude through the `for_prompt=True` view, un-park deterministically blocked cards, and (like any other human comment) re-open cards that `already_done()` considers finished.

`last_bot_comment_matches(thread, prefix, contains="")` from `sortafit.comment_thread` helps with non-deterministic status comments (push failed, worktree creation failed): post them only when Sorta's latest comment does not already say the same thing.

---

## Dry run

With `DRY_RUN=true` in `.env`, `self.config.dry_run` is `True`. The loop empties `.sorta/dry-run-report.jsonl` at the start of each cycle, Claude still runs, and every board write, push, PR or merge must be skipped and recorded instead:

```python
if self.config.dry_run:
    self._dry_run_log(issue_key, "add_comment", comment=ESTIMATED_MARKER)
else:
    self.adapter.add_comment(issue_key, comment)
```

`_dry_run_log(card_key, action, **details)` appends one JSON line with a timestamp, the runner name, the card key, the action and the details (values are converted to strings). `self._transition()` and `self._fail_deterministic()` already honor dry run; direct `adapter.update_description()` and `adapter.add_comment()` calls do not. See [Dry-Run Mode](features/dry-run-mode.md).

---

## Events

`log_event(event_type, config, runner_name="", cycle_id="", **data)` from `sortafit.events` appends one JSON line to `.sorta/events.jsonl` (and forwards it to the [team server](features/team-dashboard.md) when one is configured). The dashboard reads this file. Values in `data` are converted to strings, the current cycle ID is added automatically, dry-run events get `dry_run: "true"`, and nothing is written when `EVENT_LOGGING` is not `on`. Logging never raises.

You get these without writing any code:

| Event | Emitted by |
|---|---|
| `runner_started`, `runner_completed` (`cards_processed`) | `run()` |
| `card_processed` (`card_key`, `outcome`, and on failure `failure_category`, `failure_detail`) | `run()`, once per card |
| `claude_started`, `claude_completed` (`duration_s`, `exit_code`) | `_render_and_run_claude()` |
| `claude_usage` (tokens and cost, BYOK only) | `_render_and_run_claude()` |
| `card_transitioned`, `card_transition_failed` | `runner_transition()` |

Log anything else your runner does, for example the documenter's `log_event("pr_opened", self.config, runner_name=self.name, card_key=issue_key, pr_url=pr_url)`. See [Event Logging](features/event-logging.md).

---

## Notifications

When `SLACK_WEBHOOK_URL` or `TEAMS_WEBHOOK_URL` is set, `BaseRunner` sends a `card_picked_up` message once per card, when real work starts: when `_render_and_run_claude()` starts Claude, or after `process_card` returns anything but `"skipped"` (or raises). Cards that are only skipped never notify. If your runner starts expensive work some other way, call `self._mark_card_started(issue_key)` when it commits to the card. Exceptions from `process_card` also send a `runner_error` message. See [Slack Notifications](features/slack-notifications.md).

---

## Checklist: adding a runner

| # | Action | File |
|---|---|---|
| 1 | Runner class extending `BaseRunner`, with `name` and `process_card` | `sortafit/runners/<name>.py` |
| 2 | Prompt template | `prompts/<name>.md` |
| 3 | `runner_<name>_from`, `runner_<name>_to`, `runner_<name>_agent`, `max_cards_<name>` fields, and the matching `env.get(...)` / `_parse_int(...)` lines in `load_config()` | `sortafit/config.py` |
| 4 | If Claude must not write files: add the name to `READ_ONLY_RUNNERS` | `sortafit/runners/base.py` |
| 5 | If your comment marker does not start with `Sorta.Fit`: add it to `_BOT_COMMENT_PREFIXES` | `sortafit/adapters/base.py` |
| 6 | Import the class, add it to `RUNNER_REGISTRY` and `__all__` | `sortafit/runners/__init__.py` |
| 7 | `RUNNER_<NAME>_FROM`, `RUNNER_<NAME>_TO`, `MAX_CARDS_<NAME>`, and the name in `RUNNERS_ENABLED` (order = run order) | `.env`, documented in `.env.example` |
| 8 | Setup wizard: an entry in `RUNNER_DEFS` and `state.config.routing`, the name in the `runnerIds` arrays (and `agentRunners` if it runs Claude), lanes in `applySuggestedSetup()`; and the keys in the `.env` template of `_handle_save_config()` | `setup/index.html`, `sortafit/setup/server.py` |
| 9 | Optional: the new config attribute names in `_ALLOWED_KEYS` so [team config sync](features/team-config-sync.md) can set them | `sortafit/cloud_config_sync.py` |
| 10 | Optional: approval checkpoints for the runner in `SUPPORTED_APPROVAL_CHECKPOINTS` | `sortafit/config.py` |
| 11 | Tests | `tests/unit/test_<name>_runner.py`, `tests/unit/test_prompt_placeholders.py` |
| 12 | Documentation: lanes, settings, placeholders | `docs/runners.md` |

Until step 8 is done, the wizard does not show the runner. Keys it does not manage are kept when it saves `.env` (under "Additional Settings (preserved from previous config)"), so hand-added `RUNNER_<NAME>_*` lines survive.

### Verify it

1. `pytest tests/unit/test_<name>_runner.py`
2. `python -m sortafit --validate` reports `Unknown runner: <name>` if the registry entry is missing and warns when `RUNNER_<NAME>_FROM` is not set.
3. Set `DRY_RUN=true`, put a test card in the source lane, start the loop (`python -m sortafit`), let one cycle finish, and stop it with Ctrl+C. Check the log, `.sorta/dry-run-report.jsonl` and `.sorta/events.jsonl`.
4. Set `DRY_RUN=false` and run it for real.

---

## Testing

Use `tests/unit/test_refine_runner.py` as the model: build a `Config` directly with fake values, use a `MagicMock` adapter, build realistic comment threads with `format_thread()` from `sortafit.comment_thread`, and patch `_render_and_run_claude` and `_transition` with `patch.object`. No network, board or Claude CLI is needed.

`tests/unit/test_estimate_runner.py` for the example above:

```python
"""Unit tests for sortafit.runners.estimate."""
import json
from unittest.mock import MagicMock, patch

import pytest

from sortafit.comment_thread import format_thread
from sortafit.config import Config
from sortafit.runners.base import ClaudeRateLimited
from sortafit.runners.estimate import ESTIMATED_MARKER, EstimateRunner


def _config(tmp_path, **overrides):
    kwargs = dict(
        board_adapter="jira",
        board_domain="test.atlassian.net",
        board_project_key="TEST",
        board_api_token="test-token-do-not-use",
        target_repo=str(tmp_path),
        sorta_root=str(tmp_path),
        event_logging="off",
    )
    kwargs.update(overrides)
    return Config(**kwargs)


def _adapter(bodies):
    adapter = MagicMock()
    adapter.get_card_title.return_value = "Add a flag"
    adapter.get_card_description.return_value = "Spec"
    adapter.get_card_comments.side_effect = (
        lambda key, for_prompt=False: format_thread(list(bodies), for_prompt=for_prompt)
    )
    return adapter


def test_posts_estimate_and_moves_card(tmp_path):
    adapter = _adapter(["please size this", "--- only the CLI changes"])
    runner = EstimateRunner(_config(tmp_path), adapter)
    with patch.object(runner, "_render_and_run_claude", return_value=(0, "## Size\nS")) as claude, \
         patch.object(runner, "_transition") as transition:
        assert runner.process_card("TEST-1") == "success"
    template, variables = claude.call_args[0]
    assert template == "estimate.md"
    assert "--- only the CLI changes" in variables["CARD_COMMENTS"]
    assert claude.call_args.kwargs["work_dir"] == str(tmp_path)
    assert adapter.add_comment.call_args[0][1].startswith(ESTIMATED_MARKER)
    transition.assert_called_once_with("TEST-1", "estimated")


def test_skips_card_already_estimated(tmp_path):
    adapter = _adapter(["please size this", f"{ESTIMATED_MARKER} (2026-01-01 10:00):\n\nS"])
    runner = EstimateRunner(_config(tmp_path), adapter)
    with patch.object(runner, "_render_and_run_claude") as claude:
        assert runner.process_card("TEST-1") == "skipped"
    claude.assert_not_called()


def test_rate_limit_is_raised(tmp_path):
    runner = EstimateRunner(_config(tmp_path), _adapter([]))
    with patch.object(runner, "_render_and_run_claude", return_value=(2, "")):
        with pytest.raises(ClaudeRateLimited):
            runner.process_card("TEST-1")


def test_dry_run_writes_nothing_to_the_board(tmp_path):
    adapter = _adapter([])
    runner = EstimateRunner(_config(tmp_path, dry_run=True, runner_estimate_to="20"), adapter)
    with patch.object(runner, "_render_and_run_claude", return_value=(0, "## Size\nM")):
        assert runner.process_card("TEST-1") == "success"
    adapter.add_comment.assert_not_called()
    adapter.transition.assert_not_called()
    report = (tmp_path / ".sorta" / "dry-run-report.jsonl").read_text(encoding="utf-8")
    actions = [json.loads(line)["action"] for line in report.splitlines()]
    assert actions == ["add_comment", "transition"]
```

Other tests worth reading:

- `tests/unit/test_prompt_placeholders.py`: drives each runner through `process_card` with the real templates and a stub in place of `run_claude`, and fails if any `{{PLACEHOLDER}}` survives. Add a case for your runner.
- `tests/unit/test_runner_base.py`: the batch loop, skip-retry and sequential versus parallel dispatch, using a small `BaseRunner` subclass.
- `tests/unit/test_runner_deterministic_failures.py`: parking and un-parking cards with the `---` reply.
- `tests/unit/test_documenter_runner.py` and `tests/unit/test_code_runner.py`: worktree runners.

Use clearly fake credentials in tests (`test-token-do-not-use`) and keep `sorta_root` under `tmp_path` so events and reports never land in the real `.sorta/`.

---

## Conventions

- Python 3.10+ with type hints, PEP 8, a module docstring, and `from __future__ import annotations`.
- Log with `log_info`, `log_warn`, `log_error` and `log_step` from `sortafit.utils`, never `print()`. `log_step` is for the per-card "Processing: KEY -- title" line.
- Imports: standard library, then third-party, then `sortafit.*`.
- No hard-coded lanes, branches or limits: read them from `Config`.
- Git commands as `subprocess.run(["git", "-C", repo_root, ...])`.
- Claude only through `_render_and_run_claude()` (or `run_claude()` with the same arguments).
- Board access only through `self.adapter`.
