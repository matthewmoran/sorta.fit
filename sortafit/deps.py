"""Sorta.Fit dependency chain detection — port of core/deps.sh

Decides whether a card is blocked by unresolved board links (blocks,
parent, ``depends-on`` labels) and resolves dependency branches for
branch chaining.
"""
import json
import subprocess

from sortafit.config import Config
from sortafit.events import log_event
from sortafit.utils import find_gh, log_info, log_warn


def _warn_links_unavailable(issue_key: str, exc: Exception, consequence: str) -> None:
    """Report a failed ``get_card_links`` call instead of failing open silently."""
    log_warn(
        f"Could not read dependency links for {issue_key}: {exc}. {consequence}"
    )


def parse_done_statuses(config: Config) -> list[str]:
    """Parse DEPS_DONE_STATUSES into a list of status IDs."""
    statuses = config.deps_done_statuses
    if not statuses:
        return []
    return [s.strip() for s in statuses.split(",") if s.strip()]


def is_status_done(status_id: str, config: Config) -> bool:
    """Check if a status ID is in the done list."""
    done = parse_done_statuses(config)
    if not done:
        return False
    return status_id in done


def _is_cross_project(linked_key: str, config: Config) -> bool:
    """Return True when *linked_key* belongs to a different project.

    Jira and Linear keys carry their project/team key as the prefix
    (``PROJ-12``). GitHub Issues keys are always ``GH-<n>`` while
    ``BOARD_PROJECT_KEY`` is ``owner/repo``, and the adapter only resolves
    links inside the configured repo, so ``GH-`` keys are same-project.
    """
    if not linked_key or not config.board_project_key or "-" not in linked_key:
        return False
    prefix = linked_key.split("-")[0]
    if config.board_adapter == "github-issues" and prefix == "GH":
        return False
    return prefix != config.board_project_key


def _iter_blocking_deps(
    links_text: str, config: Config, issue_key: str = "",
) -> list[tuple[str, str, str, str]]:
    """Extract standard blocking dependencies from link text.

    Applies all standard filters: direction, type (skips labels, subtasks),
    cross-project, and done-status checks. Used by both is_card_blocked()
    and resolve_dependency_branch() to avoid duplicating link-parsing logic.

    Returns list of (linked_key, linked_status, linked_status_id, link_type).
    """
    results: list[tuple[str, str, str, str]] = []
    for line in links_text.splitlines():
        if not line.strip():
            continue
        parts = line.split("|")
        if len(parts) < 5:
            continue
        link_type, direction, linked_key, linked_status, linked_status_id = parts[:5]

        if link_type == "blocks" and direction != "inward":
            continue
        if link_type == "subtask":
            continue
        if link_type == "parent" and not config.deps_check_parents:
            continue
        if link_type == "label":
            continue

        if _is_cross_project(linked_key, config):
            if issue_key:
                log_warn(
                    f"Cross-project dependency: {issue_key} depends on "
                    f"{linked_key} (different project). Treating as unblocked."
                )
            continue

        if linked_status_id and is_status_done(linked_status_id, config):
            continue

        results.append((linked_key, linked_status, linked_status_id, link_type))
    return results


def build_dependency_graph(keys: list[str], adapter, config: Config) -> list[str]:
    """Build a dependency graph for a list of issue keys.

    Returns lines of CARD_KEY|DEP_KEY|TYPE|DEP_STATUS_NAME|DEP_STATUS_ID.
    """
    visited: list[str] = []
    results: list[str] = []
    for key in keys:
        if key in visited:
            continue
        visited.append(key)
        try:
            links = adapter.get_card_links(key)
        except Exception as exc:
            _warn_links_unavailable(key, exc, "Leaving it out of the dependency graph.")
            continue
        if not links:
            continue
        for line in links.splitlines():
            if not line.strip():
                continue
            parts = line.split("|")
            if len(parts) >= 5:
                linked_key = parts[2]
                results.append(f"{key}|{linked_key}|{parts[0]}|{parts[3]}|{parts[4]}")
    return results


