"""Sorta.Fit shared runner library — port of core/runner-lib.sh"""
import json
import os
import re
import shutil
import subprocess
import threading
import time
from datetime import datetime, timezone
from fnmatch import fnmatch
from pathlib import Path

from sortafit.adapters.base import is_bot_comment
from sortafit.claude import get_last_usage, run_claude
from sortafit.config import Config
from sortafit.conflict import parse_files_line
from sortafit.events import log_event
from sortafit.pricing import estimate_cost, format_cost, is_byok_active
from sortafit.utils import find_gh, log_error, log_info, log_warn


class WorktreeSetupError(Exception):
    """A worktree setup step failed in a way that should fail the card.

    Carries an operator-facing, actionable message (``str(exc)``) that runners
    post as a card comment instead of a misleading generic error.
    """


class SetupCommandError(WorktreeSetupError):
    """The dependency setup command (``SETUP_CMD`` or the default npm install)
    exited non-zero. Distinct from a worktree-creation failure so the runner
    can explain that the toolchain, not git, is the problem.
    """


class BranchSyncError(WorktreeSetupError):
    """The card branch could not be brought up to date with ``origin/<branch>``.

    Raised when someone else pushed to the PR branch and merging their
    commits into the local branch conflicts. The merge is aborted and the
    worktree removed; ``str(exc)`` tells the operator what to resolve. Left
    alone, the runner's push would be rejected as non-fast-forward every
    cycle (re-running Claude each time).
    """


# Default Claude wall-clock timeout when Config has no (valid)
# ``claude_timeout_minutes``.
DEFAULT_CLAUDE_TIMEOUT_MINUTES = 60


def claude_timeout_seconds(config) -> float | None:
    """Claude run timeout in seconds from ``config.claude_timeout_minutes``.

    ``CLAUDE_TIMEOUT_MINUTES`` (default 60); ``0`` or negative means no
    limit (``None``). A missing field, missing config or unparseable value
    falls back to the 60-minute default so a stuck CLI can never hold
    ``.automation.lock`` forever.
    """
    raw = getattr(config, "claude_timeout_minutes", DEFAULT_CLAUDE_TIMEOUT_MINUTES)
    try:
        minutes = float(raw)
    except (TypeError, ValueError):
        minutes = float(DEFAULT_CLAUDE_TIMEOUT_MINUTES)
    if minutes <= 0:
        return None
    return minutes * 60


# Comment marker appended to every deterministic-failure card comment. The
# runners look for it (with no newer human ``---`` reply) to avoid re-running a
# card whose failure will repeat identically on the next cycle.
DETERMINISTIC_BLOCK_MARKER = (
    "blocked — deterministic failure, awaiting human input"
)


def _user_settings_path() -> Path:
    """Path to the user-level Claude settings file.

    Factored out so tests can point the write-permission precheck away from the
    developer's real ``~/.claude`` without monkeypatching ``Path.home``.
    """
    return Path.home() / ".claude" / "settings.json"


def _read_allow_list(path: Path) -> list[str]:
    """Return the ``permissions.allow`` entries from a Claude settings file.

    Returns an empty list if the file is missing, unreadable, not JSON, or
    lacks a ``permissions.allow`` array.
    """
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except Exception:
        return []
    if not isinstance(data, dict):
        return []
    perms = data.get("permissions")
    if not isinstance(perms, dict):
        return []
    allow = perms.get("allow")
    if not isinstance(allow, list):
        return []
    return [entry for entry in allow if isinstance(entry, str)]


def _grants_from_allow(allow: list[str]) -> tuple[bool, bool]:
    """Return ``(grants_write, grants_edit)`` for one allow-list.

    An entry grants a tool when its tool name (the token before any ``(``)
    matches. ``Write(*)``, a bare ``Write``, and ``MultiEdit(...)`` all count.
    """
    grants_write = False
    grants_edit = False
    for entry in allow:
        tool = entry.split("(", 1)[0].strip()
        if tool == "Write":
            grants_write = True
        elif tool in ("Edit", "MultiEdit"):
            grants_edit = True
    return grants_write, grants_edit


def missing_write_permissions(repo_root: str, config: Config) -> list[str]:
    """Return which write tools (``Write``/``Edit``) no settings source grants.

    Checks the settings sources a headless ``claude -p`` run in the worktree
    would merge: the target repo's ``.claude/settings.local.json`` and
    ``.claude/settings.json`` (the local file is copied into the worktree by
    ``setup_worktree``) plus the user-level ``~/.claude/settings.json``. A tool
    granted by *any* source is considered granted.

    Returns ``[]`` when the precheck is disabled
    (``config.permission_precheck`` is False) or when both tools are granted.
    """
    if not getattr(config, "permission_precheck", True):
        return []

    candidates = [
        Path(repo_root) / ".claude" / "settings.local.json",
        Path(repo_root) / ".claude" / "settings.json",
        _user_settings_path(),
    ]
    grants_write = False
    grants_edit = False
    for path in candidates:
        w, e = _grants_from_allow(_read_allow_list(path))
        grants_write = grants_write or w
        grants_edit = grants_edit or e

    missing = []
    if not grants_write:
        missing.append("Write")
    if not grants_edit:
        missing.append("Edit")
    return missing


def write_permission_error_message(repo_root: str, missing: list[str]) -> str:
    """Build the actionable card comment for a missing-write-permission block."""
    tools = "/".join(missing)
    return (
        f"Sorta.Fit: Claude Code has no {tools} permission for {repo_root} in "
        f"headless mode, so it cannot create or modify files and the card would "
        f"produce zero commits. Under `claude -p` there is no interactive "
        f"approver — tools absent from the settings allow-list are "
        f"auto-denied.\n\n"
        f"Fix: add Write/Edit to {repo_root}/.claude/settings.local.json, e.g.\n"
        f'  {{ "permissions": {{ "allow": ["Write(*)", "Edit(*)", "Bash(git *)", "Bash(npm *)"] }} }}\n'
        f"then reply on the card with a line starting with `---` to retry. Or "
        f"set PERMISSION_PRECHECK=false in .env to bypass this check.\n\n"
        f"({DETERMINISTIC_BLOCK_MARKER})"
    )


