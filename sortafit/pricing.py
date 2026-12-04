"""Sorta.Fit Anthropic model pricing table and BYOK cost helpers.

Used by the BYOK usage-tracking pipeline (TEAM-12) to estimate USD cost
for a Claude run when the CLI does not surface ``total_cost_usd`` itself.
The pricing table is intentionally code-resident -- model prices change
rarely and ship with a release. Update the table (and the ``UPDATED``
constant below) when Anthropic revises their public pricing.

Source: https://www.anthropic.com/pricing  (per-million-token rates)
"""
from __future__ import annotations

import os
from decimal import Decimal

from sortafit.utils import log_warn

# Last manual refresh of the pricing table. Bump this when prices change.
UPDATED = "2026-05-06"

# Per-million-token USD rates. Keys match the prefix of the model id
# returned by the Claude CLI's ``result`` event (which usually carries a
# fully-qualified id like ``claude-3-5-sonnet-20241022``); the longest
# matching prefix wins so version-specific rows can override family-level
# defaults if needed.
_PRICING: dict[str, dict[str, Decimal]] = {
    # Claude 3.5 / 3.7 / 4.x Sonnet share the same standard rates today.
    "claude-3-5-sonnet": {
        "input": Decimal("3.00"),
        "output": Decimal("15.00"),
        "cache_creation": Decimal("3.75"),
        "cache_read": Decimal("0.30"),
    },
    "claude-3-7-sonnet": {
        "input": Decimal("3.00"),
        "output": Decimal("15.00"),
        "cache_creation": Decimal("3.75"),
        "cache_read": Decimal("0.30"),
    },
    "claude-sonnet-4": {
        "input": Decimal("3.00"),
        "output": Decimal("15.00"),
        "cache_creation": Decimal("3.75"),
        "cache_read": Decimal("0.30"),
    },
    "claude-3-5-haiku": {
        "input": Decimal("0.80"),
        "output": Decimal("4.00"),
        "cache_creation": Decimal("1.00"),
        "cache_read": Decimal("0.08"),
    },
    "claude-haiku-4": {
        "input": Decimal("0.80"),
        "output": Decimal("4.00"),
        "cache_creation": Decimal("1.00"),
        "cache_read": Decimal("0.08"),
    },
    "claude-3-opus": {
        "input": Decimal("15.00"),
        "output": Decimal("75.00"),
        "cache_creation": Decimal("18.75"),
        "cache_read": Decimal("1.50"),
    },
    "claude-opus-4": {
        "input": Decimal("15.00"),
        "output": Decimal("75.00"),
        "cache_creation": Decimal("18.75"),
        "cache_read": Decimal("1.50"),
    },
    "claude-3-haiku": {
        "input": Decimal("0.25"),
        "output": Decimal("1.25"),
        "cache_creation": Decimal("0.30"),
        "cache_read": Decimal("0.03"),
    },
}


# Track unknown models we've already warned about so the polling loop does
# not spam stderr cycle after cycle when an alias is missing from the table.
_WARNED_UNKNOWN_MODELS: set[str] = set()


def _lookup_rates(model: str) -> dict[str, Decimal] | None:
    """Return the rate dict for ``model`` or None when unknown.

    Matches the longest pricing-table prefix against the model id so a
    versioned id (e.g. ``claude-3-5-sonnet-20241022``) resolves to its
    family rates without needing per-version entries.
    """
    if not model or not isinstance(model, str):
        return None
    best_prefix = ""
    for prefix in _PRICING:
        if model.startswith(prefix) and len(prefix) > len(best_prefix):
            best_prefix = prefix
    if not best_prefix:
        return None
    return _PRICING[best_prefix]


def estimate_cost(model: str, usage: dict | None) -> float:
    """Estimate the USD cost of a single Claude run.

    Prefers ``usage["total_cost_usd"]`` when the CLI provided it directly.
    Otherwise computes ``(input * input_rate + output * output_rate
    + cache_creation * cache_creation_rate + cache_read * cache_read_rate)
    / 1_000_000`` from the pricing table. Unknown models return ``0.0``
    and emit a one-time ``log_warn`` per process.

    Returns a plain ``float`` rounded to 6 decimal places.
    """
    if not usage:
        return 0.0
    cli_cost = usage.get("total_cost_usd")
    if cli_cost is not None:
        try:
            return round(float(cli_cost), 6)
        except (TypeError, ValueError):
            pass

    rates = _lookup_rates(usage.get("model", ""))
    if rates is None:
        model_name = usage.get("model", "") or "unknown"
        if model_name not in _WARNED_UNKNOWN_MODELS:
            _WARNED_UNKNOWN_MODELS.add(model_name)
            log_warn(
                f"Unknown Claude model for cost estimation: {model_name!r}. "
                f"Update sortafit/pricing.py to add this model."
            )
        return 0.0

    million = Decimal(1_000_000)
    total = (
        Decimal(int(usage.get("input_tokens", 0))) * rates["input"]
        + Decimal(int(usage.get("output_tokens", 0))) * rates["output"]
        + Decimal(int(usage.get("cache_creation_tokens", 0))) * rates["cache_creation"]
        + Decimal(int(usage.get("cache_read_tokens", 0))) * rates["cache_read"]
    ) / million
    return round(float(total), 6)


def is_byok_active(config=None) -> bool:
    """Return True when BYOK is in effect for the current run.

    Considers BYOK active when either:

    * ``config.anthropic_api_key`` is non-empty -- the .env path, or
    * ``ANTHROPIC_API_KEY`` is set in the parent environment -- the shell
      export path. ``run_claude`` strips this from the child env when
      ``config.anthropic_api_key`` is empty so BYOK stays opt-in; we
      still treat it as a BYOK signal here so a shell-exported key without
      an .env entry does not silently fall back to subscription auth in
      every check.

    Subscription mode (neither set) returns False so the usage-tracking
    pipeline skips cost emission entirely.
    """
    if config is not None:
        key = (getattr(config, "anthropic_api_key", "") or "").strip()
        if key:
            return True
    return bool(os.environ.get("ANTHROPIC_API_KEY", "").strip())


def format_cost(cost: float) -> str:
    """Format a USD cost for serialization in event-log values.

    ``log_event`` stringifies all data values, so we pre-round to 4
    decimal places to keep the on-disk representation stable and parseable
    with ``float()`` during aggregation.
    """
    try:
        return f"{round(float(cost), 4):.4f}"
    except (TypeError, ValueError):
        return "0.0000"
