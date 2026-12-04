# Approval Gates (Human-in-the-Loop)

Approval gates pause configured runners at named checkpoints — currently before a PR is opened by the `code` runner and before a merge is performed by the `merge` runner — and require an explicit human sign-off before the runner is allowed to continue. Decisions can be recorded by reply on the card, by a chat reply convention, or via the `sortafit approve` / `sortafit reject` CLI. Gates are opt-in: when `APPROVAL_GATES` is empty (the default) every runner proceeds straight through its checkpoints.

## Overview

The approval gate sits between a runner and the side-effecting action it would otherwise take. On first encounter with a card at a configured checkpoint, the gate:

1. Generates a short correlation id (`<CARD_KEY>-<CHECKPOINT>-<8-hex>`).
2. Persists a `pending` record under `<sorta_root>/.sorta/approvals/<CARD_KEY>__<CHECKPOINT>.json`.
3. Posts an approval request to whichever incoming chat webhooks are configured — Slack ([slack-notifications](slack-notifications.md)) and/or Microsoft Teams.
4. Adds an instructional comment to the card describing the reply conventions and CLI fallback.
5. Returns `pending`, which the runner translates into a `"skipped"` outcome so the card stays in its source lane.

On every subsequent cycle the gate re-reads the persisted record and re-scans the card's comment thread for a matching reply. When a decision is found (or the operator has used the CLI in the meantime) the recorded status is returned to the runner: `approved` lets the action proceed, `rejected` aborts the action and posts a one-time card comment with the reason. Pending decisions never re-post the webhook — the request is sent exactly once per `(card, checkpoint)` pair.

Key design points:

- **Failure-tolerant** — Webhook errors, malformed records, missing files, and adapter exceptions are logged via `log_warn` and either re-posted on the next cycle or dropped silently. The gate never raises into the runner.
- **Fail-closed** — When `APPROVAL_GATES` is set but neither `SLACK_WEBHOOK_URL` nor `TEAMS_WEBHOOK_URL` is configured, the gate posts the instructional comment, returns `pending`, and counts on the operator using the CLI fallback. No action ever slips through unapproved.
- **No long-running server** — Decisions land in a JSON file under `.sorta/approvals/`; the polling loop re-reads them on the next cycle. Supports the in-card reply convention and the CLI today; an inbound HTTP server for true Slack button clicks is deferred to a separate feature.
- **Parsed once at startup, not per-call** — `load_config()` turns `APPROVAL_GATES` into the `config.approval_gates` dict. Runtime call sites only need to check whether the dict has an entry for their runner and checkpoint.
- **Dry-run safe** — In `DRY_RUN=true` the suppressed approval request is recorded in `.sorta/dry-run-report.jsonl`; nothing is posted, no persistent record is written, and the gate returns `approved` so the rest of the dry-run pipeline can flow.
- **Sensitive-data safe** — Card title is truncated and the request payload contains card key, runner name, checkpoint, correlation id, and an optional context URL (the PR URL for `pre-merge`). Card descriptions, comments, prompts, diffs, and `.env` values are never sent.

## Usage

### Configuration

Add an `APPROVAL_GATES` value (and at least one chat webhook) to your `.env`:

```bash
# Comma-separated <runner>:<checkpoint> pairs.
APPROVAL_GATES=code:pre-pr,merge:pre-merge

# At least one of these is required for the webhook delivery path.
# When neither is set, the gate falls back to the card-comment / CLI flow.
SLACK_WEBHOOK_URL=https://hooks.slack.com/services/your/webhook/here
TEAMS_WEBHOOK_URL=https://outlook.office.com/webhook/your/webhook/here
```

| Variable | Type | Default | Description |
|----------|------|---------|-------------|
| `APPROVAL_GATES` | string | `""` | Comma-separated `<runner>:<checkpoint>` pairs. Whitespace is stripped, blanks are dropped, and unknown runners or checkpoints log a warning and are skipped without raising. |
| `SLACK_WEBHOOK_URL` | string | `""` | Slack incoming webhook URL. Used by the approval gate and by lifecycle [Slack notifications](slack-notifications.md). |
| `TEAMS_WEBHOOK_URL` | string | `""` | Microsoft Teams incoming webhook URL. Used by the approval gate and by lifecycle Teams notifications. |

### Supported Checkpoints

