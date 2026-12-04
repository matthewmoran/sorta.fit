"""Every prompt is rendered with the variables its runner actually passes, and
no ``{{PLACEHOLDER}}`` may survive (bug 18).

Each runner is driven through ``process_card`` with the real template
rendering (``BaseRunner._render_and_run_claude`` / ``render_retry_prompt``);
only the Claude CLI call is replaced, by a stub that captures the rendered
prompt. Prompts are copied from the repo into a temp ``sorta_root``.
"""
from __future__ import annotations

import re
import shutil
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from sortafit.comment_thread import format_thread
from sortafit.config import Config
from sortafit.failure_classifier import FailureCategory

REPO_ROOT = Path(__file__).resolve().parents[2]
PLACEHOLDER_RE = re.compile(r"\{\{[A-Z_]+\}\}")


@pytest.fixture
def sorta_root(tmp_path):
    shutil.copytree(REPO_ROOT / "prompts", tmp_path / "prompts")
    (tmp_path / ".sorta").mkdir()
    return tmp_path


def _config(root, **overrides):
    kwargs = dict(
        board_adapter="jira",
        board_domain="test.atlassian.net",
        board_project_key="TEST",
        board_api_token="test-token-do-not-use",
        target_repo=str(root),
        sorta_root=str(root),
        event_logging="off",
        permission_precheck=False,
        runner_triage_filter_type="",
        runner_refine_filter_type="",
    )
    kwargs.update(overrides)
    return Config(**kwargs)


class _ClaudeCapture:
    """Replaces ``run_claude``: records the rendered prompt, returns 0."""

    def __init__(self, output="VERDICT: APPROVE"):
        self.prompts: list[str] = []
        self.output = output

    def __call__(self, prompt_file, result_file, work_dir="", agent="", api_key="", **kwargs):
        self.prompts.append(Path(prompt_file).read_text(encoding="utf-8"))
        Path(result_file).write_text(self.output, encoding="utf-8")
        return 0


def _claude_patches(capture):
    from contextlib import ExitStack
    stack = ExitStack()
    stack.enter_context(patch("sortafit.runners.base.run_claude", side_effect=capture))
    stack.enter_context(patch("sortafit.claude.run_claude", side_effect=capture))
    return stack


def _adapter(bodies=(), description="Spec", title="Title"):
    adapter = MagicMock()
    adapter.get_card_title.return_value = title
    adapter.get_card_type.return_value = "Bug"
    adapter.get_card_description.return_value = description
    adapter.get_card_labels.return_value = []
    adapter.get_card_comments.side_effect = (
        lambda key, for_prompt=False: format_thread(list(bodies), for_prompt=for_prompt)
    )
    return adapter


def _assert_filled(prompts, expected_count=1):
    assert len(prompts) == expected_count
    for prompt in prompts:
        leftovers = PLACEHOLDER_RE.findall(prompt)
        assert not leftovers, f"unfilled placeholders: {leftovers}"


@pytest.mark.parametrize("runner_name", ["refine", "architect", "triage"])
def test_read_only_runner_prompts_are_filled(sorta_root, runner_name):
    from sortafit.runners import RUNNER_REGISTRY
    runner = RUNNER_REGISTRY[runner_name](_config(sorta_root), _adapter(["--- an answer"]))
    capture = _ClaudeCapture(output="## Output")
    with _claude_patches(capture), \
         patch.object(runner, "_check_dependencies", return_value=False), \
         patch.object(runner, "_transition"):
        assert runner.process_card("TEST-1") == "success"
    _assert_filled(capture.prompts)
    assert "--- an answer" in capture.prompts[0]


def test_review_prompt_is_filled(sorta_root):
    from sortafit.runners.review import ReviewRunner
    adapter = _adapter(["PR opened: https://github.com/o/r/pull/1 — Sorta.Fit 2026"])
    with patch("sortafit.runners.review.find_gh", return_value="gh"):
        runner = ReviewRunner(_config(sorta_root), adapter)

    def _gh(cmd, **kwargs):
        if "diff" in cmd:
            return MagicMock(returncode=0, stdout="diff --git a/x.py b/x.py\n+x\n", stderr="")
        return MagicMock(returncode=0, stdout="MERGEABLE", stderr="")

    capture = _ClaudeCapture(output="Looks good\n\nVERDICT: APPROVE")
    with _claude_patches(capture), \
         patch("sortafit.runners.review.subprocess.run", side_effect=_gh), \
         patch.object(runner, "_transition"):
        assert runner.process_card("TEST-1") == "success"
    _assert_filled(capture.prompts)


def _code_fake_git():
    state = {"committed": False}

    def _run(cmd, **kwargs):
        args = cmd[3:] if len(cmd) > 2 and cmd[1] == "-C" else cmd[1:]
        verb = args[0] if args else ""
        if cmd[0] == "git" and verb == "rev-parse":
            return MagicMock(returncode=0, stdout="new\n" if state["committed"] else "base\n", stderr="")
        if cmd[0] == "git" and verb == "rev-list":
            return MagicMock(returncode=0, stdout="0\n", stderr="")
        if cmd[0] == "git" and verb == "log":
            return MagicMock(returncode=0, stdout="c1 change\n" if state["committed"] else "", stderr="")
        if "create" in cmd:
            return MagicMock(returncode=0, stdout="https://github.com/o/r/pull/1\n", stderr="")
        return MagicMock(returncode=0, stdout="", stderr="")

    return state, _run


