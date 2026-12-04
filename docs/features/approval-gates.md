# Approval Gates (Human-in-the-Loop)

Approval gates pause configured runners at named checkpoints — currently before the `code` runner pushes and opens its PR, and before the `merge` runner merges — and require an explicit human sign-off before the runner continues. Decisions are recorded with the `sortafit approve` / `sortafit reject` CLI, or by replying on the card with the request's **secret approval code**, which is only ever sent to chat (Slack/Teams) and the runner log. Gates are opt-in: when `APPROVAL_GATES` is empty (the default) every runner proceeds straight through its checkpoints.

## Overview

The approval gate sits between a runner and the side-effecting action it would otherwise take. On first encounter with a card at a configured checkpoint, the gate:

1. Generates a public **request id** (`<CARD_KEY>-<CHECKPOINT>-<8-hex>`) and a secret **approval code** (16 hex characters).
2. Persists a `pending` record under `<sorta_root>/.sorta/approvals/<CARD_KEY>__<CHECKPOINT>.json`. For `code:pre-pr` the record pins the exact commit that is up for approval (`head_sha`).
3. Posts the request — including the approval code — to whichever incoming chat webhooks are configured: Slack ([slack-notifications](slack-notifications.md)) and/or Microsoft Teams.
4. Prints the approval code to the runner log.
5. Adds a notice to the card **without the approval code**: the request id, where the code was sent, and the CLI commands. When no chat backend accepted the request, the notice points to the CLI.
6. Returns `pending`, which the runner turns into a `"skipped"` outcome so the card stays in its source lane.

On every later cycle the gate re-reads the record and scans the card's comments for a reply that quotes the approval code. When a decision is found (or the operator used the CLI) the status is returned to the runner: `approved` lets the action proceed, `rejected` aborts it and posts a one-time card comment with the reason. A pending request never re-posts the webhook.

Key design points:

- **Commenting on the card is not enough to approve.** The approval code is never posted on the card, in events, or in the dry-run report, so anyone who can only see the board cannot approve. Quoting the public request id does nothing. The approver must have seen the chat message, the runner log, or have shell access for the CLI.
- **Approvals are pinned and single-use.** A `code:pre-pr` approval covers one commit. Every approval is cleared once the gated action completes (PR opened, PR merged) and whenever the bounce runner sends the card back for rework or escalates it. Reworked code always needs a new approval.
- **Rejections are not dead ends.** Replying on the card after the rejection notice (or `sortafit approve`) starts the next round — see [After a rejection](#after-a-rejection).
- **Failure-tolerant** — Webhook errors, malformed records, missing files, and adapter exceptions are logged via `log_warn`. The gate never raises into the runner; unexpected errors count as `pending`.
- **Fail-closed** — With `APPROVAL_GATES` set but no working chat webhook, the gate still writes the request, posts the CLI notice, and returns `pending`. Nothing slips through unapproved.
- **No long-running server** — Decisions land in a JSON file under `.sorta/approvals/`; the polling loop re-reads them on the next cycle.
- **Atomic store** — Records are written to a temp file and swapped in with `os.replace`, so a crash or the CLI never sees a half-written record.
- **Dry-run safe** — In `DRY_RUN=true` the suppressed request is recorded in `.sorta/dry-run-report.jsonl`; nothing is posted or persisted, and the gate returns `approved` so the rest of the dry-run pipeline can flow.
- **Sensitive-data safe** — The chat payload contains card key, (truncated, escaped) card title, runner name, checkpoint, request id, approval code, and an optional context URL. Card text is Slack-escaped so a title cannot trigger `<!channel>` or render a disguised link. Card descriptions, comments, prompts, diffs, and `.env` values are never sent.

## Usage

### Configuration

Add an `APPROVAL_GATES` value (and ideally a chat webhook) to your `.env`:

```bash
# Comma-separated <runner>:<checkpoint> pairs.
APPROVAL_GATES=code:pre-pr,merge:pre-merge

# Where the approval code is delivered. Without either, decide via the CLI.
SLACK_WEBHOOK_URL=https://hooks.slack.com/services/your/webhook/here
TEAMS_WEBHOOK_URL=https://outlook.office.com/webhook/your/webhook/here
```

| Variable | Type | Default | Description |
|----------|------|---------|-------------|
| `APPROVAL_GATES` | string | `""` | Comma-separated `<runner>:<checkpoint>` pairs. Whitespace is stripped, blanks are dropped, and unknown runners or checkpoints log a warning and are skipped without raising. |
| `SLACK_WEBHOOK_URL` | string | `""` | Slack incoming webhook URL. Receives approval requests (with the code) and lifecycle [Slack notifications](slack-notifications.md). Treat the channel as the approver audience. |
| `TEAMS_WEBHOOK_URL` | string | `""` | Microsoft Teams incoming webhook URL. Same role as Slack. |

### Supported Checkpoints

| Checkpoint | Runner | Fires | Outcome on `pending` | Outcome on `approved` | Outcome on `rejected` |
|------------|--------|-------|----------------------|------------------------|------------------------|
| `code:pre-pr` | `code` | After Claude committed and the guardrails (protected paths, diff limits) passed — **before anything is pushed** | Nothing is pushed; worktree removed; `"skipped"`. Later cycles skip the card without re-running Claude. | The runner pushes **exactly the approved commit** and opens or updates the PR, without re-running Claude. The approval is cleared. | `"failed"` on the cycle that posts the one-time card comment with the reason; `"skipped"` on later cycles. Claude is not re-run until a human replies (see below). |
| `merge:pre-merge` | `merge` | After the PR is confirmed APPROVED on GitHub, before `gh pr merge` | `"skipped"`; the PR stays open. | Merge proceeds; the approval is cleared after a successful merge. | `"failed"` on the cycle that posts the one-time card comment; `"skipped"` on later cycles. |

The gate also covers the code runner's merge-conflict fix. When the PR it just opened conflicts with the base branch and Claude resolves the conflict, that merge commit gets its own `code:pre-pr` request (the notice links the PR) and waits on the local branch; the card stays in the code lane until it is decided. Approved, the merge is pushed and the card moves on. Rejected and answered with a `---` reply, the merge is dropped from the local branch before the rework.

For `code:pre-pr`, if the branch has moved since the request (its tip is no longer the approved commit), the approval does not apply: the runner re-checks the guardrails and requests a fresh approval for the new commit. A record written before commit pinning existed is treated the same way.

If pushing the approved commit is rejected as **non-fast-forward** — someone pushed to the PR branch after the approval — the approved commit can never update the branch as it is, so the approval is discarded and the card takes the normal path in the same cycle: the worktree setup merges `origin/<branch>` into the card branch, the guardrails run on the result, and a fresh approval is requested for that commit. Any other push failure keeps the approval, fails the card (the "push failed" comment is posted once, not every cycle), and is retried on the next cycle.

The approved-commit push only ever targets a `claude/...` branch. A record whose `context.branch` names anything else is refused: nothing is pushed, the record is discarded, and the card is parked with a deterministic-failure comment until a human replies with a `---` line.

Entries that name a runner outside this table — or a checkpoint that is not registered for the named runner — are dropped with a warning at config-load time.

### Recording a Decision

Both transports write to the same `<sorta_root>/.sorta/approvals/<CARD_KEY>__<CHECKPOINT>.json` record.

#### 1. CLI

Run on the host where the polling loop runs — the CLI writes to the `.sorta/approvals/` directory the runner reads from. It does not need the approval code.

```bash
# Approve without a note
sortafit approve PROJ-123 pre-pr

# Approve with an audit note and approver identity
sortafit approve PROJ-123 pre-pr --reason "Looked over diff with QA" --by alice@example.com

# Reject with a reason
sortafit reject PROJ-123 pre-merge --reason "Hold for the post-launch window" --by alice@example.com
```

`--by` defaults to `cli`. The decision is picked up on the next polling cycle.

#### 2. Card reply with the approval code

Reply on the board card with a line that quotes the approval code from the chat message or the runner log (not the request id shown on the card):

```
Sorta.Fit-Approve: 3f9a1c0d7b2e4a65
```

```
Sorta.Fit-Reject: 3f9a1c0d7b2e4a65 Diff is too risky to merge today.
```

The line must start the comment line. If several matching replies exist, the textually-last one wins, so a later approve overrides an earlier reject (and vice versa).

Requests recorded before approval codes existed have no code and can only be decided from the CLI. Their old card notice asked for a reply quoting the request id; such replies are ignored, so the runner logs a warning once per pending request (per process) naming the exact commands — `sortafit approve <CARD> <checkpoint>` / `sortafit reject <CARD> <checkpoint> --reason <why>`.

The Slack and Teams messages contain these reply lines (with the real code) and the CLI commands, so the approver can copy either. True interactive buttons would need an inbound HTTP server, which is tracked separately.

### After a rejection

A rejected record fails the card once — on the cycle that posts the `Sorta.Fit: <checkpoint> approval rejected — ...` notice — and the card is skipped on later cycles (cheaply: Claude is not run, and no failed event or "picked up" notification goes out each cycle) until one of these happens:

| Way out | `code:pre-pr` | `merge:pre-merge` |
|---------|---------------|-------------------|
| **Reply on the card** after the `Sorta.Fit: <checkpoint> approval rejected — ...` notice (any human comment, typically a `---` note saying what to change) | The rejection is dropped, Claude re-implements with your reply in its prompt, and a fresh approval is requested for the new commit. | The rejection is dropped and a fresh approval request is posted on the next cycle. |
| **`sortafit approve <CARD> <checkpoint>`** (overrides the rejection) | The previously rejected commit is pushed and the PR opened — if the branch has not moved. | The merge proceeds. |
| **The card is bounced** (bounce runner) | Stored decisions are cleared; the rework asks again. | Same. |
| Delete `.sorta/approvals/<CARD_KEY>__<CHECKPOINT>.json` | Next cycle runs from scratch. | Next cycle posts a new request. |

### Dry-Run Mode

When `DRY_RUN=true` the gate never posts a webhook, never writes to the approval store, and never waits. Each suppressed request is recorded to `.sorta/dry-run-report.jsonl`:

```json
{
  "timestamp": "2026-04-11T14:30:45Z",
  "runner": "code",
  "card_key": "PROJ-123",
  "action": "approval_request",
  "details": {
    "checkpoint": "pre-pr",
    "correlation_id": "PROJ-123-pre-pr-1a2b3c4d"
  }
}
```

The gate then returns `approved` so the rest of the dry-run pipeline (PR body rendering, push preview, etc.) can be exercised. An `approval_requested` event is also written to `.sorta/events.jsonl` with `dry_run: "true"`. See [Dry-Run Mode](dry-run-mode.md).

### Skip-Retry Interaction

A pending gate (and an already-notified rejection) returns `"skipped"`, which counts toward `MAX_SKIP_RETRIES` (default 3) like any other skipped card. If you expect long approval delays, raise `MAX_SKIP_RETRIES` so the runner does not stop paging before reaching other cards. The card stays in the source lane regardless.

### Webhook Outage Behavior

| Situation | Result |
|-----------|--------|
| Both webhooks 2xx | Request posted, `channels=slack,teams` logged, gate returns `pending`. |
| One webhook 5xx, the other 2xx | The successful channel is recorded; the failure is logged via `log_warn`. Gate returns `pending`. |
| Both webhooks 5xx / network error | `log_warn` for each failure; the card notice points to the CLI; gate returns `pending`. The record is written before posting, so later cycles do not re-post. The code is in the runner log; or use the CLI. |
| Neither webhook configured | A single `log_warn` notes "gate fails closed"; the card notice points to the CLI; gate returns `pending`. |

### Approval Store Files

Records live under `<sorta_root>/.sorta/approvals/`, one file per `(card, checkpoint)` pair, named `<CARD_KEY>__<CHECKPOINT>.json` (filesystem-unsafe characters are replaced with `_`). The directory is git-ignored with the rest of `.sorta/`, and it holds the approval codes — keep it as private as the runner's logs.

```json
{
  "approval_code": "3f9a1c0d7b2e4a65",
  "card_key": "PROJ-123",
  "checkpoint": "pre-pr",
  "context": {"branch": "claude/PROJ-123-add-login", "summary": "Added the login button ..."},
  "correlation_id": "PROJ-123-pre-pr-1a2b3c4d",
  "decided_at": "2026-04-11T15:02:11Z",
  "decided_by": "alice@example.com",
  "head_sha": "9c1e5f0a...",
  "notified": false,
  "reason": "Looked over diff with QA",
  "requested_at": "2026-04-11T14:30:45Z",
  "runner_name": "code",
  "status": "approved"
}
```

`notified` tracks whether the rejection card comment + `approval_rejected` event already fired. `head_sha` and `context` are used by `code:pre-pr` to push the approved commit and build the PR description without re-running Claude.

## Events

Each gate decision emits a structured event via the [event log](event-logging.md). All four events carry `runner_name`, `card_key`, `checkpoint`, and `correlation_id` (the public request id — never the approval code).

| Event | When | Extra fields |
|-------|------|--------------|
| `approval_requested` | First cycle: after the webhook attempt completes | `channels` — comma-separated list of channels notified (or `"none"`); in dry-run also includes `dry_run="true"` |
| `approval_pending` | Subsequent cycles where no decision is found | none |
| `approval_approved` | A decision of `approved` is observed | none |
| `approval_rejected` | A decision of `rejected` is observed (once per record because of the `notified` flag) | `reason` |

## API

### `Config.approval_gates`

Populated from `APPROVAL_GATES` at load time.

```python
config.approval_gates  # dict[str, list[str]] — e.g. {"code": ["pre-pr"], "merge": ["pre-merge"]}
```

The value is `{}` when `APPROVAL_GATES` is unset or empty. Unknown runners or checkpoints are dropped at parse time with a warning, so the dict only holds entries from `SUPPORTED_APPROVAL_CHECKPOINTS` in `sortafit/config.py`.

### `BaseRunner._is_gate_configured(checkpoint)` / `BaseRunner._check_approval_gate(issue_key, checkpoint, context_url="")`

`_is_gate_configured` is a cheap predicate. `_check_approval_gate` delegates to `check_gate` and returns `"pending"` on any unexpected error so a configured checkpoint never silently bypasses. `CodeRunner` overrides `_check_approval_gate` to also pass `head_sha` and `context`.

```python
gate = self._check_approval_gate(issue_key, "pre-merge", context_url=pr_url)
if gate == "pending":
    return "skipped"
if gate == "rejected":
    # The code and merge runners read the stored record's ``notified`` flag
    # *before* this call and return "failed" only when this cycle posted the
    # rejection notice; an already-notified rejection returns "skipped".
    return "failed"
# gate in ("approved", "disabled") — proceed with the action.
```

### `sortafit.approval_gate.check_gate(...)`

```python
from sortafit.approval_gate import check_gate

status = check_gate(
    config, adapter,
    runner_name="code",
    card_key="PROJ-123",
    checkpoint="pre-pr",
    context_url="",
    head_sha="9c1e5f0a...",                  # optional: pin the request to a commit
    context={"branch": "claude/PROJ-123-x"},  # optional: stored with a new request
)
```

| Parameter | Type | Description |
|-----------|------|-------------|
| `config` | `Config` | Reads `approval_gates`, `slack_webhook_url`, `teams_webhook_url`, `dry_run`, and `sorta_root`. |
| `adapter` | `BoardAdapter` | Used for `get_card_title`, `get_card_comments`, and `add_comment`. May be `None` in tests. |
| `runner_name` | `str` | Runner that owns the checkpoint (`code` or `merge`). |
| `card_key` | `str` | Card identifier. |
| `checkpoint` | `str` | Checkpoint name. |
| `context_url` | `str` | Optional deep link for the chat payload (the PR URL for `pre-merge`). |
| `head_sha` | `str` | Optional commit the request covers. A stored record for a different commit is replaced by a fresh request. |
| `context` | `dict` | Optional runner data stored with a new request. |

**Returns:** `"approved"`, `"rejected"`, `"pending"`, or `"disabled"` (no gate configured; treat as approved).

Helpers: `human_replied_after_rejection(comments, checkpoint)` (True when a non-Sorta comment follows the latest rejection notice — the runners' "ask again" signal) and `rejection_notice(checkpoint, reason)`.

### `sortafit.approval_store`

All writes are best-effort and atomic; failures are logged via `log_warn` and never raised.

| Function | Purpose |
|----------|---------|
| `read_decision(sorta_root, card_key, checkpoint)` | Returns an `ApprovalRecord` or `None` when the file is absent, malformed, or has an unknown status. |
| `write_request(sorta_root, card_key, checkpoint, *, runner_name, correlation_id, approval_code="", head_sha="", context=None)` | Writes a fresh `pending` record, overwriting any prior file for the same pair. |
| `record_decision(sorta_root, card_key, checkpoint, *, status, decided_by="", reason="", runner_name="", correlation_id="")` | Persists an `approved` or `rejected` decision, preserving the request's id, code, `head_sha`, and `context`. Raises `ValueError` for unknown statuses. |
| `mark_notified(sorta_root, card_key, checkpoint)` | Sets `notified=True` so the rejection card comment + event fire exactly once. |
| `clear(sorta_root, card_key, checkpoint)` | Removes the record. Called when the gated action completes and when a card is bounced. |

### `sortafit.notifications.approval.post_approval_request(...)`

Builds the Slack and Teams payloads (with the approval code in the reply lines; card text Slack-escaped) and posts to whichever webhooks are configured. Returns the channel labels that returned 2xx.

```python
from sortafit.notifications.approval import post_approval_request

notified = post_approval_request(
    config,
    runner_name="code",
    card_key="PROJ-123",
    card_title="Add login button",
    checkpoint="pre-pr",
    correlation_id="PROJ-123-pre-pr-1a2b3c4d",
    approval_code="3f9a1c0d7b2e4a65",
    context_url="",
)
# notified == ["slack"] / ["teams"] / ["slack","teams"] / []
```

### `sortafit approve` / `sortafit reject` CLI

```bash
sortafit approve <card> <checkpoint> [--reason <text>] [--by <id>]
sortafit reject  <card> <checkpoint> [--reason <text>] [--by <id>]
```

| Argument | Required | Description |
|----------|----------|-------------|
| `card` | Yes | Card key, e.g. `PROJ-123`. |
| `checkpoint` | Yes | Checkpoint name (`pre-pr`, `pre-merge`). |
| `--reason` | No | Free-text justification stored with the decision; shown in the rejection card comment. |
| `--by` | No | Approver identifier stored on the record. Defaults to `cli`. |

## Examples

### Gating PR creation behind a human approver

```bash
# .env
RUNNERS_ENABLED=refine,architect,code,review,merge
APPROVAL_GATES=code:pre-pr
SLACK_WEBHOOK_URL=https://hooks.slack.com/services/your/webhook/here
```

When the `code` runner has a committed implementation that passed the guardrails, it stops before pushing, posts the request (with the approval code) to Slack, prints the code to its log, and adds a notice to the card. The next cycles skip the card without running Claude. After `sortafit approve PROJ-123 pre-pr` (or a card reply quoting the code), the next cycle pushes exactly the approved commit, opens the PR, clears the approval, and moves the card on.

### Gating merges only

```bash
APPROVAL_GATES=merge:pre-merge
```

The `code` runner runs unchanged. The `merge` runner waits for a human approval of each merge — even when the PR itself is approved on GitHub.

### Rejecting, then trying again

```bash
sortafit reject PROJ-123 pre-pr --reason "Split the migration into its own card"
```

The next cycle posts `Sorta.Fit: pre-pr approval rejected — Split the migration into its own card` once and fails the card; later cycles skip it. Reply on the card with `--- Dropped the migration; keep only the API change.` and the following cycle re-implements with that note and requests approval for the new commit.

### Inspecting suppressed approval requests in dry-run mode

```bash
DRY_RUN=true python run.py
cat .sorta/dry-run-report.jsonl | python -m json.tool --json-lines | head
```

Look for `"action": "approval_request"` entries to see which checkpoints would have asked for sign-off.

## Related Features

- [Slack Notifications](slack-notifications.md) — shares `SLACK_WEBHOOK_URL` and the webhook posting layer.
- [Dry-Run Mode](dry-run-mode.md) — approval webhooks are suppressed and recorded to the dry-run report.
- [Event Logging](event-logging.md) — every approval-gate state change is emitted as a structured event.
- [Merge Runner](merge-runner.md) — host of the `pre-merge` checkpoint.
- [Runners](../runners.md#code) — the `code` runner's approved-commit fast path.
