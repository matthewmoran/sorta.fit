#!/usr/bin/env python3
"""Container entrypoint for the Sorta.Fit team server image.

Fly volumes and host bind mounts are mounted owned by root, which the
unprivileged ``app`` user the server runs as cannot write, so SQLite could
not create its database. The image therefore starts as root and this script:

1. creates the data directory (``TEAM_SERVER_DATA_DIR``, default
   ``/srv/sortafit/.sorta``) if needed and hands it, and everything in it,
   to ``APP_UID``:``APP_GID`` (default 10001:10001, the ``app`` user baked
   into the image);
2. drops root — supplementary groups, then gid, then uid — and refuses to
   continue if that fails;
3. execs the command (default: ``python -m sortafit.team_server``).

When the container is already started unprivileged (``docker run --user``),
steps 1-2 are skipped. Stdlib only, so it doesn't depend on ``gosu`` /
``su-exec`` being installed in the base image.
"""
from __future__ import annotations

import os
import sys

DEFAULT_DATA_DIR = "/srv/sortafit/.sorta"
DEFAULT_UID = 10001
DEFAULT_GID = 10001
DEFAULT_COMMAND = ["python", "-m", "sortafit.team_server"]


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, "") or default)
    except ValueError:
        return default


def _warn(message: str) -> None:
    sys.stderr.write(f"[entrypoint] {message}\n")
    sys.stderr.flush()


def fix_ownership(data_dir: str, uid: int, gid: int) -> None:
    """Make ``data_dir`` and its contents owned by ``uid``:``gid``.

    Only entries whose ownership differs are changed, so restarts on an
    already-fixed volume are cheap. Symlinks are changed themselves, never
    followed. A failure (e.g. read-only mount) is reported and skipped: the
    server then fails with its own, more specific error.
    """
    try:
        os.makedirs(data_dir, exist_ok=True)
    except OSError as exc:
        _warn(f"could not create {data_dir}: {exc}")
        return

    paths = [data_dir]
    for root, dirs, files in os.walk(data_dir):
        paths.extend(os.path.join(root, name) for name in dirs + files)

    for path in paths:
        try:
            st = os.lstat(path)
            if st.st_uid != uid or st.st_gid != gid:
                os.chown(path, uid, gid, follow_symlinks=False)
        except OSError as exc:
            _warn(f"could not change ownership of {path}: {exc}")


def drop_privileges(uid: int, gid: int) -> None:
    """Switch to ``uid``:``gid`` for good. Raises if any step fails.

    Order matters: supplementary groups and the gid can only be changed
    while still root, so the uid goes last.
    """
    os.setgroups([])
    os.setgid(gid)
    os.setuid(uid)
    if os.environ.get("HOME", "") in ("", "/root"):
        os.environ["HOME"] = "/srv/sortafit"


def main(argv: list[str]) -> None:
    command = list(argv) or list(DEFAULT_COMMAND)
    if os.geteuid() == 0:
        uid = _env_int("APP_UID", DEFAULT_UID)
        gid = _env_int("APP_GID", DEFAULT_GID)
        data_dir = os.environ.get("TEAM_SERVER_DATA_DIR", "") or DEFAULT_DATA_DIR
        fix_ownership(data_dir, uid, gid)
        drop_privileges(uid, gid)
    os.execvp(command[0], command)


if __name__ == "__main__":
    main(sys.argv[1:])
