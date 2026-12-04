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

# Default model used to prove auth + reachability. Anthropic occasionally
# rotates the "latest" aliases; when that happens, set
# ``ANTHROPIC_VALIDATION_MODEL`` in the environment to override without
# having to ship a new release. The validator also detects model-not-found
# style errors at runtime and treats them as "key reachable" (see below)
# so a stale alias never produces a misleading "invalid key" verdict.
DEFAULT_VALIDATION_MODEL = "claude-3-5-haiku-latest"
DEFAULT_TIMEOUT = 10.0


def _validation_model() -> str:
    """Return the model identifier used for the validation request.

    Resolved per-call so ``ANTHROPIC_VALIDATION_MODEL`` can be set at
    startup without re-importing the module.
    """
    return os.environ.get("ANTHROPIC_VALIDATION_MODEL", "").strip() or DEFAULT_VALIDATION_MODEL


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


def validate_anthropic_key(
    key: str,
    *,
    timeout: float = DEFAULT_TIMEOUT,
) -> tuple[bool, str]:
    """Validate an Anthropic API key with a single lightweight live call.

    Issues a minimal ``/v1/messages`` request (max_tokens=1) which proves both
    auth and reachability without burning meaningful quota.

    Returns:
        ``(True, "ok")`` on success.
        ``(False, <message>)`` on failure.  The message is suitable for users —
        it never contains the key value or raw API response bodies.
    """
    if not key or not key.strip():
        return False, "API key is empty"

    payload = json.dumps({
        "model": _validation_model(),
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
        log_error("Anthropic API key validation failed: request timed out")
        return False, "Could not reach Anthropic API: request timed out"
    except requests.exceptions.ConnectionError:
        log_error("Anthropic API key validation failed: connection error")
        return False, "Could not reach Anthropic API: connection error"
    except requests.exceptions.RequestException as exc:
        log_error(f"Anthropic API key validation failed: {type(exc).__name__}")
        return False, f"Could not reach Anthropic API: {type(exc).__name__}"

    status = response.status_code
    if 200 <= status < 300:
        return True, "ok"

    if status in (401, 403):
        log_error(f"Anthropic API key validation failed: HTTP {status}")
        return False, f"Invalid API key (HTTP {status})"

    # Detect "model not found" / "invalid model" errors so a stale alias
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
            "Anthropic API key validated, but the validation model alias "
            f"'{_validation_model()}' was rejected. The key works; consider "
            "setting ANTHROPIC_VALIDATION_MODEL to a current model id."
        )
        return True, "ok (validation model alias outdated; key is valid)"

    log_error(f"Anthropic API key validation failed: HTTP {status}")
    return False, f"Anthropic API rejected the request (HTTP {status})"
