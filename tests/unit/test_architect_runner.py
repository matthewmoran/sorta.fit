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


# ---------------------------------------------------------------------------
# Item 6 (stranded architected card) and item 7 (a Sorta section is replaced
# in place; whatever follows it -- another Sorta section or human notes --
# is kept)
# ---------------------------------------------------------------------------

from sortafit.runners.architect import ARCH_PLAN_HEADING, with_sorta_section  # noqa: E402
from sortafit.runners.triage import TRIAGE_HEADING  # noqa: E402

ARCHITECTED_DONE = ["Card architected by Sorta.Fit on 2026-01-01 10:00. Ready for implementation."]


class TestStrandedArchitectedCardIsMoved:
    def _config(self, tmp_path, to="20", mapped=True):
        return _make_config(
            tmp_path,
            runner_architect_from="10",
            runner_architect_to=to,
            adapter_transitions={"TRANSITION_TO_20": "31"} if mapped else {},
        )

    def test_already_architected_card_in_source_lane_is_moved_without_claude(self, tmp_path):
        adapter = _thread_adapter(ARCHITECTED_DONE, description=PLANNED_DESC)
        runner = ArchitectRunner(self._config(tmp_path), adapter)
        with patch.object(runner, "_render_and_run_claude") as mock_claude, \
             patch.object(runner, "_check_dependencies", return_value=False), \
             patch.object(runner, "_transition") as mock_transition:
            assert runner.process_card("TEST-1") == "success"
        mock_claude.assert_not_called()
        mock_transition.assert_called_once_with("TEST-1", "architected")
        adapter.update_description.assert_not_called()

    def test_transition_retry_failure_fails_the_card(self, tmp_path):
        adapter = _thread_adapter(ARCHITECTED_DONE, description=PLANNED_DESC)
        adapter.transition.side_effect = RuntimeError("board unavailable")
        runner = ArchitectRunner(self._config(tmp_path), adapter)
        with patch.object(runner, "_render_and_run_claude") as mock_claude, \
             patch.object(runner, "_check_dependencies", return_value=False):
            assert runner.process_card("TEST-1") == "failed"
        mock_claude.assert_not_called()

    def test_no_target_lane_still_skips(self, tmp_path):
        adapter = _thread_adapter(ARCHITECTED_DONE, description=PLANNED_DESC)
        runner = ArchitectRunner(self._config(tmp_path, to=""), adapter)
        with patch.object(runner, "_transition") as mock_transition, \
             patch.object(runner, "_check_dependencies", return_value=False):
            assert runner.process_card("TEST-1") == "skipped"
        mock_transition.assert_not_called()


PLAN_V1 = "## Relevant Files\n- a.py -- old\n- Files: a.py\n\n## Implementation Steps\n1. old step"
PLAN_V2 = "## Relevant Files\n- b.py -- new\n- Files: b.py\n\n## Implementation Steps\n1. new step"
TRIAGE_V1 = "## Severity\nHigh\n\n## Likely Root Cause\nold cause"
TRIAGE_V2 = "## Severity\nLow\n\n## Likely Root Cause\nnew cause"
HUMAN = "## Notes from Dana\nKeep the old endpoint alive until March."


