"""Unit tests for sortafit.runners.base -- sequential vs parallel dispatch."""
from __future__ import annotations

import threading
import time
from unittest.mock import MagicMock, patch

import pytest

from sortafit.config import Config
from sortafit.runners.base import BaseRunner, ClaudeRateLimited


def _make_config(tmp_path, max_concurrent: int = 1) -> Config:
    (tmp_path / ".sorta").mkdir(exist_ok=True)
    return Config(
        board_adapter="jira",
        board_domain="test.atlassian.net",
        board_project_key="TEST",
        target_repo=str(tmp_path),
        sorta_root=str(tmp_path),
        event_logging="on",
        max_concurrent_cards=max_concurrent,
        runner_code_from="LANE",
        runner_code_to="DONE",
        max_cards_code=10,
    )


class _FakeRunner(BaseRunner):
    name = "code"
    supports_parallel = False  # default; test cases override

    def __init__(self, config, adapter, outcome="success"):
        super().__init__(config, adapter)
        self._outcome = outcome
        self.calls: list[str] = []
        self.call_lock = threading.Lock()

    def process_card(self, issue_key: str) -> str:
        with self.call_lock:
            self.calls.append(issue_key)
        return self._outcome


class TestSequentialIdentity:
    def test_max_concurrent_one_uses_no_executor(self, tmp_path, monkeypatch):
        """``max_concurrent_cards == 1`` MUST not import the parallel path."""
        cfg = _make_config(tmp_path, max_concurrent=1)
        adapter = MagicMock()
        adapter.get_cards_in_status.return_value = ["1", "2", "3"]
        adapter.get_card_key.side_effect = lambda i: f"K-{i}"

        runner = _FakeRunner(cfg, adapter)
        runner.supports_parallel = True  # opt in but with 1 worker

        # The dispatch_cards function would only be imported in the parallel path.
        # Patch it to raise so the test fails if it's invoked.
        from sortafit import concurrency as conc_mod
        monkeypatch.setattr(
            conc_mod,
            "dispatch_cards",
            MagicMock(side_effect=AssertionError("dispatch_cards must NOT be called")),
        )

        with patch.object(runner, "_snapshot_prompts"):
            count = runner.run()
        assert count == 3
        # Order is the same as adapter returned them.
        assert runner.calls == ["K-1", "K-2", "K-3"]

    def test_runner_without_parallel_support_is_always_sequential(self, tmp_path, monkeypatch):
        """Even with high max_concurrent_cards, runner without supports_parallel stays sequential."""
        cfg = _make_config(tmp_path, max_concurrent=8)
        adapter = MagicMock()
        adapter.get_cards_in_status.return_value = ["1", "2"]
        adapter.get_card_key.side_effect = lambda i: f"K-{i}"

        runner = _FakeRunner(cfg, adapter)
        runner.supports_parallel = False

        from sortafit import concurrency as conc_mod
        monkeypatch.setattr(
            conc_mod,
            "dispatch_cards",
            MagicMock(side_effect=AssertionError("dispatch_cards must NOT be called")),
        )

        with patch.object(runner, "_snapshot_prompts"):
            count = runner.run()
        assert count == 2

    def test_skip_retry_loop_unchanged(self, tmp_path):
        """When all cards skip, we still retry max_skip_retries times."""
        cfg = _make_config(tmp_path, max_concurrent=1)
        cfg.max_skip_retries = 2
        adapter = MagicMock()
        adapter.get_cards_in_status.side_effect = [
            ["1"], ["2"], [],
        ]
        adapter.get_card_key.side_effect = lambda i: f"K-{i}"

        runner = _FakeRunner(cfg, adapter, outcome="skipped")
        with patch.object(runner, "_snapshot_prompts"):
            count = runner.run()
        assert count == 0
        # Two batches polled (then loop stops because max_skip_retries reached).
        assert adapter.get_cards_in_status.call_count == 2


