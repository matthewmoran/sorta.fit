"""Unit tests for sortafit.machine_id — stable anonymous machine identifier."""
from __future__ import annotations

import re
from unittest.mock import patch

import pytest

from sortafit.machine_id import get_machine_id

_VALID_ID = re.compile(r"^[0-9a-f]{32}$")


class TestGetMachineId:
    def test_creates_machine_id_file(self, tmp_path):
        mid = get_machine_id(str(tmp_path))
        assert (tmp_path / ".sorta" / "machine-id").exists()
        assert _VALID_ID.match(mid)

    def test_returns_same_value_on_repeated_calls(self, tmp_path):
        first = get_machine_id(str(tmp_path))
        second = get_machine_id(str(tmp_path))
        assert first == second

    def test_creates_sorta_directory(self, tmp_path):
        sorta_dir = tmp_path / ".sorta"
        assert not sorta_dir.exists()
        get_machine_id(str(tmp_path))
        assert sorta_dir.is_dir()

    def test_regenerates_on_empty_file(self, tmp_path):
        sorta_dir = tmp_path / ".sorta"
        sorta_dir.mkdir()
        (sorta_dir / "machine-id").write_text("")
        mid = get_machine_id(str(tmp_path))
        assert _VALID_ID.match(mid)
        assert (sorta_dir / "machine-id").read_text().strip() == mid

    def test_regenerates_on_whitespace_only(self, tmp_path):
        sorta_dir = tmp_path / ".sorta"
        sorta_dir.mkdir()
        (sorta_dir / "machine-id").write_text("   \n")
        mid = get_machine_id(str(tmp_path))
        assert _VALID_ID.match(mid)

    def test_regenerates_on_non_hex_content(self, tmp_path):
        sorta_dir = tmp_path / ".sorta"
        sorta_dir.mkdir()
        (sorta_dir / "machine-id").write_text("not-a-valid-hex-string!!!")
        mid = get_machine_id(str(tmp_path))
        assert _VALID_ID.match(mid)

    def test_regenerates_on_wrong_length(self, tmp_path):
        sorta_dir = tmp_path / ".sorta"
        sorta_dir.mkdir()
        (sorta_dir / "machine-id").write_text("abcdef0123456789")
        mid = get_machine_id(str(tmp_path))
        assert _VALID_ID.match(mid)
        assert len(mid) == 32

    def test_preserves_valid_existing_id(self, tmp_path):
        sorta_dir = tmp_path / ".sorta"
        sorta_dir.mkdir()
        existing = "a" * 32
        (sorta_dir / "machine-id").write_text(existing)
        mid = get_machine_id(str(tmp_path))
        assert mid == existing

    def test_defaults_to_home_directory(self, tmp_path):
        """When no directory is given, machine-id lives under the user home."""
        with patch("sortafit.machine_id.Path.home", return_value=tmp_path):
            mid = get_machine_id()
            expected_path = tmp_path / ".sorta" / "machine-id"
            assert expected_path.exists()
            assert _VALID_ID.match(mid)

    def test_atomic_write_no_corruption_on_valid_file(self, tmp_path):
        """Valid existing file is returned immediately — write path not reached."""
        sorta_dir = tmp_path / ".sorta"
        sorta_dir.mkdir()
        existing = "b" * 32
        (sorta_dir / "machine-id").write_text(existing)

        with patch("sortafit.machine_id.tempfile.NamedTemporaryFile", side_effect=OSError("disk full")):
            mid = get_machine_id(str(tmp_path))

        assert mid == existing
        assert (sorta_dir / "machine-id").read_text() == existing

    def test_atomic_write_raises_on_failure(self, tmp_path):
        """Write failure during regeneration raises without leaving partial files."""
        sorta_dir = tmp_path / ".sorta"
        sorta_dir.mkdir()
        (sorta_dir / "machine-id").write_text("invalid!")

        with patch("sortafit.machine_id.tempfile.NamedTemporaryFile", side_effect=OSError("disk full")):
            with pytest.raises(OSError):
                get_machine_id(str(tmp_path))

        assert (sorta_dir / "machine-id").read_text() == "invalid!"


