"""Sorta.Fit configuration loader — port of core/config.sh"""
from __future__ import annotations

import os
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from sortafit.adapters.config_loader import (  # noqa: F401  (re-exported)
    load_adapter_config,
    read_assignments_file,
)
from sortafit.machine_id import get_machine_id


class ConfigError(Exception):
    """Raised when configuration is invalid."""


def parse_env_file(path: Path) -> dict[str, str]:
    """Parse a .env file into a dict.

    Delegates to the shared shell-assignment parser in
    ``sortafit.adapters.config_loader`` (also used for adapter
    ``*.config.sh`` files): UTF-8 with or without a BOM, CRLF, ``export``
    prefixes, single or double quotes, and inline ``# comments`` (after
    whitespace) are all handled.
    """
    return read_assignments_file(path)


# Runners the polling loop runs when RUNNERS_ENABLED is missing or blank.
# Shared with the local dashboard so it shows what the runner will run.
DEFAULT_RUNNERS_ENABLED = "refine,code"


def env_value(env: dict[str, str], key: str, default: str = "") -> str:
    """Read a setting, treating a missing or blank value as ``default``.

    ``.env.example`` promises that ``KEY=`` means "use the default", so a
    blank line written by the wizard or left in a hand-edited file must not
    empty a setting (``GIT_BASE_BRANCH=``) or switch a feature off
    (``PERMISSION_PRECHECK=``). The value is returned stripped.
    """
    value = (env.get(key) or "").strip()
    return value if value else default


def env_bool(env: dict[str, str], key: str, default: bool) -> bool:
    """Read a boolean setting: ``true`` (any case) is True, blank is ``default``.

    Any other non-blank value reads as False, as it always has.
    """
    return env_value(env, key, "true" if default else "false").lower() == "true"


def runners_enabled_from_env(env: dict[str, str]) -> list[str]:
    """The ``RUNNERS_ENABLED`` list, defaulting to :data:`DEFAULT_RUNNERS_ENABLED`."""
    raw = env_value(env, "RUNNERS_ENABLED", DEFAULT_RUNNERS_ENABLED)
    return [r.strip() for r in raw.split(",") if r.strip()]