# A comment block in an adapter-formatted thread starts with a bare ``---``
# line followed by ``Author:`` (see the adapters' ``get_card_comments``).
_COMMENT_BOUNDARY_RE = re.compile(r"(?m)^---[ \t]*\r?\n(?=Author: )")


def _split_comment_bodies(thread: str) -> list[str]:
    """Split an adapter-formatted comment thread into bodies, oldest first.

    Strips each block's ``Author:`` / ``Date:`` header. Text without that
    framing comes back as a single body.
    """
    pieces = _COMMENT_BOUNDARY_RE.split(thread)
    if len(pieces) == 1:
        return [thread]
    bodies: list[str] = []
    for i, piece in enumerate(pieces):
        lines = piece.split("\n")
        idx = 0
        if i > 0:
            if lines and lines[0].startswith("Author: "):
                idx = 1
            if idx < len(lines) and lines[idx].startswith("Date: "):
                idx += 1
        body = "\n".join(lines[idx:]).strip("\r\n")
        if i == 0 and not body.strip():
            continue
        bodies.append(body)
    return bodies


def _has_user_commentary(body: str) -> bool:
    """True when ``body`` holds a ``---`` user-commentary line (CLAUDE.md)."""
    for line in body.splitlines():
        stripped = line.strip()
        if stripped.startswith("---") and stripped.strip("-").strip():
            return True
    return body.lstrip().startswith("---")


def is_deterministically_blocked(comments: str | None) -> bool:
    """True when the last deterministic-block marker has no newer human reply.

    The runners post ``DETERMINISTIC_BLOCK_MARKER`` when a card fails for a
    reason that will repeat identically (missing write permission, setup
    command failure, or the model stalling with no progress). On the next cycle
    they call this to avoid burning tokens re-running the same failure.

    The thread is parsed per comment (adapters frame each comment with a bare
    ``---`` line + ``Author:``/``Date:`` header, so a raw "line starts with
    ``---``" test would treat *every* later comment as a reply). The card is
    un-blocked only by a later comment that is not one of Sorta's own
    (``is_bot_comment``) and carries a ``---`` user-commentary line -- the
    human-reply convention from CLAUDE.md. Unframed text is treated as one
    comment: a ``---`` line with text after the marker un-blocks it.
    """
    if not comments or not isinstance(comments, str):
        return False
    if DETERMINISTIC_BLOCK_MARKER not in comments:
        return False
    bodies = _split_comment_bodies(comments)
    marker_idx = max(
        i for i, body in enumerate(bodies) if DETERMINISTIC_BLOCK_MARKER in body
    )
    # Same comment (unframed text): lines after the marker.
    marker_body = bodies[marker_idx]
    tail = marker_body[marker_body.rfind(DETERMINISTIC_BLOCK_MARKER):]
    for line in tail.splitlines()[1:]:
        stripped = line.strip()
        if stripped.startswith("---") and stripped.strip("-").strip():
            return False
    for body in bodies[marker_idx + 1:]:
        if is_bot_comment(body):
            continue
        if _has_user_commentary(body):
            return False
    return True


def _ensure_worktrees_ignored(repo_root: str, worktree_dir: str) -> None:
    """Add the worktree base to the target repo's ``.git/info/exclude``.

    With worktrees relocated under the target repo (so Claude runs from the
    target, not sorta.fit), the ``.worktrees/`` directory sits inside the main
    working tree and would otherwise show up as untracked content — polluting
    ``git status`` and risking an accidental ``git add``. Excluding it locally
    (never touching the committed ``.gitignore``) keeps the target clean.

    Best-effort: any failure is swallowed. No-op when the worktree base is not
    inside ``repo_root`` (e.g. the legacy sorta_root location or a test path).
    """
    try:
        rel = os.path.relpath(worktree_dir, repo_root)
    except (ValueError, TypeError):
        return
    if rel.startswith("..") or os.path.isabs(rel):
        return
    top = rel.replace("\\", "/").split("/", 1)[0]
    if not top or top == ".":
        return
    entry = f"/{top}/"
    exclude_path = Path(repo_root) / ".git" / "info" / "exclude"
    try:
        existing = (
            exclude_path.read_text(encoding="utf-8")
            if exclude_path.exists() else ""
        )
        lines = {ln.strip() for ln in existing.splitlines()}
        if entry in lines or top in lines or f"{top}/" in lines:
            return
        exclude_path.parent.mkdir(parents=True, exist_ok=True)
        prefix = "" if (not existing or existing.endswith("\n")) else "\n"
        with open(exclude_path, "a", encoding="utf-8") as f:
            f.write(f"{prefix}# Added by Sorta.Fit — card worktrees\n{entry}\n")
    except Exception:
        return


def _run_setup_command(card_worktree: str, config: Config) -> None:
    """Install dependencies in a freshly-created worktree.

    Behaviour:
      * ``SETUP_CMD`` set   -> run it (shell) in the worktree; a non-zero exit
        raises ``SetupCommandError``.
      * ``SETUP_CMD`` unset, no root ``package.json`` -> skip cleanly (info
        log). Pure-Python / non-npm targets are not treated as failures.
      * ``SETUP_CMD`` unset, root ``package.json`` present -> ``npm ci`` then a
        ``npm install`` fallback; if both fail, raise ``SetupCommandError``
        (the total failure is no longer swallowed with ``|| true``).

    ``shell=True`` is required on Windows where ``npm`` resolves to ``npm.cmd``.
    """
    setup_cmd = (getattr(config, "setup_cmd", "") or "").strip()

    if setup_cmd:
        log_info(f"Running setup command: {setup_cmd}")
        try:
            result = subprocess.run(
                setup_cmd, cwd=card_worktree, shell=True,
                capture_output=True, text=True, encoding="utf-8",
            )
        except Exception as exc:
            raise SetupCommandError(
                f"Setup command could not be run ({setup_cmd!r}): {exc}"
            ) from exc
        if result.returncode != 0:
            detail = (result.stderr or result.stdout or "").strip()
            raise SetupCommandError(
                f"Setup command failed (exit {result.returncode}): {setup_cmd}\n"
                f"{detail[:800]}"
            )
        return

    if not os.path.isfile(os.path.join(card_worktree, "package.json")):
        log_info(
            "No root package.json and no SETUP_CMD set — skipping dependency "
            "install."
        )
        return

    log_info("Installing dependencies (npm ci)...")
    result = subprocess.run(
        "npm ci --silent", cwd=card_worktree, shell=True,
        capture_output=True, text=True, encoding="utf-8",
    )
    if result.returncode == 0:
        return

    log_info("npm ci failed, trying npm install...")
    result = subprocess.run(
        "npm install --silent", cwd=card_worktree, shell=True,
        capture_output=True, text=True, encoding="utf-8",
    )
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        raise SetupCommandError(
            "Dependency install failed: both `npm ci` and `npm install` "
            f"returned non-zero in {card_worktree}. Set SETUP_CMD in .env to "
            "control how this target installs dependencies (e.g. when the JS "
            "project is not at the repo root), or fix package.json.\n"
            f"{detail[:800]}"
        )


