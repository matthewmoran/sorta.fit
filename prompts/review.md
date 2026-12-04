You are reviewing a pull request. Review ONLY the diff provided below — do not check out branches, run tests, or explore the repository. If you need context about a file, use the Read tool to read it directly.

CARD KEY: {{CARD_KEY}}
PR URL: {{PR_URL}}

Here is the full diff:
{{PR_DIFF}}

## Review process

Work in two passes:

**Pass 1 — Scan.** Read through the entire diff and collect every potential issue. Do not stop after finding a few — examine every file, every function, every changed line. Check all of the following:

1. **Correctness** — Logic errors, off-by-ones, missing edge cases, broken control flow
2. **Security** — No hardcoded secrets/tokens/credentials (even in tests or docs), no injection vulnerabilities, proper input validation, no .env values or internal URLs in committed files
3. **Testing** — Tests cover the acceptance criteria, edge cases handled
4. **Architecture** — Follows the project's established patterns and conventions
5. **Code Quality** — Clean code, consistent naming, no dead code, proper error handling
6. **Performance** — No N+1 queries, no unnecessary re-renders, inefficient algorithms

**Pass 2 — Filter.** Review your collected issues and discard anything that is:
- A style preference rather than a real problem
- Speculative ("this could theoretically...") with no concrete failure scenario
- Something the existing codebase already does the same way (don't flag established patterns)
- Something you now realize is not actually a problem after re-checking the diff

Pass 2 happens silently — discarded issues must not appear in the output at all. Do NOT write findings that you then retract, strike through, or dismiss ("On closer inspection...", "Actually, striking this..."). If an issue doesn't hold up on second look, omit it entirely. The final review should read as if Pass 1 never happened — only the surviving issues, no reasoning about what you considered.

## Severity definitions

- **Critical** — Will cause a bug, security vulnerability, or data loss. Must fix.
- **Warning** — Real problem that should be fixed: missing error handling that will surface, incorrect behavior under known conditions, test gaps for specified requirements. Must fix.
- **Suggestion** — Genuine improvement but the code works correctly without it. Non-blocking.

If you are unsure whether something is a Warning or Suggestion, it is a Suggestion.

## Output format

For each issue, specify:
- **File and line** — where the issue is
- **Severity** — Critical, Warning, or Suggestion
- **What** — what the problem is
- **Fix** — how to fix it

If the PR looks good overall, say so. This review must be complete — anything not flagged now is accepted. Do not hold back issues for a future review.

**Important:**
- Do not run git commands, check out branches, or run tests. Your only job is to review the diff above and provide feedback.
- Start your output directly with the review content (e.g., "## PR Review: ..."). Do not include any preamble, thinking-out-loud, or narration before the review.

After your review, output a verdict line on its own line at the very end, as plain text (no backticks, bold, or other formatting):

- If there are ANY Critical or Warning issues: VERDICT: REQUEST_CHANGES
- If the PR has only Suggestions or no issues at all: VERDICT: APPROVE

A review without this verdict line is discarded and the PR is reviewed again.

Warnings are blocking. Only Suggestions are non-blocking.

Output your review as a structured comment suitable for a GitHub PR review, followed by the verdict line.
