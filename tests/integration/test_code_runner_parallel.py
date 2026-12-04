"""Integration tests for parallel-card dispatch in the code runner.

These tests don't actually run git or Claude -- the adapter, ``run_claude``,
``setup_worktree``, and PR handling are all stubbed. The point is to drive
the full ``CodeRunner.run`` -> ``BaseRunner._run_batch_parallel`` ->
``dispatch_cards`` path against more than one card and verify the
end-to-end behavior described in SF-41.
"""
from __future__ import annotations

import threading
import time
from unittest.mock import MagicMock, patch

import pytest

from sortafit.config import Config
from sortafit.runners.code import CodeRunner


def _make_config(tmp_path, max_concurrent: int = 2) -> Config:
    config = Config(
        board_adapter="jira",
        board_domain="test.atlassian.net",
        board_project_key="TEST",
        board_api_token="test-token-do-not-use",
        target_repo=str(tmp_path),
        git_base_branch="main",
        event_logging="on",
        runner_code_from="10069",
        runner_code_to="10036",
        max_cards_code=10,
        sorta_root=str(tmp_path),
        max_concurrent_cards=max_concurrent,
        max_skip_retries=1,
    )
    (tmp_path / ".sorta").mkdir(exist_ok=True)
    (tmp_path / "prompts").mkdir(exist_ok=True)
    (tmp_path / "prompts" / "code.md").write_text("Implement {{CARD_KEY}}")
    return config


def _make_adapter(card_data: dict[str, dict]) -> MagicMock:
    """Build a mock adapter from a {card_key: {title, description, comments}} dict."""
    adapter = MagicMock()
    adapter.get_cards_in_status.side_effect = [list(card_data.keys()), []]
    adapter.get_card_key.side_effect = lambda i: i
    adapter.get_card_title.side_effect = lambda k: card_data[k]["title"]
    adapter.get_card_description.side_effect = lambda k: card_data[k]["description"]
    adapter.get_card_comments.side_effect = lambda k: card_data[k].get("comments", "")
    return adapter


def _passing_subprocess(*args, **kwargs):
    """Stub for subprocess.run that always returns success."""
    cmd = args[0] if args else kwargs.get("args", [])
    cmd_str = " ".join(str(c) for c in (cmd if isinstance(cmd, list) else [cmd]))
    if "log" in cmd_str:
        return MagicMock(returncode=0, stdout="abc123 commit msg\n", stderr="")
    return MagicMock(returncode=0, stdout="", stderr="")


class TestParallelCodeRunner:
    @patch("sortafit.runners.code.find_gh", return_value="gh")
    def test_two_disjoint_cards_run_concurrently(self, _gh, tmp_path):
        cfg = _make_config(tmp_path, max_concurrent=2)
        cards = {
            "SF-1": {
                "title": "Refactor A",
                "description": "## Relevant Files\n- a/file_a.py -- spec\n",
            },
            "SF-2": {
                "title": "Refactor B",
                "description": "## Relevant Files\n- b/file_b.py -- spec\n",
            },
        }
        adapter = _make_adapter(cards)
        runner = CodeRunner(cfg, adapter)

        # Track when each card's process_card starts/ends to verify overlap.
        order: list[str] = []
        order_lock = threading.Lock()
        in_flight: set[str] = set()
        max_in_flight = [0]
        gate = {k: threading.Event() for k in cards.keys()}

        original = CodeRunner.process_card

        def _instrumented(self_, issue_key):
            with order_lock:
                in_flight.add(issue_key)
                max_in_flight[0] = max(max_in_flight[0], len(in_flight))
                order.append(f"start:{issue_key}")
            # Wait for the other card to also enter, proving concurrency
            other = "SF-2" if issue_key == "SF-1" else "SF-1"
            gate[issue_key].set()
            gate[other].wait(timeout=2)
            with order_lock:
                order.append(f"end:{issue_key}")
                in_flight.remove(issue_key)
            return "success"

        with patch.object(CodeRunner, "process_card", _instrumented), \
             patch("sortafit.runners.code.subprocess.run", side_effect=_passing_subprocess), \
             patch.object(runner, "_snapshot_prompts"):
            count = runner.run()

        assert count == 2
        assert max_in_flight[0] == 2
        # Both started before either ended -> truly concurrent
        assert order.index("end:SF-1") > order.index("start:SF-2")
        assert order.index("end:SF-2") > order.index("start:SF-1")

    @patch("sortafit.runners.code.find_gh", return_value="gh")
    def test_overlapping_cards_serialize(self, _gh, tmp_path):
        cfg = _make_config(tmp_path, max_concurrent=2)
        # Both cards predict the same file -> must serialize.
        cards = {
            "SF-1": {
                "title": "Touch shared",
                "description": "## Relevant Files\n- shared/file.py -- spec\n",
            },
            "SF-2": {
                "title": "Also touch shared",
                "description": "## Relevant Files\n- shared/file.py -- spec\n",
            },
        }
        adapter = _make_adapter(cards)
        runner = CodeRunner(cfg, adapter)

        order: list[str] = []
        order_lock = threading.Lock()
        first_started = threading.Event()
        first_can_finish = threading.Event()

        def _instrumented(self_, issue_key):
            with order_lock:
                order.append(f"start:{issue_key}")
            if issue_key == "SF-1":
                first_started.set()
                first_can_finish.wait(timeout=2)
            with order_lock:
                order.append(f"end:{issue_key}")
            return "success"

        result_holder = {}

        def _go():
            with patch.object(CodeRunner, "process_card", _instrumented), \
                 patch("sortafit.runners.code.subprocess.run", side_effect=_passing_subprocess), \
                 patch.object(runner, "_snapshot_prompts"):
                result_holder["count"] = runner.run()

        t = threading.Thread(target=_go)
        t.start()

        first_started.wait(timeout=2)
        # SF-2 should not have started yet because the tracker holds it
        # against SF-1's predicted-files set {"shared/file.py"}.
        time.sleep(0.05)
        with order_lock:
            assert "start:SF-2" not in order

        first_can_finish.set()
        t.join(timeout=3)
        assert result_holder["count"] == 2
        # SF-2 starts only after SF-1 ends.
        assert order.index("end:SF-1") < order.index("start:SF-2")

    @patch("sortafit.runners.code.find_gh", return_value="gh")
    def test_failure_in_one_worker_does_not_kill_others(self, _gh, tmp_path):
        cfg = _make_config(tmp_path, max_concurrent=2)
        cards = {
            "SF-1": {
                "title": "Will fail",
                "description": "## Relevant Files\n- a/file_a.py -- spec\n",
            },
            "SF-2": {
                "title": "Will succeed",
                "description": "## Relevant Files\n- b/file_b.py -- spec\n",
            },
        }
        adapter = _make_adapter(cards)
        runner = CodeRunner(cfg, adapter)

        def _instrumented(self_, issue_key):
            if issue_key == "SF-1":
                raise RuntimeError("worktree creation failed")
            return "success"

        with patch.object(CodeRunner, "process_card", _instrumented), \
             patch("sortafit.runners.code.subprocess.run", side_effect=_passing_subprocess), \
             patch.object(runner, "_snapshot_prompts"):
            count = runner.run()
        # Only SF-2 succeeded.
        assert count == 1
