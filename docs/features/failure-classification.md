# Failure Classification & Smart Retry

## Overview

When a card's PR is rejected during code review, Sorta.Fit classifies *why* it failed and uses that classification to select an appropriate retry strategy. Instead of treating all failures identically (bounce back to the code lane), the system distinguishes between style issues, logic errors, test failures, syntax errors, and timeouts — routing each to the retry path most likely to resolve it.

Failure classification applies in two places:

1. **Bounce runner** — when a PR receives "changes requested," the review body is analyzed and the card is routed based on the category
2. **Code runner** — when Claude fails during implementation, stderr output is analyzed and the failure category is recorded in the event log

Classification data flows into the [event log](event-logging.md), giving visibility into *what kinds* of failures are occurring across the automation pipeline.

## Failure Categories

| Category | Value | Trigger signal | Retry strategy |
|---|---|---|---|
| **Syntax Error** | `syntax_error` | `SyntaxError`, `IndentationError`, `parse error` in stderr; or review mentioning build/compilation errors | Bounce to code lane — targeted fix |
| **Test Failure** | `test_failure` | `FAILED`, `AssertionError`, `pytest` in stderr; or review mentioning test failures | Bounce to code lane — re-run with test context |
| **Review Rejection (Style)** | `review_rejection_style` | All Critical/Warning issues in the review are about naming, formatting, unused code, lint, conventions | Bounce to code lane — targeted style fixes |
| **Review Rejection (Logic)** | `review_rejection_logic` | Any Critical/Warning issue is about behavior, edge cases, security, algorithms, missing validation | Route to architect lane (if configured) for re-planning, then back to code |
| **Timeout** | `timeout` | `timed out`, `SIGTERM`, `SIGKILL` in stderr (including Sorta's own `Claude timed out after N minutes …` message when `CLAUDE_TIMEOUT_MINUTES` kills a run) | Simple retry — no prompt changes |
| **Unknown** | `unknown` | No matching signal, empty inputs, or ambiguous data | Current default behavior — bounce to code lane |

## Usage

### Configuration

Add the bounce-to-architect routing target in `.env` to enable smart routing for logic failures:

```
# Where to route cards with logic-level review rejections for re-architecture.
# Set to the status ID of your architect runner's pickup lane so logic failures
# get a fresh implementation plan before re-entering the code lane.
# Leave empty to route all bounces to the code lane (default behavior).
RUNNER_BOUNCE_TO_ARCHITECT=
```

When `RUNNER_BOUNCE_TO_ARCHITECT` is empty (the default), all failure categories route to the code lane via `RUNNER_BOUNCE_TO` — behavior is identical to a system without failure classification. The only change is richer event data and more descriptive bounce comments.

### Routing Logic

```
PR rejected (CHANGES_REQUESTED)
  │
  ├── classify_failure(review_body)
  │     │
  │     ├── syntax_error ──────────────> Code lane (RUNNER_BOUNCE_TO)
  │     ├── test_failure ──────────────> Code lane (RUNNER_BOUNCE_TO)
  │     ├── review_rejection_style ────> Code lane (RUNNER_BOUNCE_TO)
  │     ├── review_rejection_logic ────> Architect lane (RUNNER_BOUNCE_TO_ARCHITECT)
  │     │                                  └── if not configured, falls back to code lane
  │     ├── timeout ───────────────────> Code lane (RUNNER_BOUNCE_TO)
  │     └── unknown ───────────────────> Code lane (RUNNER_BOUNCE_TO)
  │
  └── MAX_BOUNCES exceeded ──────────> Escalation (RUNNER_BOUNCE_ESCALATE)
        (classification still recorded)
```

Escalation via `MAX_BOUNCES` always takes precedence. A card that has bounced the maximum number of times is escalated regardless of failure category — classification does not bypass the bounce limit.

### Bounce Comments

When the bounce runner moves a card back for rework, the comment now includes the failure type:

```
Bounced by Sorta.Fit on 2026-04-11 08:27 (attempt 1/3). Failure type: Review Rejection Style. PR review requested changes.

Review feedback:
(full review body follows)
```

Escalation comments also include the last classified failure type:

```
Escalated by Sorta.Fit on 2026-04-11 09:15. This card has been bounced 3 times
and needs human attention. Last failure type: Review Rejection Logic. PR: <url>
```

### Event Log Fields

Failure classification adds a `failure_category` field to existing events:

| Event | When `failure_category` appears |
|---|---|
| `bounce_triggered` | Always — set to the classified category value |
| `bounce_escalated` | Always — set to the classified category at escalation time |
| `card_processed` (outcome: `failed`) | When the code runner captures stderr and classification succeeds |

Example `bounce_triggered` event:

```json
{
  "timestamp": "2026-04-11T15:27:01.123Z",
  "event": "bounce_triggered",
  "runner": "bounce",
  "cycle_id": "9876-1712849221",
  "data": {
    "card_key": "PROJ-42",
    "bounce_count": "2",
    "failure_category": "review_rejection_style"
  }
}
```

## API

### `classify_failure()`

The core classification function. Pure (no I/O, no subprocess calls) — all signals are passed in as arguments.

```python
from sortafit.failure_classifier import FailureCategory, classify_failure

category = classify_failure(
    review_body="",           # Review text from GitHub PR review
    claude_exit_code=None,    # Claude CLI exit code (1=failure, 2=rate limit)
    claude_stderr="",         # Stderr output from Claude CLI run
)
```

**Parameters:**

| Parameter | Type | Description |
|---|---|---|
| `review_body` | `str` | Text of the PR review that requested changes. Takes classification priority when non-empty. |
| `claude_exit_code` | `int \| None` | Exit code from the Claude CLI invocation. Code failures (exit code 1) are sub-classified from stderr. |
| `claude_stderr` | `str` | Stderr content from the Claude CLI run. Used for timeout detection and code failure classification. |

**Returns:** `FailureCategory` — a string enum value (`syntax_error`, `test_failure`, `review_rejection_style`, `review_rejection_logic`, `timeout`, or `unknown`).

**Priority order:** review body > timeout patterns in stderr > code failure patterns in stderr > `unknown`.

### `FailureCategory`

A `str, Enum` (Python 3.10 compatible) whose values serialize directly to JSON for event logging:

```python
from sortafit.failure_classifier import FailureCategory

FailureCategory.SYNTAX_ERROR            # "syntax_error"
FailureCategory.TEST_FAILURE            # "test_failure"
FailureCategory.REVIEW_REJECTION_STYLE  # "review_rejection_style"
FailureCategory.REVIEW_REJECTION_LOGIC  # "review_rejection_logic"
FailureCategory.TIMEOUT                 # "timeout"
FailureCategory.UNKNOWN                 # "unknown"
```

### `get_last_stderr()`

Accessor for the stderr of the calling thread's last Claude CLI run, used by runners to feed the classifier:

```python
from sortafit.claude import get_last_stderr

stderr = get_last_stderr()  # Returns str — empty if no stderr was captured
```

Like `get_rate_limit_reset()`, the value is thread-local, so a parallel worker always classifies its own card's failure. When the run produced no stderr, it carries Sorta's explanation instead — the error `result` text, `Claude exited with code N`, a "no result event" note, or the timeout message.

## How Classification Works

### Review Rejection Sub-classification

When a review body is present, the classifier parses it for structured issue blocks matching the review prompt format: a `Severity` field (Critical/Warning/Suggestion) followed by `What` / `Fix` fields. All common markdown spellings of a field label are accepted — `**Severity**: Warning`, `**Severity:** Warning`, `**Severity** — Warning` (the form `prompts/review.md` shows) and plain `Severity: Warning` — and likewise for `What` and `Fix`.

For each Critical or Warning issue:

- **Style indicators:** naming, formatting, dead code, unused imports, conventions, consistency, whitespace, indentation, lint, typos
- **Logic indicators:** behavior, edge cases, incorrect results, security, injection, vulnerability, algorithms, race conditions, missing validation, null handling, exceptions, off-by-one errors, boundary conditions

If any Critical/Warning issue matches a logic indicator, the entire review is classified as `review_rejection_logic`. If all match style indicators, it is classified as `review_rejection_style`. Suggestion-level issues are treated as style and do not trigger logic classification.

When the review body mentions test failures or build/compilation errors explicitly, those take priority over the style-vs-logic analysis.

Unstructured review bodies (no `Severity` fields found) default to `review_rejection_logic` as a conservative fallback — it is safer to re-plan than to assume a style-only fix will suffice.

### Smart-retry prompt

On the next code-runner pass the bounce comment's `<!-- sortafit-retry-category: … -->` marker selects `prompts/retry_sections/<category>.md`, which `sortafit.retry.render_retry_prompt()` drops into the `code_retry_base.md` base prompt. A team-synced `code_retry_base.md` in `.sorta/team-prompts/` overrides the bundled base prompt, the same way the team-prompt cache overrides other runner prompts; the section files always come from `prompts/retry_sections/`.

### Code Failure Classification

When Claude fails during implementation (exit code 1), the stderr output is matched against known patterns:

- **Syntax:** `SyntaxError`, `IndentationError`, `parse error`, `unexpected token`, `compilation failed`
- **Test:** `FAILED`, `test.*fail`, `AssertionError`, `pytest`, `jest`, `npm test`
- **Timeout:** `timed out`, `timeout`, `killed`, `SIGTERM`, `SIGKILL`

Pattern matching is case-insensitive with word boundaries to reduce false positives.

## Examples

### Typical Pipeline with Smart Retry

```
RUNNERS_ENABLED=refine,architect,code,review,bounce,merge

RUNNER_ARCHITECT_FROM=10070   # Refined
RUNNER_ARCHITECT_TO=10080     # Architected

RUNNER_CODE_FROM=10090        # Agent
RUNNER_CODE_TO=10050          # QA

RUNNER_BOUNCE_FROM=10050      # QA
RUNNER_BOUNCE_TO=10090        # Agent (code lane)
RUNNER_BOUNCE_TO_ARCHITECT=10070  # Refined (architect pickup lane)
MAX_BOUNCES=3
```

With this configuration:

- A card with a style-only review rejection bounces directly back to the Agent lane for the code runner to apply targeted fixes
- A card with a logic-level rejection routes to the Refined lane, where the architect runner generates a new implementation plan before the code runner retries
- After 3 total bounces (regardless of category), the card is escalated for human review

### Without Architect Routing (Default)

```
RUNNER_BOUNCE_FROM=10050      # QA
RUNNER_BOUNCE_TO=10090        # Agent
# RUNNER_BOUNCE_TO_ARCHITECT left empty — all bounces go to Agent
MAX_BOUNCES=3
```

All failures route to the code lane. Bounce comments and event log entries still include the failure category for observability, but routing is uniform.

### Querying Failure History

Use the event log to analyze failure patterns:

```bash
# Count failures by category
python -c "
import json, collections
with open('.sorta/events.jsonl') as f:
    events = [json.loads(line) for line in f if line.strip()]
counts = collections.Counter(
    e['data'].get('failure_category', 'n/a')
    for e in events if e['event'] == 'bounce_triggered'
)
for cat, n in counts.most_common():
    print(f'  {cat}: {n}')
"
```