| Checkpoint | Runner | Fires before | Outcome on `pending` | Outcome on `rejected` |
|------------|--------|--------------|----------------------|------------------------|
| `code:pre-pr` | `code` | `gh pr create` / `gh pr edit` (after the worktree push) | Worktree removed; `"skipped"` returned so the card stays in the source lane and the next cycle re-checks. | Worktree removed; `"failed"` returned. The gate adds a one-time card comment recording the reason. |
| `merge:pre-merge` | `merge` | `gh pr merge` (after the PR has been confirmed APPROVED) | `"skipped"` returned; the PR remains open and the card stays in the source lane. | `"failed"` returned. The gate adds a one-time card comment recording the reason. |

Entries that name a runner outside this table — or a checkpoint that is not registered for the named runner — are dropped with a warning at config-load time. Adding new runners does not require editing operator `.env` files: stale entries just become no-ops with a warning.

### Recording a Decision

Three transports are supported. All three write to the same `<sorta_root>/.sorta/approvals/<CARD_KEY>__<CHECKPOINT>.json` record, so the runner sees the decision regardless of how it was made.

#### 1. Card-comment reply convention

Reply directly on the board card. The lines must appear at the start of a comment line and reference the correlation id from the request.

```
Sorta.Fit-Approve: PROJ-123-pre-pr-1a2b3c4d
```

```
Sorta.Fit-Reject: PROJ-123-pre-pr-1a2b3c4d Diff is too risky to merge today.
```

Multiple matching replies in the comment thread are ordered by their position in the document; the textually-last match wins, so an approve later in the thread overrides an earlier reject (and vice versa).

#### 2. CLI

Run on the host where the polling loop is (or will be) executing — the CLI writes the decision to the same `.sorta/approvals/` directory the runner reads from.

```bash
# Approve without a note
sortafit approve PROJ-123 pre-pr

# Approve with an audit note and approver identity
sortafit approve PROJ-123 pre-pr --reason "Looked over diff with QA" --by alice@example.com

# Reject with a reason
sortafit reject PROJ-123 pre-merge --reason "Hold for the post-launch window" --by alice@example.com
```

`--by` defaults to `cli`. The decision is persisted immediately and picked up on the next polling cycle.

#### 3. Chat reply (documented convention)

The Slack and Teams payloads include the same `Sorta.Fit-Approve:` / `Sorta.Fit-Reject:` lines and CLI commands so an operator can copy-paste either onto the card or onto a shell. True Slack/Teams interactive button clicks require an inbound HTTP server, which is tracked separately — once that server lands it will write to the same approval store and no rework will be needed.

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

A pending gate returns `"skipped"`, which counts toward `MAX_SKIP_RETRIES` (default 3) just like any other skipped card. If you expect long approval delays, raise `MAX_SKIP_RETRIES` so the runner does not bail out before a human can respond. The card stays in the source lane regardless — the skip retry only controls how many times the runner tries the same lane within one cycle.

### Webhook Outage Behavior

| Situation | Result |
|-----------|--------|
| Both webhooks 2xx | Request posted, `notified=["slack","teams"]` logged, gate returns `pending`. |
| One webhook 5xx, the other 2xx | The successful channel is recorded; the failure is logged via `log_warn`. Gate returns `pending`. |
| Both webhooks 5xx / network error | `log_warn` for each failure; gate returns `pending`. The request will be re-posted next cycle only if no record was written — but a record **is** written before posting, so subsequent cycles re-read the existing pending record without re-posting. Use the CLI fallback to break the deadlock. |
| Neither webhook configured | A single `log_warn` notes "gate fails closed"; the instructional card comment is posted; gate returns `pending`. The CLI is the only recovery path. |

### Approval Store Files

Records live under `<sorta_root>/.sorta/approvals/`. One file per `(card, checkpoint)` pair, named `<CARD_KEY>__<CHECKPOINT>.json` (filesystem-unsafe characters are replaced with `_`).

```json
{
  "card_key": "PROJ-123",
  "checkpoint": "pre-pr",
  "correlation_id": "PROJ-123-pre-pr-1a2b3c4d",
  "decided_at": "2026-04-11T15:02:11Z",
  "decided_by": "alice@example.com",
  "notified": true,
  "reason": "Looked over diff with QA",
  "requested_at": "2026-04-11T14:30:45Z",
  "runner_name": "code",
  "status": "approved"
}
```

