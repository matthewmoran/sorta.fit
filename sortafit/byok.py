"""Sorta.Fit BYOK validator — verifies an Anthropic API key with a live test call.

This module is shared by the polling-loop startup validation and the setup
wizard "Test API key" action so both code paths use identical logic.

Sensitive-data invariant: the API key is never logged, never echoed in error
messages, and never written to event logs.  Failures are reported via
categorized messages only.
"""
from __future__ import annotations

import json
import os

import requests

from sortafit.utils import log_error, log_warn

ANTHROPIC_API_HOST = "https://api.anthropic.com"
ANTHROPIC_VERSION = "2023-06-01"

# Default model used to prove auth + reachability with a 1-token request.
# Override with ``ANTHROPIC_VALIDATION_MODEL`` (in ``.env`` -- passed in via
# ``Config.anthropic_validation_model`` -- or the process environment) when
# this model is retired. The validator also detects model-not-found style
# errors at runtime and treats them as "key accepted" (see below) so a
# retired model never produces a misleading "invalid key" verdict.
DEFAULT_VALIDATION_MODEL = "claude-haiku-4-5"
DEFAULT_TIMEOUT = 10.0

# Outcomes of ``check_anthropic_key``.
KEY_VALID = "valid"            # the API accepted the key
KEY_INVALID = "invalid"        # definite auth rejection (HTTP 401/403) or empty key
KEY_UNVERIFIED = "unverified"  # could not tell: network error, 429, 5xx/529, other 4xx


def _validation_model(override: str | None = None) -> str:
    """Return the model identifier used for the validation request.

    Precedence: explicit ``override`` (from ``.env`` via Config), then the
    ``ANTHROPIC_VALIDATION_MODEL`` process environment variable, then
    ``DEFAULT_VALIDATION_MODEL``. Resolved per call.
    """
    return (
        (override or "").strip()
        or os.environ.get("ANTHROPIC_VALIDATION_MODEL", "").strip()
        or DEFAULT_VALIDATION_MODEL
    )


def _looks_like_model_alias_error(body_text: str) -> bool:
    """Best-effort detection of model-not-found / invalid-model API errors.

    Anthropic returns these as a 4xx with an error body whose ``type`` is
    ``not_found_error`` or ``invalid_request_error`` and whose ``message``
    mentions the model. Treat them as "key reachable, model alias needs
    update" rather than as auth failures.
    """
    if not body_text:
        return False
    lowered = body_text.lower()
    if "model" not in lowered:
        return False
    return (
        "not_found_error" in lowered
        or "invalid_request_error" in lowered
        or "not a valid model" in lowered
        or "model_not_found" in lowered
    )


def check_anthropic_key(
    key: str,
    *,
    timeout: float = DEFAULT_TIMEOUT,
    model: str | None = None,
) -> tuple[str, str]:
    """Check an Anthropic API key with a single lightweight live call.

    Issues a minimal ``/v1/messages`` request (max_tokens=1) which proves both
    auth and reachability without burning meaningful quota.

    Returns ``(status, message)`` where status is one of:
        ``KEY_VALID``      -- the key was accepted.
        ``KEY_INVALID``    -- a definite rejection (HTTP 401/403) or empty key.
        ``KEY_UNVERIFIED`` -- the check could not decide (timeout, connection
                              error, 429, 5xx/529 overload, other 4xx). Callers
                              should warn and carry on rather than abort.
    The message is suitable for users -- it never contains the key value or
    raw API response bodies.
    """
    if not key or not key.strip():
        return KEY_INVALID, "API key is empty"

    model_id = _validation_model(model)
    payload = json.dumps({
        "model": model_id,
        "max_tokens": 1,
        "messages": [{"role": "user", "content": "ping"}],
    }).encode("utf-8")

    headers = {
        "x-api-key": key.strip(),
        "anthropic-version": ANTHROPIC_VERSION,
        "content-type": "application/json",
    }

    try:
        response = requests.post(
            f"{ANTHROPIC_API_HOST}/v1/messages",
            data=payload,
            headers=headers,
            timeout=timeout,
        )
    except requests.exceptions.Timeout:
        log_warn("Anthropic API key check inconclusive: request timed out")
        return KEY_UNVERIFIED, "Could not reach Anthropic API: request timed out"
    except requests.exceptions.ConnectionError:
        log_warn("Anthropic API key check inconclusive: connection error")
        return KEY_UNVERIFIED, "Could not reach Anthropic API: connection error"
    except requests.exceptions.RequestException as exc:
        log_warn(f"Anthropic API key check inconclusive: {type(exc).__name__}")
        return KEY_UNVERIFIED, f"Could not reach Anthropic API: {type(exc).__name__}"

    status = response.status_code
    if 200 <= status < 300:
        return KEY_VALID, "ok"

    if status in (401, 403):
        log_error(f"Anthropic API key validation failed: HTTP {status}")
        return KEY_INVALID, f"Invalid API key (HTTP {status})"

    if status == 429:
        log_warn("Anthropic API key check inconclusive: HTTP 429")
        return KEY_UNVERIFIED, "Anthropic API rate limited the check (HTTP 429)"

    if status >= 500:
        log_warn(f"Anthropic API key check inconclusive: HTTP {status}")
        label = "overloaded" if status == 529 else "server error"
        return KEY_UNVERIFIED, f"Anthropic API {label} (HTTP {status})"

    # Detect "model not found" / "invalid model" errors so a retired model
    # doesn't masquerade as an auth failure. The presence of such an error
    # actually proves the key was accepted -- the request reached model
    # routing -- so report success with a hint instead of failing.
    body_text = ""
    try:
        body_text = response.text or ""
    except Exception:
        body_text = ""
    if _looks_like_model_alias_error(body_text):
        log_warn(
            "Anthropic API key validated, but the validation model "
            f"'{model_id}' was rejected. The key works; consider "
            "setting ANTHROPIC_VALIDATION_MODEL to a current model id."
        )
        return KEY_VALID, "ok (validation model alias outdated; key is valid)"

    log_warn(f"Anthropic API key check inconclusive: HTTP {status}")
    return KEY_UNVERIFIED, f"Anthropic API rejected the request (HTTP {status})"


def validate_anthropic_key(
    key: str,
    *,
    timeout: float = DEFAULT_TIMEOUT,
    model: str | None = None,
) -> tuple[bool, str]:
    """Boolean wrapper around ``check_anthropic_key`` (kept for the wizard).

    Returns ``(True, "ok")`` only when the key was positively accepted;
    both ``KEY_INVALID`` and ``KEY_UNVERIFIED`` map to ``False`` with a
    user-facing message.
    """
    status, message = check_anthropic_key(key, timeout=timeout, model=model)
    return status == KEY_VALID, message
