"""Sorta.Fit failure classifier — categorizes why a card failed for smart retry.

Analyzes available signals (review body, Claude exit code, stderr) and returns
a FailureCategory that the bounce runner uses to select an appropriate retry
strategy.
"""
from __future__ import annotations

import re
from enum import Enum


class FailureCategory(str, Enum):
    """Categories of card failure for retry strategy selection."""
    SYNTAX_ERROR = "syntax_error"
    TEST_FAILURE = "test_failure"
    REVIEW_REJECTION_STYLE = "review_rejection_style"
    REVIEW_REJECTION_LOGIC = "review_rejection_logic"
    TIMEOUT = "timeout"
    MERGE_CONFLICT = "merge_conflict"
    UNKNOWN = "unknown"


# Patterns indicating style-only issues (case-insensitive)
_STYLE_PATTERNS = [
    r"\bnaming\b", r"\bformat(?:ting)?\b", r"\bdead code\b",
    r"\bunused import\b", r"\bconvention\b", r"\bconsistency\b",
    r"\bconsistent\b", r"\bwhitespace\b", r"\bindentation\b",
    r"\bindent\b", r"\blint\b", r"\btypo\b", r"\bunused\b",
]

# Patterns indicating logic/behavioral issues (case-insensitive)
_LOGIC_PATTERNS = [
    r"\bbehavior\b", r"\bedge case\b", r"\bincorrect\b",
    r"\bwrong\b", r"\bsecurity\b", r"\binjection\b",
    r"\bvulnerability\b", r"\balgorithm\b", r"\brace condition\b",
    r"\bmissing validation\b", r"\bnull\b", r"\bexception\b",
    r"\boff-by-one\b", r"\bboundary\b",
]

# Patterns indicating test/build failures in review text (case-insensitive)
_TEST_FAILURE_REVIEW_PATTERNS = [
    r"\btest failure\b", r"\btest.fail", r"\bfailing test",
]

_BUILD_FAILURE_REVIEW_PATTERNS = [
    r"\bbuild failure\b", r"\bcompilation error\b", r"\bsyntax error\b",
]

# Patterns for code failure classification from stderr
_SYNTAX_STDERR_PATTERNS = [
    r"SyntaxError", r"IndentationError", r"parse error",
    r"unexpected token", r"compilation failed",
]

_TEST_STDERR_PATTERNS = [
    r"\bFAILED\b", r"test.*fail", r"AssertionError",
    r"\bpytest\b", r"\bjest\b", r"npm test",
]

_TIMEOUT_PATTERNS = [
    r"timed out", r"\btimeout\b", r"\bkilled\b",
    r"SIGTERM", r"SIGKILL",
]


def classify_failure(
    review_body: str = "",
    claude_exit_code: int | None = None,
    claude_stderr: str = "",
) -> FailureCategory:
    """Classify why a card failed based on available signals.

    Priority: review_body > timeout patterns in stderr > code failure stderr.
    All inputs are optional; returns UNKNOWN when no signal matches.
    """
    if review_body:
        return _classify_review_rejection(review_body)

    if claude_stderr:
        if _matches_any(claude_stderr, _TIMEOUT_PATTERNS):
            return FailureCategory.TIMEOUT

        if claude_exit_code == 1:
            return _classify_code_failure(claude_stderr)

    return FailureCategory.UNKNOWN