# Git updates refs non-atomically across processes' worth of callers: two
# ``git fetch`` runs against the same repository at once make all but one
# fail with "incorrect old value provided" when the remote ref moved. Worker
# threads in parallel card processing share one repository, so serialize
# ref-updating git commands per repository.
_REPO_GIT_LOCKS: dict[str, threading.Lock] = {}
_REPO_GIT_LOCKS_GUARD = threading.Lock()


def repo_git_lock(repo_root: str) -> threading.Lock:
    """Return the lock that serializes ref-updating git commands for a repo."""
    key = os.path.normcase(os.path.realpath(os.path.abspath(repo_root)))
    with _REPO_GIT_LOCKS_GUARD:
        lock = _REPO_GIT_LOCKS.get(key)
        if lock is None:
            lock = _REPO_GIT_LOCKS[key] = threading.Lock()
        return lock


def fetch_base_branch(
    repo_root: str, branch: str, timeout: float = 300,
) -> subprocess.CompletedProcess:
    """``git -C <repo_root> fetch origin <branch>``, serialized per repository.

    Returns the CompletedProcess; a timeout is reported as returncode 1 with
    the reason in stderr so callers handle it like any failed fetch.
    """
    with repo_git_lock(repo_root):
        try:
            return subprocess.run(
                ["git", "-C", repo_root, "fetch", "origin", branch],
                capture_output=True, text=True, encoding="utf-8", timeout=timeout,
            )
        except subprocess.TimeoutExpired:
            return subprocess.CompletedProcess(
                ["git", "-C", repo_root, "fetch", "origin", branch], 1, "",
                f"git fetch timed out after {timeout:.0f}s",
            )


_DRY_RUN_LOG_LOCK = threading.Lock()


def dry_run_log(
    config: Config,
    runner_name: str,
    card_key: str,
    action: str,
    **details: str,
) -> None:
    """Log a suppressed action to the dry-run report file.

    Standalone function for use by runners and other shared code.
    """
    entry = {
        "timestamp": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "runner": runner_name,
        "card_key": card_key,
        "action": action,
        "details": {k: str(v) for k, v in details.items()},
    }
    try:
        report_dir = Path(config.sorta_root) / ".sorta"
        report_dir.mkdir(parents=True, exist_ok=True)
        line = json.dumps(entry) + "\n"
        # Parallel workers append concurrently; unlocked appends lose lines
        # on Windows.
        with _DRY_RUN_LOG_LOCK:
            with open(report_dir / "dry-run-report.jsonl", "a", encoding="utf-8") as f:
                f.write(line)
    except Exception:
        pass


def resolve_chain_base(
    issue_key: str,
    adapter,
    config: Config,
    repo_root: str,
    repo_label: str = "",
) -> str | None:
    """Resolve and fetch a dependency branch for chaining.

    When dependency chaining is enabled and all of a card's blocking
    dependencies have open PRs, resolves the dependency branch, fetches it
    from remote, and posts a comment on the card.

    ``repo_root`` and ``repo_label`` scope the lookup to the per-card
    resolved repo so dependency PRs from another repo's branches are
    never picked up. ``repo_label`` is empty for legacy single-repo
    deployments; multi-repo callers pass the registry key so the dep
    resolver searches for ``claude/{repo_label}/{dep_key}-`` branches
    instead of the legacy ``claude/{dep_key}-`` pattern.

    Returns the dependency branch name on success, None if no chaining
    should occur. Callers derive base_ref, effective_base, and pr_base
    from the returned branch name.
    """
    from sortafit.deps import resolve_dependency_branch

    dep_branch = resolve_dependency_branch(
        issue_key, adapter, config,
        repo_root=repo_root, repo_label=repo_label,
    )
    if not dep_branch:
        return None

    result = subprocess.run(
        ["git", "-C", repo_root, "fetch", "origin", dep_branch],
        capture_output=True, text=True,
    )
    if result.returncode != 0:
        log_warn(
            f"Could not fetch dependency branch {dep_branch}. "
            f"Falling back to {config.git_base_branch}."
        )
        return None

    try:
        existing_comments = adapter.get_card_comments(issue_key)
    except Exception:
        existing_comments = ""
    if "dependency chain active" not in existing_comments:
        if config.dry_run:
            log_info(f"[DRY-RUN] Would post chain comment on {issue_key}")
            dry_run_log(config, "runner_lib", issue_key, "add_comment",
                        comment=f"dependency chain active for {dep_branch}")
        else:
            try:
                adapter.add_comment(
                    issue_key,
                    f"Sorta.Fit: branched off {dep_branch} \u2014 dependency chain active",
                )
            except Exception:
                pass

    return dep_branch


_REPO_LABEL_PREFIX = "repo:"


