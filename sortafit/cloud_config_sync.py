"""Sorta.Fit team config sync — pull shared runner settings from the cloud.

This feature lets a team admin store runner settings, lane routing, and
prompt customizations on a companion server and have local sorta.fit
instances pull those defaults at the start of each polling cycle. Local ``.env`` values continue to win as overrides — the
sync skips any key that the operator set explicitly in their own .env.

Endpoint contract (TEAM-15):
    GET /api/v1/team-config
    Authorization: Bearer <CLOUD_COMPANION_TOKEN>
    Response: 200 OK with JSON object keyed by Config attribute name,
        plus an optional ``"prompts": {"<file.md>": "<content>", ...}``
        block carrying prompt overrides.

Failure modes (network error, non-200, HTML body, malformed JSON,
timeout, oversized payload) all log a warning, emit a
``team_config_sync_failed`` event, and return ``SyncResult(ok=False)``
so the loop continues running with the previously-known config. The
loop is never blocked by an unreachable companion.

Config is loaded once at startup, so the sync remembers each key's
pre-sync (baseline) value the first time it overrides it. When a later
successful sync no longer carries that key (removed on the server, or now
rejected), the baseline value is restored. When the sync is inactive
(disabled / not configured) the cached team prompts are removed so they
stop overriding the bundled prompts.
"""
from __future__ import annotations

import copy
import json
import re
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import TYPE_CHECKING, Any

import requests

from sortafit.events import log_event
from sortafit.utils import log_info, log_warn

if TYPE_CHECKING:
    from sortafit.config import Config


# Cap incoming payloads to a sane size so a misbehaving companion can't
# exhaust memory writing prompts to disk. 256 KiB is comfortably above
# the size of every bundled prompt put together.
_MAX_PAYLOAD_BYTES = 256 * 1024

# Cache directory (relative to ``sorta_root``) where prompt overrides
# from the team config are written.
_PROMPT_CACHE_DIR = Path(".sorta") / "team-prompts"

# Filenames that may be written into the prompt cache. Reject anything
# containing path separators or parent-dir traversal so a malicious or
# buggy companion can't write outside the cache.
_SAFE_PROMPT_NAME = re.compile(r"^[A-Za-z0-9._-]+\.md$")

# Config attributes the cloud companion may override. The list is an
# allowlist (never a denylist) so a future Config field is opt-in rather
# than accidentally synced. Board credentials, GitHub App secrets, team
# server / companion tokens, and ``target_repo`` are intentionally excluded.
_ALLOWED_KEYS: frozenset[str] = frozenset({
    # Polling / batch sizes
    "poll_interval", "poll_interval_active", "poll_interval_idle",
    "max_skip_retries",
    "max_cards_refine", "max_cards_architect", "max_cards_code",
    "max_cards_review", "max_cards_triage", "max_cards_bounce",
    "max_cards_merge", "max_cards_documenter",
    # Lane routing
    "runner_refine_from", "runner_refine_to", "runner_refine_filter_type",
    "runner_refine_agent",
    "runner_architect_from", "runner_architect_to", "runner_architect_agent",
    "runner_code_from", "runner_code_to", "runner_code_agent",
    "runner_review_from", "runner_review_to", "runner_review_to_rejected",
    "runner_review_agent",
    "runner_triage_from", "runner_triage_to", "runner_triage_filter_type",
    "runner_triage_agent",
    "runner_bounce_from", "runner_bounce_to", "runner_bounce_escalate",
    "runner_bounce_to_architect",
    "runner_merge_from", "runner_merge_to",
    "runner_documenter_from", "runner_documenter_to",
    "runner_documenter_agent", "runner_release_notes_agent",
    "max_bounces", "max_conflict_bounces",
    # Strategy / agents
    "merge_strategy", "claude_agent",
    # Runners enabled
    "runners_enabled",
    # Diff limits & protected paths
    "max_diff_files", "max_diff_lines", "review_max_diff_chars",
    "git_protected_paths",
    # Docs
    "docs_dir", "docs_organize_by",
    # Dependency detection
    "deps_check_enabled", "deps_chain_enabled", "deps_done_statuses",
    "deps_comment_mode", "deps_check_parents",
    # Feature toggles operators commonly tune team-wide
    "dashboard_enabled", "prompt_versioning", "smart_retry",
    # Queue ordering knobs
    "queue_priority_labels", "queue_label_weight",
    "queue_priority_field_weight", "queue_age_weight",
    "queue_bounce_penalty", "queue_verbose_logging",
    # Claude CLI wall-clock limit per run (CLAUDE_TIMEOUT_MINUTES; 0 = none)
    "claude_timeout_minutes",
})

