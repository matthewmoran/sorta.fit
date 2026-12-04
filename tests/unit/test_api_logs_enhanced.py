"""Unit tests for the enhanced /api/logs endpoint (SF-23)."""
import json
from pathlib import Path

import pytest

from sortafit.setup.server import _handle_logs


class TestHandleLogsEnhanced:
    def _write_log(self, sorta_root, lines):
        log_path = sorta_root / "runner.log"
        log_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    def test_default_200_lines(self, tmp_path):
        lines = [f"[2026-04-10] Line {i}" for i in range(500)]
        self._write_log(tmp_path, lines)
        status, data = _handle_logs({}, tmp_path)
        assert status == 200
        assert data["success"] is True
        returned_lines = data["logs"].strip().split("\n")
        assert len(returned_lines) == 200

    def test_custom_line_count(self, tmp_path):
        lines = [f"[2026-04-10] Line {i}" for i in range(500)]
        self._write_log(tmp_path, lines)
        status, data = _handle_logs({"lines": 50}, tmp_path)
        assert status == 200
        returned_lines = data["logs"].strip().split("\n")
        assert len(returned_lines) == 50

    def test_max_line_count_capped(self, tmp_path):
        lines = [f"[2026-04-10] Line {i}" for i in range(100)]
        self._write_log(tmp_path, lines)
        status, data = _handle_logs({"lines": 99999}, tmp_path)
        assert status == 200
        returned_lines = data["logs"].strip().split("\n")
        assert len(returned_lines) == 100

    def test_filter_text(self, tmp_path):
        lines = [
            "[2026-04-10] INFO: Starting runner",
            "[2026-04-10] ERROR: Connection failed",
            "[2026-04-10] INFO: Runner completed",
            "[2026-04-10] ERROR: Timeout expired",
        ]
        self._write_log(tmp_path, lines)
        status, data = _handle_logs({"filter": "ERROR"}, tmp_path)
        assert status == 200
        returned_lines = data["logs"].strip().split("\n")
        assert len(returned_lines) == 2
        assert all("ERROR" in line for line in returned_lines)

    def test_filter_case_insensitive(self, tmp_path):
        lines = [
            "[2026-04-10] ERROR: Something",
            "[2026-04-10] error: lowercase",
            "[2026-04-10] INFO: Something else",
        ]
        self._write_log(tmp_path, lines)
        status, data = _handle_logs({"filter": "error"}, tmp_path)
        assert status == 200
        returned_lines = data["logs"].strip().split("\n")
        assert len(returned_lines) == 2

    def test_ansi_stripping(self, tmp_path):
        lines = [
            "\x1b[31mRed text\x1b[0m",
            "\x1b[32;1mBold green\x1b[0m",
        ]
        self._write_log(tmp_path, lines)
        status, data = _handle_logs({}, tmp_path)
        assert status == 200
        assert "\x1b[" not in data["logs"]
        assert "Red text" in data["logs"]
        assert "Bold green" in data["logs"]

    def test_total_lines_returned(self, tmp_path):
        lines = [f"[2026-04-10] Line {i}" for i in range(350)]
        self._write_log(tmp_path, lines)
        status, data = _handle_logs({}, tmp_path)
        assert status == 200
        assert data["total_lines"] == 350

    def test_missing_log_file(self, tmp_path):
        status, data = _handle_logs({}, tmp_path)
        assert status == 200
        assert data["empty"] is True
        assert data["logs"] == ""

    def test_filter_with_custom_lines(self, tmp_path):
        lines = [f"[2026-04-10] ERROR: Issue {i}" for i in range(20)]
        lines += [f"[2026-04-10] INFO: Normal {i}" for i in range(20)]
        self._write_log(tmp_path, lines)
        status, data = _handle_logs({"filter": "ERROR", "lines": 10}, tmp_path)
        assert status == 200
        returned_lines = data["logs"].strip().split("\n")
        assert len(returned_lines) == 10
        assert all("ERROR" in line for line in returned_lines)

    def test_invalid_lines_param_uses_default(self, tmp_path):
        lines = [f"[2026-04-10] Line {i}" for i in range(300)]
        self._write_log(tmp_path, lines)
        status, data = _handle_logs({"lines": "not-a-number"}, tmp_path)
        assert status == 200
        returned_lines = data["logs"].strip().split("\n")
        assert len(returned_lines) == 200
