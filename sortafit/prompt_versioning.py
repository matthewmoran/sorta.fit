"""Sorta.Fit prompt versioning — snapshot, list, and rollback prompt templates.

Stores versioned copies of prompt templates in .sorta/prompt-versions/{runner_name}/
with a per-runner manifest.json tracking timestamps, content hashes, and metadata.
Automatic snapshots are controlled by ``PROMPT_VERSIONING`` (``Config.prompt_versioning``).
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from sortafit.config import Config
from sortafit.events import log_event
from sortafit.utils import log_info, log_warn

_SAFE_NAME = re.compile(r"^[a-zA-Z0-9_-]+$")

# Team prompt overrides written by ``cloud_config_sync`` (relative to
# ``sorta_root``). When ``<dir>/<runner>.md`` exists it wins over the
# bundled ``prompts/<runner>.md`` at runtime (see
# ``BaseRunner._resolve_prompt_path``).
_TEAM_PROMPTS_DIR = Path(".sorta") / "team-prompts"


def _validate_name(value: str, label: str) -> None:
    """Validate that a name contains only safe filesystem characters."""
    if not _SAFE_NAME.match(value):
        raise ValueError(f"Invalid {label}: {value!r}")


def _versions_dir(sorta_root: str, runner_name: str) -> Path:
    """Return the version storage directory for a runner."""
    _validate_name(runner_name, "runner name")
    return Path(sorta_root) / ".sorta" / "prompt-versions" / runner_name


def _load_manifest(versions_dir: Path) -> list[dict]:
    """Read manifest.json from a runner's version directory.

    Returns an empty list if the file is missing, empty, or corrupt.
    """
    manifest_path = versions_dir / "manifest.json"
    if not manifest_path.exists():
        return []
    try:
        text = manifest_path.read_text(encoding="utf-8").strip()
        if not text:
            return []
        data = json.loads(text)
        if not isinstance(data, list):
            return []
        return data
    except (json.JSONDecodeError, OSError):
        return []


def _save_manifest(versions_dir: Path, entries: list[dict]) -> None:
    """Write manifest.json to the runner's version directory.

    Uses write-to-temp + rename for crash safety.
    """
    manifest_path = versions_dir / "manifest.json"
    fd, tmp_path = tempfile.mkstemp(dir=str(versions_dir), suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(entries, f, indent=2)
        os.replace(tmp_path, str(manifest_path))
    except BaseException:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def _team_override_path(sorta_root: str, runner_name: str) -> Path:
    """Return the team prompt override path for a runner (may not exist)."""
    _validate_name(runner_name, "runner name")
    return Path(sorta_root) / _TEAM_PROMPTS_DIR / f"{runner_name}.md"


def _is_within(path: Path, directory: Path) -> bool:
    """True when ``path`` resolves inside ``directory``."""
    try:
        path.resolve().relative_to(directory.resolve())
        return True
    except (ValueError, OSError):
        return False


def _content_hash(content: str) -> str:
    """Return the SHA-256 hex digest of the content."""
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def snapshot_prompt(
    sorta_root: str,
    runner_name: str,
    template_path: Path,
    config: Config,
    force: bool = False,
) -> bool:
    """Snapshot a prompt template if its content has changed.

    Compares the current template content hash against the latest stored version.
    If changed (or no prior version exists), creates a timestamped copy and updates
    the manifest.

    Args:
        sorta_root: Path to the sorta.fit root directory.
        runner_name: Name of the runner (e.g., "refine", "code").
        template_path: Path to the prompt template file.
        config: Config instance for event logging.
        force: Snapshot even when ``config.prompt_versioning`` is off. Used by
            ``rollback_prompt`` so the overwritten version is always kept.

    Returns:
        True if a new snapshot was created, False otherwise.
    """
    if not force and not getattr(config, "prompt_versioning", True):
        return False

    if not template_path.exists():
        return False

    content = template_path.read_text(encoding="utf-8")
    content_sha = _content_hash(content)

    vdir = _versions_dir(sorta_root, runner_name)
    vdir.mkdir(parents=True, exist_ok=True)

    manifest = _load_manifest(vdir)

    if manifest and manifest[-1].get("hash") == content_sha:
        return False

    timestamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")

    # Ensure unique timestamp if multiple snapshots occur within the same second
    existing_timestamps = {e.get("timestamp") for e in manifest}
    if timestamp in existing_timestamps:
        counter = 1
        while f"{timestamp}-{counter}" in existing_timestamps:
            counter += 1
        timestamp = f"{timestamp}-{counter}"

    snapshot_path = vdir / f"{timestamp}.md"
    snapshot_path.write_text(content, encoding="utf-8")

    entry = {
        "timestamp": timestamp,
        "hash": content_sha,
        "size": len(content.encode("utf-8")),
        "source_path": str(template_path),
    }
    manifest.append(entry)
    _save_manifest(vdir, manifest)

    log_event(
        "prompt_snapshot", config,
        runner_name=runner_name,
        hash=content_sha,
        version=timestamp,
    )
    log_info(f"Prompt snapshot created for {runner_name}: {timestamp}")

    return True


def list_versions(sorta_root: str, runner_name: str) -> list[dict]:
    """List all stored versions for a runner, newest first.

    Args:
        sorta_root: Path to the sorta.fit root directory.
        runner_name: Name of the runner.

    Returns:
        List of manifest entries sorted by timestamp descending.
    """
    vdir = _versions_dir(sorta_root, runner_name)
    manifest = _load_manifest(vdir)
    return sorted(manifest, key=lambda e: e.get("timestamp", ""), reverse=True)


def rollback_prompt(
    sorta_root: str,
    runner_name: str,
    version_timestamp: str,
    config: Config,
) -> dict:
    """Restore a previous prompt version.

    Creates a backup snapshot of the current prompt before overwriting, so
    the overwritten version is never lost. The version is restored into
    ``prompts/<runner>.md`` (or the stored ``source_path`` when it lies
    inside ``prompts/``). Refuses while a team prompt override
    (``.sorta/team-prompts/<runner>.md``) is active, because the override
    wins at runtime and is owned by team config sync.

    Args:
        sorta_root: Path to the sorta.fit root directory.
        runner_name: Name of the runner.
        version_timestamp: Timestamp of the version to restore (YYYYMMDD-HHMMSS).
        config: Config instance for event logging.

    Returns:
        Metadata dict of the restored version.

    Raises:
        ValueError: If the runner name or version timestamp is invalid,
            the runner has no versions, the version doesn't exist, or a
            team prompt override is active for the runner.
    """
    _validate_name(version_timestamp, "version timestamp")
    vdir = _versions_dir(sorta_root, runner_name)
    manifest = _load_manifest(vdir)

    if not manifest:
        raise ValueError(f"No versions found for runner '{runner_name}'")

    target_entry = None
    for entry in manifest:
        if entry.get("timestamp") == version_timestamp:
            target_entry = entry
            break

    if target_entry is None:
        raise ValueError(
            f"No version '{version_timestamp}' found for runner '{runner_name}'"
        )

    snapshot_path = vdir / f"{version_timestamp}.md"
    if not snapshot_path.exists():
        raise ValueError(
            f"Snapshot file missing for version '{version_timestamp}' of runner '{runner_name}'"
        )

    # Rollback restores into the bundled prompts/ directory. While a team
    # override exists it is what the runners actually load, so writing
    # prompts/<runner>.md would change nothing; and the override itself is
    # owned by team config sync (rewritten on every sync), so writing there
    # would be silently reverted. Refuse rather than report a no-op success.
    override_path = _team_override_path(sorta_root, runner_name)
    if override_path.is_file():
        raise ValueError(
            f"Cannot roll back '{runner_name}': a team prompt override is active at "
            f"{override_path} and takes precedence over prompts/{runner_name}.md at "
            f"runtime. It is managed by team config sync (TEAM_CONFIG_ENABLED) and is "
            f"rewritten on every sync. Change the prompt on the team server instead, "
            f"or remove the override (drop it from the team config so the next sync "
            f"deletes it, or delete the file if team config sync is off) and retry."
        )

    target_content = snapshot_path.read_text(encoding="utf-8")

    stored_source = target_entry.get("source_path", "")
    default_path = Path(sorta_root) / "prompts" / f"{runner_name}.md"
    prompts_dir = Path(sorta_root).resolve() / "prompts"
    team_dir = Path(sorta_root) / _TEAM_PROMPTS_DIR
    if stored_source and Path(stored_source).is_absolute():
        candidate = Path(stored_source)
        if _is_within(candidate, prompts_dir):
            template_path = candidate.resolve()
        elif _is_within(candidate, team_dir):
            # Snapshot was taken while a team override was active; the
            # override is gone now, so the runtime resolves the bundled
            # prompt -- restore there.
            template_path = default_path
        else:
            log_warn(
                f"Stored source_path {stored_source!r} is outside prompts dir; using default"
            )
            template_path = default_path
    else:
        template_path = default_path

    if template_path.exists():
        snapshot_prompt(sorta_root, runner_name, template_path, config, force=True)

    template_path.write_text(target_content, encoding="utf-8")

    log_event(
        "prompt_rollback", config,
        runner_name=runner_name,
        version=version_timestamp,
    )
    log_info(f"Prompt rolled back for {runner_name} to version {version_timestamp}")

    return target_entry


def get_version_content(sorta_root: str, runner_name: str, version_timestamp: str) -> str:
    """Read the content of a specific prompt version.

    Args:
        sorta_root: Path to the sorta.fit root directory.
        runner_name: Name of the runner.
        version_timestamp: Timestamp of the version to read.

    Returns:
        The prompt content as a string.

    Raises:
        ValueError: If the runner name or version timestamp is invalid,
            or the version doesn't exist.
    """
    _validate_name(version_timestamp, "version timestamp")
    vdir = _versions_dir(sorta_root, runner_name)
    snapshot_path = vdir / f"{version_timestamp}.md"

    if not snapshot_path.exists():
        raise ValueError(
            f"No version '{version_timestamp}' found for runner '{runner_name}'"
        )

    return snapshot_path.read_text(encoding="utf-8")
