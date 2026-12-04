This branch has merge conflicts with the base branch. Your ONLY job is to resolve the conflicts so the branch merges cleanly.

CARD KEY: {{CARD_KEY}}
BRANCH: {{BRANCH_NAME}}
BASE: {{BASE_BRANCH}}

The conflicts have already been introduced by `git merge origin/{{BASE_BRANCH}}`. The working tree contains conflict markers (`<<<<<<<`, `=======`, `>>>>>>>`) in the affected files.

## Instructions

1. Find all files with conflict markers
2. For each conflict, read the surrounding code to understand the intent of both sides
3. Resolve the conflict by keeping the correct combined result — do NOT blindly pick one side
4. After resolving all conflicts, stage the resolved files with `git add` and commit with message: "resolve merge conflicts with {{BASE_BRANCH}}"
5. Verify no conflict markers remain: `grep -r "<<<<<<< " . --include="*.py" --include="*.ts" --include="*.js" --include="*.md"`

Do NOT change any code beyond what is needed to resolve the conflicts. Do NOT refactor, add features, or fix unrelated issues.
