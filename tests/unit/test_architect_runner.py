"""Unit tests for sortafit.runners.architect -- Claude work_dir routing.

Covers SF-56: the architect runner must run Claude with the working
directory set to the resolved target repo.
"""
from unittest.mock import MagicMock, patch

from sortafit.config import Config
from sortafit.runners.architect import ArchitectRunner


def _make_config(tmp_path, **overrides):
    kwargs = dict(
        board_adapter="jira",
        board_domain="test.atlassian.net",
        board_project_key="TEST",
        board_api_token="test-token-do-not-use",
        target_repo=str(tmp_path),
        sorta_root=str(tmp_path),
    )
    kwargs.update(overrides)
    return Config(**kwargs)


def _make_adapter():
    adapter = MagicMock()
    adapter.get_card_title.return_value = "Refined card title"
    adapter.get_card_description.return_value = "Existing spec"
    adapter.get_card_comments.return_value = "comment body"
    return adapter


class TestArchitectWorkDir:
    def test_runs_claude_in_target_repo(self, tmp_path):
        config = _make_config(tmp_path)
        adapter = _make_adapter()
        runner = ArchitectRunner(config, adapter)

        with patch.object(runner, "_render_and_run_claude", return_value=(0, "plan")) as mock_claude, \
             patch.object(runner, "_check_dependencies", return_value=False), \
             patch.object(runner, "_transition") as mock_transition:
            outcome = runner.process_card("TEST-1")

        assert outcome == "success"
        assert mock_claude.call_args.kwargs["work_dir"] == str(tmp_path)
        # Regression: architecture plan appended to description + transition.
        adapter.update_description.assert_called_once()
        appended = adapter.update_description.call_args[0][1]
        assert "## Architecture Plan (Sorta)" in appended
        assert "plan" in appended
        mock_transition.assert_called_once_with("TEST-1", "architected")

    def test_multi_repo_routes_to_labeled_repo(self, tmp_path):
        be_path = str(tmp_path / "backend")
        config = _make_config(
            tmp_path,
            target_repos={"backend": be_path},
        )
        adapter = _make_adapter()
        adapter.get_card_labels.return_value = ["repo:backend"]
        runner = ArchitectRunner(config, adapter)

        with patch.object(runner, "_render_and_run_claude", return_value=(0, "plan")) as mock_claude, \
             patch.object(runner, "_check_dependencies", return_value=False), \
             patch.object(runner, "_transition"):
            outcome = runner.process_card("TEST-2")

        assert outcome == "success"
        assert mock_claude.call_args.kwargs["work_dir"] == be_path


# ---------------------------------------------------------------------------
# Bug 1 (bounce feedback reaches the architect), bug 8 (already-architected
# guard), bug 19 (plan section replaced, not stacked; fresh description)
# ---------------------------------------------------------------------------

from sortafit.comment_thread import format_thread  # noqa: E402

PLANNED_DESC = "Refined spec\n\n---\n## Architecture Plan (Sorta)\n## Relevant Files\n- old.py -- old"
REVIEW = (
    "Code Review — Changes Requested (https://github.com/o/r/pull/3)\n\n"
    "### 1. Wrong layer\n- **Severity**: Critical\n- **What**: business logic in the view"
)
BOUNCE = (
    "Bounced by Sorta.Fit on 2026-01-03 (attempt 1/3). Failure type: Review Rejection Logic."
    "\n\nReview feedback:\n### 1. Wrong layer"
    "\n\n<!-- sortafit-retry-category: review_rejection_logic -->"
)


def _thread_adapter(bodies, description="Existing spec"):
    adapter = _make_adapter()
    adapter.get_card_description.return_value = description
    adapter.get_card_comments.side_effect = (
        lambda key, for_prompt=False: format_thread(list(bodies), for_prompt=for_prompt)
    )
    return adapter


class TestArchitectGuardsAndFeedback:
    def test_skips_card_already_architected(self, tmp_path):
        adapter = _thread_adapter(
            ["Card architected by Sorta.Fit on 2026-01-01 10:00. Ready for implementation."],
            description=PLANNED_DESC,
        )
        runner = ArchitectRunner(_make_config(tmp_path), adapter)
        with patch.object(runner, "_render_and_run_claude") as mock_claude, \
             patch.object(runner, "_check_dependencies", return_value=False):
            assert runner.process_card("TEST-1") == "skipped"
        mock_claude.assert_not_called()

    def test_bounce_to_architect_replans_with_review_feedback(self, tmp_path):
        adapter = _thread_adapter(
            [
                "Card architected by Sorta.Fit on 2026-01-01 10:00. Ready for implementation.",
                "PR opened: https://github.com/o/r/pull/3 — Sorta.Fit 2026-01-02",
                REVIEW,
                BOUNCE,
            ],
            description=PLANNED_DESC,
        )
        runner = ArchitectRunner(_make_config(tmp_path), adapter)
        with patch.object(runner, "_render_and_run_claude",
                          return_value=(0, "## Relevant Files\n- new.py -- new")) as mock_claude, \
             patch.object(runner, "_check_dependencies", return_value=False), \
             patch.object(runner, "_transition"):
            assert runner.process_card("TEST-1") == "success"

        feedback = mock_claude.call_args[0][1]["REVIEW_FEEDBACK"]
        assert "business logic in the view" in feedback
        updated = adapter.update_description.call_args[0][1]
        assert updated.count("## Architecture Plan (Sorta)") == 1
        assert "new.py" in updated and "old.py" not in updated
        assert updated.startswith("Refined spec")

    def test_first_plan_gets_no_feedback_placeholder(self, tmp_path):
        adapter = _thread_adapter(["--- please keep it in one module"])
        runner = ArchitectRunner(_make_config(tmp_path), adapter)
        with patch.object(runner, "_render_and_run_claude", return_value=(0, "plan")) as mock_claude, \
             patch.object(runner, "_check_dependencies", return_value=False), \
             patch.object(runner, "_transition"):
            runner.process_card("TEST-1")
        extra = mock_claude.call_args[0][1]
        assert extra["REVIEW_FEEDBACK"].startswith("None")
        assert "--- please keep it in one module" in extra["CARD_COMMENTS"]

    def test_plan_is_appended_to_the_description_read_after_claude(self, tmp_path):
        """The description is re-read right before writing so edits made
        while Claude was planning are not clobbered."""
        adapter = _thread_adapter([], description="Spec v1")
        adapter.get_card_description.side_effect = ["Spec v1", "Spec v1 + human edit"]
        runner = ArchitectRunner(_make_config(tmp_path), adapter)
        with patch.object(runner, "_render_and_run_claude", return_value=(0, "plan")), \
             patch.object(runner, "_check_dependencies", return_value=False), \
             patch.object(runner, "_transition"):
            runner.process_card("TEST-1")
        updated = adapter.update_description.call_args[0][1]
        assert updated.startswith("Spec v1 + human edit")
