"""Unit tests for sortafit.pricing -- BYOK cost estimation."""
from __future__ import annotations

import pytest

import sortafit.pricing as pricing
from sortafit.pricing import estimate_cost, format_cost, is_byok_active


class TestEstimateCost:
    def test_prefers_total_cost_usd_when_provided(self):
        usage = {
            "model": "claude-3-5-sonnet-20241022",
            "input_tokens": 999_999_999,
            "output_tokens": 999_999_999,
            "cache_creation_tokens": 0,
            "cache_read_tokens": 0,
            "total_cost_usd": 0.123,
        }
        assert estimate_cost(usage["model"], usage) == 0.123

    def test_known_sonnet_rates(self):
        # 1,000,000 input + 1,000,000 output at sonnet 3.50 / 15.00 per M.
        usage = {
            "model": "claude-3-5-sonnet-20241022",
            "input_tokens": 1_000_000,
            "output_tokens": 1_000_000,
            "cache_creation_tokens": 0,
            "cache_read_tokens": 0,
            "total_cost_usd": None,
        }
        # 1.0 * 3.0 + 1.0 * 15.0 = 18.0
        assert round(estimate_cost(usage["model"], usage), 4) == 18.0

    def test_haiku_rates(self):
        usage = {
            "model": "claude-3-5-haiku-latest",
            "input_tokens": 1_000_000,
            "output_tokens": 1_000_000,
            "cache_creation_tokens": 0,
            "cache_read_tokens": 0,
            "total_cost_usd": None,
        }
        # 1.0 * 0.80 + 1.0 * 4.00 = 4.80
        assert round(estimate_cost(usage["model"], usage), 4) == 4.8

    def test_cache_tokens_priced(self):
        usage = {
            "model": "claude-3-5-sonnet-20241022",
            "input_tokens": 0,
            "output_tokens": 0,
            "cache_creation_tokens": 1_000_000,
            "cache_read_tokens": 1_000_000,
            "total_cost_usd": None,
        }
        # 1.0 * 3.75 + 1.0 * 0.30 = 4.05
        assert round(estimate_cost(usage["model"], usage), 4) == 4.05

    def test_unknown_model_returns_zero(self, capsys):
        # Reset the warned-set so the warning is asserted afresh.
        pricing._WARNED_UNKNOWN_MODELS.clear()
        usage = {
            "model": "totally-unknown-model",
            "input_tokens": 1_000_000,
            "output_tokens": 1_000_000,
            "cache_creation_tokens": 0,
            "cache_read_tokens": 0,
            "total_cost_usd": None,
        }
        assert estimate_cost(usage["model"], usage) == 0.0
        captured = capsys.readouterr()
        assert "totally-unknown-model" in captured.err

    def test_unknown_model_warns_only_once(self, capsys):
        pricing._WARNED_UNKNOWN_MODELS.clear()
        usage = {
            "model": "second-unknown",
            "input_tokens": 0,
            "output_tokens": 0,
            "cache_creation_tokens": 0,
            "cache_read_tokens": 0,
            "total_cost_usd": None,
        }
        estimate_cost(usage["model"], usage)
        first = capsys.readouterr()
        estimate_cost(usage["model"], usage)
        second = capsys.readouterr()
        assert "second-unknown" in first.err
        assert "second-unknown" not in second.err

    def test_none_usage_returns_zero(self):
        assert estimate_cost("claude-3-5-sonnet-20241022", None) == 0.0

    def test_total_cost_usd_can_be_zero(self):
        # CLI may legitimately report 0.0 for cached-only requests; do not
        # fall back to the table when the field is present.
        usage = {
            "model": "claude-3-5-sonnet-20241022",
            "input_tokens": 0,
            "output_tokens": 0,
            "cache_creation_tokens": 0,
            "cache_read_tokens": 0,
            "total_cost_usd": 0.0,
        }
        assert estimate_cost(usage["model"], usage) == 0.0

    def test_malformed_total_cost_falls_back_to_table(self):
        usage = {
            "model": "claude-3-5-sonnet-20241022",
            "input_tokens": 1_000_000,
            "output_tokens": 0,
            "cache_creation_tokens": 0,
            "cache_read_tokens": 0,
            "total_cost_usd": "not-a-number",
        }
        # Bad string -> falls back to table; 1M input * 3.0 = 3.0
        assert round(estimate_cost(usage["model"], usage), 4) == 3.0