class TestParallelDispatchPath:
    def test_parallel_path_used_when_opted_in(self, tmp_path):
        cfg = _make_config(tmp_path, max_concurrent=2)
        adapter = MagicMock()
        adapter.get_cards_in_status.return_value = ["1", "2"]
        adapter.get_card_key.side_effect = lambda i: f"K-{i}"
        adapter.get_card_description.return_value = ""
        adapter.get_card_comments.return_value = ""

        runner = _FakeRunner(cfg, adapter)
        runner.supports_parallel = True

        with patch.object(runner, "_snapshot_prompts"):
            count = runner.run()
        assert count == 2
        # both cards processed
        assert set(runner.calls) == {"K-1", "K-2"}

    def test_parallel_failure_does_not_kill_other_workers(self, tmp_path):
        cfg = _make_config(tmp_path, max_concurrent=2)
        adapter = MagicMock()
        adapter.get_cards_in_status.return_value = ["1", "2"]
        adapter.get_card_key.side_effect = lambda i: f"K-{i}"
        adapter.get_card_description.return_value = ""
        adapter.get_card_comments.return_value = ""

        class _BoomRunner(_FakeRunner):
            def process_card(self, issue_key):
                with self.call_lock:
                    self.calls.append(issue_key)
                if issue_key == "K-1":
                    raise RuntimeError("boom")
                return "success"

        runner = _BoomRunner(cfg, adapter)
        runner.supports_parallel = True

        with patch.object(runner, "_snapshot_prompts"):
            count = runner.run()
        # One success ("K-2"), one failure that's caught.
        assert count == 1

    def test_failure_category_is_thread_local(self, tmp_path):
        """Issue #2 regression: ``_last_failure_category`` must be per-thread
        so a failed card's category cannot leak onto a successful card's
        ``card_processed`` event in the parallel path.
        """
        import json
        cfg = _make_config(tmp_path, max_concurrent=2)
        adapter = MagicMock()
        adapter.get_cards_in_status.return_value = ["1", "2"]
        adapter.get_card_key.side_effect = lambda i: f"K-{i}"
        adapter.get_card_description.return_value = ""
        adapter.get_card_comments.return_value = ""

        # "K-1" fails with category; "K-2" succeeds. They run concurrently.
        # If category leaks across threads, "K-2"'s success event would
        # carry "K-1"'s failure_category.
        gate_a = threading.Event()
        gate_b = threading.Event()

        class _CategoryRunner(_FakeRunner):
            def process_card(self, issue_key):
                with self.call_lock:
                    self.calls.append(issue_key)
                if issue_key == "K-1":
                    self._last_failure_category = "diff_too_large"
                    gate_a.set()       # signal we set the cat
                    gate_b.wait(0.5)   # wait for B to read its slot
                    return "failed"
                # K-2: wait for K-1 to set its category, then check ours
                gate_a.wait(0.5)
                # In a buggy impl, this would now show "diff_too_large".
                # In the threadlocal impl, it's still "" for this thread.
                assert self._last_failure_category == "", (
                    "_last_failure_category leaked across threads -- "
                    f"got {self._last_failure_category!r}"
                )
                gate_b.set()
                return "success"

        runner = _CategoryRunner(cfg, adapter)
        runner.supports_parallel = True

        with patch.object(runner, "_snapshot_prompts"):
            count = runner.run()
        assert count == 1  # K-2 success
        # And the events log: K-2's card_processed must NOT have failure_category.
        events = [
            json.loads(line)
            for line in (tmp_path / ".sorta" / "events.jsonl").read_text().splitlines()
            if line
        ]
        k2_event = next(
            e for e in events
            if e["event"] == "card_processed" and e["data"]["card_key"] == "K-2"
        )
        assert "failure_category" not in k2_event["data"]
        k1_event = next(
            e for e in events
            if e["event"] == "card_processed" and e["data"]["card_key"] == "K-1"
        )
        assert k1_event["data"].get("failure_category") == "diff_too_large"

    def test_predict_files_logs_adapter_failure(self, tmp_path, capsys):
        """Issue #4 regression: an adapter exception inside the predictor's
        prefetch must surface as a warning, not be silently swallowed.
        """
        cfg = _make_config(tmp_path, max_concurrent=1)
        adapter = MagicMock()
        adapter.get_card_description.side_effect = RuntimeError("network down")
        adapter.get_card_comments.return_value = ""

        runner = _FakeRunner(cfg, adapter)
        description, comments = runner._fetch_card_content_for_predict("K-1")
        assert description is None
        assert runner._predict_files("K-1", description, comments) is None
        err = capsys.readouterr().err
        assert "predict_modified_files" in err
        assert "K-1" in err

    def test_parallel_propagates_rate_limited(self, tmp_path):
        cfg = _make_config(tmp_path, max_concurrent=2)
        adapter = MagicMock()
        adapter.get_cards_in_status.return_value = ["1", "2"]
        adapter.get_card_key.side_effect = lambda i: f"K-{i}"
        adapter.get_card_description.return_value = ""
        adapter.get_card_comments.return_value = ""

        class _RateLimitedRunner(_FakeRunner):
            def process_card(self, issue_key):
                raise ClaudeRateLimited(reset_epoch=12345)

        runner = _RateLimitedRunner(cfg, adapter)
        runner.supports_parallel = True

        with patch.object(runner, "_snapshot_prompts"):
            with pytest.raises(ClaudeRateLimited):
                runner.run()

    def test_card_processed_event_persists_when_sibling_rate_limits(self, tmp_path):
        """Issue #1 regression: a card that successfully completed before a
        sibling worker hit ClaudeRateLimited must still have its
        ``card_processed`` event written. The sequential path emits the
        event after each card; the parallel path must do the same so
        partial-batch state is consistent with the event log even when
        ``dispatch_cards`` re-raises.
        """
        import json
        cfg = _make_config(tmp_path, max_concurrent=2)
        adapter = MagicMock()
        adapter.get_cards_in_status.return_value = ["ok", "rate"]
        adapter.get_card_key.side_effect = lambda i: i
        adapter.get_card_description.return_value = ""
        adapter.get_card_comments.return_value = ""

        ok_done = threading.Event()
        rate_can_fire = threading.Event()

        class _MixedRunner(_FakeRunner):
            def process_card(self, issue_key):
                with self.call_lock:
                    self.calls.append(issue_key)
                if issue_key == "ok":
                    ok_done.set()
                    return "success"
                # "rate" waits for "ok" to finish, then rate-limits. This
                # ensures ok's _DispatchOutcome has been built before the
                # exception propagates.
                ok_done.wait(timeout=1)
                rate_can_fire.set()
                raise ClaudeRateLimited(reset_epoch=12345)

        runner = _MixedRunner(cfg, adapter)
        runner.supports_parallel = True

        with patch.object(runner, "_snapshot_prompts"):
            with pytest.raises(ClaudeRateLimited):
                runner.run()

        events_file = tmp_path / ".sorta" / "events.jsonl"
        assert events_file.exists()
        events = [
            json.loads(line)
            for line in events_file.read_text().splitlines()
            if line
        ]
        # The "ok" card was fully processed before the rate-limit propagated.
        # Its event MUST be on disk so an operator restarting after the
        # rate-limit window doesn't see "this card is done on the board but
        # has no card_processed event in the log".
        ok_processed = [
            e for e in events
            if e["event"] == "card_processed" and e["data"]["card_key"] == "ok"
        ]
        assert len(ok_processed) == 1
        assert ok_processed[0]["data"]["outcome"] == "success"

    def test_parallel_reuses_prefetched_description(self, tmp_path):
        """Issue #5 regression: in the parallel path, ``process_card`` must
        reuse description/comments fetched by the dispatcher's predictor
        instead of issuing duplicate adapter calls.
        """
        cfg = _make_config(tmp_path, max_concurrent=2)
        adapter = MagicMock()
        adapter.get_cards_in_status.return_value = ["1", "2"]
        adapter.get_card_key.side_effect = lambda i: f"K-{i}"
        adapter.get_card_description.return_value = "DESC"
        adapter.get_card_comments.return_value = "CMT"

        seen_descriptions: list[str] = []
        seen_comments: list[str] = []
        seen_lock = threading.Lock()

        class _ReusingRunner(_FakeRunner):
            def process_card(self, issue_key):
                # Use the cache-aware helpers; in the parallel path these
                # should NOT issue another adapter call.
                desc = self._get_card_description(issue_key)
                cmts = self._get_card_comments(issue_key)
                with seen_lock:
                    seen_descriptions.append(desc)
                    seen_comments.append(cmts)
                return "success"

        runner = _ReusingRunner(cfg, adapter)
        runner.supports_parallel = True

        with patch.object(runner, "_snapshot_prompts"):
            count = runner.run()

        assert count == 2
        # Each card hits the adapter at most once for description+comments
        # -- the predictor's call. The runner's own ``_get_card_*`` reads
        # from the per-thread cache. Two cards => two calls each.
        assert adapter.get_card_description.call_count == 2
        assert adapter.get_card_comments.call_count == 2
        # And the runner saw the prefetched values.
        assert seen_descriptions == ["DESC", "DESC"]
        assert seen_comments == ["CMT", "CMT"]


