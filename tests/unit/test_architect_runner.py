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