def _usage(model, *, inp=0, out=0, cw=0, cr=0):
    return {
        "model": model,
        "input_tokens": inp,
        "output_tokens": out,
        "cache_creation_tokens": cw,
        "cache_read_tokens": cr,
        "total_cost_usd": None,
    }


def _cost_per_million(model):
    """Return (input, output, cache_write, cache_read) USD per 1M tokens."""
    M = 1_000_000
    return (
        round(estimate_cost(model, _usage(model, inp=M)), 6),
        round(estimate_cost(model, _usage(model, out=M)), 6),
        round(estimate_cost(model, _usage(model, cw=M)), 6),
        round(estimate_cost(model, _usage(model, cr=M)), 6),
    )


class TestCurrentRates:
    """Rates from Anthropic's model table as of 2026-11 (USD per 1M tokens).

    Cache write = 1.25x input (5-minute TTL); cache read = 0.1x input
    unless the table publishes a specific cache-read rate.
    """

    @pytest.mark.parametrize("model,expected", [
        ("claude-fable-5-2", (8.0, 40.0, 10.0, 0.20)),
        ("claude-fable-5-1", (10.0, 50.0, 12.5, 1.0)),
        ("claude-fable-5", (10.0, 50.0, 12.5, 1.0)),
        ("claude-mythos-5-2", (8.0, 40.0, 10.0, 0.8)),
        ("claude-mythos-5-1", (10.0, 50.0, 12.5, 1.0)),
        ("claude-mythos-5", (10.0, 50.0, 12.5, 1.0)),
        ("claude-opus-5-5", (4.0, 20.0, 5.0, 0.20)),
        ("claude-opus-5", (5.0, 25.0, 6.25, 0.5)),
        ("claude-opus-4-8", (5.0, 25.0, 6.25, 0.5)),
        ("claude-opus-4-7", (5.0, 25.0, 6.25, 0.5)),
        ("claude-opus-4-6", (5.0, 25.0, 6.25, 0.5)),
        ("claude-opus-4-5-20251101", (5.0, 25.0, 6.25, 0.5)),
        ("claude-opus-4-1-20250805", (15.0, 75.0, 18.75, 1.5)),
        ("claude-opus-4-20250514", (15.0, 75.0, 18.75, 1.5)),
        ("claude-sonnet-5-5", (2.0, 10.0, 2.5, 0.10)),
        ("claude-sonnet-5", (2.0, 10.0, 2.5, 0.2)),
        ("claude-sonnet-4-6", (3.0, 15.0, 3.75, 0.3)),
        ("claude-sonnet-4-5-20250929", (3.0, 15.0, 3.75, 0.3)),
        ("claude-sonnet-4-20250514", (3.0, 15.0, 3.75, 0.3)),
        ("claude-haiku-5-5", (0.10, 0.50, 0.125, 0.01)),
        ("claude-haiku-4-5-20251001", (1.0, 5.0, 1.25, 0.1)),
        ("claude-haiku-4", (1.0, 5.0, 1.25, 0.1)),
        # Claude 3.x rows are kept unchanged.
        ("claude-3-5-sonnet-20241022", (3.0, 15.0, 3.75, 0.3)),
        ("claude-3-7-sonnet-20250219", (3.0, 15.0, 3.75, 0.3)),
        ("claude-3-5-haiku-20241022", (0.8, 4.0, 1.0, 0.08)),
        ("claude-3-opus-20240229", (15.0, 75.0, 18.75, 1.5)),
        ("claude-3-haiku-20240307", (0.25, 1.25, 0.30, 0.03)),
    ])
    def test_rates(self, model, expected):
        assert _cost_per_million(model) == pytest.approx(expected)

    def test_specific_prefix_beats_family_prefix(self):
        # claude-opus-4-6 must not fall back to the 15/75 claude-opus-4 row.
        assert _cost_per_million("claude-opus-4-6")[0] == 5.0
        # claude-opus-5-5 must not fall back to claude-opus-5.
        assert _cost_per_million("claude-opus-5-5")[0] == 4.0

    def test_model_id_matching_is_case_insensitive(self):
        assert _cost_per_million("Claude-Sonnet-4-6")[0] == 3.0

    def test_updated_constant_bumped(self):
        assert pricing.UPDATED >= "2026-11-01"