class TestApprovalGateHelper:
    """SF-51: BaseRunner exposes a thin helper around approval_gate.check_gate."""

    def test_is_gate_configured_true(self, tmp_path):
        cfg = _make_config(tmp_path)
        cfg.approval_gates = {"code": ["pre-pr"]}
        runner = _FakeRunner(cfg, MagicMock())
        assert runner._is_gate_configured("pre-pr") is True

    def test_is_gate_configured_false_when_unset(self, tmp_path):
        cfg = _make_config(tmp_path)
        runner = _FakeRunner(cfg, MagicMock())
        assert runner._is_gate_configured("pre-pr") is False

    def test_is_gate_configured_false_for_other_runner(self, tmp_path):
        cfg = _make_config(tmp_path)
        cfg.approval_gates = {"merge": ["pre-merge"]}
        runner = _FakeRunner(cfg, MagicMock())
        # _FakeRunner.name == "code" so only code: gates count
        assert runner._is_gate_configured("pre-merge") is False

    def test_helper_delegates_to_check_gate(self, tmp_path):
        cfg = _make_config(tmp_path)
        cfg.approval_gates = {"code": ["pre-pr"]}
        runner = _FakeRunner(cfg, MagicMock())
        with patch(
            "sortafit.approval_gate.check_gate",
            return_value="approved",
        ) as mock_check:
            result = runner._check_approval_gate("TEST-1", "pre-pr")
        assert result == "approved"
        mock_check.assert_called_once()
        kwargs = mock_check.call_args.kwargs
        assert kwargs["runner_name"] == "code"
        assert kwargs["card_key"] == "TEST-1"
        assert kwargs["checkpoint"] == "pre-pr"

    def test_helper_fails_closed_on_unexpected_errors(self, tmp_path, capsys):
        cfg = _make_config(tmp_path)
        cfg.approval_gates = {"code": ["pre-pr"]}
        runner = _FakeRunner(cfg, MagicMock())
        with patch(
            "sortafit.approval_gate.check_gate",
            side_effect=RuntimeError("boom"),
        ):
            result = runner._check_approval_gate("TEST-1", "pre-pr")
        # Buggy gate must NOT silently let an unapproved action through.
        # Failing closed (returns "pending") makes the runner re-skip the
        # card next cycle so the operator notices the persistent skip +
        # warning rather than discovering an un-reviewed PR after the fact.
        assert result == "pending"
        err = capsys.readouterr().err
        assert "Approval gate check failed" in err