The `notified` flag tracks whether the rejection card-comment + `approval_rejected` event have already fired so they are emitted exactly once even if the rejected record is re-read on later cycles. The directory is git-ignored alongside the rest of `.sorta/`.

## Events

Each gate decision emits a structured event via the [event log](event-logging.md). All four events carry `runner_name`, `card_key`, `checkpoint`, and `correlation_id`.

| Event | When | Extra fields |
|-------|------|--------------|
| `approval_requested` | First cycle: after the webhook attempt completes | `channels` — comma-separated list of channels notified (or `"none"`); in dry-run also includes `dry_run="true"` |
| `approval_pending` | Subsequent cycles where no decision is found in comments or in the store | none |
| `approval_approved` | A decision of `approved` is observed | none |
| `approval_rejected` | A decision of `rejected` is observed (fires once per record because of the `notified` flag) | `reason` |

## API

### `Config.approval_gates`

A new field on the `Config` dataclass populated from the `APPROVAL_GATES` env var.

```python
config.approval_gates  # dict[str, list[str]] — e.g. {"code": ["pre-pr"], "merge": ["pre-merge"]}
```

The value is `{}` when `APPROVAL_GATES` is unset or empty. Unknown runners or checkpoints in the source string are dropped at parse time with a warning, so the dict only ever holds entries from the `SUPPORTED_APPROVAL_CHECKPOINTS` table in `sortafit/config.py`.

### `BaseRunner._is_gate_configured(checkpoint)`

Returns `True` when the runner has the named checkpoint configured. Cheap predicate runners use to decide whether to incur the gate-check call at all.

```python
if self._is_gate_configured("pre-pr"):
    gate = self._check_approval_gate(issue_key, "pre-pr")
```

### `BaseRunner._check_approval_gate(issue_key, checkpoint, context_url="")`

Evaluates the approval gate for one card at one checkpoint. Delegates to `sortafit.approval_gate.check_gate` and is failure-tolerant — any unexpected exception is logged and the helper returns `"pending"` so a configured human checkpoint never silently bypasses.

```python
gate = self._check_approval_gate(issue_key, "pre-merge", context_url=pr_url)
if gate == "pending":
    return "skipped"
if gate == "rejected":
    return "failed"
# gate in ("approved", "disabled") — proceed with the action.
```

| Parameter | Type | Description |
|-----------|------|-------------|
| `issue_key` | `str` | Card identifier, e.g. `PROJ-123`. |
| `checkpoint` | `str` | Checkpoint name (one of the supported pairs above). |
| `context_url` | `str` | Optional deep link surfaced in the chat payload — e.g. the PR URL for `pre-merge`. |

**Returns:** one of `"approved"`, `"rejected"`, `"pending"`, or `"disabled"`. `"disabled"` means the operator has not configured a gate for this checkpoint; callers treat it the same as `"approved"`.

### `sortafit.approval_gate.check_gate(...)`

Pure-logic entry point used by `BaseRunner._check_approval_gate`. Exposed for direct testing.

```python
from sortafit.approval_gate import check_gate

status = check_gate(
    config, adapter,
    runner_name="code",
    card_key="PROJ-123",
    checkpoint="pre-pr",
    context_url="",
)
```

| Parameter | Type | Description |
|-----------|------|-------------|
| `config` | `Config` | Loaded configuration. Reads `approval_gates`, `slack_webhook_url`, `teams_webhook_url`, `dry_run`, and `sorta_root`. |
| `adapter` | `BoardAdapter` | Used for `get_card_title`, `get_card_comments`, and `add_comment`. May be `None` for tests; helpers fall back to empty strings. |
| `runner_name` | `str` | Runner that owns the checkpoint (`code` or `merge` today). |
| `card_key` | `str` | Card identifier. |
| `checkpoint` | `str` | Checkpoint name. |
| `context_url` | `str` | Optional deep link for the chat payload. |

**Returns:** `"approved"`, `"rejected"`, `"pending"`, or `"disabled"`.

### `sortafit.approval_store`

Persistence layer. All writes are best-effort; failures are logged via `log_warn` and never raised.

