"""Unit tests for the team-server CLI entry point."""
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from sortafit.team_server import server as server_module
from sortafit.team_server.server import _parse_args, build_server, main


TOKEN_ENV_VARS = ("TEAM_SERVER_TOKENS", "TEAM_SERVER_TOKEN")


@pytest.fixture
def no_token_env(monkeypatch):
    for name in TOKEN_ENV_VARS:
        monkeypatch.delenv(name, raising=False)


class TestParseArgs:
    def test_defaults(self):
        ns = _parse_args([])
        assert ns.data_dir is None
        assert ns.host is None
        assert ns.port is None
        assert ns.database_url is None
        assert ns.tokens is None

    def test_data_dir_resolves_to_path(self, tmp_path):
        ns = _parse_args(["--data-dir", str(tmp_path)])
        assert isinstance(ns.data_dir, Path)
        assert ns.data_dir == Path(str(tmp_path))

    def test_port_parsed_as_int(self):
        ns = _parse_args(["--port", "9999"])
        assert ns.port == 9999

    def test_invalid_port_rejected(self):
        with pytest.raises(SystemExit):
            _parse_args(["--port", "not-a-number"])

    def test_host_and_database_url_strings(self):
        ns = _parse_args(["--host", "0.0.0.0", "--database-url", "sqlite://x.db"])
        assert ns.host == "0.0.0.0"
        assert ns.database_url == "sqlite://x.db"

    def test_tokens_string(self):
        ns = _parse_args(["--tokens", "core:test-token-do-not-use"])
        assert ns.tokens == "core:test-token-do-not-use"

    def test_help_does_not_crash(self):
        """Smoke test: --help must produce a SystemExit(0), not a stack trace."""
        with pytest.raises(SystemExit) as excinfo:
            _parse_args(["--help"])
        assert excinfo.value.code == 0


class TestMainConfiguresUtf8Stdio:
    """The ``sortafit-team-server`` console script calls ``main()`` directly
    (bypassing ``team-dashboard.py``), so ``main`` itself must force UTF-8
    stdio before anything is logged — otherwise a redirected stdout on
    Windows falls back to cp1252 and logging non-ASCII raises."""

    def test_main_configures_stdio_before_anything_else(self, no_token_env, tmp_path):
        calls: list[str] = []

        def parse_args(argv):
            calls.append("args")
            return _parse_args(argv)

        with patch.object(server_module, "configure_utf8_stdio",
                          side_effect=lambda: calls.append("stdio")), \
                patch.object(server_module, "_parse_args", side_effect=parse_args), \
                patch.object(server_module, "log_error"):
            with pytest.raises(SystemExit):
                main(["--data-dir", str(tmp_path)])
        assert calls[:2] == ["stdio", "args"]


