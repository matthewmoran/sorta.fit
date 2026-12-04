"""Integration tests for event logging -- port of event-logging.bats"""
import json
from unittest.mock import patch

from sortafit.config import Config
from sortafit.events import log_event


def _make_config(tmp_path, **overrides):
    (tmp_path / ".sorta").mkdir(exist_ok=True)
    base = dict(
        board_adapter="jira", board_domain="test.atlassian.net",
        board_project_key="TEST", target_repo=str(tmp_path),
        sorta_root=str(tmp_path), event_logging="on",
    )
    base.update(overrides)
    return Config(**base)


class TestEventSequence:
    def test_full_cycle_sequence(self, tmp_path):
        config = _make_config(tmp_path)
        cycle_id = "test-123"
        log_event("cycle_started", config, runner_name="loop", cycle_id=cycle_id)
        log_event("runner_started", config, runner_name="refine", cycle_id=cycle_id)
        log_event("card_processed", config, runner_name="refine", cycle_id=cycle_id, card_key="TEST-1", outcome="success")
        log_event("runner_completed", config, runner_name="refine", cycle_id=cycle_id, cards_processed="1")
        log_event("cycle_completed", config, runner_name="loop", cycle_id=cycle_id)

        events_file = tmp_path / ".sorta" / "events.jsonl"
        lines = events_file.read_text().strip().split("\n")
        events = [json.loads(l) for l in lines]

        assert len(events) == 5
        assert events[0]["event"] == "cycle_started"
        assert events[-1]["event"] == "cycle_completed"
        # All share the same cycle_id
        assert all(e["cycle_id"] == cycle_id for e in events)

    def test_runner_name_propagation(self, tmp_path):
        config = _make_config(tmp_path)
        log_event("runner_started", config, runner_name="code")
        log_event("card_processed", config, runner_name="code", card_key="TEST-2")

        events_file = tmp_path / ".sorta" / "events.jsonl"
        lines = events_file.read_text().strip().split("\n")
        events = [json.loads(l) for l in lines]

        assert all(e["runner"] == "code" for e in events)


class TestByokUsageEventLogging:
    """SF-45: end-to-end -- run_claude_safe writes a claude_usage line."""

    def test_claude_usage_event_emitted(self, tmp_path, monkeypatch):
        from sortafit.runner_lib import run_claude_safe

        # No shell-exported key; rely on config.anthropic_api_key.
        monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)

        config = _make_config(
            tmp_path,
            anthropic_api_key="sk-ant-test-do-not-use",
            byok_usage_tracking_enabled=True,
            current_cycle_id="cycle-int-1",
        )

        prompt = tmp_path / "prompt.txt"
        prompt.write_text("test")
        result = tmp_path / "result.txt"
        result.write_text("done")

        def _fake_run(*args, **kwargs):
            import sortafit.claude as _claude
            _claude._last_usage = {
                "model": "claude-3-5-sonnet-20241022",
                "input_tokens": 1000,
                "output_tokens": 500,
                "cache_creation_tokens": 0,
                "cache_read_tokens": 0,
                "total_cost_usd": 0.01,
            }
            return 0

        with patch("sortafit.runner_lib.run_claude", side_effect=_fake_run):
            run_claude_safe(prompt, result, config=config,
                            runner_name="refine", card_key="SF-1")

        events_file = tmp_path / ".sorta" / "events.jsonl"
        events = [
            json.loads(line)
            for line in events_file.read_text().strip().splitlines()
            if line.strip()
        ]
        usage = [e for e in events if e["event"] == "claude_usage"]
        assert len(usage) == 1
        ev = usage[0]
        assert ev["runner"] == "refine"
        assert ev["cycle_id"] == "cycle-int-1"
        d = ev["data"]
        assert set(d.keys()) >= {
            "model",
            "input_tokens",
            "output_tokens",
            "cache_creation_tokens",
            "cache_read_tokens",
            "cost_usd",
            "card_key",
        }
        assert d["card_key"] == "SF-1"
        assert d["cost_usd"] == "0.0100"
