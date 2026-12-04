"""Unit tests for the team-server container entrypoint (deploy/team-server).

Fly volumes (and host bind mounts) are mounted owned by root, but the server
runs as the unprivileged ``app`` user (uid 10001), so SQLite could not create
its database. The image now starts as root, and the entrypoint chowns the data
directory and then drops privileges before exec'ing the server.
"""
import importlib.util
import os
from pathlib import Path
from unittest.mock import MagicMock

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
DEPLOY_DIR = REPO_ROOT / "deploy" / "team-server"
ENTRYPOINT = DEPLOY_DIR / "entrypoint.py"


@pytest.fixture
def ep():
    spec = importlib.util.spec_from_file_location("team_server_entrypoint", ENTRYPOINT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def fake_os(monkeypatch, ep):
    """Record privilege-related calls; these don't exist on Windows."""
    calls: list[tuple] = []
    monkeypatch.setattr(ep.os, "chown",
                        lambda path, uid, gid, **kw: calls.append(("chown", str(path), uid, gid)),
                        raising=False)
    monkeypatch.setattr(ep.os, "setgroups",
                        lambda groups: calls.append(("setgroups", tuple(groups))),
                        raising=False)
    monkeypatch.setattr(ep.os, "setgid",
                        lambda gid: calls.append(("setgid", gid)), raising=False)
    monkeypatch.setattr(ep.os, "setuid",
                        lambda uid: calls.append(("setuid", uid)), raising=False)
    monkeypatch.setattr(ep.os, "execvp",
                        lambda file, args: calls.append(("execvp", file, tuple(args))))
    return calls


class TestRunningAsRoot:
    def test_chowns_data_dir_then_drops_privileges_then_execs(
        self, ep, fake_os, monkeypatch, tmp_path,
    ):
        data = tmp_path / "data"
        data.mkdir()
        (data / "team-server.db").write_text("x")
        monkeypatch.setattr(ep.os, "geteuid", lambda: 0, raising=False)
        monkeypatch.setenv("TEAM_SERVER_DATA_DIR", str(data))
        monkeypatch.setenv("APP_UID", "10001")
        monkeypatch.setenv("APP_GID", "10001")

        ep.main(["python", "-m", "sortafit.team_server"])

        kinds = [c[0] for c in fake_os]
        chowned = {c[1] for c in fake_os if c[0] == "chown"}
        assert str(data) in chowned
        assert str(data / "team-server.db") in chowned
        assert all(c[2:] == (10001, 10001) for c in fake_os if c[0] == "chown")
        # Order matters: chown while still root, drop groups/gid before uid
        # (after setuid we could no longer change gid), exec last.
        last_chown = max(i for i, k in enumerate(kinds) if k == "chown")
        assert kinds[last_chown + 1:] == ["setgroups", "setgid", "setuid", "execvp"]
        assert fake_os[-1] == ("execvp", "python",
                               ("python", "-m", "sortafit.team_server"))
        assert ("setuid", 10001) in fake_os and ("setgid", 10001) in fake_os

    def test_creates_missing_data_dir(self, ep, fake_os, monkeypatch, tmp_path):
        data = tmp_path / "missing" / ".sorta"
        monkeypatch.setattr(ep.os, "geteuid", lambda: 0, raising=False)
        monkeypatch.setenv("TEAM_SERVER_DATA_DIR", str(data))
        ep.main(["true"])
        assert data.is_dir()
        assert ("chown", str(data), 10001, 10001) in fake_os

    def test_failed_privilege_drop_never_execs_as_root(
        self, ep, fake_os, monkeypatch, tmp_path,
    ):
        monkeypatch.setattr(ep.os, "geteuid", lambda: 0, raising=False)
        monkeypatch.setenv("TEAM_SERVER_DATA_DIR", str(tmp_path))

        def deny(uid):
            raise PermissionError("operation not permitted")

        monkeypatch.setattr(ep.os, "setuid", deny, raising=False)
        with pytest.raises(PermissionError):
            ep.main(["python", "-m", "sortafit.team_server"])
        assert not any(c[0] == "execvp" for c in fake_os)

    def test_chown_failure_warns_and_still_drops_privileges(
        self, ep, fake_os, monkeypatch, tmp_path, capsys,
    ):
        monkeypatch.setattr(ep.os, "geteuid", lambda: 0, raising=False)
        monkeypatch.setenv("TEAM_SERVER_DATA_DIR", str(tmp_path))

        def ro_chown(path, uid, gid, **kw):
            raise OSError(30, "Read-only file system")

        monkeypatch.setattr(ep.os, "chown", ro_chown, raising=False)
        ep.main(["python"])
        kinds = [c[0] for c in fake_os]
        assert kinds == ["setgroups", "setgid", "setuid", "execvp"]
        assert "could not" in capsys.readouterr().err.lower()


class TestRunningUnprivileged:
    def test_execs_directly_without_touching_ownership(
        self, ep, fake_os, monkeypatch, tmp_path,
    ):
        monkeypatch.setattr(ep.os, "geteuid", lambda: 10001, raising=False)
        monkeypatch.setenv("TEAM_SERVER_DATA_DIR", str(tmp_path))
        ep.main(["python", "-m", "sortafit.team_server"])
        assert fake_os == [("execvp", "python",
                            ("python", "-m", "sortafit.team_server"))]

    def test_default_command_is_team_server(self, ep, fake_os, monkeypatch):
        monkeypatch.setattr(ep.os, "geteuid", lambda: 10001, raising=False)
        ep.main([])
        assert fake_os == [("execvp", "python",
                            ("python", "-m", "sortafit.team_server"))]


class TestDockerfile:
    def test_dockerfile_uses_entrypoint_and_starts_as_root(self):
        text = (DEPLOY_DIR / "Dockerfile").read_text(encoding="utf-8")
        assert "COPY deploy/team-server/entrypoint.py" in text
        assert "ENTRYPOINT" in text and "entrypoint" in text.split("ENTRYPOINT", 1)[1]
        # The privilege drop happens in the entrypoint; a ``USER app`` line
        # would make the chown impossible.
        assert not any(line.strip().startswith("USER ")
                       for line in text.splitlines())
        # The old comment claimed the Fly/compose mounts already had
        # matching permissions, which is false for Fly volumes.
        assert "already mount with matching permissions" not in text
        assert 'CMD ["python", "-m", "sortafit.team_server"]' in text

    def test_entrypoint_ids_match_dockerfile_user(self, ep):
        text = (DEPLOY_DIR / "Dockerfile").read_text(encoding="utf-8")
        assert f"--uid {ep.DEFAULT_UID}" in text
        assert f"--gid {ep.DEFAULT_GID}" in text
        assert ep.DEFAULT_DATA_DIR == "/srv/sortafit/.sorta"
