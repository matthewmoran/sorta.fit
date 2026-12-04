"""Unit tests for sortafit.pricing -- BYOK cost estimation."""
from __future__ import annotations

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


class TestFormatCost:
    def test_rounds_to_four_decimals(self):
        assert format_cost(0.123456) == "0.1235"

    def test_handles_zero(self):
        assert format_cost(0) == "0.0000"

    def test_handles_invalid(self):
        assert format_cost("oops") == "0.0000"


class TestIsByokActive:
    def test_returns_true_when_env_set(self, monkeypatch):
        monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test-do-not-use")
        assert is_byok_active() is True

    def test_returns_false_when_unset(self, monkeypatch):
        monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
        assert is_byok_active() is False

    def test_returns_true_when_config_has_key(self, monkeypatch):
        monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)

        class Cfg:
            anthropic_api_key = "sk-ant-cfg-do-not-use"

        assert is_byok_active(Cfg()) is True

    def test_returns_false_when_config_empty_and_env_unset(self, monkeypatch):
        monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)

        class Cfg:
            anthropic_api_key = ""

        assert is_byok_active(Cfg()) is False
