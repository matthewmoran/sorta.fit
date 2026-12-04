# Architect Runner

The architect runner sits between `refine` and `code` in the pipeline. It picks up refined cards, analyzes the current codebase, and appends an implementation plan to the card description — giving the `code` runner a more actionable, codebase-aware spec to work from.

```
[Refined] --architect--> [Architected] --you--> [Agent] --code--> [QA]
```

## Overview

When a card reaches the architect's pickup lane, the runner:

1. Fetches the card's title, description, and comments
2. Skips the card if it was already architected and nothing new arrived since (see [Already-architected cards](#already-architected-cards))
3. Skips the card if it has unresolved [dependencies](dependency-detection.md)
4. Renders the `prompts/architect.md` template with the card data — including the latest code review when the card was bounced back for re-planning
5. Passes the prompt to Claude Code CLI (run in the target repo, with file-writing tools disabled), which reads the codebase and produces a structured implementation plan
6. Re-reads the description and writes the plan under `## Architecture Plan (Sorta)` (the refined spec and anything below the plan are preserved; an earlier Sorta plan is replaced in place, not stacked)
7. Posts `Card architected by Sorta.Fit on <time>. Ready for implementation.`
8. Transitions the card to the configured target lane

The architecture plan Claude produces includes:

- **Relevant Files** — file paths and why they matter for this card
- **Patterns to Follow** — existing codebase patterns the implementation should match
- **Implementation Steps** — concrete, ordered steps with file paths
- **Technology & Approach** — technology choices consistent with the codebase
- **Open Questions** — ambiguities the implementer should decide (omitted if none)

### Already-architected cards

A card is treated as done when it has the `Card architected by Sorta.Fit` comment **and** its description contains `## Architecture Plan (Sorta)`. Such a card is skipped — so a card that stays in the lane (empty or unmapped `RUNNER_ARCHITECT_TO`) is not re-planned and re-appended every cycle — unless, after that comment, there is:

- a human comment (anything not posted by Sorta, e.g. a `---` note answering an open question), or
- a `Bounced by Sorta.Fit` comment (the bounce runner sent the card back after a logic-level review rejection; see `RUNNER_BOUNCE_TO_ARCHITECT`).

Removing the plan section from the description also lets the card be planned again. To force a re-plan without other changes, add a comment to the card.

If such a card is still in the architect's pickup lane even though `RUNNER_ARCHITECT_TO` is set and mapped, the move failed on the cycle that wrote the plan (a transient board error). The runner then retries only the transition — Claude is not run — and the card counts as processed (or failed, if the move fails again).

### Re-planning after a review rejection

When the bounce runner routes a logic-level rejection to the architect lane, the most recent `Code Review —` comment (plus the bounce note) is passed to Claude as `{{REVIEW_FEEDBACK}}`, so the new plan addresses what the reviewer found. On a first plan the placeholder reads "None -- this card has not been bounced back from code review." The previous Sorta plan section is replaced by the new one.

### How the description is written

The board adapters only support replacing the whole description, so the runner still does a read-modify-write. To avoid losing edits a human makes while Claude is planning, it re-reads the description immediately before writing and adds the plan to that fresh copy.

The plan's own headings are nested one level below `## Architecture Plan (Sorta)` (`### Relevant Files`, `### Implementation Steps`, ...). The Sorta section therefore runs from its `---` / `## Architecture Plan (Sorta)` heading to the next `#` or `##` heading (or the end of the description), and only that span is replaced on a re-plan. Another Sorta section below it (for example `## Triage Analysis (Sorta)`) and human notes under their own `#`/`##` heading are kept. Text added directly below the plan *without* a heading of its own is part of the plan section and is replaced — give notes a heading, or put them in comments. Plans written before sub-headings were nested (their first line is a `##` heading) still run to the next Sorta section or `#` heading.

## Usage

### In the Polling Loop

Runners are not run on their own; add `architect` to `RUNNERS_ENABLED` in `.env`:

```bash
RUNNERS_ENABLED=refine,architect,code,review
```

The loop runs runners in the order listed. Place `architect` after `refine` and before `code` so cards flow through naturally.

## Configuration

All configuration is set in `.env`. Defaults are defined in `sortafit/config.py`.

| Variable | Purpose | Default |
|---|---|---|
| `RUNNER_ARCHITECT_FROM` | Status ID of the lane to pick up cards from | (empty) |
| `RUNNER_ARCHITECT_TO` | Status ID to transition cards to after architecting | (empty — no transition) |
| `MAX_CARDS_ARCHITECT` | Maximum cards to process per polling cycle | `5` |

### Finding Status IDs

Status IDs are board-specific. Use the setup wizard (`python setup_wizard.py`) to discover them; it calls the adapter's `discover()` method.

### Setup Wizard

The setup wizard UI includes the architect runner in its runner configuration panel. Lane routing fields (`RUNNER_ARCHITECT_FROM`, `RUNNER_ARCHITECT_TO`, `MAX_CARDS_ARCHITECT`) are exposed in the wizard and saved to `.env` when you complete setup.

## Examples

### Typical Pipeline Configuration

A human-gated workflow where you review the architecture plan before moving cards to the Agent lane:

```
RUNNERS_ENABLED=refine,architect,code,review,bounce,merge
RUNNER_REFINE_FROM=10000      # To Do
RUNNER_REFINE_TO=10070        # Refined
RUNNER_ARCHITECT_FROM=10070   # Refined
RUNNER_ARCHITECT_TO=10080     # Architected
RUNNER_CODE_FROM=10090        # Agent
RUNNER_CODE_TO=10050          # QA
```

Cards flow: To Do -> Refined -> Architected -> (you review) -> Agent -> QA.

### Fully Autonomous Configuration

Skip the human review gate between architect and code:

```
RUNNER_ARCHITECT_FROM=10070   # Refined
RUNNER_ARCHITECT_TO=10090     # Agent (skip Architected, go straight to code)
```

### Card Description After Architecting

The architect runner appends its output below the existing refined description, separated by a horizontal rule:

```markdown
## Summary
(original refined spec content...)

---
## Architecture Plan (Sorta)
### Relevant Files
- src/api/handler.ts — main request handler, needs new endpoint
- src/db/queries.ts — existing query patterns to follow

### Patterns to Follow
- REST handlers in src/api/ follow the controller pattern in handler.ts

### Implementation Steps
1. Add new query function in src/db/queries.ts
2. Create handler in src/api/handler.ts following existing pattern
3. Register route in src/api/routes.ts

### Technology & Approach
- Use existing Express middleware chain
- Follow the repository pattern already in src/db/
```

### Dependency Detection

When [dependency detection](dependency-detection.md) is enabled (`DEPS_CHECK_ENABLED=true`), the architect runner checks each card for unresolved blockers before generating an implementation plan. Cards whose dependencies are still in-flight are skipped and retried on the next polling cycle. This prevents architecture plans from being built on assumptions about code that hasn't landed yet.

### Skipping Transition

If `RUNNER_ARCHITECT_TO` is left empty, the runner updates the card description and posts a comment but does not move the card to a new lane. This is useful if you want to architect cards in place without changing their board status. The already-architected guard keeps such cards from being planned again on every cycle.

### Prompt Placeholders

| Placeholder | Value |
|-------------|-------|
| `{{CARD_KEY}}` | Issue key |
| `{{CARD_TITLE}}` | Card title |
| `{{CARD_DESCRIPTION}}` | Current description (the refined spec, plus any earlier Sorta plan) |
| `{{CARD_COMMENTS}}` | Human comments (Sorta's bookkeeping comments are stripped) |
| `{{REVIEW_FEEDBACK}}` | Latest code review when the card was bounced back for re-planning; otherwise "None ..." |
