"""Unit tests for sortafit.failure_classifier — failure category classification."""
import pytest

from sortafit.failure_classifier import (
    FailureCategory,
    classify_failure,
    _classify_review_rejection,
    _classify_code_failure,
)


class TestFailureCategory:
    def test_enum_values(self):
        assert FailureCategory.SYNTAX_ERROR == "syntax_error"
        assert FailureCategory.TEST_FAILURE == "test_failure"
        assert FailureCategory.REVIEW_REJECTION_STYLE == "review_rejection_style"
        assert FailureCategory.REVIEW_REJECTION_LOGIC == "review_rejection_logic"
        assert FailureCategory.TIMEOUT == "timeout"
        assert FailureCategory.UNKNOWN == "unknown"

    def test_enum_is_str(self):
        assert isinstance(FailureCategory.SYNTAX_ERROR, str)


class TestClassifyFailure:
    def test_empty_inputs_returns_unknown(self):
        assert classify_failure() == FailureCategory.UNKNOWN

    def test_none_inputs_returns_unknown(self):
        assert classify_failure(review_body="", claude_exit_code=None, claude_stderr="") == FailureCategory.UNKNOWN

    def test_review_body_takes_precedence_over_stderr(self):
        review = (
            "## Issues\n\n"
            "### 1. Missing edge case\n"
            "- **Severity**: Critical\n"
            "- **What**: The function does not handle null input correctly\n"
            "- **Fix**: Add a null check\n"
        )
        result = classify_failure(
            review_body=review,
            claude_exit_code=1,
            claude_stderr="SyntaxError: unexpected token",
        )
        assert result == FailureCategory.REVIEW_REJECTION_LOGIC

    def test_stderr_classification_when_no_review(self):
        result = classify_failure(
            claude_exit_code=1,
            claude_stderr="SyntaxError: invalid syntax\n  File 'test.py', line 5",
        )
        assert result == FailureCategory.SYNTAX_ERROR

    def test_timeout_from_stderr(self):
        result = classify_failure(
            claude_exit_code=1,
            claude_stderr="Process timed out after 300 seconds",
        )
        assert result == FailureCategory.TIMEOUT

    def test_timeout_from_sigterm(self):
        result = classify_failure(
            claude_exit_code=1,
            claude_stderr="Process received SIGTERM",
        )
        assert result == FailureCategory.TIMEOUT

    def test_timeout_from_sigkill(self):
        result = classify_failure(
            claude_exit_code=1,
            claude_stderr="killed by SIGKILL",
        )
        assert result == FailureCategory.TIMEOUT

    def test_timeout_detected_regardless_of_exit_code(self):
        result = classify_failure(
            claude_exit_code=None,
            claude_stderr="Process timed out",
        )
        assert result == FailureCategory.TIMEOUT

    def test_code_failure_requires_exit_code_1(self):
        result = classify_failure(
            claude_exit_code=0,
            claude_stderr="SyntaxError: unexpected token",
        )
        assert result == FailureCategory.UNKNOWN