class TestSortaSectionReplacement:
    def test_appends_a_new_section(self):
        assert with_sorta_section("Spec", ARCH_PLAN_HEADING, "plan") == (
            "Spec\n\n---\n## Architecture Plan (Sorta)\nplan"
        )

    def test_triage_then_architect_then_retriage_keeps_the_plan(self):
        d = with_sorta_section("Bug report", TRIAGE_HEADING, TRIAGE_V1)
        d = with_sorta_section(d, ARCH_PLAN_HEADING, PLAN_V1)
        d = with_sorta_section(d, TRIAGE_HEADING, TRIAGE_V2)
        assert d.startswith("Bug report")
        assert d.count(TRIAGE_HEADING) == 1 and d.count(ARCH_PLAN_HEADING) == 1
        assert "new cause" in d and "old cause" not in d
        assert "a.py -- old" in d and "old step" in d
        assert d.index(TRIAGE_HEADING) < d.index(ARCH_PLAN_HEADING)

    def test_architect_then_triage_then_replan_keeps_the_triage(self):
        d = with_sorta_section("Spec", ARCH_PLAN_HEADING, PLAN_V1)
        d = with_sorta_section(d, TRIAGE_HEADING, TRIAGE_V1)
        d = with_sorta_section(d, ARCH_PLAN_HEADING, PLAN_V2)
        assert d.count(TRIAGE_HEADING) == 1 and d.count(ARCH_PLAN_HEADING) == 1
        assert "b.py -- new" in d and "a.py -- old" not in d and "old step" not in d
        assert "old cause" in d
        assert d.index(ARCH_PLAN_HEADING) < d.index(TRIAGE_HEADING)

    def test_human_section_after_the_plan_survives_a_replan(self):
        d = with_sorta_section("Spec", ARCH_PLAN_HEADING, PLAN_V1)
        d = f"{d}\n\n{HUMAN}"
        d = with_sorta_section(d, ARCH_PLAN_HEADING, PLAN_V2)
        assert "b.py -- new" in d and "a.py -- old" not in d and "old step" not in d
        assert d.rstrip().endswith(HUMAN)

    def test_human_level_one_heading_after_triage_survives_retriage(self):
        d = with_sorta_section("Bug", TRIAGE_HEADING, TRIAGE_V1)
        d = f"{d}\n\n# Appendix\nlogs attached"
        d = with_sorta_section(d, TRIAGE_HEADING, TRIAGE_V2)
        assert "new cause" in d and "old cause" not in d
        assert d.rstrip().endswith("# Appendix\nlogs attached")

    def test_replanning_twice_never_stacks(self):
        d = with_sorta_section("Spec", ARCH_PLAN_HEADING, PLAN_V1)
        d = with_sorta_section(d, ARCH_PLAN_HEADING, PLAN_V2)
        d = with_sorta_section(d, ARCH_PLAN_HEADING, PLAN_V2)
        assert d.count(ARCH_PLAN_HEADING) == 1
        assert d.count("b.py -- new") == 1
        assert d.count("\n---\n") == 1

    def test_section_sub_headings_are_nested_under_the_sorta_heading(self):
        d = with_sorta_section("Spec", ARCH_PLAN_HEADING, PLAN_V1)
        section = d[d.index(ARCH_PLAN_HEADING) + len(ARCH_PLAN_HEADING):]
        assert "\n### Relevant Files" in section
        assert "\n## " not in section

    def test_code_fence_comments_are_not_headings(self):
        plan = "## Implementation Steps\n```bash\n# run the migration\nmake migrate\n```\n1. step"
        d = with_sorta_section("Spec", ARCH_PLAN_HEADING, plan)
        assert "\n# run the migration\n" in d  # not demoted
        d = f"{d}\n\n{HUMAN}"
        d = with_sorta_section(d, ARCH_PLAN_HEADING, PLAN_V2)
        assert "make migrate" not in d and "run the migration" not in d
        assert d.rstrip().endswith(HUMAN)

    def test_legacy_section_is_replaced_whole_and_next_sorta_section_kept(self):
        """Sections written before sub-headings were nested start straight
        with a level-2 heading; they still run to the next Sorta section."""
        legacy = (
            "Bug\n\n---\n## Triage Analysis (Sorta)\n## Severity\nHigh\n\n"
            "## Likely Root Cause\nold cause\n\n---\n## Architecture Plan (Sorta)\n"
            "## Relevant Files\n- a.py -- keep"
        )
        d = with_sorta_section(legacy, TRIAGE_HEADING, TRIAGE_V2)
        assert d.count(TRIAGE_HEADING) == 1 and d.count(ARCH_PLAN_HEADING) == 1
        assert "old cause" not in d and "new cause" in d
        assert "a.py -- keep" in d
        assert d.startswith("Bug\n\n---\n## Triage Analysis (Sorta)")

    def test_replan_keeps_human_notes_end_to_end(self, tmp_path):
        desc = with_sorta_section("Refined spec", ARCH_PLAN_HEADING, PLAN_V1)
        desc = f"{desc}\n\n{HUMAN}"
        adapter = _thread_adapter(
            ARCHITECTED_DONE + ["--- please use b.py instead"], description=desc,
        )
        runner = ArchitectRunner(_make_config(tmp_path), adapter)
        with patch.object(runner, "_render_and_run_claude", return_value=(0, PLAN_V2)), \
             patch.object(runner, "_check_dependencies", return_value=False), \
             patch.object(runner, "_transition"):
            assert runner.process_card("TEST-1") == "success"
        updated = adapter.update_description.call_args[0][1]
        assert "b.py -- new" in updated and "a.py -- old" not in updated
        assert updated.rstrip().endswith(HUMAN)