def resolve_repo_label_and_path(
    issue_key: str,
    adapter,
    config: Config,
) -> tuple[str, str]:
    """Resolve which target repo a card belongs to, returning ``(label, path)``.

    ``label`` is the registry key (e.g. ``"frontend"``) the card resolved
    to and is used to disambiguate worktree directories and branch names
    in multi-repo mode. ``path`` is the absolute repo path. When the
    registry is empty (single-repo mode: no ``TARGET_REPOS`` configured)
    the label is ``""`` and the
    path is ``config.target_repo`` so callers can keep the legacy
    single-repo branch/path conventions.

    See ``resolve_repo_for_card`` for the full fallback chain; this
    helper applies the same rules and exposes the resolved label so
    callers can build paths like
    ``{sorta_root}/.worktrees/{label}/{ISSUE_KEY}`` and branches like
    ``claude/{label}/{ISSUE_KEY}-{slug}``.
    """
    registry = getattr(config, "target_repos", {}) or {}
    if not registry:
        return "", config.target_repo

    default_key = (getattr(config, "default_repo", "") or "").strip()

    try:
        labels = adapter.get_card_labels(issue_key) or []
    except Exception as exc:
        log_warn(
            f"Failed to fetch labels for {issue_key} ({exc}); "
            f"falling back to default repo."
        )
        labels = []

    repo_keys: list[str] = []
    for label in labels:
        if not isinstance(label, str):
            continue
        lowered = label.lower()
        if lowered.startswith(_REPO_LABEL_PREFIX):
            key = label[len(_REPO_LABEL_PREFIX):].strip()
            if key:
                repo_keys.append(key)

    if len(repo_keys) > 1:
        log_warn(
            f"{issue_key} has multiple repo: labels ({', '.join(repo_keys)}); "
            f"using the first match."
        )

    # Map lower-cased keys back to the canonical (case-preserved) label so
    # downstream branch / path segments match what the operator typed in
    # ``TARGET_REPOS``.
    registry_lookup = {key.lower(): (key, path) for key, path in registry.items()}

    if repo_keys:
        first_key = repo_keys[0]
        match = registry_lookup.get(first_key.lower())
        if match:
            return match
        log_warn(
            f"{issue_key} references unknown repo key '{first_key}'; "
            f"falling back to default repo."
        )

    if default_key:
        match = registry_lookup.get(default_key.lower())
        if match:
            return match
        log_warn(
            f"default_repo '{default_key}' is not present in target_repos "
            f"registry; falling back to config.target_repo."
        )

    return "", config.target_repo


def resolve_repo_for_card(
    issue_key: str,
    adapter,
    config: Config,
) -> str:
    """Resolve which target repo a card belongs to.

    Honours the multi-repo registry introduced by TEAM-1
    (``config.target_repos``) by reading the card's labels through the
    adapter and matching any ``repo:<key>`` label against the registry.

    Falls back to ``config.target_repo`` (single-repo mode) when:
      * the registry is empty (no ``TARGET_REPOS`` configured);
      * the card has no ``repo:`` label and ``default_repo`` is unset or
        not present in the registry;
      * the ``repo:`` label points at an unknown registry key (logs a
        warning);
      * the adapter raises while fetching labels (logs a warning so the
        outage is visible).

    Multiple ``repo:`` labels resolve to the first match in label order
    and emit a warning. Matching is case-insensitive on both the
    ``repo:`` prefix and the key, so ``repo:Frontend`` and
    ``repo:frontend`` both route to the ``frontend`` registry entry.

    Use ``resolve_repo_label_and_path`` when the caller also needs the
    matched registry label (e.g. to segment worktree paths or branch
    names per repo).
    """
    return resolve_repo_label_and_path(issue_key, adapter, config)[1]


def runner_transition(
    issue_key: str,
    target_status: str,
    verb: str,
    config: Config,
    adapter,
) -> None:
    """Transition a card to a target status. Port of runner_transition().

    Passes ``target_status`` through to ``adapter.transition`` so adapters
    whose transition IDs are workflow-specific (Jira) can pick the
    transition that actually reaches the target. Adapter writes raise on
    failure; the error is logged, recorded as a ``card_transition_failed``
    event and re-raised so the runner fails the card -- it is never
    reported as "moved to ...".
    """
    if not target_status:
        log_info(f"Done: {issue_key} {verb} (no transition configured)")
        log_event("card_transitioned", config, card_key=issue_key, target_status="", transition_configured="false")
        return

    safe_status = re.sub(r"[^a-zA-Z0-9_]", "_", target_status)
    transition_var = f"TRANSITION_TO_{safe_status}"
    transition_id = config.adapter_transitions.get(transition_var, "")

    if config.dry_run:
        log_info(f"[DRY-RUN] Would transition {issue_key} to {target_status} ({verb})")
        dry_run_log(config, "runner_lib", issue_key, "transition",
                    target_status=target_status, verb=verb,
                    transition_id=transition_id)
        log_event("card_transitioned", config, card_key=issue_key,
                  target_status=target_status,
                  transition_configured="true" if transition_id else "false")
        return

    if transition_id:
        try:
            adapter.transition(issue_key, transition_id, target_status=target_status)
        except Exception as exc:
            log_error(
                f"Could not move {issue_key} to {target_status} "
                f"(transition {transition_id}): {exc}"
            )
            log_event("card_transition_failed", config, card_key=issue_key,
                      target_status=target_status, error=str(exc)[:500])
            raise
        log_info(f"Done: {issue_key} {verb} and moved to {target_status}")
        log_event("card_transitioned", config, card_key=issue_key, target_status=target_status, transition_configured="true")
    else:
        log_warn(f"No transition mapping found for status {target_status} — card {verb} but not moved. Add {transition_var} to your adapter config.")
        log_event("card_transitioned", config, card_key=issue_key, target_status=target_status, transition_configured="false")


def _remote_branch_exists(git_dir: str, branch_name: str) -> bool:
    """True when ``refs/remotes/origin/<branch_name>`` exists in ``git_dir``."""
    result = subprocess.run(
        ["git", "-C", git_dir, "rev-parse", "--verify", "--quiet",
         f"refs/remotes/origin/{branch_name}"],
        capture_output=True, text=True, encoding="utf-8",
    )
    return result.returncode == 0


def _fetch_remote_branch(repo_root: str, branch_name: str) -> bool:
    """Fetch ``origin/<branch_name>``; True when it exists on the remote.

    A missing remote branch makes ``git fetch`` exit non-zero ("couldn't
    find remote ref"), which simply means there is nothing to continue from.
    """
    result = subprocess.run(
        ["git", "-C", repo_root, "fetch", "origin", branch_name],
        capture_output=True, text=True, encoding="utf-8",
    )
    if result.returncode != 0:
        return False
    return _remote_branch_exists(repo_root, branch_name)


