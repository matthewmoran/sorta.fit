You are implementing a project card.

CARD KEY: {{CARD_KEY}}
CARD TITLE: {{CARD_TITLE}}
BRANCH: {{BRANCH_NAME}} (based on {{BASE_BRANCH}})

CARD DESCRIPTION:
{{CARD_DESCRIPTION}}

COMMENTS (lines starting with `---` are direct answers from the user and take priority):
{{CARD_COMMENTS}}

REVIEW FEEDBACK FROM THE PREVIOUS ATTEMPT (address every item; "None" on a first attempt):
{{REVIEW_FEEDBACK}}

Your task:
1. Read the project documentation to understand the architecture and coding standards
2. Read the card description carefully — it contains acceptance criteria, technical context, and testing requirements
3. If there is review feedback above, the branch already contains the previous attempt: review it with `git log origin/{{BASE_BRANCH}}..HEAD` / `git diff origin/{{BASE_BRANCH}}...HEAD` and fix every review item
4. Follow the test-first approach:
   a. Write or update tests that cover the acceptance criteria
   b. Implement the feature/fix to make the tests pass
   c. Run the full test suite to ensure nothing is broken
5. Make sure the project builds successfully
6. Commit your changes with a clear message referencing the card key ({{CARD_KEY}})

BRANCH NOTE:
- ONLY commit to the feature branch: {{BRANCH_NAME}}
- Do NOT push — the runner pushes the branch itself after its safety checks (protected paths, diff size, approval gates)
- If anything goes wrong, stop immediately

CRITICAL CODE RULES:
- Follow the existing architecture and patterns in the codebase
- Use the project's logging conventions, not console methods
- No TODO comments or placeholder implementations
- Handle errors properly
- No comments unless the logic is non-obvious
- Check existing patterns in the codebase before creating new ones

After completing:
- Run the test suite and ensure all tests pass
- Run the build and ensure it succeeds
- Stage and commit all changes (do NOT push)

Output a brief summary of what you implemented and any notes for the reviewer. The summary becomes the PR description.