class TestClassifyReviewRejection:
    def test_style_issues_only(self):
        review = (
            "## Issues\n\n"
            "### 1. Inconsistent naming\n"
            "- **Severity**: Warning\n"
            "- **What**: Variable naming is inconsistent with project conventions\n"
            "- **Fix**: Rename `myVar` to `my_var` for consistency\n"
        )
        assert _classify_review_rejection(review) == FailureCategory.REVIEW_REJECTION_STYLE

    def test_formatting_style(self):
        review = (
            "### 1. Formatting issue\n"
            "- **Severity**: Warning\n"
            "- **What**: Inconsistent indentation in the file\n"
            "- **Fix**: Fix the indentation to match project style\n"
        )
        assert _classify_review_rejection(review) == FailureCategory.REVIEW_REJECTION_STYLE

    def test_dead_code_style(self):
        review = (
            "### 1. Dead code\n"
            "- **Severity**: Warning\n"
            "- **What**: Unused import `os` is dead code\n"
            "- **Fix**: Remove the unused import\n"
        )
        assert _classify_review_rejection(review) == FailureCategory.REVIEW_REJECTION_STYLE

    def test_unused_import_style(self):
        review = (
            "### 1. Unused import\n"
            "- **Severity**: Critical\n"
            "- **What**: The import `json` is unused\n"
            "- **Fix**: Remove it\n"
        )
        assert _classify_review_rejection(review) == FailureCategory.REVIEW_REJECTION_STYLE

    def test_lint_style(self):
        review = (
            "### 1. Lint violation\n"
            "- **Severity**: Warning\n"
            "- **What**: Line exceeds maximum length (lint rule)\n"
            "- **Fix**: Break the line\n"
        )
        assert _classify_review_rejection(review) == FailureCategory.REVIEW_REJECTION_STYLE

    def test_typo_style(self):
        review = (
            "### 1. Typo\n"
            "- **Severity**: Warning\n"
            "- **What**: There is a typo in the variable name\n"
            "- **Fix**: Rename to correct spelling\n"
        )
        assert _classify_review_rejection(review) == FailureCategory.REVIEW_REJECTION_STYLE

    def test_logic_issue_incorrect_behavior(self):
        review = (
            "## Issues\n\n"
            "### 1. Incorrect return value\n"
            "- **Severity**: Critical\n"
            "- **What**: The function returns incorrect results for negative input\n"
            "- **Fix**: Add handling for negative values\n"
        )
        assert _classify_review_rejection(review) == FailureCategory.REVIEW_REJECTION_LOGIC

    def test_logic_issue_missing_edge_case(self):
        review = (
            "### 1. Missing edge case\n"
            "- **Severity**: Warning\n"
            "- **What**: Missing edge case for empty list input\n"
            "- **Fix**: Check for empty list before processing\n"
        )
        assert _classify_review_rejection(review) == FailureCategory.REVIEW_REJECTION_LOGIC

    def test_logic_issue_security(self):
        review = (
            "### 1. Security vulnerability\n"
            "- **Severity**: Critical\n"
            "- **What**: SQL injection vulnerability in the query builder\n"
            "- **Fix**: Use parameterized queries\n"
        )
        assert _classify_review_rejection(review) == FailureCategory.REVIEW_REJECTION_LOGIC

    def test_logic_issue_wrong_algorithm(self):
        review = (
            "### 1. Wrong algorithm\n"
            "- **Severity**: Critical\n"
            "- **What**: Using bubble sort where quicksort is needed for performance\n"
            "- **Fix**: Replace with correct algorithm\n"
        )
        assert _classify_review_rejection(review) == FailureCategory.REVIEW_REJECTION_LOGIC

    def test_logic_issue_race_condition(self):
        review = (
            "### 1. Race condition\n"
            "- **Severity**: Critical\n"
            "- **What**: Concurrent access without locking leads to race condition\n"
            "- **Fix**: Add proper synchronization\n"
        )
        assert _classify_review_rejection(review) == FailureCategory.REVIEW_REJECTION_LOGIC

    def test_logic_issue_missing_validation(self):
        review = (
            "### 1. Missing input validation\n"
            "- **Severity**: Warning\n"
            "- **What**: Missing validation for user input, could cause null pointer\n"
            "- **Fix**: Add validation before processing\n"
        )
        assert _classify_review_rejection(review) == FailureCategory.REVIEW_REJECTION_LOGIC

    def test_mixed_style_and_logic_returns_logic(self):
        review = (
            "### 1. Naming issue\n"
            "- **Severity**: Warning\n"
            "- **What**: Inconsistent naming convention\n"
            "- **Fix**: Rename for consistency\n\n"
            "### 2. Missing edge case handling\n"
            "- **Severity**: Critical\n"
            "- **What**: Missing edge case for boundary values\n"
            "- **Fix**: Add boundary checks\n"
        )
        assert _classify_review_rejection(review) == FailureCategory.REVIEW_REJECTION_LOGIC

    def test_suggestion_only_returns_style(self):
        review = (
            "### 1. Consider renaming\n"
            "- **Severity**: Suggestion\n"
            "- **What**: This variable could have a better name\n"
            "- **Fix**: Rename to something more descriptive\n"
        )
        assert _classify_review_rejection(review) == FailureCategory.REVIEW_REJECTION_STYLE

    def test_review_mentioning_test_failure(self):
        review = (
            "### 1. Test failures\n"
            "- **Severity**: Critical\n"
            "- **What**: Multiple test failures detected in the CI output\n"
            "- **Fix**: Fix the failing tests\n"
        )
        assert _classify_review_rejection(review) == FailureCategory.TEST_FAILURE

    def test_review_mentioning_build_failure(self):
        review = (
            "### 1. Build broken\n"
            "- **Severity**: Critical\n"
            "- **What**: Build failure due to compilation error\n"
            "- **Fix**: Fix the compilation errors\n"
        )
        assert _classify_review_rejection(review) == FailureCategory.SYNTAX_ERROR

    def test_review_mentioning_syntax_error(self):
        review = (
            "### 1. Syntax issue\n"
            "- **Severity**: Critical\n"
            "- **What**: There is a syntax error on line 42\n"
            "- **Fix**: Fix the syntax\n"
        )
        assert _classify_review_rejection(review) == FailureCategory.SYNTAX_ERROR

    def test_empty_review_defaults_to_logic(self):
        assert _classify_review_rejection("") == FailureCategory.REVIEW_REJECTION_LOGIC

    def test_unstructured_review_defaults_to_logic(self):
        review = "This PR has issues but I can't be more specific."
        assert _classify_review_rejection(review) == FailureCategory.REVIEW_REJECTION_LOGIC

    def test_case_insensitive_matching(self):
        review = (
            "### 1. NAMING CONVENTION\n"
            "- **Severity**: Warning\n"
            "- **What**: NAMING is inconsistent\n"
            "- **Fix**: Fix the NAMING\n"
        )
        assert _classify_review_rejection(review) == FailureCategory.REVIEW_REJECTION_STYLE