def is_card_blocked(issue_key: str, adapter, config: Config) -> tuple[bool, str]:
    """Check if a card is blocked by unresolved dependencies.

    Returns (is_blocked, blockers_description).
    """
    try:
        links = adapter.get_card_links(issue_key)
    except Exception as exc:
        _warn_links_unavailable(
            issue_key, exc,
            "Treating it as unblocked for this cycle (blockers cannot be checked).",
        )
        return False, ""

    links = links.rstrip()
    if not links:
        return False, ""

    blocked = False
    blockers: list[str] = []

    # Label-based deps (require adapter.get_card_status, handled separately)
    for line in links.splitlines():
        if not line.strip():
            continue
        parts = line.split("|")
        if len(parts) < 5:
            continue
        link_type = parts[0]
        if link_type != "label":
            continue
        linked_key = parts[2]

        if _is_cross_project(linked_key, config):
            log_warn(f"Cross-project dependency: {issue_key} depends on {linked_key} (different project). Treating as unblocked.")
            continue
        if linked_key:
            try:
                label_status = adapter.get_card_status(linked_key)
            except Exception:
                label_status = ""
            if label_status:
                label_status_id = label_status.split("|")[-1] if "|" in label_status else ""
                if label_status_id and is_status_done(label_status_id, config):
                    continue
        blocked = True
        blockers.append(linked_key or "label:blocked")
        log_event("dep_blocked", config, card_key=issue_key, blocked_by=linked_key or "label:blocked")

    # Standard deps via shared helper (blocks, parent)
    for linked_key, linked_status, linked_status_id, link_type in _iter_blocking_deps(links, config, issue_key):
        blocked = True
        if link_type == "parent":
            blockers.append(f"{linked_key}(parent, {linked_status})")
        else:
            blockers.append(f"{linked_key}({linked_status})")
        log_event("dep_blocked", config, card_key=issue_key, blocked_by=linked_key, blocker_status=linked_status, blocker_status_id=linked_status_id)

    return blocked, ", ".join(blockers)


def has_label_blockers(issue_key: str, adapter, config: Config) -> bool:
    """Check if a card has label-based blocking dependencies.

    Label blockers are separate from standard link-based deps and are not
    covered by branch chaining. This allows runners to check for label
    blockers even when chaining has resolved standard dependencies.
    """
    try:
        links = adapter.get_card_links(issue_key)
    except Exception as exc:
        _warn_links_unavailable(
            issue_key, exc, "Assuming no label blockers for this cycle.",
        )
        return False

    links = links.rstrip()
    if not links:
        return False

    for line in links.splitlines():
        if not line.strip():
            continue
        parts = line.split("|")
        if len(parts) < 5:
            continue
        link_type = parts[0]
        if link_type != "label":
            continue
        linked_key = parts[2]
        linked_status_id = parts[4]

        if _is_cross_project(linked_key, config):
            continue

        if linked_status_id and is_status_done(linked_status_id, config):
            continue

        try:
            label_status = adapter.get_card_status(linked_key)
        except Exception:
            label_status = ""
        if label_status:
            label_status_id = label_status.split("|")[-1] if "|" in label_status else ""
            if label_status_id and is_status_done(label_status_id, config):
                continue

        return True

    return False