class TestFailureDetailLogging:
    """Failed cards enrich the event with failure_detail and write failures.log."""

    def _run_failed(self, tmp_path, detail="npm ci exploded", category="setup"):
        config = _make_config(tmp_path)
        adapter = MagicMock()
        adapter.get_card_key.return_value = "COPA-4"

        class _FailingRunner(BaseRunner):
            name = "code"

            def process_card(self, issue_key: str) -> str:
                self._last_failure_category = category
                self._last_failure_detail = detail
                return "failed"

        _FailingRunner(config, adapter)._run_batch_sequential(["id-1"])
        return config

    def test_event_carries_failure_detail(self, tmp_path):
        import json
        self._run_failed(tmp_path)
        events = [
            json.loads(ln)
            for ln in (tmp_path / ".sorta" / "events.jsonl")
            .read_text(encoding="utf-8").splitlines() if ln.strip()
        ]
        processed = [e for e in events if e["event"] == "card_processed"][-1]
        assert processed["data"]["outcome"] == "failed"
        assert processed["data"]["failure_category"] == "setup"
        assert "npm ci exploded" in processed["data"]["failure_detail"]

    def test_failures_log_written(self, tmp_path):
        self._run_failed(tmp_path)
        text = (tmp_path / ".sorta" / "failures.log").read_text(encoding="utf-8")
        assert "code COPA-4 (setup)" in text
        assert "npm ci exploded" in text

    def test_unexpected_exception_detail_captured(self, tmp_path):
        config = _make_config(tmp_path)
        adapter = MagicMock()
        adapter.get_card_key.return_value = "COPA-9"

        class _BoomRunner(BaseRunner):
            name = "code"

            def process_card(self, issue_key: str) -> str:
                raise RuntimeError("kaboom in process_card")

        _BoomRunner(config, adapter)._run_batch_sequential(["id-1"])
        text = (tmp_path / ".sorta" / "failures.log").read_text(encoding="utf-8")
        assert "kaboom in process_card" in text