def _sync_remote_branch(
    issue_key: str,
    branch_name: str,
    repo_root: str,
    card_worktree: str,
) -> None:
    """Merge ``origin/<branch_name>`` into the worktree's branch, if it exists.

    The local ``claude/...`` branch is reused across cycles, but a teammate
    (or another Sorta machine) may have pushed to the PR branch since. Without
    this, the runner's push is rejected as non-fast-forward and Claude re-runs
    every cycle. Fast-forwards when possible, otherwise creates a merge
    commit (unpushed local commits are kept). Expects ``git fetch origin`` to
    have run.

    Raises:
        BranchSyncError: the merge conflicted. The merge is aborted and the
            worktree removed so the card fails cleanly with an actionable
            message instead of running Claude on a branch that cannot be
            pushed.
    """
    if not _remote_branch_exists(card_worktree, branch_name):
        return
    remote_branch = f"origin/{branch_name}"
    merge = subprocess.run(
        ["git", "-C", card_worktree, "merge", remote_branch, "--no-edit",
         "-m", f"Merge {remote_branch} into {branch_name}"],
        capture_output=True, text=True, encoding="utf-8",
    )
    if merge.returncode == 0:
        if "Already up to date" in (merge.stdout or ""):
            log_info(f"Branch {branch_name} already contains {remote_branch}.")
        else:
            log_info(f"Synced {branch_name} with {remote_branch}.")
        return

    detail = ((merge.stdout or "") + (merge.stderr or "")).strip()
    subprocess.run(
        ["git", "-C", card_worktree, "merge", "--abort"],
        capture_output=True, text=True, encoding="utf-8",
    )
    subprocess.run(
        ["git", "-C", repo_root, "worktree", "remove", card_worktree, "--force"],
        capture_output=True, text=True, encoding="utf-8",
    )
    message = (
        f"Sorta.Fit: the local branch {branch_name} has diverged from "
        f"{remote_branch} and merging the remote commits produced a conflict, "
        f"so the PR branch cannot be updated without losing work. Resolve it "
        f"by hand (merge {remote_branch} into {branch_name} and push, or "
        f"delete the local branch to continue from the remote), then reply on "
        f"the card with a line starting with `---` to retry."
    )
    if detail:
        message += f"\n\n{detail[:800]}"
    log_error(f"Branch sync failed for {issue_key}: {remote_branch} conflicts with {branch_name}.")
    raise BranchSyncError(message)


def setup_worktree(
    issue_key: str,
    branch_name: str,
    repo_root: str,
    worktree_dir: str,
    config: Config,
    base_ref: str | None = None,
) -> str | None:
    """Set up a git worktree for a card. Port of setup_worktree().

    Reuses an existing local branch (rework), or continues from
    ``origin/<branch_name>`` when only the remote has it, or creates the
    branch from ``base_ref`` / ``origin/<GIT_BASE_BRANCH>``. Existing
    branches are first synced with ``origin/<branch_name>`` (other people may
    have pushed to the PR) and then have the base merged in.

    Returns worktree path on success, None on failure.

    Raises:
        BranchSyncError: merging ``origin/<branch_name>`` conflicted (the
            worktree is removed; ``str(exc)`` is an actionable comment).
        SetupCommandError: the dependency setup command failed.
    """
    protected = ["main", "master", "dev", "develop"]
    if branch_name in protected:
        log_error("Branch name matches protected branch. Skipping.")
        return None

    card_worktree = os.path.join(worktree_dir, issue_key)

    # Clean up leftover worktree
    if os.path.isdir(card_worktree):
        log_warn("Cleaning up leftover worktree...")
        result = subprocess.run(
            ["git", "-C", repo_root, "worktree", "remove", card_worktree, "--force"],
            capture_output=True, text=True, encoding="utf-8"
        )
        if result.returncode != 0:
            try:
                shutil.rmtree(card_worktree)
            except Exception:
                log_warn(f"Locked worktree for {issue_key}. Using alternate directory.")
                card_worktree = f"{card_worktree}-{int(time.time())}"

    # Create or reuse branch
    result = subprocess.run(
        ["git", "-C", repo_root, "rev-parse", "--verify", branch_name],
        capture_output=True, text=True, encoding="utf-8"
    )
    effective_base = base_ref or f"origin/{config.git_base_branch}"

    branch_existed = result.returncode == 0
    remote_branch = f"origin/{branch_name}"
    if branch_existed:
        log_info(f"Branch {branch_name} already exists (retry/rework case).")
    elif _fetch_remote_branch(repo_root, branch_name):
        # The PR branch exists on the remote but not locally (opened from
        # another machine, or the local branch was deleted). Continue from
        # it -- starting over from base would produce a push the remote
        # rejects as non-fast-forward.
        log_info(f"Creating branch: {branch_name} from {remote_branch} (exists on the remote)")
        result = subprocess.run(
            ["git", "-C", repo_root, "branch", branch_name, remote_branch],
            capture_output=True, text=True, encoding="utf-8"
        )
        if result.returncode != 0:
            log_error(f"Could not create branch: {result.stderr}")
            return None
        # Treat like a rework so the base branch gets merged in below.
        branch_existed = True
    else:
        log_info(f"Creating branch: {branch_name} from {effective_base}")
        result = subprocess.run(
            ["git", "-C", repo_root, "branch", branch_name, effective_base],
            capture_output=True, text=True, encoding="utf-8"
        )
        if result.returncode != 0:
            log_error(f"Could not create branch: {result.stderr}")
            return None

    # Create worktree. When the worktree base lives inside the target repo
    # (worktrees relocated so Claude runs from the target, not sorta.fit),
    # exclude it locally so it never pollutes the target's git status.
    _ensure_worktrees_ignored(repo_root, worktree_dir)
    os.makedirs(worktree_dir, exist_ok=True)
    subprocess.run(["git", "-C", repo_root, "worktree", "prune"], capture_output=True)
    result = subprocess.run(
        ["git", "-C", repo_root, "worktree", "add", card_worktree, branch_name],
        capture_output=True, text=True, encoding="utf-8"
    )
    if result.returncode != 0:
        log_error(f"Could not create worktree for {issue_key}")
        return None

    # Bring existing branches up to date: first with the remote PR branch
    # (someone may have pushed to it since our last cycle), then with base.
    if branch_existed:
        log_info(f"Merging {effective_base} into {branch_name}...")
        with repo_git_lock(repo_root):
            fetch_result = subprocess.run(
                ["git", "-C", card_worktree, "fetch", "origin"],
                capture_output=True, text=True, encoding="utf-8",
            )
        if fetch_result.returncode != 0:
            log_warn(f"Fetch failed: {fetch_result.stderr}")
        else:
            _sync_remote_branch(
                issue_key, branch_name, repo_root, card_worktree,
            )
            merge_result = subprocess.run(
                ["git", "-C", card_worktree, "merge", effective_base,
                 "--no-edit", "-m", f"Merge {effective_base} into {branch_name}"],
                capture_output=True, text=True, encoding="utf-8",
            )
            if merge_result.returncode != 0:
                log_warn(f"Merge of {effective_base} had conflicts — aborting merge.")
                subprocess.run(
                    ["git", "-C", card_worktree, "merge", "--abort"],
                    capture_output=True, text=True, encoding="utf-8",
                )
            elif "Already up to date" in merge_result.stdout:
                log_info(f"Branch already up to date with {effective_base}.")
            else:
                log_info(f"Merged {effective_base} into {branch_name}.")

    # Copy Claude permissions
    settings_src = os.path.join(repo_root, ".claude", "settings.local.json")
    if os.path.isfile(settings_src):
        settings_dst_dir = os.path.join(card_worktree, ".claude")
        os.makedirs(settings_dst_dir, exist_ok=True)
        shutil.copy2(settings_src, os.path.join(settings_dst_dir, "settings.local.json"))
    else:
        log_warn(
            f"Missing .claude/settings.local.json in {repo_root} — "
            f"Claude Code will rely on other settings sources for permissions "
            f"(see the write-permission precheck)."
        )

    # Copy Claude agents (role definitions like the coder/reviewer agents).
    # Like settings.local.json these are often gitignored / machine-local, so a
    # fresh worktree checkout of the feature branch would not include them —
    # copy the target repo's ``.claude/agents/`` so a configured ``--agent``
    # resolves in the headless run. The target's own agents win; sorta.fit never
    # imposes its own agents on another repo.
    agents_src = os.path.join(repo_root, ".claude", "agents")
    if os.path.isdir(agents_src):
        agents_dst = os.path.join(card_worktree, ".claude", "agents")
        try:
            os.makedirs(os.path.dirname(agents_dst), exist_ok=True)
            shutil.copytree(agents_src, agents_dst, dirs_exist_ok=True)
        except Exception as exc:
            log_warn(f"Could not copy .claude/agents into worktree: {exc}")

    # Install dependencies. A hard failure removes the worktree we just
    # created and raises SetupCommandError so the runner fails the card with an
    # actionable message instead of proceeding with an empty toolchain (which
    # previously surfaced only as a misleading "No commits on branch").
    try:
        _run_setup_command(card_worktree, config)
    except SetupCommandError:
        subprocess.run(
            ["git", "-C", repo_root, "worktree", "remove", card_worktree, "--force"],
            capture_output=True, text=True, encoding="utf-8",
        )
        raise

    return card_worktree