def resolve_dependency_branch(
    issue_key: str,
    adapter,
    config: Config,
    repo_root: str | None = None,
    repo_label: str = "",
) -> str | None:
    """Resolve a dependency branch for branch chaining.

    When chaining is enabled and ALL of a card's blocking dependencies have
    open PRs, returns the most recently updated dependency's branch name so
    the child card can branch off it. If any blocking dependency lacks an
    open PR, returns None (the card remains blocked).

    ``repo_root`` and ``repo_label`` keep chain resolution scoped to the
    card's resolved repo (TEAM-3, multi-repo). When ``repo_label`` is set
    (multi-repo mode) the search prefix becomes
    ``claude/{repo_label}/{dep_key}-`` so dependency PRs in another repo
    are never picked up; gh and git invocations target ``repo_root``.
    Both default to single-repo behavior (``config.target_repo`` and the
    legacy ``claude/{dep_key}-`` pattern) so existing callers stay
    unchanged.

    Returns the branch name string or None if no chaining should occur.
    """
    if not config.deps_chain_enabled or not config.deps_check_enabled:
        return None

    target_repo = repo_root or config.target_repo

    try:
        links = adapter.get_card_links(issue_key)
    except Exception as exc:
        _warn_links_unavailable(
            issue_key, exc, "Not chaining; branching from the base branch.",
        )
        return None

    links = links.rstrip()
    if not links:
        return None

    dep_keys = [key for key, _, _, _ in _iter_blocking_deps(links, config, issue_key)]

    if not dep_keys:
        return None

    branch_prefix = f"claude/{repo_label}/" if repo_label else "claude/"

    gh_cmd = find_gh()
    candidates: list[tuple[str, str]] = []  # (branch_name, updated_at)

    for dep_key in dep_keys:
        try:
            result = subprocess.run(
                [gh_cmd, "pr", "list",
                 "--search", f"head:{branch_prefix}{dep_key}-",
                 "--state", "open",
                 "--json", "headRefName,updatedAt"],
                capture_output=True, text=True, timeout=30,
                cwd=target_repo,
            )
            if result.returncode != 0 or not result.stdout.strip():
                return None

            prs = json.loads(result.stdout.strip())
            if not prs:
                return None

            prs.sort(key=lambda p: p.get("updatedAt", ""), reverse=True)
            branch = prs[0]["headRefName"]
            updated = prs[0].get("updatedAt", "")
            candidates.append((branch, updated))
        except Exception:
            return None

    if len(candidates) > 1:
        candidates.sort(key=lambda c: c[1], reverse=True)
        best_branch = candidates[0][0]
        log_warn(f"Multiple dependency branches found for {issue_key}. Using most recent: {best_branch}")
    else:
        best_branch = candidates[0][0]

    # Verify branch exists on remote
    try:
        result = subprocess.run(
            ["git", "-C", target_repo, "ls-remote", "--heads", "origin", best_branch],
            capture_output=True, text=True, timeout=30,
        )
        if result.returncode != 0 or not result.stdout.strip():
            log_warn(f"Dependency branch {best_branch} no longer exists on remote. Falling back to base branch.")
            return None
    except Exception:
        log_warn(f"Could not verify dependency branch {best_branch}. Falling back to base branch.")
        return None

    log_event("dep_chain_branched", config, card_key=issue_key, dep_branch=best_branch)
    return best_branch


def _post_dependency_comment(issue_key: str, adapter, config: Config, text: str) -> None:
    """Post a dependency status comment, or record it in the dry-run report."""
    if config.dry_run:
        # Imported here: runner_lib imports conflict, which imports this module.
        from sortafit.runner_lib import dry_run_log
        log_info(f"[DRY-RUN] Would comment on {issue_key}: {text}")
        dry_run_log(config, "deps", issue_key, "add_comment", comment=text)
        return
    try:
        adapter.add_comment(issue_key, text)
    except Exception:
        pass


def check_dependencies(issue_key: str, adapter, config: Config) -> bool:
    """Check dependencies for a card before processing.

    Returns True if card should be SKIPPED (blocked), False if clear to proceed.
    """
    if not config.deps_check_enabled:
        return False

    blocked, blockers = is_card_blocked(issue_key, adapter, config)

    if not blocked:
        # Post "resolved" comment if previously blocked
        comment_mode = config.deps_comment_mode
        if comment_mode != "never":
            try:
                comments = adapter.get_card_comments(issue_key)
            except Exception:
                comments = ""
            if "Sorta.Fit: blocked by" in comments:
                if "Sorta.Fit: dependencies resolved" not in comments:
                    _post_dependency_comment(
                        issue_key, adapter, config,
                        "Sorta.Fit: dependencies resolved. Card is no longer blocked.",
                    )
                    log_event("dep_resolved", config, card_key=issue_key)
        return False

    # Post blocked comment
    comment_mode = config.deps_comment_mode
    if comment_mode == "never":
        return True

    if comment_mode == "first":
        try:
            comments = adapter.get_card_comments(issue_key)
        except Exception:
            comments = ""
        if "Sorta.Fit: blocked by" in comments:
            return True

    _post_dependency_comment(
        issue_key, adapter, config,
        f"Sorta.Fit: blocked by unresolved dependencies: {blockers or 'unknown'}. "
        f"Will retry when dependencies are resolved.",
    )
    return True
