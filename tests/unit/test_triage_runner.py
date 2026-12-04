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