def emit_claude_usage(
    config: Config | None,
    runner_name: str,
    card_key: str = "",
) -> None:
    """Emit a ``claude_usage`` event after a successful Claude run.

    No-ops when BYOK is not active, when ``config`` is None, when usage
    tracking has been gated off (``byok_usage_tracking_enabled`` is
    False), or when the most recent run produced no parseable usage data.
    Token counts and the model name come from
    :func:`sortafit.claude.get_last_usage`; cost comes from
    :func:`sortafit.pricing.estimate_cost`.

    Subscription mode (no ``ANTHROPIC_API_KEY``) is skipped intentionally
    because the per-token rates do not apply to a flat-rate subscription.
    """
    if config is None:
        return
    if not getattr(config, "byok_usage_tracking_enabled", False):
        return
    if not is_byok_active(config):
        return

    usage = get_last_usage()
    if not usage:
        return

    cost = estimate_cost(usage.get("model", ""), usage)
    kwargs = {
        "model": usage.get("model", "unknown"),
        "input_tokens": str(usage.get("input_tokens", 0)),
        "output_tokens": str(usage.get("output_tokens", 0)),
        "cache_creation_tokens": str(usage.get("cache_creation_tokens", 0)),
        "cache_read_tokens": str(usage.get("cache_read_tokens", 0)),
        "cost_usd": format_cost(cost),
    }
    if card_key:
        kwargs["card_key"] = card_key

    log_event(
        "claude_usage",
        config,
        runner_name=runner_name,
        cycle_id=getattr(config, "current_cycle_id", "") or "",
        **kwargs,
    )


def run_claude_safe(
    prompt_file: Path,
    result_file: Path,
    work_dir: str = "",
    agent: str = "",
    config: Config | None = None,
    runner_name: str = "",
    api_key: str = "",
    card_key: str = "",
    *,
    timeout_seconds: float | None = None,
    disallowed_tools: list[str] | None = None,
) -> int:
    """Run Claude with cleanup on failure. Port of run_claude_safe().

    Standalone helper for code outside ``BaseRunner`` (custom runners,
    scripts). Built-in runners go through ``BaseRunner._render_and_run_claude``,
    which renders the prompt (honouring the team-prompt cache) and applies
    the same timeout / BYOK / usage-event handling.

    When BYOK is configured on ``config.anthropic_api_key``, the key is
    forwarded to ``run_claude()``.  An explicit
    ``api_key`` argument takes precedence for callers that need to override.

    ``timeout_seconds`` defaults to ``claude_timeout_seconds(config)``
    (``CLAUDE_TIMEOUT_MINUTES``, 60 by default; 0 disables it).
    ``disallowed_tools`` is passed through as ``--disallowedTools``.

    Returns 0=success, 1=error, 2=rate-limited, 3=non-progress abort.
    """
    start_time = int(time.time())
    if config:
        log_event("claude_started", config, runner_name=runner_name)

    effective_key = api_key or (config.anthropic_api_key if config else "")
    if timeout_seconds is None:
        timeout_seconds = claude_timeout_seconds(config)
    rc = run_claude(
        prompt_file, result_file, work_dir, agent, api_key=effective_key,
        timeout_seconds=timeout_seconds, disallowed_tools=disallowed_tools,
    )

    if config:
        duration = int(time.time()) - start_time
        log_event("claude_completed", config, runner_name=runner_name,
                  duration_s=str(duration), exit_code=str(rc))
        if rc == 0:
            emit_claude_usage(config, runner_name, card_key=card_key)

    if rc != 0:
        prompt_file.unlink(missing_ok=True)
        result_file.unlink(missing_ok=True)

    return rc