class TestMainRefusesToStartWithoutTokens:
    """The server must fail closed: no configured tokens means no server."""

    def test_no_tokens_exits_with_error(self, no_token_env, tmp_path):
        with patch.object(server_module, "open_store") as mock_open, \
                patch.object(server_module, "build_server") as mock_build, \
                patch.object(server_module, "log_error") as mock_error:
            with pytest.raises(SystemExit) as excinfo:
                main(["--data-dir", str(tmp_path)])
        assert excinfo.value.code == 1
        mock_open.assert_not_called()
        mock_build.assert_not_called()
        assert mock_error.call_count >= 1
        message = " ".join(str(c.args[0]) for c in mock_error.call_args_list)
        assert "TEAM_SERVER_TOKENS" in message

    def test_blank_tokens_exits_with_error(self, no_token_env, monkeypatch, tmp_path):
        monkeypatch.setenv("TEAM_SERVER_TOKENS", " , ")
        monkeypatch.setenv("TEAM_SERVER_TOKEN", "   ")
        with patch.object(server_module, "open_store") as mock_open, \
                patch.object(server_module, "log_error"):
            with pytest.raises(SystemExit) as excinfo:
                main(["--data-dir", str(tmp_path)])
        assert excinfo.value.code == 1
        mock_open.assert_not_called()

    def test_malformed_tokens_exit_without_echoing_secret(
        self, no_token_env, monkeypatch, tmp_path,
    ):
        secret = "malformed-secret-do-not-use"
        monkeypatch.setenv("TEAM_SERVER_TOKENS", secret)
        with patch.object(server_module, "open_store") as mock_open, \
                patch.object(server_module, "log_error") as mock_error:
            with pytest.raises(SystemExit) as excinfo:
                main(["--data-dir", str(tmp_path)])
        assert excinfo.value.code == 1
        mock_open.assert_not_called()
        message = " ".join(str(c.args[0]) for c in mock_error.call_args_list)
        assert "TEAM_SERVER_TOKENS" in message
        assert secret not in message

    def test_configured_tokens_are_passed_to_server(
        self, no_token_env, monkeypatch, tmp_path,
    ):
        monkeypatch.setenv(
            "TEAM_SERVER_TOKENS",
            "core:test-token-core-do-not-use,mobile:test-token-mobile-do-not-use",
        )
        fake_server = MagicMock()
        fake_server.serve_forever.side_effect = KeyboardInterrupt
        fake_store = MagicMock()
        fake_store.driver = "sqlite"
        with patch.object(server_module, "open_store", return_value=fake_store), \
                patch.object(server_module, "build_server",
                             return_value=fake_server) as mock_build, \
                patch.object(server_module, "log_info"):
            main(["--data-dir", str(tmp_path), "--port", "0"])
        assert mock_build.call_count == 1
        assert mock_build.call_args.kwargs["tokens"] == {
            "core": "test-token-core-do-not-use",
            "mobile": "test-token-mobile-do-not-use",
        }
        fake_store.close.assert_called_once()

    def test_cli_tokens_flag_overrides_env(self, no_token_env, monkeypatch, tmp_path):
        monkeypatch.setenv("TEAM_SERVER_TOKEN", "test-token-env-do-not-use")
        fake_server = MagicMock()
        fake_server.serve_forever.side_effect = KeyboardInterrupt
        fake_store = MagicMock()
        fake_store.driver = "sqlite"
        with patch.object(server_module, "open_store", return_value=fake_store), \
                patch.object(server_module, "build_server",
                             return_value=fake_server) as mock_build, \
                patch.object(server_module, "log_info"):
            main([
                "--data-dir", str(tmp_path), "--port", "0",
                "--tokens", "cli:test-token-cli-do-not-use",
            ])
        assert mock_build.call_args.kwargs["tokens"] == {
            "cli": "test-token-cli-do-not-use",
        }

    def test_startup_log_never_contains_token(self, no_token_env, monkeypatch, tmp_path):
        secret = "test-token-secret-do-not-use"
        monkeypatch.setenv("TEAM_SERVER_TOKENS", f"core:{secret}")
        fake_server = MagicMock()
        fake_server.serve_forever.side_effect = KeyboardInterrupt
        fake_store = MagicMock()
        fake_store.driver = "sqlite"
        with patch.object(server_module, "open_store", return_value=fake_store), \
                patch.object(server_module, "build_server", return_value=fake_server), \
                patch.object(server_module, "log_info") as mock_info:
            main(["--data-dir", str(tmp_path), "--port", "0"])
        logged = " ".join(str(c.args[0]) for c in mock_info.call_args_list)
        assert secret not in logged
        assert "core" in logged


class TestBuildServerRequiresTokens:
    def test_empty_token_map_rejected(self, tmp_path):
        store = MagicMock()
        with pytest.raises(ValueError):
            build_server("127.0.0.1", 0, store, tokens={})


class TestDataDirEnv:
    """Re-review: the deploy entrypoint and README use TEAM_SERVER_DATA_DIR
    for the database directory, but the server ignored it and kept the
    database under <cwd>/.sorta, so a volume mounted elsewhere stayed empty."""

    def _run_main(self, monkeypatch, argv):
        monkeypatch.setenv("TEAM_SERVER_TOKEN", "test-token-do-not-use")
        fake_server = MagicMock()
        fake_server.serve_forever.side_effect = KeyboardInterrupt
        fake_store = MagicMock()
        fake_store.driver = "sqlite"
        with patch.object(server_module, "open_store", return_value=fake_store) as mock_open, \
                patch.object(server_module, "build_server", return_value=fake_server), \
                patch.object(server_module, "log_info"):
            main(argv)
        return mock_open.call_args

    def test_env_sets_sqlite_location(self, no_token_env, monkeypatch, tmp_path):
        data = tmp_path / "data"
        monkeypatch.delenv("DATABASE_URL", raising=False)
        monkeypatch.setenv("TEAM_SERVER_DATA_DIR", str(data))
        call = self._run_main(monkeypatch, ["--port", "0"])
        url = call.args[0] if call.args else call.kwargs.get("database_url")
        assert url.startswith("sqlite://")
        assert url.endswith("/data/team-server.db")

    def test_database_url_wins_over_env(self, no_token_env, monkeypatch, tmp_path):
        monkeypatch.setenv("TEAM_SERVER_DATA_DIR", str(tmp_path / "data"))
        monkeypatch.setenv("DATABASE_URL", "postgresql://user@db/teams")
        call = self._run_main(monkeypatch, ["--port", "0"])
        url = call.args[0] if call.args else call.kwargs.get("database_url")
        assert url == "postgresql://user@db/teams"

    def test_data_dir_flag_wins_over_env(self, no_token_env, monkeypatch, tmp_path):
        monkeypatch.delenv("DATABASE_URL", raising=False)
        monkeypatch.setenv("TEAM_SERVER_DATA_DIR", str(tmp_path / "data"))
        call = self._run_main(monkeypatch, ["--data-dir", str(tmp_path), "--port", "0"])
        url = call.args[0] if call.args else call.kwargs.get("database_url")
        assert not url