class TestClassifyCodeFailure:
    def test_syntax_error(self):
        assert _classify_code_failure("SyntaxError: invalid syntax") == FailureCategory.SYNTAX_ERROR

    def test_indentation_error(self):
        assert _classify_code_failure("IndentationError: unexpected indent") == FailureCategory.SYNTAX_ERROR

    def test_parse_error(self):
        assert _classify_code_failure("parse error near line 10") == FailureCategory.SYNTAX_ERROR

    def test_unexpected_token(self):
        assert _classify_code_failure("Error: unexpected token '}'") == FailureCategory.SYNTAX_ERROR

    def test_compilation_failed(self):
        assert _classify_code_failure("compilation failed: cannot find module") == FailureCategory.SYNTAX_ERROR

    def test_pytest_failure(self):
        assert _classify_code_failure("FAILED tests/test_foo.py::test_bar") == FailureCategory.TEST_FAILURE

    def test_assertion_error(self):
        assert _classify_code_failure("AssertionError: expected 5, got 3") == FailureCategory.TEST_FAILURE

    def test_test_fail_pattern(self):
        assert _classify_code_failure("test suite failed with 3 errors") == FailureCategory.TEST_FAILURE

    def test_npm_test_failure(self):
        assert _classify_code_failure("npm test failed with exit code 1") == FailureCategory.TEST_FAILURE

    def test_jest_failure(self):
        assert _classify_code_failure("jest test runner: 3 tests failed") == FailureCategory.TEST_FAILURE

    def test_timed_out(self):
        assert _classify_code_failure("Process timed out") == FailureCategory.TIMEOUT

    def test_timeout_keyword(self):
        assert _classify_code_failure("Error: timeout after 60s") == FailureCategory.TIMEOUT

    def test_killed_keyword(self):
        assert _classify_code_failure("Process was killed") == FailureCategory.TIMEOUT

    def test_unknown_stderr(self):
        assert _classify_code_failure("Something weird happened") == FailureCategory.UNKNOWN

    def test_empty_stderr(self):
        assert _classify_code_failure("") == FailureCategory.UNKNOWN


class TestSeverityFormats:
    """Bug 14: reviewers write ``**Severity:**`` and plain ``Severity:`` too."""

    @pytest.mark.parametrize("sev,what", [
        ("- **Severity:** Warning", "- **What:** Variable naming is inconsistent"),
        ("- Severity: Warning", "- What: Variable naming is inconsistent"),
        ("- **Severity**: Warning", "- **What**: Variable naming is inconsistent"),
        ("- **Severity** — Warning", "- **What** — Variable naming is inconsistent"),
    ])
    def test_style_issue_detected_in_all_formats(self, sev, what):
        body = f"### 1. Naming\n{sev}\n{what}\n- **Fix:** rename it\n"
        assert classify_failure(review_body=body) == FailureCategory.REVIEW_REJECTION_STYLE

    def test_suggestion_only_with_colon_inside_bold_is_style(self):
        body = (
            "- **Severity:** Suggestion\n"
            "- **What:** Consider adding a helper for the null check\n"
        )
        assert classify_failure(review_body=body) == FailureCategory.REVIEW_REJECTION_STYLE

    def test_logic_issue_with_colon_inside_bold(self):
        body = (
            "- **Severity:** Critical\n"
            "- **What:** SQL injection vulnerability in the query builder\n"
            "- **Fix:** use parameterized queries\n"
        )
        assert classify_failure(review_body=body) == FailureCategory.REVIEW_REJECTION_LOGIC