def check_diff_size(
    repo_root: str,
    base_ref: str,
    branch_name: str,
    max_files: int,
    max_lines: int,
) -> tuple[int, int]:
    """Measure diff size between base_ref and branch_name.

    Returns (files_changed, lines_changed). When both limits are 0 the
    check is skipped entirely and (0, 0) is returned without running git.
    Binary files (shown as ``-\\t-\\tfilename`` in --numstat output) count
    as 1 file but 0 lines. Returns (-1, -1) if the git command fails.
    """
    if max_files == 0 and max_lines == 0:
        return (0, 0)

    try:
        result = subprocess.run(
            ["git", "-C", repo_root, "diff", "--numstat", f"{base_ref}...{branch_name}"],
            capture_output=True, text=True, encoding="utf-8", timeout=60,
        )
    except Exception as exc:  # noqa: BLE001 -- reported as "could not measure"
        log_warn(f"git diff --numstat could not run: {exc}")
        return (-1, -1)

    if result.returncode != 0:
        log_warn(f"git diff --numstat failed (rc={result.returncode}): {result.stderr.strip()}")
        return (-1, -1)

    files_changed = 0
    lines_changed = 0
    for line in result.stdout.strip().splitlines():
        if not line.strip():
            continue
        parts = line.split("\t")
        files_changed += 1
        if parts[0] != "-":
            lines_changed += int(parts[0]) + int(parts[1])

    return (files_changed, lines_changed)


def enforce_diff_limits(
    repo_root: str,
    base_ref: str,
    branch_name: str,
    config: Config,
    adapter,
    issue_key: str,
    runner_name: str,
) -> bool:
    """Check diff size and reject if limits are exceeded.

    Returns True if limits were exceeded or the diff could not be measured
    (caller should not push). Returns False if within limits or limits are
    disabled. Fails closed: a branch whose size is unknown is not pushed.
    """
    files_changed, lines_changed = check_diff_size(
        repo_root, base_ref, branch_name,
        config.max_diff_files, config.max_diff_lines,
    )

    if files_changed < 0 or lines_changed < 0:
        log_warn(f"Diff size check could not run for {issue_key}; not pushing.")
        adapter.add_comment(
            issue_key,
            f"Sorta.Fit: PR blocked \u2014 the diff size could not be measured "
            f"(git diff {base_ref}...{branch_name} failed), so the branch could "
            f"not be checked against MAX_DIFF_FILES / MAX_DIFF_LINES.",
        )
        return True

    files_exceeded = config.max_diff_files > 0 and files_changed > config.max_diff_files
    lines_exceeded = config.max_diff_lines > 0 and lines_changed > config.max_diff_lines

    if not (files_exceeded or lines_exceeded):
        return False

    parts = []
    if files_exceeded:
        parts.append(f"{files_changed} files changed (limit: {config.max_diff_files})")
    if lines_exceeded:
        parts.append(f"{lines_changed} lines changed (limit: {config.max_diff_lines})")

    adapter.add_comment(
        issue_key,
        f"Sorta.Fit: PR too large \u2014 {', '.join(parts)}. "
        f"Break this card into smaller pieces.",
    )
    log_event(
        "diff_size_exceeded", config,
        runner_name=runner_name,
        card_key=issue_key,
        files_changed=str(files_changed),
        lines_changed=str(lines_changed),
        max_files=str(config.max_diff_files),
        max_lines=str(config.max_diff_lines),
    )
    return True


def predict_modified_files(
    description: str | None,
    comments: str | None,
) -> set[str] | None:
    """Best-effort prediction of which files a card is likely to touch.

    Parses the architect plan's ``## Relevant Files`` section (rendered as
    bullets like ``- path/to/file.py -- ...`` plus the ``- Files: a, b``
    contract line, parsed by ``conflict.parse_files_line``) and the refined
    spec's "Relevant files" Technical Context bullets (often nested with
    backticks).

    Returns a set of POSIX-normalized paths, or ``None`` when no
    recognizable block was found. Callers treat ``None`` as "unknown" and
    serialize the card conservatively against all in-flight work.
    """
    sources: list[str] = []
    if description:
        sources.append(description)
    if comments:
        sources.append(comments)

    if not sources:
        return None

    paths: set[str] = set()
    found_block = False

    # Match a "Relevant Files" section heading. Three forms are accepted:
    #   * markdown headings (``## Relevant Files``)
    #   * plain text on its own line (``Relevant files:``)
    #   * a bullet at any indent (``- Relevant files:``) -- the refined-spec
    #     Technical Context list renders this way, with sub-bullets nested
    #     underneath at deeper indentation.
    # We keep the bullet+heading parse separate from the path-bullet parse so
    # ``- Relevant files:`` isn't accidentally mined for a path called
    # "Relevant".
    heading_re = re.compile(
        r"^\s*(?:[-*]\s+)?(?:#{1,6}\s*)?relevant\s+files\b[:\s]*$",
        re.IGNORECASE,
    )
    bullet_re = re.compile(
        r"""^\s*[-*]\s+              # leading bullet
            `?([^\s`]+?)`?           # path (optionally backtick-wrapped)
            (?:\s+(?:—|–|--|-|:)\s+|\s*$|:\s+)  # em/en-dash/double-dash/colon separator OR end of line
        """,
        re.VERBOSE,
    )

    for source in sources:
        in_block = False
        for raw_line in source.splitlines():
            line = raw_line.rstrip()
            if heading_re.match(line):
                in_block = True
                found_block = True
                continue
            if not in_block:
                continue

            if not line.strip():
                # Blank lines do NOT terminate the block -- the spec
                # often has blank lines between bullets (architect plan).
                continue

            # A markdown heading ends the block.
            if line.lstrip().startswith("#"):
                in_block = False
                continue

            # The architect plan's ``- Files: a, b`` contract line lists
            # every path; parse it with the shared conflict-module parser
            # (the bullet regex would otherwise yield a fake path "Files"
            # that makes every pair of architected cards "overlap").
            files_line = parse_files_line(line)
            if files_line is not None:
                paths.update(files_line)
                continue

            match = bullet_re.match(line)
            if match:
                path = match.group(1).strip().strip("`")
                if path:
                    # Normalize backslashes to forward slashes.
                    path = path.replace("\\", "/")
                    paths.add(path)
                continue

            # Non-bullet, non-blank, non-heading line: terminate the block.
            # Empirically, architect plans put trailing prose right after the
            # bullets, so we stop accumulating here to avoid grabbing prose.
            in_block = False

    if not found_block:
        return None
    return paths or set()


