You are revisiting a previous implementation attempt that was sent back (rejected in review, or bounced for another reason such as a merge conflict). This is a retry, not a fresh implementation. Read this entire prompt carefully before writing any code.

CARD KEY: {{CARD_KEY}}
CARD TITLE: {{CARD_TITLE}}
BRANCH: {{BRANCH_NAME}}

## Original specification

{{CARD_DESCRIPTION}}

## Comments on the card

Lines starting with `---` are direct answers from the user — treat them as authoritative.

{{CARD_COMMENTS}}

## Previous attempt

The branch `{{BRANCH_NAME}}` already contains commits from the previous attempt. Start by reviewing what was done:

- `git -C {{WORKTREE}} log origin/{{BASE_BRANCH}}..{{BRANCH_NAME}} --oneline` — list previous commits
- `git -C {{WORKTREE}} diff origin/{{BASE_BRANCH}}..{{BRANCH_NAME}}` — see the full previous diff

## Review feedback (the reason this was bounced)

{{REVIEW_FEEDBACK}}

## Universal retry instructions

These apply regardless of what category of failure this is:

1. **Enumerate the review's findings.** Before writing any code, list every individual issue the reviewer raised. Not just the ones you think matter — all of them. If the review has 5 items, you must have 5 items in your list.
2. **Map each issue to a resolution plan.** For each item, write one line describing exactly what you will change to resolve it.
3. **Resolve every issue.** Do not skip any. If an item is genuinely unclear, do NOT guess — leave it as-is, finish the other items, and list the unclear item (with your question) under "Could not resolve" in your output summary. That summary is posted on the PR for a human to answer.
4. **Do not expand scope.** The only changes you should make are the ones required to resolve the review feedback. Do not refactor unrelated code. Do not add features. Do not "improve" things.
5. **Verify every resolution.** After your changes, walk through the review feedback one more time and confirm each item is actually addressed in the code you wrote. If you cannot point to the specific lines that resolve an item, it is not resolved.
6. **Commit with a clear message.** Use a commit message like `fix review feedback: <short summary>`. Keep it focused on what was fixed. You must create at least one new commit — a retry that changes nothing is treated as a failure.
7. **Do NOT push.** The runner pushes the branch itself after its safety checks.

## Category-specific guidance

{{CATEGORY_SECTION}}

## What to output

After your changes, output a brief summary:
- The list of review items
- What you did to resolve each one
- "Could not resolve": any items you could not resolve and why (including questions for a human)

Do NOT include narration of your process ("First I looked at X, then I considered Y"). Just the summary of what changed and why.
