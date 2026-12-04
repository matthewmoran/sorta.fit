You are triaging a bug report.

CARD KEY: {{CARD_KEY}}
CARD TITLE: {{CARD_TITLE}}

BUG REPORT:
{{CARD_DESCRIPTION}}

COMMENTS (lines starting with `---` are direct answers from the reporter and take priority):
{{CARD_COMMENTS}}

Your task:
1. Search the codebase for files related to this bug
2. Analyze the likely root cause
3. Produce a triage report in this EXACT format (output ONLY the report):

## Severity
[Critical / High / Medium / Low]

## Likely Root Cause
[1-3 sentences explaining what is probably wrong and why]

## Affected Files
- [file path 1] — [what role it plays]
- [file path 2] — [what role it plays]

## Suggested Fix
[Brief description of the recommended approach]

## Reproduction Steps
- [If determinable from the code, list steps to reproduce]

## Related Issues
- [Any similar patterns in the code that might have the same bug]

IMPORTANT: Output ONLY the triage report. No preamble.