# Lower bounds for synced int keys, mirroring the ``minimum=`` that
# ``load_config`` applies to the same keys in ``.env`` -- a team config must
# not push a value the local ``.env`` would be refused for.
_INT_MINIMUMS: dict[str, int] = {
    "poll_interval": 0, "poll_interval_active": 0, "poll_interval_idle": 0,
    "max_skip_retries": 0,
    "max_cards_refine": 0, "max_cards_architect": 0, "max_cards_code": 0,
    "max_cards_review": 0, "max_cards_triage": 0, "max_cards_bounce": 0,
    "max_cards_merge": 0, "max_cards_documenter": 0,
    "max_bounces": 0, "max_conflict_bounces": 0,
    "max_diff_files": 0, "max_diff_lines": 0, "review_max_diff_chars": 1,
    "claude_timeout_minutes": 0,
}


# Private attribute stashed on the ``Config`` instance holding the
# pre-sync value of every key the team config currently overrides.
# Kept on the instance (not module state) so separate configs -- e.g. in
# tests -- never share baselines.
_BASELINE_ATTR = "_team_config_baseline"


def _baseline(config: "Config") -> dict[str, Any]:
    """Return (creating on first use) the per-config baseline store."""
    store = getattr(config, _BASELINE_ATTR, None)
    if not isinstance(store, dict):
        store = {}
        setattr(config, _BASELINE_ATTR, store)
    return store


def _attr_to_env_key(attr: str) -> str:
    """Map a Config attribute name to its ``.env`` key form."""
    return attr.upper()


def _config_field_types() -> dict[str, Any]:
    """Return a mapping of Config field name -> declared annotation."""
    from sortafit.config import Config as _Config
    types: dict[str, Any] = {}
    for f in fields(_Config):
        types[f.name] = f.type
    return types


@dataclass
class SyncResult:
    """Outcome of a single ``sync_team_config`` call.

    ``overridden``: attributes the cloud successfully merged into config.
    ``skipped_locally``: attributes the cloud sent that the local .env
        had set explicitly (local wins).
    ``rejected_keys``: payload keys not on the allowlist (silently
        dropped — protected attributes never reach the merge step).
    ``ok``: True on a clean sync; False when an HTTP/parse/IO failure
        occurred. ``reason`` carries a short human-readable explanation
        for failure cases (otherwise empty).
    ``prompts_written``: number of prompt files written to the cache.
    ``reverted``: attributes a previous sync had overridden that this
        payload no longer (validly) carries, restored to their pre-sync
        value.
    """

    ok: bool = True
    overridden: list[str] = field(default_factory=list)
    skipped_locally: list[str] = field(default_factory=list)
    rejected_keys: list[str] = field(default_factory=list)
    prompts_written: int = 0
    reason: str = ""
    reverted: list[str] = field(default_factory=list)


def _normalize_url(raw: str) -> str:
    """Return the fully-qualified team-config endpoint URL.

    Accepts a host with or without scheme and with or without a trailing
    slash. Adds ``https://`` when missing and appends
    ``/api/v1/team-config``.
    """
    url = raw.strip().rstrip("/")
    if "://" not in url:
        url = f"https://{url}"
    return f"{url}/api/v1/team-config"


