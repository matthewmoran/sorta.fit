"""Shell-assignment parser for adapter ``*.config.sh`` files and ``.env`` lines.

This is the single implementation of Sorta.Fit's ``KEY=value`` parsing.
``load_adapter_config`` uses it for ``adapters/<board>.config.sh`` (the
``STATUS_*`` / ``TRANSITION_TO_*`` mappings) and ``sortafit.config``'s
``parse_env_file`` uses it for ``.env``, so hand-edited files behave the
same everywhere. Supported syntax (a pragmatic subset of POSIX shell):

* blank lines and ``# comment`` lines are skipped
* an optional ``export `` prefix before the key
* ``"double"`` or ``'single'`` quoted values (outer quotes removed, ``#``
  inside the quotes kept)
* inline comments: `` # ...`` after an unquoted value (``#`` must follow
  whitespace -- ``a#b`` and ``#1`` stay literal, as in the shell) or after
  the closing quote of a quoted value
* CRLF line endings and a UTF-8 BOM (as written by Windows PowerShell)
"""
from __future__ import annotations

import re
from pathlib import Path

_EXPORT_PREFIX_RE = re.compile(r"^export\s+")
_INLINE_COMMENT_RE = re.compile(r"\s#")


def _parse_value(raw: str) -> str:
    """Return the value of a ``KEY=<raw>`` assignment (quotes/comments removed)."""
    stripped = raw.strip()
    if stripped[:1] in ('"', "'"):
        quote = stripped[0]
        # A value wrapped in a matching pair: strip just the outer quotes.
        # The setup wizard writes ``"{value}"`` without escaping, so inner
        # quotes and `` #`` must survive (``"my "agent" #1"`` -> ``my "agent" #1``).
        if len(stripped) >= 2 and stripped[-1] == quote:
            return stripped[1:-1]
        # Otherwise a quoted span followed by an inline comment: ``"x"  # note``.
        q = re.escape(quote)
        match = re.match(rf"^{q}(.*?){q}\s+#.*$", stripped, re.DOTALL)
        if match:
            return match.group(1)
        return stripped  # unbalanced quote -- keep verbatim
    return _INLINE_COMMENT_RE.split(raw, maxsplit=1)[0].strip()


def parse_assignment_line(line: str) -> tuple[str, str] | None:
    """Parse one ``[export ]KEY=value`` line, or return None to skip it."""
    line = line.strip().lstrip("﻿").strip()
    if not line or line.startswith("#"):
        return None
    line = _EXPORT_PREFIX_RE.sub("", line, count=1)
    key, sep, raw_value = line.partition("=")
    if not sep:
        return None
    key = key.strip()
    if not key:
        return None
    return key, _parse_value(raw_value)


def parse_assignments(text: str) -> dict[str, str]:
    """Parse every assignment in ``text``; later duplicates win."""
    result: dict[str, str] = {}
    for line in text.lstrip("﻿").splitlines():
        parsed = parse_assignment_line(line)
        if parsed is not None:
            key, value = parsed
            result[key] = value
    return result


def read_assignments_file(path: Path) -> dict[str, str]:
    """Read and parse a ``.env`` / ``.config.sh`` file (BOM-tolerant UTF-8)."""
    return parse_assignments(path.read_text(encoding="utf-8-sig"))


def load_adapter_config(config_path: Path) -> tuple[dict[str, str], dict[str, str]]:
    """Parse an adapter .config.sh file.

    Returns (statuses, transitions) where:
        statuses = {"STATUS_10000": "To Do", ...}
        transitions = {"TRANSITION_TO_10070": "42", ...}
    Missing files yield two empty dicts.
    """
    statuses: dict[str, str] = {}
    transitions: dict[str, str] = {}
    if not config_path.exists():
        return statuses, transitions
    for key, value in read_assignments_file(config_path).items():
        if key.startswith("STATUS_"):
            statuses[key] = value
        elif key.startswith("TRANSITION_TO_"):
            transitions[key] = value
    return statuses, transitions