# ---------------------------------------------------------------------------
# Claude invocation from BaseRunner._render_and_run_claude
# ---------------------------------------------------------------------------

def _runner_named(name, cfg, adapter):
    class _Named(BaseRunner):
        def process_card(self, issue_key):  # pragma: no cover - unused
            return "success"
    _Named.name = name
    return _Named(cfg, adapter)


def _prompt_config(tmp_path, **over):
    cfg = _make_config(tmp_path)
    for key, value in over.items():
        setattr(cfg, key, value)
    prompts = tmp_path / "prompts"
    prompts.mkdir(exist_ok=True)
    for name in ("refine", "architect", "triage", "review", "code", "documenter"):
        (prompts / f"{name}.md").write_text("Do {{CARD_KEY}}", encoding="utf-8")
    return cfg


def _fake_run_claude(captured):
    def _fake(prompt_file, result_file, work_dir="", agent="", api_key="", **kwargs):
        captured.append(kwargs)
        Path(result_file).write_text("result text", encoding="utf-8")
        return 0
    return _fake


from pathlib import Path  # noqa: E402  (used by the helpers above)


class TestRenderAndRunClaudeToolRestrictions:
    """Bug 6: read-only runners must not get write tools in the real repo."""

    @pytest.mark.parametrize("name", ["refine", "architect", "triage", "review"])
    def test_read_only_runners_disallow_write_tools(self, tmp_path, name):
        cfg = _prompt_config(tmp_path)
        runner = _runner_named(name, cfg, MagicMock())
        captured: list = []
        with patch("sortafit.runners.base.run_claude", side_effect=_fake_run_claude(captured)):
            rc, text = runner._render_and_run_claude(f"{name}.md", {"CARD_KEY": "K-1"},
                                                     card_key="K-1")
        assert (rc, text) == (0, "result text")
        tools = captured[0]["disallowed_tools"]
        for tool in ("Write", "Edit", "NotebookEdit"):
            assert tool in tools
        assert any(t.startswith("Bash(git commit") for t in tools)
        assert any(t.startswith("Bash(git push") for t in tools)
        assert any(t.startswith("Bash(git checkout") for t in tools)
        assert any(t.startswith("Bash(git reset") for t in tools)

    @pytest.mark.parametrize("name", ["code", "documenter"])
    def test_worktree_runners_keep_write_tools_but_cannot_push(self, tmp_path, name):
        """The runner pushes only after its guardrails, dry-run check and
        approval gate, so Claude itself must never push -- even if the target
        repo's settings still allow it (older example settings did)."""
        cfg = _prompt_config(tmp_path)
        runner = _runner_named(name, cfg, MagicMock())
        captured: list = []
        with patch("sortafit.runners.base.run_claude", side_effect=_fake_run_claude(captured)):
            runner._render_and_run_claude(f"{name}.md", {"CARD_KEY": "K-1"}, card_key="K-1")
        tools = captured[0]["disallowed_tools"]
        assert any(t.startswith("Bash(git push") for t in tools)
        for tool in ("Write", "Edit"):
            assert tool not in tools


class TestRenderAndRunClaudeTimeout:
    """Bug 3: the Claude wall-clock timeout comes from config."""

    def _timeout_for(self, tmp_path, **over):
        cfg = _prompt_config(tmp_path, **over)
        runner = _runner_named("refine", cfg, MagicMock())
        captured: list = []
        with patch("sortafit.runners.base.run_claude", side_effect=_fake_run_claude(captured)):
            runner._render_and_run_claude("refine.md", {"CARD_KEY": "K-1"}, card_key="K-1")
        return captured[0]["timeout_seconds"]

    def test_minutes_converted_to_seconds(self, tmp_path):
        assert self._timeout_for(tmp_path, claude_timeout_minutes=5) == 300

    def test_zero_means_no_limit(self, tmp_path):
        assert self._timeout_for(tmp_path, claude_timeout_minutes=0) is None

    def test_default_is_sixty_minutes_when_config_lacks_field(self, tmp_path):
        cfg = _prompt_config(tmp_path)
        if hasattr(cfg, "claude_timeout_minutes"):
            # Field already added by config.py -- its default must be 60.
            assert cfg.claude_timeout_minutes == 60
            return
        assert self._timeout_for(tmp_path) == 3600