def _classify_review_rejection(review_body: str) -> FailureCategory:
    """Sub-classify a review rejection as style vs. logic.

    Parses structured review format (Severity/What/Fix blocks) and classifies
    each Critical/Warning issue. Logic takes precedence over style.
    """
    if not review_body.strip():
        return FailureCategory.REVIEW_REJECTION_LOGIC

    # Check for test/build failure mentions first — these are more specific
    all_text = review_body.lower()
    if _matches_any(all_text, _TEST_FAILURE_REVIEW_PATTERNS):
        return FailureCategory.TEST_FAILURE
    if _matches_any(all_text, _BUILD_FAILURE_REVIEW_PATTERNS):
        return FailureCategory.SYNTAX_ERROR

    # Extract issue blocks: look for Severity + What + Fix patterns
    issue_blocks = _extract_issue_blocks(review_body)

    if not issue_blocks:
        return FailureCategory.REVIEW_REJECTION_LOGIC

    has_logic = False
    has_style = False

    for severity, text in issue_blocks:
        if severity == "suggestion":
            has_style = True
            continue

        if _matches_any(text, _LOGIC_PATTERNS):
            has_logic = True
        elif _matches_any(text, _STYLE_PATTERNS):
            has_style = True
        else:
            has_logic = True

    if has_logic:
        return FailureCategory.REVIEW_REJECTION_LOGIC
    if has_style:
        return FailureCategory.REVIEW_REJECTION_STYLE

    return FailureCategory.REVIEW_REJECTION_LOGIC


def _classify_code_failure(stderr: str) -> FailureCategory:
    """Classify a code runner failure from Claude's stderr output."""
    if not stderr:
        return FailureCategory.UNKNOWN

    if _matches_any(stderr, _SYNTAX_STDERR_PATTERNS):
        return FailureCategory.SYNTAX_ERROR

    if _matches_any(stderr, _TEST_STDERR_PATTERNS):
        return FailureCategory.TEST_FAILURE

    if _matches_any(stderr, _TIMEOUT_PATTERNS):
        return FailureCategory.TIMEOUT

    return FailureCategory.UNKNOWN


def _field_re(name: str, value: str) -> re.Pattern[str]:
    """Regex for a review field label in any of the formats reviewers use.

    Matches ``**Name**: v``, ``**Name:** v``, ``**Name** — v`` (the format
    ``prompts/review.md`` asks for) and plain ``Name: v``, optionally after
    a list bullet.
    """
    return re.compile(
        r"(?:^|[\s>*-])"                     # line start, bullet or space
        r"(?:\*\*" + name + r"\*\*\s*[:—–-]"  # **Name**: / **Name** —
        r"|\*\*" + name + r"\s*:\*\*"         # **Name:**
        r"|\b" + name + r"\s*:)"              # Name:
        r"\s*" + value,
        re.IGNORECASE,
    )


_SEVERITY_RE = _field_re("Severity", r"\**\s*(Critical|Warning|Suggestion)\b")
_WHAT_RE = _field_re("What", r"(.*)")
_FIX_RE = _field_re("Fix", r"(.*)")


def _extract_issue_blocks(
    review_body: str,
) -> list[tuple[str, str]]:
    """Extract (severity, combined_text) tuples from structured review blocks.

    Looks for ``Severity`` fields (``**Severity**: <level>``,
    ``**Severity:** <level>``, ``**Severity** — <level>`` or plain
    ``Severity: <level>``) and collects the following What/Fix text for
    classification.
    """
    blocks: list[tuple[str, str]] = []
    lines = review_body.splitlines()

    current_severity = ""
    current_text_parts: list[str] = []

    for line in lines:
        sev_match = _SEVERITY_RE.search(line)
        if sev_match:
            if current_severity and current_text_parts:
                blocks.append((current_severity, " ".join(current_text_parts)))
            current_severity = sev_match.group(1).lower()
            current_text_parts = []
            continue

        if current_severity:
            what_match = _WHAT_RE.search(line)
            fix_match = _FIX_RE.search(line)
            if what_match:
                current_text_parts.append(what_match.group(1))
            elif fix_match:
                current_text_parts.append(fix_match.group(1))

    if current_severity and current_text_parts:
        blocks.append((current_severity, " ".join(current_text_parts)))

    return blocks


def _matches_any(text: str, patterns: list[str]) -> bool:
    """Check if text matches any of the given regex patterns (case-insensitive)."""
    for pattern in patterns:
        if re.search(pattern, text, re.IGNORECASE):
            return True
    return False