def _coerce_value(attr: str, value: Any, annotated_type: Any) -> Any:
    """Coerce a raw payload value to the type the Config field expects.

    Returns the coerced value or raises ``ValueError`` / ``TypeError``
    when the value is incompatible — the caller skips that key and
    records it as a failure. Handles the common cases:
    bool / int / float / str / list[str].
    """
    type_str = annotated_type if isinstance(annotated_type, str) else getattr(
        annotated_type, "__name__", str(annotated_type)
    )

    if type_str == "bool" or annotated_type is bool:
        if isinstance(value, bool):
            return value
        if isinstance(value, str):
            v = value.strip().lower()
            if v in ("true", "1", "yes", "on"):
                return True
            if v in ("false", "0", "no", "off"):
                return False
        raise ValueError(f"cannot coerce {value!r} to bool for {attr}")

    if type_str == "int" or annotated_type is int:
        if isinstance(value, bool):
            raise ValueError(f"refusing to coerce bool to int for {attr}")
        if isinstance(value, float):
            # JSON numbers like 7.0 are fine; 1.5 would be silently truncated.
            if not value.is_integer():
                raise ValueError(f"expected a whole number for {attr}, got {value!r}")
            value = int(value)
        result = int(value)
        minimum = _INT_MINIMUMS.get(attr)
        if minimum is not None and result < minimum:
            raise ValueError(f"{attr} must be at least {minimum} (got {result})")
        return result

    if type_str == "float" or annotated_type is float:
        if isinstance(value, bool):
            raise ValueError(f"refusing to coerce bool to float for {attr}")
        return float(value)

    if type_str == "str" or annotated_type is str:
        if isinstance(value, str):
            return value
        raise ValueError(f"expected str for {attr}, got {type(value).__name__}")

    if type_str.startswith("list") or annotated_type is list:
        if isinstance(value, list):
            return [str(v) for v in value]
        if isinstance(value, str):
            return [p.strip() for p in value.split(",") if p.strip()]
        raise ValueError(f"expected list/str for {attr}, got {type(value).__name__}")

    if type_str.startswith("dict") or annotated_type is dict:
        if isinstance(value, dict):
            return value
        raise ValueError(f"expected dict for {attr}, got {type(value).__name__}")

    return value


def _write_prompt_cache(sorta_root: str, prompts: dict[str, str]) -> int:
    """Write ``prompts`` to ``<sorta_root>/.sorta/team-prompts/``.

    Stale ``*.md`` files in the cache that aren't in the new payload
    are removed so server-side deletions propagate. Returns the count
    of files written. Filenames containing path separators or parent
    traversal are rejected to keep the writer inside its own directory.
    """
    cache_dir = Path(sorta_root) / _PROMPT_CACHE_DIR
    cache_dir.mkdir(parents=True, exist_ok=True)

    keep: set[str] = set()
    written = 0
    if isinstance(prompts, dict):
        for name, content in prompts.items():
            if not isinstance(name, str) or not isinstance(content, str):
                log_warn(
                    f"team config sync: skipping prompt with non-string "
                    f"name/content ({type(name).__name__}/{type(content).__name__})"
                )
                continue
            if not _SAFE_PROMPT_NAME.match(name):
                log_warn(
                    f"team config sync: rejecting unsafe prompt filename {name!r}"
                )
                continue
            target = cache_dir / name
            target.write_text(content, encoding="utf-8")
            keep.add(name)
            written += 1

    for existing in cache_dir.iterdir():
        if existing.is_file() and existing.name not in keep:
            try:
                existing.unlink()
            except OSError:
                pass

    return written


def _clear_prompt_cache(sorta_root: str) -> None:
    """Remove cached team prompts when the sync is not active.

    Runners prefer ``.sorta/team-prompts/<name>`` over the bundled prompt
    whenever the file exists, so leftovers from an earlier sync-enabled
    run would keep overriding the bundled prompts after the operator
    turned sync off. Best-effort: errors are logged, never raised.
    """
    cache_dir = Path(sorta_root) / _PROMPT_CACHE_DIR
    try:
        entries = list(cache_dir.iterdir()) if cache_dir.is_dir() else []
    except OSError as exc:
        log_warn(f"Team config sync: could not list prompt cache: {exc}")
        return
    removed = 0
    for existing in entries:
        if existing.is_file() and existing.suffix == ".md":
            try:
                existing.unlink()
                removed += 1
            except OSError as exc:
                log_warn(f"Team config sync: could not remove cached prompt {existing.name}: {exc}")
    if removed:
        log_info(
            f"Team config sync inactive: removed {removed} cached team prompt(s); "
            f"bundled prompts are in effect."
        )


def _fetch_payload(config: "Config") -> dict:
    """Fetch and validate the team config payload from the cloud companion.

    Raises ``ValueError`` (with a short reason) or
    ``requests.RequestException`` on any failure so the caller can log
    and emit a single ``team_config_sync_failed`` event.
    """
    url = _normalize_url(config.cloud_companion_url)
    headers = {
        "Authorization": f"Bearer {config.cloud_companion_token}",
        "Accept": "application/json",
    }
    resp = requests.get(url, headers=headers, timeout=config.team_config_sync_timeout)

    if resp.status_code >= 400:
        raise ValueError(f"HTTP {resp.status_code}")

    body = resp.text
    if body and body[0] == "<":
        raise ValueError("received HTML instead of JSON")

    if len(resp.content) > _MAX_PAYLOAD_BYTES:
        raise ValueError(
            f"payload too large ({len(resp.content)} > {_MAX_PAYLOAD_BYTES} bytes)"
        )

    try:
        data = resp.json()
    except (ValueError, json.JSONDecodeError) as exc:
        raise ValueError(f"malformed JSON: {exc}") from exc

    if not isinstance(data, dict):
        raise ValueError(f"expected JSON object, got {type(data).__name__}")

    return data