class TestEstimateCostGracefulModel:
    def test_explicit_model_argument_used_when_usage_lacks_model(self):
        usage = _usage(None, inp=1_000_000)
        del usage["model"]
        assert estimate_cost("claude-sonnet-4-6", usage) == 3.0

    def test_none_model_everywhere_returns_zero(self, capsys):
        pricing._WARNED_UNKNOWN_MODELS.clear()
        usage = _usage(None, inp=1_000_000)
        assert estimate_cost(None, usage) == 0.0
        assert "model" in capsys.readouterr().err.lower()

    def test_unknown_sentinel_returns_zero_without_crash(self, capsys):
        # claude.py records "unknown" when the CLI result event has no model.
        pricing._WARNED_UNKNOWN_MODELS.clear()
        usage = _usage("unknown", inp=1_000_000)
        assert estimate_cost("unknown", usage) == 0.0

    def test_unknown_model_still_uses_cli_cost(self):
        usage = _usage("unknown", inp=1_000_000)
        usage["total_cost_usd"] = 0.42
        assert estimate_cost("unknown", usage) == 0.42

    def test_none_and_bad_token_counts_count_as_zero(self):
        usage = {
            "model": "claude-sonnet-4-6",
            "input_tokens": None,
            "output_tokens": "oops",
            "cache_creation_tokens": 1_000_000,
            "total_cost_usd": None,
        }
        # Missing cache_read, None input, bad output -> only cache write counts.
        assert estimate_cost("claude-sonnet-4-6", usage) == 3.75

    def test_non_dict_usage_returns_zero(self):
        assert estimate_cost("claude-sonnet-4-6", "garbage") == 0.0


class TestFormatCost:
    def test_rounds_to_four_decimals(self):
        assert format_cost(0.123456) == "0.1235"

    def test_handles_zero(self):
        assert format_cost(0) == "0.0000"

    def test_handles_invalid(self):
        assert format_cost("oops") == "0.0000"


class TestIsByokActive:
    """BYOK is decided from ``config.anthropic_api_key`` (the .env value) only.

    ``run_claude`` strips a shell-exported ``ANTHROPIC_API_KEY`` from the
    Claude subprocess when the .env key is empty, so the CLI bills the
    subscription; counting that export as BYOK produced phantom
    ``claude_usage`` costs and budget alerts.
    """

    def test_shell_export_alone_is_not_byok(self, monkeypatch):
        monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test-do-not-use")
        assert is_byok_active() is False

    def test_shell_export_with_empty_config_key_is_not_byok(self, monkeypatch):
        monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test-do-not-use")

        class Cfg:
            anthropic_api_key = ""

        assert is_byok_active(Cfg()) is False

    def test_returns_false_when_unset(self, monkeypatch):
        monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
        assert is_byok_active() is False

    def test_returns_true_when_config_has_key(self, monkeypatch):
        monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)

        class Cfg:
            anthropic_api_key = "sk-ant-cfg-do-not-use"

        assert is_byok_active(Cfg()) is True

    def test_whitespace_config_key_is_not_byok(self, monkeypatch):
        monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)

        class Cfg:
            anthropic_api_key = "   "

        assert is_byok_active(Cfg()) is False

    def test_returns_false_when_config_empty_and_env_unset(self, monkeypatch):
        monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)

        class Cfg:
            anthropic_api_key = ""

        assert is_byok_active(Cfg()) is False

    def test_config_without_attribute_is_not_byok(self, monkeypatch):
        monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test-do-not-use")
        assert is_byok_active(object()) is False
