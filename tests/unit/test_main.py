"""Unit tests for sortafit.__main__ — CLI argument parsing and subcommand routing."""
from unittest.mock import MagicMock, patch

import pytest

from sortafit.__main__ import build_parser, main


class TestBuildParser:
    def test_no_args_defaults_to_run(self):
        parser = build_parser()
        args = parser.parse_args([])
        assert args.command is None

    def test_validate_flag_under_run_subcommand(self):
        parser = build_parser()
        args = parser.parse_args(["run", "--validate"])
        assert args.command == "run"
        assert args.validate is True

    def test_validate_flag_on_top_level(self):
        parser = build_parser()
        args = parser.parse_args(["--validate"])
        assert args.command is None
        assert args.validate is True

    def test_prompt_history_subcommand(self):
        parser = build_parser()
        args = parser.parse_args(["prompt-history", "refine"])
        assert args.command == "prompt-history"
        assert args.runner == "refine"

    def test_prompt_rollback_subcommand(self):
        parser = build_parser()
        args = parser.parse_args(["prompt-rollback", "refine", "20260410-143000"])
        assert args.command == "prompt-rollback"
        assert args.runner == "refine"
        assert args.version == "20260410-143000"

    def test_prompt_history_requires_runner(self):
        parser = build_parser()
        with pytest.raises(SystemExit):
            parser.parse_args(["prompt-history"])

    def test_prompt_rollback_requires_runner_and_version(self):
        parser = build_parser()
        with pytest.raises(SystemExit):
            parser.parse_args(["prompt-rollback", "refine"])


class TestMain:
    @patch("sortafit.loop.run_loop")
    @patch("sortafit.config.load_config")
    def test_default_runs_loop(self, mock_load_config, mock_run_loop):
        mock_config = MagicMock()
        mock_load_config.return_value = mock_config

        with patch("sys.argv", ["sortafit"]):
            main()

        mock_load_config.assert_called_once()
        mock_run_loop.assert_called_once_with(mock_config, validate=False)

    @patch("sortafit.loop.run_loop")
    @patch("sortafit.config.load_config")
    def test_validate_flag_passes_through(self, mock_load_config, mock_run_loop):
        mock_config = MagicMock()
        mock_load_config.return_value = mock_config

        with patch("sys.argv", ["sortafit", "run", "--validate"]):
            main()

        mock_run_loop.assert_called_once_with(mock_config, validate=True)

    @patch("sortafit.loop.run_loop")
    @patch("sortafit.config.load_config")
    def test_top_level_validate_flag_passes_through(self, mock_load_config, mock_run_loop):
        mock_config = MagicMock()
        mock_load_config.return_value = mock_config

        with patch("sys.argv", ["sortafit", "--validate"]):
            main()

        mock_run_loop.assert_called_once_with(mock_config, validate=True)

    @patch("sortafit.__main__._handle_prompt_history")
    def test_prompt_history_routes_correctly(self, mock_handler):
        with patch("sys.argv", ["sortafit", "prompt-history", "refine"]):
            main()

        mock_handler.assert_called_once_with("refine")

    @patch("sortafit.__main__._handle_prompt_rollback")
    def test_prompt_rollback_routes_correctly(self, mock_handler):
        with patch("sys.argv", ["sortafit", "prompt-rollback", "refine", "20260410-143000"]):
            main()

        mock_handler.assert_called_once_with("refine", "20260410-143000")

    @patch("sortafit.__main__._handle_approval_decision")
    def test_approve_subcommand_routes_correctly(self, mock_handler):
        with patch(
            "sys.argv",
            ["sortafit", "approve", "TEST-1", "pre-pr", "--reason", "ok",
             "--by", "alice"],
        ):
            main()

        mock_handler.assert_called_once_with(
            "approved", "TEST-1", "pre-pr", "ok", "alice",
        )

    @patch("sortafit.__main__._handle_approval_decision")
    def test_reject_subcommand_routes_correctly(self, mock_handler):
        with patch(
            "sys.argv",
            ["sortafit", "reject", "TEST-1", "pre-pr",
             "--reason", "not yet"],
        ):
            main()

        mock_handler.assert_called_once_with(
            "rejected", "TEST-1", "pre-pr", "not yet", "cli",
        )


class TestApprovalDecisionHandler:
    """``_handle_approval_decision`` writes to the approval store."""

    @patch("sortafit.config.load_config")
    def test_writes_record_via_store(self, mock_load_config, tmp_path):
        from sortafit.__main__ import _handle_approval_decision
        from sortafit.approval_store import read_decision

        mock_cfg = MagicMock()
        mock_cfg.sorta_root = str(tmp_path)
        mock_load_config.return_value = mock_cfg

        _handle_approval_decision(
            "approved", "TEST-1", "pre-pr", "looks good", "alice",
        )

        record = read_decision(tmp_path, "TEST-1", "pre-pr")
        assert record is not None
        assert record.status == "approved"
        assert record.decided_by == "alice"
        assert record.reason == "looks good"