def _parse_int(
    env: dict[str, str],
    key: str,
    default: int,
    minimum: int | None = None,
) -> int:
    """Read an integer setting from the parsed ``.env``.

    A missing or blank value (``KEY=``) yields ``default``. Anything that is
    not a whole number, or is below ``minimum``, raises ``ConfigError``
    naming the key so the operator knows exactly which line to fix.
    """
    raw = (env.get(key) or "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        raise ConfigError(f"{key} must be a whole number (got {raw!r})") from None
    if minimum is not None and value < minimum:
        raise ConfigError(f"{key} must be at least {minimum} (got {value})")
    return value


@dataclass
class Config:
    """All Sorta.Fit configuration — typed equivalent of the 40+ env vars."""

    # Required
    board_adapter: str = ""
    board_domain: str = ""
    board_project_key: str = ""
    board_api_token: str = ""
    board_email: str = ""
    target_repo: str = ""

    # Multi-repo registry (TARGET_REPOS / DEFAULT_REPO)
    target_repos: dict[str, str] = field(default_factory=dict)
    default_repo: str = ""

    # Git
    git_base_branch: str = "main"
    git_release_branch: str = ""

    # Worktree dependency setup. When SETUP_CMD is set it runs (via the shell)
    # in each freshly-created worktree before Claude starts, so targets whose
    # JS project is not at the worktree root (or that use a non-npm toolchain)
    # can install correctly, e.g. ``cd frontend/app && npm ci`` or ``uv sync``.
    # A non-zero exit fails the card with an actionable message instead of
    # silently proceeding with an empty toolchain. When unset, the runner
    # installs npm dependencies only if a root ``package.json`` exists
    # (skipping cleanly otherwise), and treats a total install failure as a
    # card-level error rather than swallowing it.
    setup_cmd: str = ""

    # Precheck that the resolved target repo grants Claude Code Write/Edit
    # before running it headless. Under ``claude -p`` there is no interactive
    # approver, so tools absent from the settings allow-list are auto-denied
    # and the card produces zero commits. When True (default) and no settings
    # source grants writes, the card fails loudly with an actionable message.
    # Set PERMISSION_PRECHECK=false to bypass (e.g. permissions granted via a
    # user-level or managed settings source the precheck cannot see).
    permission_precheck: bool = True

    # Polling
    poll_interval: int = 3600
    poll_interval_active: int = 300   # seconds between cycles when work was found
    poll_interval_idle: int = 900     # seconds between cycles when no work was found
    runners_enabled: list[str] = field(
        default_factory=lambda: DEFAULT_RUNNERS_ENABLED.split(",")
    )
    max_skip_retries: int = 3
    max_concurrent_cards: int = 1

    # Per-runner max cards
    max_cards_refine: int = 5
    max_cards_architect: int = 5
    max_cards_code: int = 2
    max_cards_review: int = 10
    max_cards_triage: int = 5
    max_cards_bounce: int = 10
    max_cards_merge: int = 10
    max_cards_documenter: int = 5

    # Runner lane routing
    runner_refine_from: str = ""
    runner_refine_to: str = ""
    runner_refine_filter_type: str = ""
    runner_refine_agent: str = ""

    runner_architect_from: str = ""
    runner_architect_to: str = ""
    runner_architect_agent: str = ""

    runner_code_from: str = ""
    runner_code_to: str = ""
    runner_code_agent: str = ""

    runner_review_from: str = ""
    runner_review_to: str = ""
    runner_review_to_rejected: str = ""
    runner_review_agent: str = ""

    runner_triage_from: str = ""
    runner_triage_to: str = ""
    runner_triage_filter_type: str = "Bug"
    runner_triage_agent: str = ""

    runner_bounce_from: str = ""
    runner_bounce_to: str = ""
    max_bounces: int = 3
    max_conflict_bounces: int = 3
    runner_bounce_escalate: str = ""
    runner_bounce_to_architect: str = ""

    runner_merge_from: str = ""
    runner_merge_to: str = ""
    merge_strategy: str = "merge"

    runner_documenter_from: str = ""
    runner_documenter_to: str = ""
    docs_dir: str = "docs"
    docs_organize_by: str = "feature"
    runner_documenter_agent: str = ""

    runner_release_notes_agent: str = ""

    # Diff limits
    max_diff_files: int = 0
    max_diff_lines: int = 0
    review_max_diff_chars: int = 100000

    # Git safety
    git_protected_paths: list[str] = field(default_factory=list)

    # Claude
    claude_agent: str = ""

    # Wall-clock limit for a single ``claude -p`` run, in minutes
    # (CLAUDE_TIMEOUT_MINUTES). 0 disables the limit. Read by the Claude
    # CLI wrapper so a hung run cannot hold the automation lock forever.
    claude_timeout_minutes: int = 60

    # Bring-Your-Own-Key (BYOK).
    # When set, the Claude CLI is invoked with this API key
    # via the child process environment instead of using subscription auth.
    anthropic_api_key: str = ""

    # Model used for the 1-token BYOK key check (ANTHROPIC_VALIDATION_MODEL).
    # Empty = the default in ``sortafit.byok``. Read from ``.env`` here
    # because ``.env`` values are never exported to ``os.environ``.
    anthropic_validation_model: str = ""

    # BYOK usage and cost tracking.
    # When True (the default), each Claude run emits a
    # ``claude_usage`` event carrying token counts and a USD cost estimate.
    # ``byok_budget_usd_monthly`` of 0.0 disables alerting; otherwise an
    # alert event is logged once per month when monthly spend crosses
    # ``byok_budget_alert_pct`` percent of the limit.
    byok_usage_tracking_enabled: bool = True
    byok_budget_usd_monthly: float = 0.0
    byok_budget_alert_pct: int = 80

    # GitHub App auth
    gh_app_id: str = ""
    gh_app_installation_id: str = ""
    gh_app_private_key_path: str = ""
    gh_app_token: str = ""  # set at runtime by refresh_gh_token, not from .env

    # Event logging
    event_logging: str = "on"

    # Notifications
    slack_webhook_url: str = ""
    teams_webhook_url: str = ""

    # Approval gates (human-in-the-loop checkpoints).
    # Maps runner name -> list of checkpoints requiring human sign-off
    # (e.g. ``{"code": ["pre-pr"], "merge": ["pre-merge"]}``).
    approval_gates: dict[str, list[str]] = field(default_factory=dict)

    # Team companion server (self-hosted — see sortafit/team_server).
    # ``team_server_token`` is the shared bearer token the runner sends when
    # uploading events; it must match one of the server's TEAM_SERVER_TOKENS.
    # (The server's own bind port, TEAM_SERVER_PORT, is read by the server
    # process from its environment -- it is not a runner setting.)
    team_server_url: str = ""
    team_server_token: str = ""
    team_server_enabled: bool = False

    # Dependency detection
    deps_check_enabled: bool = False
    deps_chain_enabled: bool = False
    deps_done_statuses: str = ""
    deps_comment_mode: str = "first"
    deps_check_parents: bool = False

    # Safety & testing
    dry_run: bool = False

    # Feature toggles
    dashboard_enabled: bool = True
    prompt_versioning: bool = True
    smart_retry: bool = True

    conflict_prevention: bool = True
    team_analytics_enabled: bool = True

    # Team analytics — sprint windowing length in days (default: 14)
    sprint_length_days: int = 14

    # Multi-user dashboard view served by the team server. Read by the
    # team server when serving the multi-user route and by local
    # navigation rendering to show or hide the link.
    team_dashboard_enabled: bool = True

    # Optional human-identity stamps for outgoing events. Picked up by the
    # cloud companion forwarder (TEAM-15) so the multi-user dashboard can
    # attribute activity to a person rather than the anonymous machine_id.
    # Empty values keep the existing "Unknown" bucket behavior on the
    # cloud side.
    user_display_name: str = ""
    user_email: str = ""

    # Shared team config sync
    team_config_enabled: bool = False
    cloud_companion_url: str = ""
    cloud_companion_token: str = ""
    team_config_sync_timeout: int = 10

    # Priority card queue
    parallel_queue_enabled: bool = False
    queue_priority_labels: list[str] = field(default_factory=lambda: [
        "priority", "urgent", "p0", "priority:high",
    ])
    queue_label_weight: float = 1000.0
    queue_priority_field_weight: float = 100.0
    queue_age_weight: float = 1.0
    queue_bounce_penalty: float = 50.0
    queue_verbose_logging: bool = False

    # Adapter config (loaded from .config.sh)
    adapter_statuses: dict[str, str] = field(default_factory=dict)
    adapter_transitions: dict[str, str] = field(default_factory=dict)

    # Resolved at load time
    sorta_root: str = ""

    # Anonymous machine identity (set at runtime, not from .env)
    machine_id: str = ""

    # Current polling-cycle id, refreshed by ``loop.run_loop`` so runners
    # can stamp the cycle id onto downstream events (e.g. ``claude_usage``)
    # without threading it through every helper signature.
    current_cycle_id: str = ""

    # Set of keys the loaded ``.env`` file gives a non-blank value. Used by
    # ``cloud_config_sync`` so explicit local overrides win over team
    # defaults pulled from the cloud companion. A blank ``KEY=`` means "use
    # the default", so it is not an override (the wizard writes many blank
    # keys). Populated by ``load_config()``; defaults to an empty frozenset
    # for in-test ``Config(...)`` constructions.
    explicit_env_keys: frozenset[str] = field(default_factory=frozenset)


def _git_bash_to_windows(path: str, is_windows: bool | None = None) -> str:
    """Convert Git Bash paths (/c/Repos/...) to Windows paths (C:/Repos/...).

    Only applies on Windows: on Linux/macOS ``/w/project`` is a real POSIX
    path and must be left alone. ``is_windows`` defaults to ``os.name == "nt"``
    and exists so tests can exercise both platforms.
    """
    if is_windows is None:
        is_windows = os.name == "nt"
    if not is_windows:
        return path
    if len(path) >= 3 and path[0] == "/" and path[1].isalpha() and path[2] == "/":
        return f"{path[1].upper()}:{path[2:]}"
    return path


def _resolve_target_repo(raw: str, sorta_root: Path) -> str:
    """Validate TARGET_REPO or infer from cwd."""
    if raw:
        raw = _git_bash_to_windows(raw)
        repo_path = Path(raw)
        if not repo_path.is_absolute():
            raise ConfigError(f"TARGET_REPO must be an absolute path (got: {raw})")
        if not repo_path.is_dir():
            raise ConfigError(f"TARGET_REPO does not exist: {raw}")
        result = subprocess.run(
            ["git", "-C", str(repo_path), "rev-parse", "--git-dir"],
            capture_output=True, text=True, encoding="utf-8"
        )
        if result.returncode != 0:
            raise ConfigError(f"TARGET_REPO is not a git repository: {raw}")
        return raw

    # Fallback: infer from cwd
    result = subprocess.run(
        ["git", "rev-parse", "--show-toplevel"],
        capture_output=True, text=True, encoding="utf-8"
    )
    if result.returncode == 0:
        return result.stdout.strip()
    raise ConfigError(
        "TARGET_REPO is not set and current directory is not inside a git repository."
    )


# Allowed TARGET_REPOS labels. Shared with the setup wizard (server-side
# check, and copied verbatim into setup/index.html -- a test keeps the two in
# step) so the wizard never refuses a label the runner accepts.
TARGET_REPOS_LABEL_RE = re.compile(r"^[A-Za-z0-9._\-]+$")


# Hard-coded set of supported approval-gate checkpoints. Any entry in
# ``APPROVAL_GATES`` that does not match this map logs a warning and is
# dropped (load_config does not raise — runners can be added without
# forcing every operator to update their .env immediately).
SUPPORTED_APPROVAL_CHECKPOINTS: dict[str, frozenset[str]] = {
    "code": frozenset({"pre-pr"}),
    "merge": frozenset({"pre-merge"}),
}


def _parse_approval_gates(raw: str) -> dict[str, list[str]]:
    """Parse ``APPROVAL_GATES`` env value into a runner -> [checkpoints] map.

    Format: comma-separated ``<runner>:<checkpoint>`` pairs, e.g.
    ``"code:pre-pr,merge:pre-merge"``. Whitespace is stripped, blanks
    are dropped, and unknown ``<runner>``/``<checkpoint>`` entries log
    a warning and are dropped (failure-tolerant: a stale entry never
    blocks startup).
    """
    if not raw or not raw.strip():
        return {}
    from sortafit.utils import log_warn as _log_warn

    gates: dict[str, list[str]] = {}
    for entry in raw.split(","):
        entry = entry.strip()
        if not entry:
            continue
        if ":" not in entry:
            _log_warn(
                f"APPROVAL_GATES entry malformed (expected runner:checkpoint, "
                f"got: {entry!r}); dropping."
            )
            continue
        runner_name, _, checkpoint = entry.partition(":")
        runner_name = runner_name.strip()
        checkpoint = checkpoint.strip()
        if not runner_name or not checkpoint:
            _log_warn(
                f"APPROVAL_GATES entry malformed (empty runner or checkpoint): "
                f"{entry!r}; dropping."
            )
            continue
        allowed = SUPPORTED_APPROVAL_CHECKPOINTS.get(runner_name)
        if allowed is None:
            _log_warn(
                f"APPROVAL_GATES entry refers to unknown runner "
                f"{runner_name!r}; dropping."
            )
            continue
        if checkpoint not in allowed:
            _log_warn(
                f"APPROVAL_GATES entry refers to unknown checkpoint "
                f"{checkpoint!r} for runner {runner_name!r} "
                f"(supported: {sorted(allowed)}); dropping."
            )
            continue
        bucket = gates.setdefault(runner_name, [])
        if checkpoint not in bucket:
            bucket.append(checkpoint)
    return gates


def _parse_target_repos(
    raw: str, default_label: str
) -> tuple[dict[str, str], str]:
    """Parse the TARGET_REPOS registry into a label -> raw-path dict.

    Performs *structural* validation only — empty/duplicate labels,
    malformed entries, label-character whitelist, DEFAULT_REPO present in
    the registry. Filesystem and git-repository checks are deferred to
    ``_validate_target_repos``, which ``load_config`` runs once the
    rest of the config has been assembled.

    Returns ({}, "") when raw is empty.
    """
    default_label = default_label.strip()
    if not raw.strip():
        if default_label:
            raise ConfigError(
                f"DEFAULT_REPO '{default_label}' is set but TARGET_REPOS is empty"
            )
        return {}, ""

    repos: dict[str, str] = {}
    for entry in raw.split(","):
        entry = entry.strip()
        if not entry:
            continue
        if "=" not in entry:
            raise ConfigError(
                f"TARGET_REPOS entry malformed (expected label=path, got: {entry!r})"
            )
        label, _, path_raw = entry.partition("=")
        label = label.strip()
        path_raw = path_raw.strip()
        if not label:
            raise ConfigError(
                f"TARGET_REPOS entry has empty label (got: {entry!r})"
            )
        if not TARGET_REPOS_LABEL_RE.fullmatch(label):
            raise ConfigError(
                f"TARGET_REPOS label '{label}' is invalid "
                f"(allowed characters: A-Z a-z 0-9 . _ -)"
            )
        if not path_raw:
            raise ConfigError(
                f"TARGET_REPOS entry '{label}' has empty path"
            )
        if label in repos:
            raise ConfigError(
                f"TARGET_REPOS has duplicate label '{label}'"
            )
        repos[label] = path_raw

    if default_label and default_label not in repos:
        raise ConfigError(
            f"DEFAULT_REPO '{default_label}' is not a key in TARGET_REPOS"
        )

    return repos, default_label


def _validate_base_branch_in_repos(
    repos: dict[str, str], base_branch: str
) -> None:
    """Confirm that ``base_branch`` exists in every registered repo.

    Accepts either a local branch (``rev-parse --verify <branch>``) or a
    remote-tracking ref (``rev-parse --verify origin/<branch>``) so that
    a repo whose base branch only exists on the remote (no local
    checkout yet) does not falsely fail validation. Collects every
    failing repo into a single ``ConfigError`` so operators see the
    full list rather than fixing them one at a time.

    Only runs in multi-repo mode (when the registry is in use).
    Single-repo deployments are unchanged.
    """
    if not repos:
        return

    missing: list[str] = []
    for label, path in repos.items():
        local = subprocess.run(
            ["git", "-C", path, "rev-parse", "--verify", base_branch],
            capture_output=True, text=True, encoding="utf-8",
        )
        if local.returncode == 0:
            continue
        remote = subprocess.run(
            ["git", "-C", path, "rev-parse", "--verify", f"origin/{base_branch}"],
            capture_output=True, text=True, encoding="utf-8",
        )
        if remote.returncode == 0:
            continue
        missing.append(f"{label} ({path})")

    if missing:
        raise ConfigError(
            f"Base branch '{base_branch}' not found in: "
            f"{', '.join(missing)}. Ensure the branch (or origin/{base_branch}) "
            f"exists in every TARGET_REPOS entry."
        )


def _validate_target_repos(repos: dict[str, str]) -> dict[str, str]:
    """Validate that each TARGET_REPOS path resolves to an existing git repo.

    Applies ``_git_bash_to_windows`` to each path and returns a new dict
    keyed by the same labels with the converted paths. Raises
    ``ConfigError`` if any path is missing, not absolute, or not a git
    repository. The check prefers the cheap ``(repo / ".git").exists()``
    test (handles both regular checkouts and worktree pointer files) and
    only shells out to ``git rev-parse`` for unusual layouts (e.g. bare
    repositories) where ``.git`` is absent.
    """
    validated: dict[str, str] = {}
    for label, path_raw in repos.items():
        path_str = _git_bash_to_windows(path_raw)
        repo_path = Path(path_str)

        # Include the original raw path in error messages when conversion
        # changed it, so Windows users who pasted a Git-Bash path can see
        # what they typed.
        path_display = path_raw if path_raw == path_str else f"{path_raw} -> {path_str}"

        if not repo_path.is_absolute():
            raise ConfigError(
                f"TARGET_REPOS entry '{label}' must be an absolute path "
                f"(got: {path_display})"
            )
        if not repo_path.is_dir():
            raise ConfigError(
                f"TARGET_REPOS entry '{label}' does not exist: {path_display}"
            )

        if not (repo_path / ".git").exists():
            result = subprocess.run(
                ["git", "-C", str(repo_path), "rev-parse", "--git-dir"],
                capture_output=True, text=True, encoding="utf-8"
            )
            if result.returncode != 0:
                raise ConfigError(
                    f"TARGET_REPOS entry '{label}' is not a git repository: "
                    f"{path_display}"
                )
        validated[label] = path_str
    return validated


def load_config(env_path: Path | None = None, sorta_root: Path | None = None) -> Config:
    """Load configuration from .env file and validate."""
    if sorta_root is None:
        sorta_root = Path(__file__).resolve().parent.parent

    if env_path is None:
        env_path = sorta_root / ".env"

    if not env_path.exists():
        raise ConfigError(f".env not found at {env_path}. Run the setup wizard first.")

    env = parse_env_file(env_path)

    # Required fields
    adapter = env.get("BOARD_ADAPTER", "")
    if not adapter:
        raise ConfigError("BOARD_ADAPTER not set (jira, linear, github-issues)")
    if adapter not in ("jira", "linear", "github-issues"):
        raise ConfigError(f"Unknown adapter: {adapter}")

    domain = env.get("BOARD_DOMAIN", "")
    if not domain:
        raise ConfigError("BOARD_DOMAIN not set")
    if not re.match(r"^[a-zA-Z0-9][a-zA-Z0-9.-]+[a-zA-Z0-9]$", domain):
        raise ConfigError(f"Invalid BOARD_DOMAIN: {domain}")

    project_key = env.get("BOARD_PROJECT_KEY", "")
    if not project_key:
        raise ConfigError("BOARD_PROJECT_KEY not set")

    api_token = env.get("BOARD_API_TOKEN", "")
    if not api_token and adapter != "github-issues":
        raise ConfigError(f"BOARD_API_TOKEN not set (required for {adapter} adapter)")

    target_repo = _resolve_target_repo(env.get("TARGET_REPO", ""), sorta_root)
    # Parse TARGET_REPOS structurally now; path/git validation runs at the
    # end of load_config().
    target_repos, default_repo = _parse_target_repos(
        env.get("TARGET_REPOS", ""),
        env.get("DEFAULT_REPO", ""),
    )

    # Settings with a non-empty default go through env_value / env_bool, so a
    # blank ``KEY=`` falls back to the default instead of becoming "" / False.
    runners_enabled = runners_enabled_from_env(env)

    # Parse deps booleans
    deps_enabled = env_bool(env, "DEPS_CHECK_ENABLED", False)
    deps_chain_enabled = env_bool(env, "DEPS_CHAIN_ENABLED", False)
    deps_parents = env_bool(env, "DEPS_CHECK_PARENTS", False)

    # Parse dry-run flag
    dry_run = env_bool(env, "DRY_RUN", False)

    # BYOK usage tracking.
    byok_usage_tracking = env_bool(env, "BYOK_USAGE_TRACKING_ENABLED", True)
    try:
        byok_budget_usd_monthly = float(env.get("BYOK_BUDGET_USD_MONTHLY", "0") or "0")
    except (TypeError, ValueError):
        byok_budget_usd_monthly = 0.0
    if byok_budget_usd_monthly < 0:
        byok_budget_usd_monthly = 0.0
    try:
        byok_budget_alert_pct = int(env.get("BYOK_BUDGET_ALERT_PCT", "80") or "80")
    except (TypeError, ValueError):
        byok_budget_alert_pct = 80
    if byok_budget_alert_pct < 0:
        byok_budget_alert_pct = 0
    if byok_budget_alert_pct > 100:
        byok_budget_alert_pct = 100

    # Load adapter config
    adapter_config_path = sorta_root / "adapters" / f"{adapter}.config.sh"
    statuses, transitions = load_adapter_config(adapter_config_path)

    team_server_url = env.get("SORTA_TEAM_SERVER_URL", "").strip()
    team_server_enabled = bool(team_server_url)

    # Dependency "done" lanes. The setup wizard always writes the key, often
    # blank (``DEPS_DONE_STATUSES=``), so fall back on an *empty* value --
    # not only a missing one -- or every blocked card stays blocked forever.
    deps_done_statuses = (
        env.get("DEPS_DONE_STATUSES", "").strip()
        or env.get("RUNNER_MERGE_TO", "").strip()
    )
    if deps_enabled and not deps_done_statuses:
        from sortafit.utils import log_warn as _log_warn
        _log_warn(
            "DEPS_CHECK_ENABLED=true but neither DEPS_DONE_STATUSES nor "
            "RUNNER_MERGE_TO is set -- every linked card will be treated as "
            "blocking. Set DEPS_DONE_STATUSES to your Done status ID(s)."
        )

    # Integer settings: blank -> default, junk -> ConfigError naming the key.
    poll_interval = _parse_int(env, "POLL_INTERVAL", 3600, minimum=0)
    legacy_interval = _parse_int(env, "POLL_INTERVAL", 0, minimum=0)
    poll_interval_active = (
        _parse_int(env, "POLL_INTERVAL_ACTIVE", 0, minimum=0) or legacy_interval or 300
    )
    poll_interval_idle = (
        _parse_int(env, "POLL_INTERVAL_IDLE", 0, minimum=0) or legacy_interval or 900
    )

    team_config_enabled = env_bool(env, "TEAM_CONFIG_ENABLED", False)
    cloud_companion_url = env.get("CLOUD_COMPANION_URL", "").strip()
    cloud_companion_token = env.get("CLOUD_COMPANION_TOKEN", "").strip()
    try:
        team_config_sync_timeout = int(env.get("TEAM_CONFIG_SYNC_TIMEOUT", "10") or "10")
    except (TypeError, ValueError):
        team_config_sync_timeout = 10
    if team_config_sync_timeout <= 0:
        team_config_sync_timeout = 10

    parallel_queue_enabled = env_bool(env, "PARALLEL_QUEUE_ENABLED", False)

    team_analytics_enabled = env_bool(env, "TEAM_ANALYTICS_ENABLED", True)
    try:
        sprint_length_days = max(1, int(env.get("SPRINT_LENGTH_DAYS", "14") or "14"))
    except (TypeError, ValueError):
        sprint_length_days = 14

    # The one deliberate exception to "blank means default": an explicitly
    # empty QUEUE_PRIORITY_LABELS= turns label scoring off.
    queue_priority_labels_raw = env.get(
        "QUEUE_PRIORITY_LABELS", "priority,urgent,p0,priority:high",
    )
    queue_priority_labels = [
        p.strip() for p in queue_priority_labels_raw.split(",") if p.strip()
    ]

    def _parse_float(name: str, default: float) -> float:
        raw = env.get(name, "")
        if not raw:
            return default
        try:
            return float(raw)
        except (TypeError, ValueError):
            from sortafit.utils import log_warn as _log_warn
            _log_warn(
                f"{name} is not a valid number ({raw!r}); defaulting to {default}."
            )
            return default

    queue_label_weight = _parse_float("QUEUE_LABEL_WEIGHT", 1000.0)
    queue_priority_field_weight = _parse_float("QUEUE_PRIORITY_FIELD_WEIGHT", 100.0)
    queue_age_weight = _parse_float("QUEUE_AGE_WEIGHT", 1.0)
    queue_bounce_penalty = _parse_float("QUEUE_BOUNCE_PENALTY", 50.0)
    queue_verbose_logging = env_bool(env, "QUEUE_VERBOSE_LOGGING", False)

    raw_concurrency = env.get("MAX_CONCURRENT_CARDS", "1") or "1"
    try:
        parsed_concurrency = int(raw_concurrency)
    except (TypeError, ValueError):
        from sortafit.utils import log_warn as _log_warn
        _log_warn(
            f"MAX_CONCURRENT_CARDS is not a valid integer ({raw_concurrency!r}); "
            f"defaulting to 1."
        )
        parsed_concurrency = 1
    if parsed_concurrency <= 0:
        from sortafit.utils import log_warn as _log_warn
        _log_warn(
            f"MAX_CONCURRENT_CARDS must be >= 1 (got {parsed_concurrency}); "
            f"coercing to 1."
        )
        parsed_concurrency = 1

    config = Config(
        board_adapter=adapter,
        board_domain=domain,
        board_project_key=project_key,
        board_api_token=api_token,
        board_email=env.get("BOARD_EMAIL", ""),
        target_repo=target_repo,
        target_repos=target_repos,
        default_repo=default_repo,
        git_base_branch=env_value(env, "GIT_BASE_BRANCH", "main"),
        git_release_branch=env.get("GIT_RELEASE_BRANCH", ""),
        setup_cmd=env.get("SETUP_CMD", "").strip(),
        permission_precheck=env_bool(env, "PERMISSION_PRECHECK", True),
        poll_interval=poll_interval,
        poll_interval_active=poll_interval_active,
        poll_interval_idle=poll_interval_idle,
        runners_enabled=runners_enabled,
        max_skip_retries=_parse_int(env, "MAX_SKIP_RETRIES", 3, minimum=0),
        max_concurrent_cards=parsed_concurrency,
        max_cards_refine=_parse_int(env, "MAX_CARDS_REFINE", 5, minimum=0),
        max_cards_architect=_parse_int(env, "MAX_CARDS_ARCHITECT", 5, minimum=0),
        max_cards_code=_parse_int(env, "MAX_CARDS_CODE", 2, minimum=0),
        max_cards_review=_parse_int(env, "MAX_CARDS_REVIEW", 10, minimum=0),
        max_cards_triage=_parse_int(env, "MAX_CARDS_TRIAGE", 5, minimum=0),
        max_cards_bounce=_parse_int(env, "MAX_CARDS_BOUNCE", 10, minimum=0),
        max_cards_merge=_parse_int(env, "MAX_CARDS_MERGE", 10, minimum=0),
        max_cards_documenter=_parse_int(env, "MAX_CARDS_DOCUMENTER", 5, minimum=0),
        runner_refine_from=env.get("RUNNER_REFINE_FROM", ""),
        runner_refine_to=env.get("RUNNER_REFINE_TO", ""),
        runner_refine_filter_type=env.get("RUNNER_REFINE_FILTER_TYPE", ""),
        runner_refine_agent=env.get("RUNNER_REFINE_AGENT", ""),
        runner_architect_from=env.get("RUNNER_ARCHITECT_FROM", ""),
        runner_architect_to=env.get("RUNNER_ARCHITECT_TO", ""),
        runner_architect_agent=env.get("RUNNER_ARCHITECT_AGENT", ""),
        runner_code_from=env.get("RUNNER_CODE_FROM", ""),
        runner_code_to=env.get("RUNNER_CODE_TO", ""),
        runner_code_agent=env.get("RUNNER_CODE_AGENT", ""),
        runner_review_from=env.get("RUNNER_REVIEW_FROM", ""),
        runner_review_to=env.get("RUNNER_REVIEW_TO", ""),
        runner_review_to_rejected=env.get("RUNNER_REVIEW_TO_REJECTED", ""),
        runner_review_agent=env.get("RUNNER_REVIEW_AGENT", ""),
        runner_triage_from=env.get("RUNNER_TRIAGE_FROM", ""),
        runner_triage_to=env.get("RUNNER_TRIAGE_TO", ""),
        # Blank deliberately means "all types" (an empty type filter matches
        # every card); only an absent key falls back to the Bug default.
        runner_triage_filter_type=env.get("RUNNER_TRIAGE_FILTER_TYPE", "Bug").strip(),
        runner_triage_agent=env.get("RUNNER_TRIAGE_AGENT", ""),
        runner_bounce_from=env.get("RUNNER_BOUNCE_FROM", ""),
        runner_bounce_to=env.get("RUNNER_BOUNCE_TO", ""),
        max_bounces=_parse_int(env, "MAX_BOUNCES", 3, minimum=0),
        max_conflict_bounces=_parse_int(env, "MAX_CONFLICT_BOUNCES", 3, minimum=0),
        runner_bounce_escalate=env.get("RUNNER_BOUNCE_ESCALATE", ""),
        runner_bounce_to_architect=env.get("RUNNER_BOUNCE_TO_ARCHITECT", ""),
        runner_merge_from=env.get("RUNNER_MERGE_FROM", ""),
        runner_merge_to=env.get("RUNNER_MERGE_TO", ""),
        merge_strategy=env_value(env, "MERGE_STRATEGY", "merge"),
        runner_documenter_from=env.get("RUNNER_DOCUMENTER_FROM", ""),
        runner_documenter_to=env.get("RUNNER_DOCUMENTER_TO", ""),
        docs_dir=env_value(env, "DOCS_DIR", "docs"),
        docs_organize_by=env_value(env, "DOCS_ORGANIZE_BY", "feature"),
        runner_documenter_agent=env.get("RUNNER_DOCUMENTER_AGENT", ""),
        runner_release_notes_agent=env.get("RUNNER_RELEASE_NOTES_AGENT", ""),
        max_diff_files=_parse_int(env, "MAX_DIFF_FILES", 0, minimum=0),
        max_diff_lines=_parse_int(env, "MAX_DIFF_LINES", 0, minimum=0),
        review_max_diff_chars=_parse_int(env, "REVIEW_MAX_DIFF_CHARS", 100000, minimum=1),
        git_protected_paths=[p.strip() for p in env.get("GIT_PROTECTED_PATHS", "").split(",") if p.strip()],
        dashboard_enabled=env_bool(env, "DASHBOARD_ENABLED", True),
        prompt_versioning=env_bool(env, "PROMPT_VERSIONING", True),
        smart_retry=env_bool(env, "SMART_RETRY", True),
        conflict_prevention=env_bool(env, "CONFLICT_PREVENTION", True),
        team_analytics_enabled=team_analytics_enabled,
        sprint_length_days=sprint_length_days,
        team_dashboard_enabled=env_bool(env, "TEAM_DASHBOARD_ENABLED", True),
        user_display_name=env.get("USER_DISPLAY_NAME", "").strip(),
        user_email=env.get("USER_EMAIL", "").strip(),
        team_config_enabled=team_config_enabled,
        cloud_companion_url=cloud_companion_url,
        cloud_companion_token=cloud_companion_token,
        team_config_sync_timeout=team_config_sync_timeout,
        parallel_queue_enabled=parallel_queue_enabled,
        queue_priority_labels=queue_priority_labels,
        queue_label_weight=queue_label_weight,
        queue_priority_field_weight=queue_priority_field_weight,
        queue_age_weight=queue_age_weight,
        queue_bounce_penalty=queue_bounce_penalty,
        queue_verbose_logging=queue_verbose_logging,
        claude_agent=env.get("CLAUDE_AGENT", ""),
        claude_timeout_minutes=_parse_int(env, "CLAUDE_TIMEOUT_MINUTES", 60, minimum=0),
        anthropic_api_key=env.get("ANTHROPIC_API_KEY", "").strip(),
        anthropic_validation_model=env.get("ANTHROPIC_VALIDATION_MODEL", "").strip(),
        byok_usage_tracking_enabled=byok_usage_tracking,
        byok_budget_usd_monthly=byok_budget_usd_monthly,
        byok_budget_alert_pct=byok_budget_alert_pct,
        gh_app_id=env.get("GH_APP_ID", ""),
        gh_app_installation_id=env.get("GH_APP_INSTALLATION_ID", ""),
        gh_app_private_key_path=env.get("GH_APP_PRIVATE_KEY_PATH", ""),
        event_logging=env_value(env, "EVENT_LOGGING", "on"),
        slack_webhook_url=env.get("SLACK_WEBHOOK_URL", "").strip(),
        teams_webhook_url=env.get("TEAMS_WEBHOOK_URL", "").strip(),
        approval_gates=_parse_approval_gates(env.get("APPROVAL_GATES", "")),
        team_server_url=team_server_url,
        team_server_token=env.get("SORTA_TEAM_SERVER_TOKEN", "").strip(),
        team_server_enabled=team_server_enabled,
        deps_check_enabled=deps_enabled,
        deps_chain_enabled=deps_chain_enabled,
        deps_done_statuses=deps_done_statuses,
        deps_comment_mode=env_value(env, "DEPS_COMMENT_MODE", "first"),
        deps_check_parents=deps_parents,
        dry_run=dry_run,
        adapter_statuses=statuses,
        adapter_transitions=transitions,
        sorta_root=str(sorta_root),
        explicit_env_keys=frozenset(
            key for key, value in env.items() if value.strip()
        ),
    )

    config.machine_id = get_machine_id()

    if config.target_repos:
        config.target_repos = _validate_target_repos(config.target_repos)
        _validate_base_branch_in_repos(
            config.target_repos, config.git_base_branch,
        )

    return config