def _drive_code_runner(sorta_root, bodies, smart_retry=True):
    from sortafit.runners.code import CodeRunner
    config = _config(sorta_root, smart_retry=smart_retry)
    with patch("sortafit.runners.code.find_gh", return_value="gh"):
        runner = CodeRunner(config, _adapter(bodies))
    state, fake = _code_fake_git()

    class _Capture(_ClaudeCapture):
        def __call__(self, *args, **kwargs):
            state["committed"] = True
            return super().__call__(*args, **kwargs)

    capture = _Capture(output="implemented")
    with _claude_patches(capture), \
         patch("sortafit.runners.code.setup_worktree", return_value=str(sorta_root / "wt")), \
         patch("sortafit.runners.code.resolve_chain_base", return_value=None), \
         patch.object(runner, "_check_dependencies", return_value=False), \
         patch("sortafit.runners.code.subprocess.run", side_effect=fake), \
         patch("sortafit.runners.code.enforce_protected_paths", return_value=False), \
         patch("sortafit.runners.code.enforce_diff_limits", return_value=False), \
         patch.object(runner, "_resolve_if_conflicting"), \
         patch.object(runner, "_transition"):
        assert runner.process_card("TEST-1") == "success"
    return capture.prompts


def test_code_prompt_first_attempt_is_filled(sorta_root):
    prompts = _drive_code_runner(sorta_root, ["--- use the v2 API"])
    _assert_filled(prompts)
    assert "--- use the v2 API" in prompts[0]


def test_code_prompt_with_feedback_and_smart_retry_off_is_filled(sorta_root):
    prompts = _drive_code_runner(sorta_root, [
        "Code Review — Changes Requested (https://github.com/o/r/pull/1)\n\nfix X",
        "Bounced by Sorta.Fit on x.\n\n<!-- sortafit-retry-category: unknown -->",
    ], smart_retry=False)
    _assert_filled(prompts)
    assert "fix X" in prompts[0]


@pytest.mark.parametrize("category", list(FailureCategory))
def test_retry_prompt_for_every_category_is_filled(sorta_root, category):
    # Every category the bounce runner can write has its own section file.
    assert (sorta_root / "prompts" / "retry_sections" / f"{category.value}.md").exists()
    prompts = _drive_code_runner(sorta_root, [
        "Code Review — Changes Requested (https://github.com/o/r/pull/1)\n\nfix Y",
        f"Bounced by Sorta.Fit on x.\n\n<!-- sortafit-retry-category: {category.value} -->",
        "--- answer for the retry",
    ])
    _assert_filled(prompts)
    assert "fix Y" in prompts[0]
    assert "--- answer for the retry" in prompts[0]


def test_resolve_conflicts_prompt_is_filled(sorta_root):
    from sortafit.runners.code import CodeRunner
    with patch("sortafit.runners.code.find_gh", return_value="gh"):
        runner = CodeRunner(_config(sorta_root), _adapter())

    def _run(cmd, **kwargs):
        if cmd[0] == "gh":
            return MagicMock(returncode=0, stdout="CONFLICTING\n", stderr="")
        args = cmd[3:] if len(cmd) > 2 and cmd[1] == "-C" else cmd[1:]
        if args and args[0] == "merge" and "--abort" not in args:
            return MagicMock(returncode=1, stdout="", stderr="CONFLICT")
        if args and args[0] == "diff":
            return MagicMock(returncode=0, stdout="a.txt\n", stderr="")
        return MagicMock(returncode=0, stdout="", stderr="")

    capture = _ClaudeCapture(output="resolved")
    with _claude_patches(capture), \
         patch("sortafit.runners.code.subprocess.run", side_effect=_run), \
         patch("sortafit.runners.code.time.sleep"):
        runner._resolve_if_conflicting("TEST-1", "claude/TEST-1-x", "main",
                                       str(sorta_root / "wt"), repo_root=str(sorta_root))
    _assert_filled(capture.prompts)


def test_documenter_prompt_is_filled(sorta_root):
    from sortafit.runners.documenter import DocumenterRunner
    with patch("sortafit.runners.documenter.find_gh", return_value="gh"):
        runner = DocumenterRunner(_config(sorta_root), _adapter(["--- docs please"]))

    def _run(cmd, **kwargs):
        if "log" in cmd:
            return MagicMock(returncode=0, stdout="", stderr="")
        return MagicMock(returncode=0, stdout="", stderr="")

    capture = _ClaudeCapture(output="no changes")
    with _claude_patches(capture), \
         patch("sortafit.runners.documenter.setup_worktree", return_value=str(sorta_root / "wt")), \
         patch("sortafit.runners.documenter.resolve_chain_base", return_value=None), \
         patch.object(runner, "_check_dependencies", return_value=False), \
         patch("sortafit.runners.documenter.subprocess.run", side_effect=_run), \
         patch.object(runner, "_transition"):
        assert runner.process_card("TEST-1") == "success"
    _assert_filled(capture.prompts)


class TestPromptSafetyWording:
    def test_code_prompt_does_not_tell_claude_to_push(self):
        text = (REPO_ROOT / "prompts" / "code.md").read_text(encoding="utf-8")
        assert "git push" not in text
        assert "Do NOT push" in text

    @pytest.mark.parametrize("name", ["code_retry_base.md", "documenter.md", "resolve_conflicts.md"])
    def test_worktree_prompts_do_not_push(self, name):
        text = (REPO_ROOT / "prompts" / name).read_text(encoding="utf-8")
        assert "git push" not in text
        assert re.search(r"(?i)do not (commit and do not )?push", text)

    def test_retry_prompts_never_ask_for_card_comments(self):
        files = [REPO_ROOT / "prompts" / "code_retry_base.md",
                 *sorted((REPO_ROOT / "prompts" / "retry_sections").glob("*.md"))]
        for path in files:
            text = path.read_text(encoding="utf-8").lower()
            for phrase in ("comment on the card", "card comment", "post a comment", "leave a comment"):
                assert phrase not in text, f"{path.name}: {phrase!r}"
