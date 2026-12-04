"""Sorta.Fit Anthropic model pricing table and BYOK cost helpers.

Used by the BYOK usage-tracking pipeline (TEAM-12) to estimate USD cost
for a Claude run when the CLI does not surface ``total_cost_usd`` itself.
The pricing table is intentionally code-resident -- model prices change
rarely and ship with a release. Update the table (and the ``UPDATED``
constant below) when Anthropic revises their public pricing.

Source: Anthropic's public model pricing table (per-million-token rates),
as of 2026-11.
"""
from __future__ import annotations

from decimal import Decimal

from sortafit.utils import log_warn

# Last manual refresh of the pricing table. Bump this when prices change.
UPDATED = "2026-12-03"

# Cache-write tokens bill at 1.25x the input rate (5-minute TTL); cache-read
# tokens at 0.1x the input rate unless a model publishes its own rate.
_CACHE_WRITE_MULTIPLIER = Decimal("1.25")
_CACHE_READ_MULTIPLIER = Decimal("0.1")


def _rates(
    input_rate: str,
    output_rate: str,
    *,
    cache_read: str | None = None,
    cache_creation: str | None = None,
) -> dict[str, Decimal]:
    """Build a rate row, deriving cache rates from the input rate by default."""
    inp = Decimal(input_rate)
    return {
        "input": inp,
        "output": Decimal(output_rate),
        "cache_creation": (
            Decimal(cache_creation) if cache_creation is not None
            else inp * _CACHE_WRITE_MULTIPLIER
        ),
        "cache_read": (
            Decimal(cache_read) if cache_read is not None
            else inp * _CACHE_READ_MULTIPLIER
        ),
    }


# Per-million-token USD rates. Keys are model-id prefixes; the longest
# matching prefix wins, so version-specific rows (``claude-opus-4-6``)
# override family rows (``claude-opus-4``) and dated ids such as
# ``claude-sonnet-4-5-20250929`` resolve without per-date entries.
_PRICING: dict[str, dict[str, Decimal]] = {
    # Fable
    "claude-fable-5-2": _rates("8", "40", cache_read="0.20"),
    "claude-fable-5-1": _rates("10", "50"),
    "claude-fable-5": _rates("10", "50"),
    # Mythos
    "claude-mythos-5-2": _rates("8", "40"),
    "claude-mythos-5-1": _rates("10", "50"),
    "claude-mythos-5": _rates("10", "50"),
    # Opus
    "claude-opus-5-5": _rates("4", "20", cache_read="0.20"),
    "claude-opus-5": _rates("5", "25"),
    "claude-opus-4-8": _rates("5", "25"),
    "claude-opus-4-7": _rates("5", "25"),
    "claude-opus-4-6": _rates("5", "25"),
    "claude-opus-4-5": _rates("5", "25"),
    # Opus 4.0 / 4.1 (``claude-opus-4-20250514``, ``claude-opus-4-1-...``).
    "claude-opus-4": _rates("15", "75"),
    # Sonnet
    "claude-sonnet-5-5": _rates("2", "10", cache_read="0.10"),
    "claude-sonnet-5": _rates("2", "10"),
    "claude-sonnet-4-6": _rates("3", "15"),
    "claude-sonnet-4-5": _rates("3", "15"),
    "claude-sonnet-4": _rates("3", "15"),
    # Haiku. Haiku 5.5 bills 0.10 / 0.50 for prompts up to 100K tokens and
    # 0.50 / 2.50 beyond that; the base tier is used here because this
    # table only produces estimates (the CLI's total_cost_usd wins when set).
    "claude-haiku-5-5": _rates("0.10", "0.50"),
    "claude-haiku-4-5": _rates("1", "5"),
    "claude-haiku-4": _rates("1", "5"),
    # Claude 3.x (published cache rates kept verbatim).
    "claude-3-7-sonnet": _rates("3.00", "15.00", cache_creation="3.75", cache_read="0.30"),
    "claude-3-5-sonnet": _rates("3.00", "15.00", cache_creation="3.75", cache_read="0.30"),
    "claude-3-5-haiku": _rates("0.80", "4.00", cache_creation="1.00", cache_read="0.08"),
    "claude-3-opus": _rates("15.00", "75.00", cache_creation="18.75", cache_read="1.50"),
    "claude-3-haiku": _rates("0.25", "1.25", cache_creation="0.30", cache_read="0.03"),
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
    model = model.strip().lower()
    best_prefix = ""
    for prefix in _PRICING:
        if model.startswith(prefix) and len(prefix) > len(best_prefix):
            best_prefix = prefix
    if not best_prefix:
        return None
    return _PRICING[best_prefix]


def _token_count(usage: dict, key: str) -> int:
    """Return a non-negative int token count; missing/malformed counts as 0."""
    try:
        return max(int(usage.get(key) or 0), 0)
    except (TypeError, ValueError):
        return 0


def estimate_cost(model: str | None, usage: dict | None) -> float:
    """Estimate the USD cost of a single Claude run.

    Prefers ``usage["total_cost_usd"]`` when the CLI provided it directly.
    Otherwise computes ``(input * input_rate + output * output_rate
    + cache_creation * cache_creation_rate + cache_read * cache_read_rate)
    / 1_000_000`` from the pricing table, using ``model`` (falling back to
    ``usage["model"]``). A missing, ``None``, ``"unknown"`` or unlisted
    model returns ``0.0`` and emits a one-time ``log_warn`` per process;
    missing or malformed token counts count as zero. Never raises.

    Returns a plain ``float`` rounded to 6 decimal places.
    """
    if not usage or not isinstance(usage, dict):
        return 0.0
    cli_cost = usage.get("total_cost_usd")
    if cli_cost is not None:
        try:
            return round(float(cli_cost), 6)
        except (TypeError, ValueError):
            pass

    if not isinstance(model, str) or not model.strip():
        model = usage.get("model")
    rates = _lookup_rates(model) if isinstance(model, str) else None
    if rates is None:
        model_name = model if isinstance(model, str) and model.strip() else "unknown"
        if model_name not in _WARNED_UNKNOWN_MODELS:
            _WARNED_UNKNOWN_MODELS.add(model_name)
            if model_name == "unknown":
                log_warn(
                    "Claude run reported no model id and no total_cost_usd; "
                    "recording its estimated cost as 0."
                )
            else:
                log_warn(
                    f"Unknown Claude model for cost estimation: {model_name!r}. "
                    f"Update sortafit/pricing.py to add this model."
                )
        return 0.0

    million = Decimal(1_000_000)
    total = (
        Decimal(_token_count(usage, "input_tokens")) * rates["input"]
        + Decimal(_token_count(usage, "output_tokens")) * rates["output"]
        + Decimal(_token_count(usage, "cache_creation_tokens")) * rates["cache_creation"]
        + Decimal(_token_count(usage, "cache_read_tokens")) * rates["cache_read"]
    ) / million
    return round(float(total), 6)


def is_byok_active(config=None) -> bool:
    """Return True when BYOK is in effect for the current run.

    Decided from ``config.anthropic_api_key`` (loaded from ``.env``) only.
    A shell-exported ``ANTHROPIC_API_KEY`` does **not** count: ``run_claude``
    strips it from the Claude subprocess when the .env key is empty, so the
    CLI bills the subscription and recording per-token costs would produce
    phantom ``claude_usage`` spend and budget alerts.

    Subscription mode returns False so the usage-tracking pipeline skips
    cost emission entirely.
    """
    if config is None:
        return False
    key = getattr(config, "anthropic_api_key", "") or ""
    return bool(isinstance(key, str) and key.strip())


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