def check_protected_paths(
    repo_root: str,
    base_ref: str,
    branch_name: str,
    protected_globs: list[str],
) -> list[str] | None:
    """Return the list of changed files that match any protected glob.

    ``protected_globs`` entries can be plain filenames (``".env"``),
    basename patterns (``"*.pem"``), or path-prefixed globs
    (``"terraform/production/**"``). Matching uses fnmatch on both the
    full relative path and the basename, so entries like ``".env"``
    match an ``.env`` file anywhere in the tree.

    Returns an empty list when no files are protected or the glob list is
    empty, and ``None`` when the git command fails, so callers can tell
    "could not check" from "clean".
    """
    if not protected_globs:
        return []

    try:
        result = subprocess.run(
            ["git", "-C", repo_root, "diff", "--name-only", f"{base_ref}...{branch_name}"],
            capture_output=True, text=True, encoding="utf-8", timeout=30,
        )
    except Exception as exc:  # noqa: BLE001 -- reported as "could not check"
        log_warn(f"git diff --name-only could not run: {exc}")
        return None

    if result.returncode != 0:
        log_warn(f"git diff --name-only failed (rc={result.returncode}): {result.stderr.strip()}")
        return None

    changed = [line.strip() for line in result.stdout.splitlines() if line.strip()]
    violations: list[str] = []
    for path in changed:
        basename = path.rsplit("/", 1)[-1]
        for glob in protected_globs:
            if fnmatch(path, glob) or fnmatch(basename, glob):
                violations.append(path)
                break

    return violations


def enforce_protected_paths(
    repo_root: str,
    base_ref: str,
    branch_name: str,
    config: Config,
    adapter,
    issue_key: str,
    runner_name: str,
) -> bool:
    """Fail the card if any protected paths were modified.

    Returns True when the diff touched a protected path or the changed
    files could not be listed (caller should not push). Returns False when
    the diff is clean or protected paths are disabled (empty list). Fails
    closed: a branch that could not be checked is not pushed.
    """
    violations = check_protected_paths(
        repo_root, base_ref, branch_name, config.git_protected_paths,
    )
    if violations is None:
        log_warn(f"Protected-path check could not run for {issue_key}; not pushing.")
        adapter.add_comment(
            issue_key,
            f"Sorta.Fit: PR blocked \u2014 the changed files could not be listed "
            f"(git diff {base_ref}...{branch_name} failed), so the branch could "
            f"not be checked against GIT_PROTECTED_PATHS.",
        )
        return True
    if not violations:
        return False

    file_list = ", ".join(violations[:10])
    if len(violations) > 10:
        file_list += f", and {len(violations) - 10} more"

    adapter.add_comment(
        issue_key,
        f"Sorta.Fit: PR blocked \u2014 changes to protected paths are not "
        f"allowed: {file_list}. A human must make these changes.",
    )
    log_event(
        "protected_paths_violated", config,
        runner_name=runner_name,
        card_key=issue_key,
        violations=str(len(violations)),
        files=file_list,
    )
    log_warn(f"Protected path violation for {issue_key}: {file_list}")
    return True


# Review states that set (or clear) a reviewer's verdict. COMMENTED and
# PENDING reviews leave the reviewer's previous verdict in force, matching
# GitHub's own reviewDecision semantics.
_VERDICT_STATES = frozenset({"APPROVED", "CHANGES_REQUESTED", "DISMISSED"})


def _latest_review_states(reviews: list) -> dict[str, str]:
    """Map each reviewer to their latest verdict (APPROVED / CHANGES_REQUESTED).

    Reviews are ordered by ``submittedAt`` (stable for missing timestamps).
    A DISMISSED review clears that reviewer's verdict.
    """
    entries = [r for r in reviews if isinstance(r, dict)]
    entries.sort(key=lambda r: str(r.get("submittedAt") or ""))
    latest: dict[str, str] = {}
    for review in entries:
        state = str(review.get("state") or "").upper()
        if state not in _VERDICT_STATES:
            continue
        author = review.get("author")
        login = author.get("login") if isinstance(author, dict) else author
        login = str(login or "")
        if state == "DISMISSED":
            latest.pop(login, None)
        else:
            latest[login] = state
    return latest


def check_pr_review_state(pr_url: str, expected: str) -> bool:
    """Check if a PR has a specific review state. Port of check_pr_review_state().

    Uses GitHub's ``reviewDecision`` when the repo reports one. When it is
    empty (no required reviews configured), falls back to each reviewer's
    *latest* verdict -- not just the last review on the PR, which let a later
    approval from someone else hide an outstanding change request:

    * ``APPROVED``: at least one approval and no outstanding
      ``CHANGES_REQUESTED``.
    * ``CHANGES_REQUESTED``: any reviewer's latest verdict requests changes.
    * anything else: any reviewer's latest verdict equals ``expected``.
    """
    gh_cmd = find_gh()
    result = subprocess.run(
        [gh_cmd, "pr", "view", pr_url, "--json", "reviewDecision", "--jq", ".reviewDecision"],
        capture_output=True, text=True, encoding="utf-8"
    )
    state = (result.stdout or "").strip()
    if state == expected:
        return True
    if state and state != "null":
        return False

    # Fallback: compute the decision from the individual reviews.
    result = subprocess.run(
        [gh_cmd, "pr", "view", pr_url, "--json", "reviews"],
        capture_output=True, text=True, encoding="utf-8"
    )
    if result.returncode != 0:
        return False
    try:
        data = json.loads(result.stdout or "")
    except ValueError:
        return False
    reviews = data.get("reviews") if isinstance(data, dict) else None
    if not isinstance(reviews, list):
        return False

    verdicts = set(_latest_review_states(reviews).values())
    if expected == "APPROVED":
        return "APPROVED" in verdicts and "CHANGES_REQUESTED" not in verdicts
    return expected in verdicts