class TestTeamPromptOverride:
    def test_team_prompt_cache_wins_for_render(self, tmp_path):
        cfg = _prompt_config(tmp_path)
        team = tmp_path / ".sorta" / "team-prompts"
        team.mkdir(parents=True)
        (team / "refine.md").write_text("TEAM {{CARD_KEY}}", encoding="utf-8")
        runner = _runner_named("refine", cfg, MagicMock())
        seen = {}

        def _fake(prompt_file, result_file, *a, **k):
            seen["prompt"] = Path(prompt_file).read_text(encoding="utf-8")
            Path(result_file).write_text("ok", encoding="utf-8")
            return 0

        with patch("sortafit.runners.base.run_claude", side_effect=_fake):
            runner._render_and_run_claude("refine.md", {"CARD_KEY": "K-9"}, card_key="K-9")
        assert seen["prompt"] == "TEAM K-9"


# ---------------------------------------------------------------------------
# Notifications (bug 7) and adapter cache (bug 8)
# ---------------------------------------------------------------------------

class _OutcomeRunner(BaseRunner):
    name = "refine"

    def __init__(self, config, adapter, outcomes, use_claude=False):
        super().__init__(config, adapter)
        self._outcomes = outcomes
        self._use_claude = use_claude

    def process_card(self, issue_key):
        outcome = self._outcomes[issue_key]
        if isinstance(outcome, Exception):
            raise outcome
        if self._use_claude and outcome != "skipped":
            self._render_and_run_claude("refine.md", {"CARD_KEY": issue_key},
                                        card_key=issue_key)
        return outcome


def _notify_config(tmp_path, max_concurrent=1):
    cfg = _prompt_config(tmp_path)
    cfg.slack_webhook_url = "https://hooks.example.invalid/test-do-not-use"
    cfg.max_concurrent_cards = max_concurrent
    cfg.max_skip_retries = 1
    cfg.runner_refine_from = "LANE"
    return cfg


def _picked_up(mock_notify):
    return [
        c.kwargs.get("card_key") for c in mock_notify.call_args_list
        if c.args[1] == "card_picked_up"
    ]


class TestCardPickedUpNotification:
    def _run(self, tmp_path, outcomes, parallel=False, use_claude=False):
        cfg = _notify_config(tmp_path, max_concurrent=2 if parallel else 1)
        adapter = MagicMock()
        adapter.get_cards_in_status.side_effect = [list(outcomes), [], [], []]
        adapter.get_card_key.side_effect = lambda i: i
        adapter.get_card_title.return_value = "Title"
        adapter.get_card_description.return_value = ""
        adapter.get_card_comments.return_value = ""
        runner = _OutcomeRunner(cfg, adapter, outcomes, use_claude=use_claude)
        runner.supports_parallel = parallel
        with patch("sortafit.notifications.notify") as mock_notify, \
             patch("sortafit.runners.base.run_claude",
                   side_effect=_fake_run_claude([])), \
             patch.object(runner, "_snapshot_prompts"):
            runner.run()
        return mock_notify

    @pytest.mark.parametrize("parallel", [False, True])
    def test_skipped_cards_do_not_notify(self, tmp_path, parallel):
        mock_notify = self._run(tmp_path, {"K-1": "skipped", "K-2": "skipped"},
                                parallel=parallel)
        assert _picked_up(mock_notify) == []

    @pytest.mark.parametrize("parallel", [False, True])
    def test_worked_cards_notify_once(self, tmp_path, parallel):
        mock_notify = self._run(
            tmp_path, {"K-1": "success", "K-2": "skipped", "K-3": "failed"},
            parallel=parallel,
        )
        assert sorted(_picked_up(mock_notify)) == ["K-1", "K-3"]

    def test_claude_run_notifies_before_claude_and_only_once(self, tmp_path):
        mock_notify = self._run(tmp_path, {"K-1": "success"}, use_claude=True)
        assert _picked_up(mock_notify) == ["K-1"]

    def test_exception_notifies_pickup_then_error(self, tmp_path):
        mock_notify = self._run(tmp_path, {"K-1": RuntimeError("boom")})
        events = [c.args[1] for c in mock_notify.call_args_list]
        assert events == ["card_picked_up", "runner_error"]


