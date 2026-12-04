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
