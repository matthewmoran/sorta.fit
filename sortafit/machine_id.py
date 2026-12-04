"""Sorta.Fit machine identity — a stable, anonymous per-machine identifier.

The ID is stamped onto structured events (``sortafit.events``) so the team
server and local dashboard can tell installations apart without collecting
any personal information.
"""
from __future__ import annotations

import os
import re
import tempfile
import uuid
from pathlib import Path

_VALID_MACHINE_ID = re.compile(r"^[0-9a-f]{32}$")


def get_machine_id(machine_id_dir: str | None = None) -> str:
    """Return a stable anonymous machine identifier, creating one if needed.

    The ID is a UUID v4 (hex, no hyphens) stored in ``<dir>/.sorta/machine-id``.
    When *machine_id_dir* is ``None`` (the default), the user home directory is
    used, making the identifier machine-local and independent of ``sorta_root``.
    Pass an explicit directory for testing.

    On first call the file is created; subsequent calls read the existing value.
    Invalid content (empty, whitespace, non-hex, wrong length) triggers regeneration.
    File writes are atomic (write-to-temp then rename) to prevent partial reads.
    """
    if machine_id_dir is None:
        base = Path.home()
    else:
        base = Path(machine_id_dir)

    machine_id_path = base / ".sorta" / "machine-id"

    if machine_id_path.exists():
        content = machine_id_path.read_text(encoding="utf-8").strip()
        if _VALID_MACHINE_ID.match(content):
            return content

    new_id = uuid.uuid4().hex
    machine_id_path.parent.mkdir(parents=True, exist_ok=True)

    tmp_fd = tempfile.NamedTemporaryFile(
        mode="w", dir=str(machine_id_path.parent), delete=False, suffix=".tmp"
    )
    try:
        tmp_fd.write(new_id)
        tmp_fd.close()
        os.replace(tmp_fd.name, str(machine_id_path))
    except Exception:
        tmp_fd.close()
        try:
            os.unlink(tmp_fd.name)
        except OSError:
            pass
        raise

    return new_id
