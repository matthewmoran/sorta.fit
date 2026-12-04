"""Integration tests for Slack notifications end-to-end.

Mocks the Slack webhook with the `responses` library and exercises the
full notification flow through `BaseRunner.run()` to confirm that runner
pickup actually fires a Slack POST with the expected shape.
"""
from __future__ import annotations

import json
from unittest.mock import MagicMock

import pytest
import responses

from sortafit.config import Config
from sortafit.runners.base import BaseRunner


SAMPLE_WEBHOOK = "https://hooks.slack.com/services/T0/B0/xxx"


def _make_config(tmp_path, *, webhook_url: str = SAMPLE_WEBHOOK,
                  dry_run: bool = False) -> Config:
    cfg = Config(
        board_adapter="jira",
        board_domain="company.atlassian.net",
        board_project_key="TEST",
        target_repo=str(tmp_path),
        sorta_root=str(tmp_path),
        slack_webhook_url=webhook_url,
        dry_run=dry_run,
        runner_refine_from="10000",
        runner_refine_to="10070",
        max_cards_refine=5,
        max_skip_retries=1,
    )
    (tmp_path / ".sorta").mkdir(exist_ok=True)
    (tmp_path / "prompts").mkdir(exist_ok=True)
    (tmp_path / "prompts" / "refine.md").write_text("Implement {{CARD_KEY}}")
    return cfg


class _StubRunner(BaseRunner):
    """Minimal concrete runner for exercising the BaseRunner pickup loop."""

    name = "refine"

    def __init__(self, config, adapter, outcome="success", raise_exc=False):
        super().__init__(config, adapter)
        self._outcome = outcome
        self._raise = raise_exc

    def process_card(self, issue_key: str) -> str:
        if self._raise:
            raise RuntimeError("kaboom")
        return self._outcome


def _make_adapter(card_id="ID-1", card_key="PROJ-1", title="Add login"):
    adapter = MagicMock()
    adapter.get_cards_in_status.side_effect = [[card_id], []]
    adapter.get_card_key.return_value = card_key
    adapter.get_card_title.return_value = title
    return adapter


class TestRunnerPickupFiresSlack:
    @responses.activate
    def test_pickup_posts_to_slack(self, tmp_path):
        responses.add(responses.POST, SAMPLE_WEBHOOK, json={"ok": True}, status=200)
        config = _make_config(tmp_path)
        adapter = _make_adapter()
        runner = _StubRunner(config, adapter)

        runner.run()

        # At least one POST happened (card_picked_up); when no exception,
        # only the pickup notification fires from BaseRunner.
        assert len(responses.calls) >= 1
        first_body = json.loads(responses.calls[0].request.body)
        assert "text" in first_body
        assert "PROJ-1" in first_body["text"]
        assert "Add login" in first_body["text"]
        assert "refine" in first_body["text"]

    @responses.activate
    def test_no_post_when_webhook_unset(self, tmp_path):
        responses.add(responses.POST, SAMPLE_WEBHOOK, json={"ok": True}, status=200)
        config = _make_config(tmp_path, webhook_url="")
        adapter = _make_adapter()
        runner = _StubRunner(config, adapter)

        runner.run()
        assert len(responses.calls) == 0

    @responses.activate
    def test_runner_error_fires_notification(self, tmp_path):
        responses.add(responses.POST, SAMPLE_WEBHOOK, json={"ok": True}, status=200)
        config = _make_config(tmp_path)
        adapter = _make_adapter()
        runner = _StubRunner(config, adapter, raise_exc=True)

        runner.run()

        # Two posts: pickup + runner_error
        assert len(responses.calls) == 2
        bodies = [json.loads(c.request.body) for c in responses.calls]
        events_text = " | ".join(b["text"] for b in bodies)
        assert "Picked up" in events_text
        assert "Runner error" in events_text

    @responses.activate
    def test_failing_webhook_does_not_break_runner(self, tmp_path):
        responses.add(responses.POST, SAMPLE_WEBHOOK, body="bad", status=500)
        config = _make_config(tmp_path)
        adapter = _make_adapter()
        runner = _StubRunner(config, adapter)

        # Should complete without raising
        cards = runner.run()
        assert cards == 1
