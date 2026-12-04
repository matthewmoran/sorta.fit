"""Sorta.Fit release notes generator -- standalone, NOT loop-based.

Port of runners/release-notes.sh. Called directly with arguments, not as a runner
(``sortafit release-notes <since>``). Gets commit log since a tag/date/SHA,
renders a prompt, runs Claude (with the BYOK key when configured), outputs
release notes to stdout and optionally to a file.

Claude runs in the real target repo (no worktree), so it gets the same
read-only tool restrictions as the refine/architect/triage/review runners
(``READ_ONLY_DISALLOWED_TOOLS``) and the ``CLAUDE_TIMEOUT_MINUTES`` limit.
"""
from __future__ import annotations

import os
import subprocess
import tempfile
from pathlib import Path

from sortafit.claude import run_claude
from sortafit.config import Config
from sortafit.runner_lib import claude_timeout_seconds
from sortafit.runners.base import READ_ONLY_DISALLOWED_TOOLS
from sortafit.utils import log_error, log_info, log_warn

# Upper bound for the ``git log`` call; a hung git (credential prompt, huge
# repo on a slow disk) must not block the CLI forever.
GIT_LOG_TIMEOUT_SECONDS = 120


def _temp_path(suffix: str) -> Path:
    """Create an empty temp file safely (no ``mktemp`` race) and return its path."""
    fd, name = tempfile.mkstemp(suffix=suffix)
    os.close(fd)
    return Path(name)


def release_notes(
    since: str,
    output_file: str = "",
    config: Config | None = None,
    repo_path: str = "",
) -> str:
    """Generate release notes from commits since a tag, date, or SHA.

    Args:
        since: Git tag, date (YYYY-MM-DD), or commit SHA.
        output_file: Optional path to write the release notes to.
        config: Config instance. Required for TARGET_REPO and agent.
        repo_path: Optional explicit repo path to read commits from. When
            empty, falls back to ``config.target_repo``. ``release_notes``
            runs standalone (not inside the polling loop) so it has no
            card to label-route against; multi-repo callers must pass the
            target repo explicitly.

    Returns:
        The generated release notes text, or empty string on failure.
    """
    if not since:
        raise ValueError("Usage: release_notes(since, [output_file], [config])\n"
                         "  since: git tag, date (YYYY-MM-DD), or commit SHA")

    if config is None:
        from sortafit.config import load_config
        config = load_config()

    target_repo = repo_path or config.target_repo
    agent = config.runner_release_notes_agent or config.claude_agent

    log_info(f"Generating release notes since: {since}")

    # Get commit log
    try:
        result = subprocess.run(
            ["git", "-C", target_repo, "log",
             f"{since}..HEAD", "--pretty=format:%H|%s", "--no-merges"],
            capture_output=True, text=True, encoding="utf-8",
            timeout=GIT_LOG_TIMEOUT_SECONDS,
        )
        git_log = result.stdout.strip()
    except subprocess.TimeoutExpired:
        log_error(f"git log timed out after {GIT_LOG_TIMEOUT_SECONDS}s in {target_repo}")
        git_log = ""
    except Exception:
        git_log = ""

    if not git_log:
        log_warn(f"No commits found since {since}")
        return ""

    # Build commit list for the prompt
    commit_list = ""
    for line in git_log.splitlines():
        if not line.strip():
            continue
        parts = line.split("|", 1)
        if len(parts) < 2:
            continue
        sha, subject = parts
        commit_list += f"\n- {sha[:8]}: {subject}"

    prompt = (
        f"Generate user-friendly release notes from these commits. "
        f"Group into: New Features, Improvements, Bug Fixes, Breaking Changes. "
        f"Omit empty sections. Write for end users, not developers. Be concise.\n\n"
        f"## Commits since {since}\n"
        f"{commit_list}\n\n"
        f"Output the release notes in markdown format."
    )

    prompt_file = _temp_path(".prompt.md")
    result_file = _temp_path(".result.md")

    try:
        prompt_file.write_text(prompt, encoding="utf-8")

        rc = run_claude(
            prompt_file, result_file, target_repo, agent,
            api_key=config.anthropic_api_key,
            timeout_seconds=claude_timeout_seconds(config),
            disallowed_tools=list(READ_ONLY_DISALLOWED_TOOLS),
        )

        if rc != 0:
            log_error("Claude failed to generate release notes")
            return ""

        notes = result_file.read_text(encoding="utf-8") if result_file.exists() else ""
    finally:
        prompt_file.unlink(missing_ok=True)
        result_file.unlink(missing_ok=True)

    if notes:
        print(notes)

        if output_file:
            Path(output_file).write_text(notes, encoding="utf-8")
            log_info(f"Written to {output_file}")

    return notes
