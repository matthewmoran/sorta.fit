"""Unit tests for sortafit.runners.triage -- Claude work_dir routing.

Covers SF-56: the triage runner must run Claude with the working
directory set to the resolved target repo.
"""
from unittest.mock import MagicMock, patch

from sortafit.config import Config
from sortafit.runners.triage import TriageRunner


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


def _make_adapter(card_type="Bug"):
    adapter = MagicMock()
    adapter.get_card_type.return_value = card_type
    adapter.get_card_title.return_value = "Bug report title"
    adapter.get_card_description.return_value = "Steps to reproduce"
    adapter.get_card_comments.return_value = "No comments"
    return adapter


class TestTriageWorkDir:
    def test_runs_claude_in_target_repo(self, tmp_path):
        config = _make_config(tmp_path)
        adapter = _make_adapter()
        runner = TriageRunner(config, adapter)

        with patch.object(runner, "_render_and_run_claude", return_value=(0, "analysis")) as mock_claude, \
             patch.object(runner, "_transition") as mock_transition:
            outcome = runner.process_card("TEST-1")

        assert outcome == "success"
        assert mock_claude.call_args.kwargs["work_dir"] == str(tmp_path)
        # Regression: triage analysis appended to description + transition.
        adapter.update_description.assert_called_once()
        appended = adapter.update_description.call_args[0][1]
        assert "## Triage Analysis (Sorta)" in appended
        assert "analysis" in appended
        mock_transition.assert_called_once_with("TEST-1", "triaged")

    def test_type_filter_skips_before_resolving_work_dir(self, tmp_path):
        config = _make_config(tmp_path)
        adapter = _make_adapter(card_type="Story")
        runner = TriageRunner(config, adapter)

        with patch.object(runner, "_render_and_run_claude") as mock_claude:
            outcome = runner.process_card("TEST-3")

        assert outcome == "skipped"
        mock_claude.assert_not_called()

    def test_multi_repo_routes_to_labeled_repo(self, tmp_path):
        api_path = str(tmp_path / "api")
        config = _make_config(
            tmp_path,
            target_repos={"api": api_path},
        )
        adapter = _make_adapter()
        adapter.get_card_labels.return_value = ["repo:api"]
        runner = TriageRunner(config, adapter)

        with patch.object(runner, "_render_and_run_claude", return_value=(0, "analysis")) as mock_claude, \
             patch.object(runner, "_transition"):
            outcome = runner.process_card("TEST-2")

        assert outcome == "success"
        assert mock_claude.call_args.kwargs["work_dir"] == api_path


# ---------------------------------------------------------------------------
# Bug 8 (already-triaged guard) and bug 18 (comments reach the prompt)
# ---------------------------------------------------------------------------

from sortafit.comment_thread import format_thread  # noqa: E402

TRIAGED_DESC = "Steps to reproduce\n\n---\n## Triage Analysis (Sorta)\n## Severity\nHigh"


def _thread_adapter(bodies, description="Steps to reproduce"):
    adapter = _make_adapter()
    adapter.get_card_description.return_value = description
    adapter.get_card_comments.side_effect = (
        lambda key, for_prompt=False: format_thread(list(bodies), for_prompt=for_prompt)
    )
    return adapter


class TestTriageGuardsAndComments:
    def test_comments_reach_the_prompt(self, tmp_path):
        adapter = _thread_adapter(["--- happens only on Safari 17"])
        runner = TriageRunner(_make_config(tmp_path), adapter)
        with patch.object(runner, "_render_and_run_claude", return_value=(0, "analysis")) as mock_claude, \
             patch.object(runner, "_transition"):
            runner.process_card("TEST-1")
        assert "--- happens only on Safari 17" in mock_claude.call_args[0][1]["CARD_COMMENTS"]

    def test_skips_card_already_triaged(self, tmp_path):
        adapter = _thread_adapter(
            ["Bug triaged by Sorta.Fit on 2026-01-01 10:00."], description=TRIAGED_DESC,
        )
        runner = TriageRunner(_make_config(tmp_path), adapter)
        with patch.object(runner, "_render_and_run_claude") as mock_claude:
            assert runner.process_card("TEST-1") == "skipped"
        mock_claude.assert_not_called()
        adapter.update_description.assert_not_called()

    def test_new_human_input_retriages_and_replaces_section(self, tmp_path):
        adapter = _thread_adapter(
            ["Bug triaged by Sorta.Fit on 2026-01-01 10:00.", "--- also crashes on Linux"],
            description=TRIAGED_DESC,
        )
        runner = TriageRunner(_make_config(tmp_path), adapter)
        with patch.object(runner, "_render_and_run_claude", return_value=(0, "new analysis")), \
             patch.object(runner, "_transition"):
            assert runner.process_card("TEST-1") == "success"
        updated = adapter.update_description.call_args[0][1]
        assert updated.count("## Triage Analysis (Sorta)") == 1
        assert "new analysis" in updated
        assert "## Severity\nHigh" not in updated
        assert updated.startswith("Steps to reproduce")


