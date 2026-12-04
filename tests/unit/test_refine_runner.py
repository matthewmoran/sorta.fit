"""Unit tests for sortafit.runners.refine -- Claude work_dir routing.

Covers SF-56: the refine runner must run Claude with the working directory
set to the resolved target repo so Claude loads the target repo's
CLAUDE.md / .claude / agents rather than sorta.fit's own.
"""
from unittest.mock import MagicMock, patch

from sortafit.config import Config
from sortafit.runners.refine import RefineRunner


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
    adapter.get_card_title.return_value = "Raw card title"
    adapter.get_card_description.return_value = "Raw description"
    adapter.get_card_comments.return_value = "comment body"
    return adapter


class TestRefineWorkDir:
    def test_runs_claude_in_target_repo(self, tmp_path):
        config = _make_config(tmp_path)
        adapter = _make_adapter()
        runner = RefineRunner(config, adapter)

        with patch.object(runner, "_render_and_run_claude", return_value=(0, "spec")) as mock_claude, \
             patch.object(runner, "_transition") as mock_transition:
            outcome = runner.process_card("TEST-1")

        assert outcome == "success"
        assert mock_claude.call_args.kwargs["work_dir"] == str(tmp_path)
        # Regression: description update + transition still fire.
        adapter.update_description.assert_called_once()
        assert adapter.update_description.call_args[0][0] == "TEST-1"
        mock_transition.assert_called_once_with("TEST-1", "refined")

    def test_multi_repo_routes_to_labeled_repo(self, tmp_path):
        fe_path = str(tmp_path / "frontend")
        config = _make_config(
            tmp_path,
            target_repos={"frontend": fe_path},
        )
        adapter = _make_adapter()
        adapter.get_card_labels.return_value = ["repo:frontend"]
        runner = RefineRunner(config, adapter)

        with patch.object(runner, "_render_and_run_claude", return_value=(0, "spec")) as mock_claude, \
             patch.object(runner, "_transition"):
            outcome = runner.process_card("TEST-2")

        assert outcome == "success"
        assert mock_claude.call_args.kwargs["work_dir"] == fe_path


# ---------------------------------------------------------------------------
# Bug 8: "already refined" guard (no endless re-refinement when TO is unset)
# ---------------------------------------------------------------------------

from sortafit.comment_thread import format_thread  # noqa: E402


def _thread_adapter(bodies, description="Raw description"):
    adapter = MagicMock()
    adapter.get_card_title.return_value = "Raw card title"
    adapter.get_card_description.return_value = description
    adapter.get_card_comments.side_effect = (
        lambda key, for_prompt=False: format_thread(list(bodies), for_prompt=for_prompt)
    )
    return adapter


class TestAlreadyRefinedGuard:
    def test_skips_card_already_refined_without_new_input(self, tmp_path):
        adapter = _thread_adapter([
            "please spec this",
            "Card refined by Sorta.Fit on 2026-01-01 10:00. Review and move to Agent lane when ready.",
        ])
        runner = RefineRunner(_make_config(tmp_path), adapter)
        with patch.object(runner, "_render_and_run_claude") as mock_claude:
            assert runner.process_card("TEST-1") == "skipped"
        mock_claude.assert_not_called()
        adapter.update_description.assert_not_called()

    def test_human_answer_after_refinement_reruns(self, tmp_path):
        adapter = _thread_adapter([
            "Card refined by Sorta.Fit on 2026-01-01 10:00.",
            "--- the export must be CSV, not XLSX",
        ])
        runner = RefineRunner(_make_config(tmp_path), adapter)
        with patch.object(runner, "_render_and_run_claude", return_value=(0, "spec v2")) as mock_claude, \
             patch.object(runner, "_transition"):
            assert runner.process_card("TEST-1") == "success"
        assert "--- the export must be CSV" in mock_claude.call_args[0][1]["CARD_COMMENTS"]

    def test_never_refined_card_runs(self, tmp_path):
        adapter = _thread_adapter(["please spec this"])
        runner = RefineRunner(_make_config(tmp_path), adapter)
        with patch.object(runner, "_render_and_run_claude", return_value=(0, "spec")), \
             patch.object(runner, "_transition"):
            assert runner.process_card("TEST-1") == "success"


# ---------------------------------------------------------------------------
# Item 6: a failed transition must not strand an already-refined card
# ---------------------------------------------------------------------------

REFINED_DONE = [
    "Card refined by Sorta.Fit on 2026-01-01 10:00. Review and move to Agent lane when ready.",
]


def _lane_config(tmp_path, to="20", mapped=True):
    return _make_config(
        tmp_path,
        runner_refine_from="10",
        runner_refine_to=to,
        adapter_transitions={"TRANSITION_TO_20": "31"} if mapped else {},
    )


class TestStrandedRefinedCardIsMoved:
    def test_already_refined_card_in_source_lane_is_moved_without_claude(self, tmp_path):
        adapter = _thread_adapter(REFINED_DONE)
        runner = RefineRunner(_lane_config(tmp_path), adapter)
        with patch.object(runner, "_render_and_run_claude") as mock_claude, \
             patch.object(runner, "_transition") as mock_transition:
            assert runner.process_card("TEST-1") == "success"
        mock_claude.assert_not_called()
        mock_transition.assert_called_once_with("TEST-1", "refined")
        adapter.update_description.assert_not_called()
        adapter.add_comment.assert_not_called()

    def test_transition_retry_failure_fails_the_card(self, tmp_path):
        adapter = _thread_adapter(REFINED_DONE)
        adapter.transition.side_effect = RuntimeError("HTTP 409 from board")
        runner = RefineRunner(_lane_config(tmp_path), adapter)
        with patch.object(runner, "_render_and_run_claude") as mock_claude:
            assert runner.process_card("TEST-1") == "failed"
        mock_claude.assert_not_called()
        adapter.transition.assert_called_once()
        assert "HTTP 409" in runner._last_failure_detail

    def test_no_target_lane_still_skips(self, tmp_path):
        adapter = _thread_adapter(REFINED_DONE)
        runner = RefineRunner(_lane_config(tmp_path, to=""), adapter)
        with patch.object(runner, "_transition") as mock_transition:
            assert runner.process_card("TEST-1") == "skipped"
        mock_transition.assert_not_called()

    def test_unmapped_target_lane_still_skips(self, tmp_path):
        adapter = _thread_adapter(REFINED_DONE)
        runner = RefineRunner(_lane_config(tmp_path, mapped=False), adapter)
        with patch.object(runner, "_transition") as mock_transition:
            assert runner.process_card("TEST-1") == "skipped"
        mock_transition.assert_not_called()
