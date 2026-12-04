"""Sorta.Fit smart retry — per-category retry prompt composition.

When a card comes back through the code runner after being bounced, the
bounce runner attaches a machine-readable marker to the card
(``<!-- sortafit-retry-category: <category> -->``). The code runner
reads that marker and uses this module to compose a retry prompt that
includes the appropriate category-specific guidance section.

The retry prompt is assembled from:
- ``prompts/code_retry_base.md`` — shared structure and universal instructions
- ``prompts/retry_sections/<category>.md`` — category-specific guidance

The base prompt has a ``{{CATEGORY_SECTION}}`` placeholder that the
category file content fills. Remaining ``{{KEY}}`` placeholders are
then filled from the ``extra_vars`` dict like any other template.
"""
from __future__ import annotations

import re
from pathlib import Path

from sortafit.failure_classifier import FailureCategory
from sortafit.utils import log_warn, render_template


_MARKER_RE = re.compile(r"<!--\s*sortafit-retry-category:\s*([a-z_]+)\s*-->")


def extract_retry_category(comments: str) -> FailureCategory | None:
    """Find the most recent retry-category marker in card comments.

    Returns the parsed ``FailureCategory`` or ``None`` if no marker is
    present. When multiple markers exist, the last one wins — this
    matches the bounce runner writing a new marker on every bounce.
    """
    if not comments:
        return None
    matches = _MARKER_RE.findall(comments)
    if not matches:
        return None

    raw = matches[-1]
    try:
        return FailureCategory(raw)
    except ValueError:
        log_warn(f"Unknown retry category in marker: {raw!r}")
        return None


def render_retry_prompt(
    sorta_root: str,
    category: FailureCategory,
    **extra_vars: str,
) -> str:
    """Render a retry prompt for the given failure category.

    Composes ``code_retry_base.md`` with the matching section from
    ``retry_sections/<category>.md``, then substitutes ``{{KEY}}``
    placeholders from ``extra_vars``.

    When a section file is missing, falls back to the UNKNOWN section.
    """
    prompts_dir = Path(sorta_root) / "prompts"
    base_path = prompts_dir / "code_retry_base.md"

    section_path = prompts_dir / "retry_sections" / f"{category.value}.md"
    if not section_path.exists():
        log_warn(f"No retry section for category {category.value}; using UNKNOWN.")
        section_path = prompts_dir / "retry_sections" / "unknown.md"

    section_content = section_path.read_text(encoding="utf-8").strip()
    rendered = render_template(base_path, CATEGORY_SECTION=section_content, **extra_vars)
    return rendered
