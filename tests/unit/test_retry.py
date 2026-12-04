"""Unit tests for sortafit.retry — smart retry prompt composition."""
from __future__ import annotations

import pytest

from sortafit.failure_classifier import FailureCategory
from sortafit.retry import extract_retry_category, render_retry_prompt


class TestExtractRetryCategory:
    def test_returns_none_when_no_marker(self):
        assert extract_retry_category("just a regular comment") is None

    def test_returns_none_when_empty(self):
        assert extract_retry_category("") is None

    def test_extracts_test_failure(self):
        comments = "<!-- sortafit-retry-category: test_failure -->"
        assert extract_retry_category(comments) == FailureCategory.TEST_FAILURE

    def test_extracts_review_rejection_logic(self):
        comments = "Bounced... <!-- sortafit-retry-category: review_rejection_logic -->"
        assert extract_retry_category(comments) == FailureCategory.REVIEW_REJECTION_LOGIC

    def test_extracts_most_recent_when_multiple(self):
        comments = (
            "<!-- sortafit-retry-category: test_failure -->\n"
            "later bounce\n"
            "<!-- sortafit-retry-category: syntax_error -->\n"
        )
        assert extract_retry_category(comments) == FailureCategory.SYNTAX_ERROR

    def test_unknown_category_returns_none(self):
        comments = "<!-- sortafit-retry-category: invented_category -->"
        assert extract_retry_category(comments) is None

    def test_tolerates_extra_whitespace(self):
        comments = "<!--   sortafit-retry-category:    timeout   -->"
        assert extract_retry_category(comments) == FailureCategory.TIMEOUT


class TestRenderRetryPrompt:
    def test_includes_category_section(self, tmp_path):
        # Use the real prompts directory from the repo
        import sortafit
        from pathlib import Path
        sorta_root = str(Path(sortafit.__file__).resolve().parent.parent)

        prompt = render_retry_prompt(
            sorta_root,
            FailureCategory.TEST_FAILURE,
            CARD_KEY="SF-1",
            CARD_TITLE="test",
            CARD_DESCRIPTION="do the thing",
            BRANCH_NAME="claude/SF-1-test",
            BASE_BRANCH="main",
            WORKTREE="/tmp/wt",
            REVIEW_FEEDBACK="tests failed",
        )

        # Base content
        assert "SF-1" in prompt
        assert "claude/SF-1-test" in prompt
        # Category-specific content
        assert "failing tests" in prompt.lower() or "test-first" in prompt.lower()
        # Placeholder was replaced
        assert "{{CATEGORY_SECTION}}" not in prompt
        assert "{{CARD_KEY}}" not in prompt

    def test_different_category_different_content(self, tmp_path):
        import sortafit
        from pathlib import Path
        sorta_root = str(Path(sortafit.__file__).resolve().parent.parent)

        vars_ = dict(
            CARD_KEY="SF-1", CARD_TITLE="t", CARD_DESCRIPTION="d",
            BRANCH_NAME="b", BASE_BRANCH="main", WORKTREE="/w",
            REVIEW_FEEDBACK="r",
        )
        test_prompt = render_retry_prompt(
            sorta_root, FailureCategory.TEST_FAILURE, **vars_,
        )
        logic_prompt = render_retry_prompt(
            sorta_root, FailureCategory.REVIEW_REJECTION_LOGIC, **vars_,
        )
        # They should differ meaningfully (not just a one-liner)
        assert test_prompt != logic_prompt
        # Logic section should mention edge cases
        assert "edge case" in logic_prompt.lower()
        # Test section should mention running tests
        assert "test" in test_prompt.lower()

    def test_unknown_category_uses_unknown_section(self, tmp_path):
        import sortafit
        from pathlib import Path
        sorta_root = str(Path(sortafit.__file__).resolve().parent.parent)

        prompt = render_retry_prompt(
            sorta_root, FailureCategory.UNKNOWN,
            CARD_KEY="SF-1", CARD_TITLE="t", CARD_DESCRIPTION="d",
            BRANCH_NAME="b", BASE_BRANCH="main", WORKTREE="/w",
            REVIEW_FEEDBACK="r",
        )
        assert "{{CATEGORY_SECTION}}" not in prompt
        assert "SF-1" in prompt


class TestRetryPromptTeamOverride:
    """The team-prompt cache (``.sorta/team-prompts/``) overrides bundled
    prompts for BaseRunner templates; the smart-retry base prompt must honour
    it the same way."""

    def _seed(self, root):
        prompts = root / "prompts"
        (prompts / "retry_sections").mkdir(parents=True)
        (prompts / "code_retry_base.md").write_text(
            "BUNDLED {{CARD_KEY}}\n{{CATEGORY_SECTION}}", encoding="utf-8")
        (prompts / "retry_sections" / "unknown.md").write_text("U", encoding="utf-8")
        (prompts / "retry_sections" / "timeout.md").write_text("T", encoding="utf-8")

    def test_bundled_base_used_without_cache(self, tmp_path):
        self._seed(tmp_path)
        out = render_retry_prompt(str(tmp_path), FailureCategory.TIMEOUT, CARD_KEY="K-1")
        assert out.startswith("BUNDLED K-1")
        assert "T" in out

    def test_team_cache_base_wins(self, tmp_path):
        self._seed(tmp_path)
        team = tmp_path / ".sorta" / "team-prompts"
        team.mkdir(parents=True)
        (team / "code_retry_base.md").write_text(
            "TEAM {{CARD_KEY}}\n{{CATEGORY_SECTION}}", encoding="utf-8")
        out = render_retry_prompt(str(tmp_path), FailureCategory.TIMEOUT, CARD_KEY="K-1")
        assert out.startswith("TEAM K-1")
        assert out.rstrip().endswith("T")


class TestRetrySectionPlaceholders:
    """Placeholders inside a retry section are filled like the base prompt's.

    The section is inserted as the value of ``{{CATEGORY_SECTION}}``, and the
    single-pass renderer never re-scans substituted values, so the section must
    be rendered with the same variables before it is inserted.
    """

    def test_section_placeholders_are_filled(self, tmp_path):
        prompts = tmp_path / "prompts"
        (prompts / "retry_sections").mkdir(parents=True)
        (prompts / "code_retry_base.md").write_text(
            "Card {{CARD_KEY}}\n{{CATEGORY_SECTION}}\n", encoding="utf-8",
        )
        (prompts / "retry_sections" / "test_failure.md").write_text(
            "Fix the failing tests on {{BRANCH_NAME}}.", encoding="utf-8",
        )
        prompt = render_retry_prompt(
            str(tmp_path), FailureCategory.TEST_FAILURE,
            CARD_KEY="SF-9", BRANCH_NAME="claude/SF-9-x",
        )
        assert "Fix the failing tests on claude/SF-9-x." in prompt
        assert "{{" not in prompt

    def test_card_text_is_not_rescanned(self, tmp_path):
        prompts = tmp_path / "prompts"
        (prompts / "retry_sections").mkdir(parents=True)
        (prompts / "code_retry_base.md").write_text(
            "{{CARD_DESCRIPTION}}\n{{CATEGORY_SECTION}}\n", encoding="utf-8",
        )
        (prompts / "retry_sections" / "unknown.md").write_text("Section.", encoding="utf-8")
        prompt = render_retry_prompt(
            str(tmp_path), FailureCategory.UNKNOWN,
            CARD_DESCRIPTION="Mention {{BRANCH_NAME}} literally", BRANCH_NAME="b",
        )
        assert "Mention {{BRANCH_NAME}} literally" in prompt