# ---------------------------------------------------------------------------
# Item 6 (stranded triaged card) and item 7 (section replacement keeps the
# architecture plan and human sections that follow it)
# ---------------------------------------------------------------------------

TRIAGED_DONE = ["Bug triaged by Sorta.Fit on 2026-01-01 10:00."]


class TestStrandedTriagedCardIsMoved:
    def _config(self, tmp_path, to="20", mapped=True):
        return _make_config(
            tmp_path,
            runner_triage_from="10",
            runner_triage_to=to,
            adapter_transitions={"TRANSITION_TO_20": "31"} if mapped else {},
        )

    def test_already_triaged_card_in_source_lane_is_moved_without_claude(self, tmp_path):
        adapter = _thread_adapter(TRIAGED_DONE, description=TRIAGED_DESC)
        runner = TriageRunner(self._config(tmp_path), adapter)
        with patch.object(runner, "_render_and_run_claude") as mock_claude, \
             patch.object(runner, "_transition") as mock_transition:
            assert runner.process_card("TEST-1") == "success"
        mock_claude.assert_not_called()
        mock_transition.assert_called_once_with("TEST-1", "triaged")
        adapter.update_description.assert_not_called()

    def test_transition_retry_failure_fails_the_card(self, tmp_path):
        adapter = _thread_adapter(TRIAGED_DONE, description=TRIAGED_DESC)
        adapter.transition.side_effect = RuntimeError("board unavailable")
        runner = TriageRunner(self._config(tmp_path), adapter)
        with patch.object(runner, "_render_and_run_claude") as mock_claude:
            assert runner.process_card("TEST-1") == "failed"
        mock_claude.assert_not_called()

    def test_unmapped_target_lane_still_skips(self, tmp_path):
        adapter = _thread_adapter(TRIAGED_DONE, description=TRIAGED_DESC)
        runner = TriageRunner(self._config(tmp_path, mapped=False), adapter)
        with patch.object(runner, "_transition") as mock_transition:
            assert runner.process_card("TEST-1") == "skipped"
        mock_transition.assert_not_called()


class TestRetriageKeepsFollowingSections:
    def test_retriage_keeps_architecture_plan_and_human_notes(self, tmp_path):
        from sortafit.runners.architect import with_sorta_section
        from sortafit.runners.triage import TRIAGE_HEADING
        desc = with_sorta_section("Steps to reproduce", TRIAGE_HEADING,
                                  "## Severity\nHigh\n\n## Likely Root Cause\nold cause")
        desc = with_sorta_section(desc, "## Architecture Plan (Sorta)",
                                  "## Relevant Files\n- app.py -- the plan")
        desc += "\n\n## Reporter notes\nOnly on Safari."
        adapter = _thread_adapter(
            ["Bug triaged by Sorta.Fit on 2026-01-01 10:00.", "--- also crashes on Linux"],
            description=desc,
        )
        runner = TriageRunner(_make_config(tmp_path), adapter)
        with patch.object(runner, "_render_and_run_claude",
                          return_value=(0, "## Severity\nCritical\n\n## Likely Root Cause\nnew cause")), \
             patch.object(runner, "_transition"):
            assert runner.process_card("TEST-1") == "success"

        updated = adapter.update_description.call_args[0][1]
        assert updated.count(TRIAGE_HEADING) == 1
        assert "new cause" in updated and "old cause" not in updated
        assert "## Architecture Plan (Sorta)" in updated
        assert "app.py -- the plan" in updated
        assert "## Reporter notes\nOnly on Safari." in updated