def sync_team_config(config: "Config") -> SyncResult:
    """Pull team config from the cloud companion and merge it into ``config``.

    No-op (returns ``SyncResult(ok=True)`` without HTTP) when the
    feature is disabled (``TEAM_CONFIG_ENABLED`` is not ``true``) or
    the companion URL/token are not configured. Failure modes are
    swallowed: a warning is logged, a structured event is emitted, and
    the existing config is left untouched.
    """
    if not config.team_config_enabled:
        _clear_prompt_cache(config.sorta_root)
        return SyncResult(ok=True, reason="disabled")
    if not config.cloud_companion_url or not config.cloud_companion_token:
        _clear_prompt_cache(config.sorta_root)
        return SyncResult(ok=True, reason="not_configured")

    log_event("team_config_sync_started", config, runner_name="loop")

    try:
        payload = _fetch_payload(config)
    except requests.RequestException as exc:
        reason = f"network error: {exc}"
        log_warn(f"Team config sync failed: {reason}")
        log_event(
            "team_config_sync_failed", config,
            runner_name="loop", reason=reason[:200],
        )
        return SyncResult(ok=False, reason=reason)
    except ValueError as exc:
        reason = str(exc)
        log_warn(f"Team config sync failed: {reason}")
        log_event(
            "team_config_sync_failed", config,
            runner_name="loop", reason=reason[:200],
        )
        return SyncResult(ok=False, reason=reason)

    prompts = payload.pop("prompts", {}) if isinstance(payload, dict) else {}
    if prompts and not isinstance(prompts, dict):
        log_warn(
            f"Team config sync: 'prompts' must be an object, got "
            f"{type(prompts).__name__}; ignoring."
        )
        prompts = {}

    field_types = _config_field_types()
    explicit_env = config.explicit_env_keys or frozenset()

    overridden: list[str] = []
    skipped_locally: list[str] = []
    rejected_keys: list[str] = []
    baseline = _baseline(config)

    for key, value in payload.items():
        if key not in _ALLOWED_KEYS:
            rejected_keys.append(key)
            continue

        env_key = _attr_to_env_key(key)
        if env_key in explicit_env:
            skipped_locally.append(key)
            continue

        if key not in field_types:
            rejected_keys.append(key)
            continue

        try:
            coerced = _coerce_value(key, value, field_types[key])
        except (TypeError, ValueError) as exc:
            log_warn(
                f"Team config sync: ignoring {key!r} (type mismatch: {exc})"
            )
            rejected_keys.append(key)
            continue

        if key not in baseline:
            baseline[key] = copy.deepcopy(getattr(config, key))
        setattr(config, key, coerced)
        overridden.append(key)

    # Restore keys a previous sync overrode that this payload no longer
    # (validly) sets -- otherwise a setting deleted on the server would
    # keep its synced value for the life of the process.
    applied = set(overridden)
    reverted: list[str] = []
    for key in list(baseline):
        if key in applied:
            continue
        setattr(config, key, baseline.pop(key))
        reverted.append(key)
    if reverted:
        log_info(
            f"Team config sync: reverted {len(reverted)} key(s) no longer set "
            f"by the team config: {', '.join(sorted(reverted))}"
        )

    try:
        prompts_written = _write_prompt_cache(config.sorta_root, prompts)
    except OSError as exc:
        log_warn(f"Team config sync: prompt cache write failed: {exc}")
        prompts_written = 0

    log_event(
        "team_config_sync_completed", config,
        runner_name="loop",
        overridden_count=len(overridden),
        skipped_local_count=len(skipped_locally),
        rejected_keys_count=len(rejected_keys),
        prompts_count=prompts_written,
        reverted_count=len(reverted),
    )
    if overridden:
        log_info(
            f"Team config sync: applied {len(overridden)} override(s) "
            f"({len(skipped_locally)} skipped due to local .env)."
        )

    return SyncResult(
        ok=True,
        overridden=overridden,
        skipped_locally=skipped_locally,
        rejected_keys=rejected_keys,
        prompts_written=prompts_written,
        reverted=reverted,
    )