| Function | Purpose |
|----------|---------|
| `read_decision(sorta_root, card_key, checkpoint)` | Returns an `ApprovalRecord` or `None` when the file is absent, malformed, or has an unknown status. |
| `write_request(sorta_root, card_key, checkpoint, *, runner_name, correlation_id)` | Writes a fresh `pending` record, overwriting any prior file for the same pair. Returns the persisted `ApprovalRecord`. |
| `record_decision(sorta_root, card_key, checkpoint, *, status, decided_by="", reason="", runner_name="", correlation_id="")` | Persists an `approved` or `rejected` decision. Preserves any existing `requested_at` / `correlation_id`. Raises `ValueError` for unknown statuses. |
| `mark_notified(sorta_root, card_key, checkpoint)` | Sets `notified=True` so the rejection card comment + event fire exactly once. |
| `clear(sorta_root, card_key, checkpoint)` | Removes the JSON file if present. |

### `sortafit.notifications.approval.post_approval_request(...)`

Builds the Slack and Teams payloads for an approval request and posts to whichever webhook URLs are configured. Returns the list of channel labels that returned 2xx.

```python
from sortafit.notifications.approval import post_approval_request

notified = post_approval_request(
    config,
    runner_name="code",
    card_key="PROJ-123",
    card_title="Add login button",
    checkpoint="pre-pr",
    correlation_id="PROJ-123-pre-pr-1a2b3c4d",
    context_url="",
)
# notified == ["slack"] / ["teams"] / ["slack","teams"] / []
```

Returns `[]` when neither webhook is configured (and logs a single warning). HTTP errors and 4xx/5xx responses are caught, logged, and excluded from the returned list.

### `sortafit approve` / `sortafit reject` CLI

```bash
sortafit approve <card> <checkpoint> [--reason <text>] [--by <id>]
sortafit reject  <card> <checkpoint> [--reason <text>] [--by <id>]
```

| Argument | Required | Description |
|----------|----------|-------------|
| `card` | Yes | Card key, e.g. `PROJ-123`. |
| `checkpoint` | Yes | Checkpoint name (e.g. `pre-pr`, `pre-merge`). |
| `--reason` | No | Free-text justification stored alongside the decision. Surfaced in the rejection card comment when set. |
| `--by` | No | Approver identifier stored on the record. Defaults to `cli`. |

Both subcommands write directly to `<sorta_root>/.sorta/approvals/` and exit. The polling loop picks up the decision on its next cycle.

## Examples

### Gating PR creation behind a human approver

```bash
# .env
RUNNERS_ENABLED=refine,architect,code,review,merge
APPROVAL_GATES=code:pre-pr
SLACK_WEBHOOK_URL=https://hooks.slack.com/services/your/webhook/here
```

When the `code` runner finishes the implementation, pushes the branch, and is about to call `gh pr create`, it pauses, posts the request to Slack, and adds a comment to the card with the correlation id and the available reply formats. The card stays in the source lane until somebody approves; the next polling cycle picks it back up and proceeds to open the PR.

### Gating merges only (no PR-creation gate)

```bash
APPROVAL_GATES=merge:pre-merge
```

The `code` runner runs unchanged. The `merge` runner waits until somebody has approved each merge — even though the PR itself is already approved on GitHub.

### Approving with the CLI

```bash
sortafit approve PROJ-123 pre-pr --reason "Diff reviewed" --by alice@example.com
```

The next time the polling loop runs the `code` runner, it sees the recorded `approved` status, emits an `approval_approved` event, and proceeds to open the PR.

### Rejecting with a reason

```bash
sortafit reject PROJ-123 pre-merge --reason "Hold for post-launch window"
```

On the next cycle the `merge` runner emits `approval_rejected`, posts a one-time comment to the card (`Sorta.Fit: pre-merge approval rejected — Hold for post-launch window`), and returns `"failed"` for the card. The PR is left untouched.

### Inspecting suppressed approval requests in dry-run mode

```bash
DRY_RUN=true python run.py
cat .sorta/dry-run-report.jsonl | python -m json.tool --json-lines | head
```

Look for `"action": "approval_request"` entries to confirm which checkpoints would have prompted for sign-off.

## Related Features

- [Slack Notifications](slack-notifications.md) — shares the `SLACK_WEBHOOK_URL` config field and the underlying webhook posting layer.
- [Dry-Run Mode](dry-run-mode.md) — when enabled, approval webhooks are suppressed and the would-be requests are recorded to the dry-run report.
- [Event Logging](event-logging.md) — every approval-gate state change is also emitted as a structured event for the dashboard and audit trails.
- [Merge Runner](merge-runner.md) — host of the `pre-merge` checkpoint.