class TestAdapterCacheClearedEachRun:
    def test_run_clears_whole_adapter_cache_first(self, tmp_path):
        cfg = _make_config(tmp_path)
        adapter = MagicMock()
        order: list[str] = []
        adapter.clear_cache.side_effect = lambda *a, **k: order.append(f"clear{a}")
        adapter.get_cards_in_status.side_effect = (
            lambda *a, **k: order.append("fetch") or []
        )
        runner = _FakeRunner(cfg, adapter)
        with patch.object(runner, "_snapshot_prompts"):
            runner.run()
        assert order[0] == "clear()"
        assert "fetch" in order

    def test_adapter_without_clear_all_does_not_break_run(self, tmp_path):
        cfg = _make_config(tmp_path)
        adapter = MagicMock()
        adapter.clear_cache.side_effect = TypeError("needs a key")
        adapter.get_cards_in_status.return_value = []
        runner = _FakeRunner(cfg, adapter)
        with patch.object(runner, "_snapshot_prompts"):
            assert runner.run() == 0


# ---------------------------------------------------------------------------
# Conflict prevention wiring (bug 10)
# ---------------------------------------------------------------------------

class TestConflictPreventionPrediction:
    PLAN = (
        "Spec mentions `sortafit/extra.py`.\n\n---\n"
        "## Architecture Plan (Sorta)\n"
        "## Relevant Files\n"
        "- sortafit/a.py — does a\n"
        "- Files: sortafit/a.py, sortafit/b.py\n"
    )

    def test_enabled_unions_conflict_footprint(self, tmp_path):
        cfg = _make_config(tmp_path)
        cfg.conflict_prevention = True
        runner = _FakeRunner(cfg, MagicMock())
        predicted = runner._predict_files("K-1", self.PLAN, "")
        assert predicted == {"sortafit/a.py", "sortafit/b.py", "sortafit/extra.py"}

    def test_disabled_uses_relevant_files_only(self, tmp_path):
        cfg = _make_config(tmp_path)
        cfg.conflict_prevention = False
        runner = _FakeRunner(cfg, MagicMock())
        predicted = runner._predict_files("K-1", self.PLAN, "")
        assert predicted == {"sortafit/a.py", "sortafit/b.py"}

    def test_unknown_prediction_stays_unknown(self, tmp_path):
        """No Relevant Files block -> None (serialize against everything);
        stray path mentions must never relax that to a known set."""
        cfg = _make_config(tmp_path)
        cfg.conflict_prevention = True
        runner = _FakeRunner(cfg, MagicMock())
        assert runner._predict_files("K-1", "Touches `sortafit/x.py`.", "") is None

    def test_description_overlap_serializes_parallel_cards(self, tmp_path):
        """Two architected cards with disjoint Relevant Files but the same
        file mentioned in their specs must not run concurrently when
        CONFLICT_PREVENTION is on."""
        cfg = _make_config(tmp_path, max_concurrent=2)
        cfg.conflict_prevention = True
        descriptions = {
            "K-1": "Edit `shared/config.py`.\n## Relevant Files\n- a/one.py — x\n",
            "K-2": "Also edit `shared/config.py`.\n## Relevant Files\n- b/two.py — y\n",
        }
        adapter = MagicMock()
        adapter.get_cards_in_status.return_value = ["K-1", "K-2"]
        adapter.get_card_key.side_effect = lambda i: i
        adapter.get_card_description.side_effect = lambda k: descriptions[k]
        adapter.get_card_comments.return_value = ""

        active: list[str] = []
        max_active = [0]
        lock = threading.Lock()

        class _Tracking(_FakeRunner):
            def process_card(self, issue_key):
                with lock:
                    active.append(issue_key)
                    max_active[0] = max(max_active[0], len(active))
                time.sleep(0.1)
                with lock:
                    active.remove(issue_key)
                return "success"

        runner = _Tracking(cfg, adapter)
        runner.supports_parallel = True
        with patch.object(runner, "_snapshot_prompts"):
            assert runner.run() == 2
        assert max_active[0] == 1
