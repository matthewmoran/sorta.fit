"""Unit tests for sortafit.runners.code — dependency branch chaining."""
import threading
from pathlib import Path
from unittest.mock import ANY, MagicMock, patch

import pytest

from sortafit.config import Config
from sortafit.runners.code import CodeRunner


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch):
    monkeypatch.setattr("sortafit.runners.code.time.sleep", lambda *_: None)


def _make_config(tmp_path, chain_enabled=False, check_enabled=True,
                  max_diff_files=0, max_diff_lines=0):
    config = Config(
        board_adapter="jira",
        board_domain="test.atlassian.net",
        board_project_key="TEST",
        board_api_token="test-token-do-not-use",
        target_repo=str(tmp_path),
        git_base_branch="main",
        event_logging="on",
        deps_check_enabled=check_enabled,
        deps_chain_enabled=chain_enabled,
        runner_code_from="10069",
        runner_code_to="10036",
        max_diff_files=max_diff_files,
        max_diff_lines=max_diff_lines,
        sorta_root=str(tmp_path),
        # These tests mock setup_worktree and the target repos have no
        # .claude settings; the write-permission precheck is exercised by its
        # own dedicated tests (TestCodeRunnerWritePermissionPrecheck).
        permission_precheck=False,
    )
    (tmp_path / ".sorta").mkdir(exist_ok=True)
    (tmp_path / "prompts").mkdir(exist_ok=True)
    (tmp_path / "prompts" / "code.md").write_text("Implement {{CARD_KEY}} on {{BASE_BRANCH}}")
    return config


class FakeGit:
    """Stateful stand-in for the ``git`` / ``gh`` subprocess calls.

    HEAD only moves when the Claude stub calls ``commit(work_dir)``, and
    ``git log <pre_head>..HEAD`` lists commits only when Claude really
    committed in that worktree -- so a no-op run is visible to the runner
    (the old stub returned a commit for *any* ``git log``). Thread-safe so
    it can back the parallel-dispatch tests.
    """

    BASE = "base0000"

    def __init__(self, *, prior_commits=0, pr_list_url="",
                 pr_create_url="https://github.com/o/r/pull/1",
                 push_rc=0, branch_sha=None, push_stderr="",
                 remote_branch=True, unshipped=0):
        self.prior_commits = prior_commits
        self.pr_list_url = pr_list_url
        self.pr_create_url = pr_create_url
        self.push_rc = push_rc
        self.push_stderr = push_stderr
        self.branch_sha = branch_sha
        # ``refs/remotes/origin/<card branch>`` exists (the branch was pushed).
        self.remote_branch = remote_branch
        # Non-merge commits on the branch that origin does not have yet.
        self.unshipped = unshipped
        self.committed = set()
        self.calls = []
        # Optional hook called (outside the lock) for ref-updating commands
        # (``fetch`` / ``push``) -- lets tests observe concurrency.
        self.on_ref_update = None
        self._lock = threading.Lock()

    # -- helpers for tests -------------------------------------------------
    def commit(self, work_dir):
        with self._lock:
            self.committed.add(str(work_dir))

    def claude(self, result="implementation result"):
        """``_render_and_run_claude`` stub that commits in its work_dir."""
        def _run(template, extra_vars, work_dir="", card_key=""):
            self.commit(work_dir)
            return (0, result)
        return _run

    def cmds(self, *needles):
        return [c for c, _ in self.calls if all(n in c for n in needles)]

    def head(self, cwd):
        return f"new-{cwd}" if str(cwd) in self.committed else self.BASE

    # -- subprocess.run replacement ----------------------------------------
    def __call__(self, cmd, **kwargs):
        with self._lock:
            self.calls.append((list(cmd), kwargs))

        def ok(out=""):
            return MagicMock(returncode=0, stdout=out, stderr="")

        if cmd and cmd[0] == "git":
            cwd = cmd[2] if len(cmd) > 2 and cmd[1] == "-C" else ""
            args = cmd[3:] if cwd else cmd[1:]
            verb = args[0] if args else ""
            if verb in ("fetch", "push") and self.on_ref_update is not None:
                self.on_ref_update(verb, cwd)
            if verb == "rev-parse":
                ref = args[-1]
                if ref == "MERGE_HEAD":
                    return MagicMock(returncode=1, stdout="", stderr="")
                if ref.startswith("refs/remotes/origin/claude/") and not self.remote_branch:
                    return MagicMock(returncode=1, stdout="", stderr="")
                if ref.startswith("refs/heads/") and self.branch_sha is not None:
                    return ok(self.branch_sha + "\n")
                return ok(self.head(cwd) + "\n")
            if verb == "rev-list":
                if "--no-merges" in args:
                    return ok(f"{self.unshipped}\n")
                return ok(f"{self.prior_commits}\n")
            if verb == "log":
                rng = next(a for a in args if ".." in a)
                start = rng.split("..")[0]
                if start == self.BASE and str(cwd) in self.committed:
                    return ok("c0ffee1 implement\n")
                return ok("")
            if verb == "push":
                return MagicMock(returncode=self.push_rc, stdout="",
                                 stderr=self.push_stderr)
            return ok()
        if "pr" in cmd and "list" in cmd:
            return ok(self.pr_list_url)
        if "pr" in cmd and "create" in cmd:
            return ok(self.pr_create_url + "\n")
        return ok()


def _subprocess_side_effect():
    """For tests that never reach the commit check."""
    return FakeGit()


class TestCodeRunnerBranchChaining:
    """Tests for CodeRunner branch chaining behavior."""

    @patch("sortafit.runners.code.find_gh", return_value="gh")
    def test_uses_dep_branch_for_worktree_when_chaining(self, mock_find_gh, tmp_path):
        config = _make_config(tmp_path, chain_enabled=True)
        adapter = MagicMock()
        adapter.get_card_title.return_value = "Feature Title"
        adapter.get_card_description.return_value = "Description"
        adapter.get_card_comments.return_value = ""
        runner = CodeRunner(config, adapter)
        fake = FakeGit()

        with patch("sortafit.runners.code.setup_worktree") as mock_wt, \
             patch("sortafit.runners.code.resolve_chain_base") as mock_chain, \
             patch.object(runner, "_render_and_run_claude") as mock_claude, \
             patch("subprocess.run", side_effect=fake), \
             patch.object(runner, "_handle_pr", return_value="https://github.com/org/repo/pull/1"), \
             patch.object(runner, "_transition"), \
             patch.object(runner, "_remove_worktree"):

            mock_chain.return_value = "claude/TEST-1-parent"
            mock_wt.return_value = str(tmp_path / "worktree")
            mock_claude.side_effect = fake.claude("implementation result")

            result = runner.process_card("TEST-2")

        assert result == "success"
        mock_wt.assert_called_once()
        call_kwargs = mock_wt.call_args
        assert call_kwargs[1].get("base_ref") == "origin/claude/TEST-1-parent"

    @patch("sortafit.runners.code.find_gh", return_value="gh")
    def test_uses_dep_branch_as_pr_base(self, mock_find_gh, tmp_path):
        config = _make_config(tmp_path, chain_enabled=True)
        adapter = MagicMock()
        adapter.get_card_title.return_value = "Feature Title"
        adapter.get_card_description.return_value = "Description"
        adapter.get_card_comments.return_value = ""
        runner = CodeRunner(config, adapter)
        fake = FakeGit()

        with patch("sortafit.runners.code.setup_worktree") as mock_wt, \
             patch("sortafit.runners.code.resolve_chain_base") as mock_chain, \
             patch.object(runner, "_render_and_run_claude") as mock_claude, \
             patch("subprocess.run", side_effect=fake), \
             patch.object(runner, "_handle_pr") as mock_pr, \
             patch.object(runner, "_transition"), \
             patch.object(runner, "_remove_worktree"):

            mock_chain.return_value = "claude/TEST-1-parent"
            mock_wt.return_value = str(tmp_path / "worktree")
            mock_claude.side_effect = fake.claude("implementation result")
            mock_pr.return_value = "https://github.com/org/repo/pull/1"

            runner.process_card("TEST-2")

        call_args = mock_pr.call_args
        assert call_args[1].get("pr_base") == "claude/TEST-1-parent"

    @patch("sortafit.runners.code.find_gh", return_value="gh")
    def test_passes_dep_branch_as_base_branch_template_var(self, mock_find_gh, tmp_path):
        config = _make_config(tmp_path, chain_enabled=True)
        adapter = MagicMock()
        adapter.get_card_title.return_value = "Feature Title"
        adapter.get_card_description.return_value = "Description"
        adapter.get_card_comments.return_value = ""
        runner = CodeRunner(config, adapter)
        fake = FakeGit()

        with patch("sortafit.runners.code.setup_worktree") as mock_wt, \
             patch("sortafit.runners.code.resolve_chain_base") as mock_chain, \
             patch.object(runner, "_render_and_run_claude") as mock_claude, \
             patch("subprocess.run", side_effect=fake), \
             patch.object(runner, "_handle_pr", return_value="https://github.com/org/repo/pull/1"), \
             patch.object(runner, "_transition"), \
             patch.object(runner, "_remove_worktree"):

            mock_chain.return_value = "claude/TEST-1-parent"
            mock_wt.return_value = str(tmp_path / "worktree")
            mock_claude.side_effect = fake.claude("implementation result")

            runner.process_card("TEST-2")

        claude_call = mock_claude.call_args
        template_vars = claude_call[0][1]
        assert template_vars["BASE_BRANCH"] == "claude/TEST-1-parent"

    @patch("sortafit.runners.code.find_gh", return_value="gh")
    def test_falls_back_to_base_branch_when_no_chain(self, mock_find_gh, tmp_path):
        config = _make_config(tmp_path, chain_enabled=True)
        adapter = MagicMock()
        adapter.get_card_title.return_value = "Feature Title"
        adapter.get_card_description.return_value = "Description"
        adapter.get_card_comments.return_value = ""
        runner = CodeRunner(config, adapter)
        fake = FakeGit()

        with patch("sortafit.runners.code.setup_worktree") as mock_wt, \
             patch("sortafit.runners.code.resolve_chain_base") as mock_chain, \
             patch.object(runner, "_render_and_run_claude") as mock_claude, \
             patch.object(runner, "_check_dependencies", return_value=False), \
             patch("subprocess.run", side_effect=fake), \
             patch.object(runner, "_handle_pr", return_value="https://github.com/org/repo/pull/1"), \
             patch.object(runner, "_transition"), \
             patch.object(runner, "_remove_worktree"):

            mock_chain.return_value = None
            mock_wt.return_value = str(tmp_path / "worktree")
            mock_claude.side_effect = fake.claude("implementation result")

            runner.process_card("TEST-2")

        call_kwargs = mock_wt.call_args
        assert call_kwargs[1].get("base_ref") is None

    @patch("sortafit.runners.code.find_gh", return_value="gh")
    def test_skips_dep_check_when_chain_resolves(self, mock_find_gh, tmp_path):
        """When resolve_chain_base returns a branch, _check_dependencies is skipped."""
        config = _make_config(tmp_path, chain_enabled=True)
        adapter = MagicMock()
        adapter.get_card_title.return_value = "Feature Title"
        adapter.get_card_description.return_value = "Description"
        adapter.get_card_comments.return_value = ""
        runner = CodeRunner(config, adapter)
        fake = FakeGit()

        with patch("sortafit.runners.code.setup_worktree") as mock_wt, \
             patch("sortafit.runners.code.resolve_chain_base") as mock_chain, \
             patch.object(runner, "_render_and_run_claude") as mock_claude, \
             patch.object(runner, "_check_dependencies") as mock_deps, \
             patch("subprocess.run", side_effect=fake), \
             patch.object(runner, "_handle_pr", return_value="https://github.com/org/repo/pull/1"), \
             patch.object(runner, "_transition"), \
             patch.object(runner, "_remove_worktree"):

            mock_chain.return_value = "claude/TEST-1-parent"
            mock_wt.return_value = str(tmp_path / "worktree")
            mock_claude.side_effect = fake.claude("implementation result")

            runner.process_card("TEST-2")

        mock_deps.assert_not_called()

    @patch("sortafit.runners.code.find_gh", return_value="gh")
    def test_checks_deps_when_no_chain(self, mock_find_gh, tmp_path):
        """When resolve_chain_base returns None, _check_dependencies is called."""
        config = _make_config(tmp_path, chain_enabled=True)
        adapter = MagicMock()
        adapter.get_card_title.return_value = "Feature Title"
        runner = CodeRunner(config, adapter)

        with patch("sortafit.runners.code.resolve_chain_base") as mock_chain, \
             patch.object(runner, "_check_dependencies", return_value=True) as mock_deps:

            mock_chain.return_value = None
            result = runner.process_card("TEST-2")

        assert result == "skipped"
        mock_deps.assert_called_once_with("TEST-2")

    @patch("sortafit.runners.code.find_gh", return_value="gh")
    def test_skips_card_when_chain_resolves_but_label_blocked(self, mock_find_gh, tmp_path):
        """When chain resolves but card has label-based blockers, skip the card."""
        config = _make_config(tmp_path, chain_enabled=True)
        adapter = MagicMock()
        adapter.get_card_title.return_value = "Feature Title"
        runner = CodeRunner(config, adapter)

        with patch("sortafit.runners.code.resolve_chain_base") as mock_chain, \
             patch("sortafit.runners.code.has_label_blockers") as mock_labels:

            mock_chain.return_value = "claude/TEST-1-parent"
            mock_labels.return_value = True
            result = runner.process_card("TEST-2")

        assert result == "skipped"
        mock_labels.assert_called_once_with("TEST-2", adapter, config)

    @patch("sortafit.runners.code.find_gh", return_value="gh")
    def test_proceeds_when_chain_resolves_no_label_blockers(self, mock_find_gh, tmp_path):
        """When chain resolves and no label blockers, proceed normally."""
        config = _make_config(tmp_path, chain_enabled=True)
        adapter = MagicMock()
        adapter.get_card_title.return_value = "Feature Title"
        adapter.get_card_description.return_value = "Description"
        adapter.get_card_comments.return_value = ""
        runner = CodeRunner(config, adapter)
        fake = FakeGit()

        with patch("sortafit.runners.code.setup_worktree") as mock_wt, \
             patch("sortafit.runners.code.resolve_chain_base") as mock_chain, \
             patch("sortafit.runners.code.has_label_blockers") as mock_labels, \
             patch.object(runner, "_render_and_run_claude") as mock_claude, \
             patch("subprocess.run", side_effect=fake), \
             patch.object(runner, "_handle_pr", return_value="https://github.com/org/repo/pull/1"), \
             patch.object(runner, "_transition"), \
             patch.object(runner, "_remove_worktree"):

            mock_chain.return_value = "claude/TEST-1-parent"
            mock_labels.return_value = False
            mock_wt.return_value = str(tmp_path / "worktree")
            mock_claude.side_effect = fake.claude("implementation result")

            result = runner.process_card("TEST-2")

        assert result == "success"

    @patch("sortafit.runners.code.find_gh", return_value="gh")
    def test_mixed_deps_chain_resolves_but_label_blocks(self, mock_find_gh, tmp_path):
        """Full flow: card has standard dep (chained) and label dep (blocking).

        Standard dep TEST-1 has an open PR → resolve_chain_base returns a branch.
        Label dep TEST-3 is unresolved → has_label_blockers returns True.
        Card should be skipped even though chaining resolved the standard dep.
        """
        config = _make_config(tmp_path, chain_enabled=True)
        adapter = MagicMock()
        adapter.get_card_title.return_value = "Feature Title"
        runner = CodeRunner(config, adapter)

        with patch("sortafit.runners.code.resolve_chain_base") as mock_chain, \
             patch("sortafit.runners.code.has_label_blockers") as mock_labels, \
             patch.object(runner, "_check_dependencies") as mock_deps:

            mock_chain.return_value = "claude/TEST-1-parent"
            mock_labels.return_value = True  # Label dep blocks
            result = runner.process_card("TEST-2")

        assert result == "skipped"
        mock_labels.assert_called_once()
        mock_deps.assert_not_called()

    @patch("sortafit.runners.code.find_gh", return_value="gh")
    def test_guardrails_diff_against_dep_branch(self, mock_find_gh, tmp_path):
        """With chaining, the pre-push guardrails diff against the parent
        branch, and prior-commit accounting is measured from it too."""
        config = _make_config(tmp_path, chain_enabled=True)
        adapter = MagicMock()
        adapter.get_card_title.return_value = "Feature Title"
        adapter.get_card_description.return_value = "Description"
        adapter.get_card_comments.return_value = ""
        runner = CodeRunner(config, adapter)
        fake = FakeGit()

        with patch("sortafit.runners.code.setup_worktree") as mock_wt, \
             patch("sortafit.runners.code.resolve_chain_base") as mock_chain, \
             patch.object(runner, "_render_and_run_claude", side_effect=fake.claude()), \
             patch("subprocess.run", side_effect=fake), \
             patch("sortafit.runners.code.enforce_protected_paths", return_value=False) as mock_prot, \
             patch("sortafit.runners.code.enforce_diff_limits", return_value=False) as mock_diff, \
             patch.object(runner, "_handle_pr", return_value="https://github.com/org/repo/pull/1"), \
             patch.object(runner, "_resolve_if_conflicting"), \
             patch.object(runner, "_transition"), \
             patch.object(runner, "_remove_worktree"):

            mock_chain.return_value = "claude/TEST-1-parent"
            mock_wt.return_value = str(tmp_path / "worktree")

            assert runner.process_card("TEST-2") == "success"

        assert mock_prot.call_args[0][1] == "origin/claude/TEST-1-parent"
        assert mock_diff.call_args[0][1] == "origin/claude/TEST-1-parent"
        rev_list = fake.cmds("rev-list")[0]
        assert "origin/claude/TEST-1-parent..HEAD" in rev_list

    @patch("sortafit.runners.code.find_gh", return_value="gh")
    def test_commit_count_starts_at_pre_run_head(self, mock_find_gh, tmp_path):
        """New work is measured from the worktree HEAD recorded before Claude
        ran, never from the base branch (which would count old attempts)."""
        config = _make_config(tmp_path, chain_enabled=True)
        adapter = MagicMock()
        adapter.get_card_title.return_value = "Feature Title"
        adapter.get_card_description.return_value = "Description"
        adapter.get_card_comments.return_value = ""
        runner = CodeRunner(config, adapter)
        fake = FakeGit()

        with patch("sortafit.runners.code.setup_worktree") as mock_wt, \
             patch("sortafit.runners.code.resolve_chain_base") as mock_chain, \
             patch.object(runner, "_render_and_run_claude", side_effect=fake.claude()), \
             patch("subprocess.run", side_effect=fake), \
             patch.object(runner, "_handle_pr", return_value="https://github.com/org/repo/pull/1"), \
             patch.object(runner, "_resolve_if_conflicting"), \
             patch.object(runner, "_transition"), \
             patch.object(runner, "_remove_worktree"):

            mock_chain.return_value = "claude/TEST-1-parent"
            mock_wt.return_value = str(tmp_path / "worktree")

            runner.process_card("TEST-2")

        log_calls = fake.cmds("log")
        assert len(log_calls) == 1
        log_range = [a for a in log_calls[0] if ".." in a][0]
        assert log_range == f"{FakeGit.BASE}..HEAD"


class TestCodeRunnerDiffSizeCheck:
    """Tests for diff size limit enforcement in the code runner."""

    @patch("sortafit.runners.code.find_gh", return_value="gh")
    def test_fails_when_diff_limits_exceeded(self, mock_find_gh, tmp_path):
        config = _make_config(tmp_path, max_diff_files=50, max_diff_lines=0)
        adapter = MagicMock()
        adapter.get_card_title.return_value = "Feature Title"
        adapter.get_card_description.return_value = "Description"
        adapter.get_card_comments.return_value = ""
        runner = CodeRunner(config, adapter)
        fake = FakeGit()

        with patch("sortafit.runners.code.setup_worktree") as mock_wt, \
             patch("sortafit.runners.code.resolve_chain_base") as mock_chain, \
             patch.object(runner, "_render_and_run_claude") as mock_claude, \
             patch.object(runner, "_check_dependencies", return_value=False), \
             patch("sortafit.runners.code.enforce_diff_limits", return_value=True) as mock_enforce, \
             patch("subprocess.run", side_effect=fake), \
             patch.object(runner, "_remove_worktree"):

            mock_chain.return_value = None
            mock_wt.return_value = str(tmp_path / "worktree")
            mock_claude.side_effect = fake.claude("implementation result")

            result = runner.process_card("TEST-1")

        assert result == "failed"
        mock_enforce.assert_called_once()

    @patch("sortafit.runners.code.find_gh", return_value="gh")
    def test_proceeds_when_within_limits(self, mock_find_gh, tmp_path):
        config = _make_config(tmp_path, max_diff_files=50, max_diff_lines=2000)
        adapter = MagicMock()
        adapter.get_card_title.return_value = "Feature Title"
        adapter.get_card_description.return_value = "Description"
        adapter.get_card_comments.return_value = ""
        runner = CodeRunner(config, adapter)
        fake = FakeGit()

        with patch("sortafit.runners.code.setup_worktree") as mock_wt, \
             patch("sortafit.runners.code.resolve_chain_base") as mock_chain, \
             patch.object(runner, "_render_and_run_claude") as mock_claude, \
             patch.object(runner, "_check_dependencies", return_value=False), \
             patch("sortafit.runners.code.enforce_diff_limits", return_value=False) as mock_enforce, \
             patch("subprocess.run", side_effect=fake), \
             patch.object(runner, "_handle_pr", return_value="https://github.com/org/repo/pull/1"), \
             patch.object(runner, "_transition"), \
             patch.object(runner, "_remove_worktree"):

            mock_chain.return_value = None
            mock_wt.return_value = str(tmp_path / "worktree")
            mock_claude.side_effect = fake.claude("implementation result")

            result = runner.process_card("TEST-1")

        assert result == "success"
        mock_enforce.assert_called_once()

    @patch("sortafit.runners.code.find_gh", return_value="gh")
    def test_skips_check_when_limits_zero(self, mock_find_gh, tmp_path):
        config = _make_config(tmp_path, max_diff_files=0, max_diff_lines=0)
        adapter = MagicMock()
        adapter.get_card_title.return_value = "Feature Title"
        adapter.get_card_description.return_value = "Description"
        adapter.get_card_comments.return_value = ""
        runner = CodeRunner(config, adapter)
        fake = FakeGit()

        with patch("sortafit.runners.code.setup_worktree") as mock_wt, \
             patch("sortafit.runners.code.resolve_chain_base") as mock_chain, \
             patch.object(runner, "_render_and_run_claude") as mock_claude, \
             patch.object(runner, "_check_dependencies", return_value=False), \
             patch("sortafit.runners.code.enforce_diff_limits", return_value=False) as mock_enforce, \
             patch("subprocess.run", side_effect=fake), \
             patch.object(runner, "_handle_pr", return_value="https://github.com/org/repo/pull/1"), \
             patch.object(runner, "_transition"), \
             patch.object(runner, "_remove_worktree"):

            mock_chain.return_value = None
            mock_wt.return_value = str(tmp_path / "worktree")
            mock_claude.side_effect = fake.claude("implementation result")

            result = runner.process_card("TEST-1")

        assert result == "success"
        mock_enforce.assert_called_once()


class TestCodeRunnerMultiRepoRouting:
    """The code runner must use the per-card resolved repo path."""

    def _multi_repo_config(self, tmp_path):
        config = _make_config(tmp_path)
        config.target_repos = {
            "frontend": str(tmp_path / "frontend"),
            "backend": str(tmp_path / "backend"),
        }
        config.default_repo = "frontend"
        return config

    @patch("sortafit.runners.code.find_gh", return_value="gh")
    def test_routes_card_to_labelled_repo(self, mock_find_gh, tmp_path):
        config = self._multi_repo_config(tmp_path)
        adapter = MagicMock()
        adapter.get_card_title.return_value = "Backend feature"
        adapter.get_card_description.return_value = "Description"
        adapter.get_card_comments.return_value = ""
        adapter.get_card_labels.return_value = ["repo:backend"]
        runner = CodeRunner(config, adapter)
        fake = FakeGit()

        with patch("sortafit.runners.code.setup_worktree") as mock_wt, \
             patch("sortafit.runners.code.resolve_chain_base", return_value=None), \
             patch.object(runner, "_check_dependencies", return_value=False), \
             patch.object(runner, "_render_and_run_claude", side_effect=fake.claude("impl")), \
             patch("sortafit.runners.code.subprocess.run", side_effect=fake), \
             patch.object(runner, "_handle_pr", return_value="https://github.com/o/r/pull/1") as mock_pr, \
             patch.object(runner, "_resolve_if_conflicting"), \
             patch.object(runner, "_transition"), \
             patch.object(runner, "_remove_worktree") as mock_rm, \
             patch("sortafit.runners.code.enforce_protected_paths", return_value=False), \
             patch("sortafit.runners.code.enforce_diff_limits", return_value=False):
            mock_wt.return_value = str(tmp_path / "worktree")
            result = runner.process_card("TEST-1")

        assert result == "success"
        backend_path = str(tmp_path / "backend")
        # The per-card fetch must run against the resolved backend repo.
        fetch_calls = fake.cmds("fetch")
        assert any(backend_path in c for c in fetch_calls)
        # setup_worktree receives the backend repo path as repo_root (3rd positional arg).
        wt_call = mock_wt.call_args
        assert wt_call[0][2] == backend_path
        # PR handling and worktree cleanup receive the same per-card repo.
        assert mock_pr.call_args.kwargs["repo_root"] == backend_path
        assert mock_rm.call_args[0][1] == backend_path
        # No per-card routing state is left on the shared runner instance.
        assert not hasattr(runner, "_repo_root")

    @patch("sortafit.runners.code.find_gh", return_value="gh")
    def test_routes_card_to_default_repo_without_label(self, mock_find_gh, tmp_path):
        config = self._multi_repo_config(tmp_path)
        adapter = MagicMock()
        adapter.get_card_title.return_value = "No label"
        adapter.get_card_description.return_value = "Description"
        adapter.get_card_comments.return_value = ""
        adapter.get_card_labels.return_value = ["bug"]
        runner = CodeRunner(config, adapter)
        fake = FakeGit()

        with patch("sortafit.runners.code.setup_worktree") as mock_wt, \
             patch("sortafit.runners.code.resolve_chain_base", return_value=None), \
             patch.object(runner, "_check_dependencies", return_value=False), \
             patch.object(runner, "_render_and_run_claude", side_effect=fake.claude("impl")), \
             patch("sortafit.runners.code.subprocess.run", side_effect=fake), \
             patch.object(runner, "_handle_pr", return_value="https://github.com/o/r/pull/1") as mock_pr, \
             patch.object(runner, "_resolve_if_conflicting"), \
             patch.object(runner, "_transition"), \
             patch.object(runner, "_remove_worktree"), \
             patch("sortafit.runners.code.enforce_protected_paths", return_value=False), \
             patch("sortafit.runners.code.enforce_diff_limits", return_value=False):
            mock_wt.return_value = str(tmp_path / "worktree")
            runner.process_card("TEST-1")

        assert mock_wt.call_args[0][2] == str(tmp_path / "frontend")
        assert mock_pr.call_args.kwargs["repo_root"] == str(tmp_path / "frontend")

    @patch("sortafit.runners.code.find_gh", return_value="gh")
    def test_label_fetch_failure_falls_back_to_default(self, mock_find_gh, tmp_path):
        config = self._multi_repo_config(tmp_path)
        adapter = MagicMock()
        adapter.get_card_title.return_value = "Label fetch fails"
        adapter.get_card_description.return_value = "Description"
        adapter.get_card_comments.return_value = ""
        adapter.get_card_labels.side_effect = RuntimeError("API down")
        runner = CodeRunner(config, adapter)
        fake = FakeGit()

        with patch("sortafit.runners.code.setup_worktree") as mock_wt, \
             patch("sortafit.runners.code.resolve_chain_base", return_value=None), \
             patch.object(runner, "_check_dependencies", return_value=False), \
             patch.object(runner, "_render_and_run_claude", side_effect=fake.claude("impl")), \
             patch("sortafit.runners.code.subprocess.run", side_effect=fake), \
             patch.object(runner, "_handle_pr", return_value="https://github.com/o/r/pull/1"), \
             patch.object(runner, "_resolve_if_conflicting"), \
             patch.object(runner, "_transition"), \
             patch.object(runner, "_remove_worktree"), \
             patch("sortafit.runners.code.enforce_protected_paths", return_value=False), \
             patch("sortafit.runners.code.enforce_diff_limits", return_value=False):
            mock_wt.return_value = str(tmp_path / "worktree")
            result = runner.process_card("TEST-1")

        # Resolver swallows the exception and falls back; the runner does
        # not crash. Falls back to default_repo (frontend) since the
        # registry is non-empty.
        assert result == "success"
        assert mock_wt.call_args[0][2] == str(tmp_path / "frontend")

    @patch("sortafit.runners.code.find_gh", return_value="gh")
    def test_per_card_fetch_failure_returns_failed(self, mock_find_gh, tmp_path):
        config = self._multi_repo_config(tmp_path)
        adapter = MagicMock()
        adapter.get_card_title.return_value = "Fetch fails"
        adapter.get_card_labels.return_value = ["repo:backend"]
        runner = CodeRunner(config, adapter)

        def _fetch_fails(cmd, **kwargs):
            if "fetch" in cmd:
                return MagicMock(returncode=1, stdout="", stderr="not found")
            return MagicMock(returncode=0, stdout="", stderr="")

        calls = []

        def _record(cmd, **kwargs):
            calls.append(cmd)
            return _fetch_fails(cmd, **kwargs)

        with patch("sortafit.runners.code.subprocess.run", side_effect=_record):
            result = runner.process_card("TEST-1")

        assert result == "failed"
        fetches = [c for c in calls if "fetch" in c]
        assert fetches and str(tmp_path / "backend") in fetches[0]

    @patch("sortafit.runners.code.find_gh", return_value="gh")
    def test_gh_pr_calls_use_resolved_repo_cwd(self, mock_find_gh, tmp_path):
        """``gh`` resolves the target repo from cwd. Without ``cwd=`` it
        would target whatever repo the polling loop is sitting in, which
        in multi-repo mode is the wrong repo. Every ``gh pr ...`` call in
        the code runner must pass the per-card ``repo_root`` as ``cwd`` so
        the PR operations target the per-card resolved repo."""
        config = self._multi_repo_config(tmp_path)
        adapter = MagicMock()
        adapter.get_card_title.return_value = "Backend feature"
        adapter.get_card_description.return_value = "Description"
        adapter.get_card_comments.return_value = ""
        adapter.get_card_labels.return_value = ["repo:backend"]
        runner = CodeRunner(config, adapter)
        fake = FakeGit()

        backend_path = str(tmp_path / "backend")
        with patch("sortafit.runners.code.setup_worktree") as mock_wt, \
             patch("sortafit.runners.code.resolve_chain_base", return_value=None), \
             patch.object(runner, "_check_dependencies", return_value=False), \
             patch.object(runner, "_render_and_run_claude", side_effect=fake.claude("impl")), \
             patch("sortafit.runners.code.subprocess.run", side_effect=fake), \
             patch.object(runner, "_resolve_if_conflicting"), \
             patch.object(runner, "_transition"), \
             patch.object(runner, "_remove_worktree"), \
             patch("sortafit.runners.code.enforce_protected_paths", return_value=False), \
             patch("sortafit.runners.code.enforce_diff_limits", return_value=False):
            mock_wt.return_value = str(tmp_path / "worktree")
            runner.process_card("TEST-1")

        # Every ``gh pr ...`` invocation must have cwd=backend_path.
        gh_calls = [
            (cmd, kw) for cmd, kw in fake.calls
            if cmd and cmd[0] == "gh" and "pr" in cmd
        ]
        assert gh_calls, "expected at least one gh pr invocation"
        for cmd, kw in gh_calls:
            assert kw.get("cwd") == backend_path, (
                f"gh pr call missing cwd=backend_path: {cmd}"
            )


class TestCodeRunnerRepoSegmentedBranchAndWorktree:
    """SF-38: branch name + worktree path include the resolved repo label."""

    def _multi_repo_config(self, tmp_path):
        config = _make_config(tmp_path)
        config.target_repos = {
            "frontend": str(tmp_path / "frontend"),
            "backend": str(tmp_path / "backend"),
        }
        config.default_repo = "frontend"
        return config

    @patch("sortafit.runners.code.find_gh", return_value="gh")
    def test_branch_includes_repo_label_segment(self, mock_find_gh, tmp_path):
        config = self._multi_repo_config(tmp_path)
        adapter = MagicMock()
        adapter.get_card_title.return_value = "Backend feature"
        adapter.get_card_description.return_value = "Description"
        adapter.get_card_comments.return_value = ""
        adapter.get_card_labels.return_value = ["repo:backend"]
        runner = CodeRunner(config, adapter)
        fake = FakeGit()

        with patch("sortafit.runners.code.setup_worktree") as mock_wt, \
             patch("sortafit.runners.code.resolve_chain_base", return_value=None), \
             patch.object(runner, "_check_dependencies", return_value=False), \
             patch.object(runner, "_render_and_run_claude", side_effect=fake.claude("impl")), \
             patch("sortafit.runners.code.subprocess.run", side_effect=fake), \
             patch.object(runner, "_handle_pr", return_value="https://x/pr/1"), \
             patch.object(runner, "_transition"), \
             patch.object(runner, "_remove_worktree"), \
             patch.object(runner, "_resolve_if_conflicting"), \
             patch("sortafit.runners.code.enforce_protected_paths", return_value=False), \
             patch("sortafit.runners.code.enforce_diff_limits", return_value=False):
            mock_wt.return_value = str(tmp_path / "worktree")
            runner.process_card("TEST-1")

        wt_call = mock_wt.call_args
        # Positional args: (issue_key, branch_name, repo_root, worktree_dir, config)
        branch_name = wt_call[0][1]
        worktree_dir = wt_call[0][3]
        assert branch_name.startswith("claude/backend/TEST-1-")
        # Worktrees relocated under the resolved target repo (not sorta.fit).
        assert worktree_dir == str(Path(config.target_repos["backend"]) / ".worktrees")

    @patch("sortafit.runners.code.find_gh", return_value="gh")
    def test_legacy_branch_when_registry_empty(self, mock_find_gh, tmp_path):
        """Single-repo (legacy) deployments must keep the original branch path."""
        config = _make_config(tmp_path)  # no target_repos / default_repo
        adapter = MagicMock()
        adapter.get_card_title.return_value = "Single repo"
        adapter.get_card_description.return_value = "Description"
        adapter.get_card_comments.return_value = ""
        runner = CodeRunner(config, adapter)
        fake = FakeGit()

        with patch("sortafit.runners.code.setup_worktree") as mock_wt, \
             patch("sortafit.runners.code.resolve_chain_base", return_value=None), \
             patch.object(runner, "_check_dependencies", return_value=False), \
             patch.object(runner, "_render_and_run_claude", side_effect=fake.claude("impl")), \
             patch("sortafit.runners.code.subprocess.run", side_effect=fake), \
             patch.object(runner, "_handle_pr", return_value="https://x/pr/1"), \
             patch.object(runner, "_transition"), \
             patch.object(runner, "_remove_worktree"), \
             patch.object(runner, "_resolve_if_conflicting"), \
             patch("sortafit.runners.code.enforce_protected_paths", return_value=False), \
             patch("sortafit.runners.code.enforce_diff_limits", return_value=False):
            mock_wt.return_value = str(tmp_path / "worktree")
            runner.process_card("TEST-1")

        wt_call = mock_wt.call_args
        branch_name = wt_call[0][1]
        worktree_dir = wt_call[0][3]
        assert branch_name.startswith("claude/TEST-1-")
        assert "backend" not in branch_name
        assert "frontend" not in branch_name
        # Single-repo: worktree relocated under the target repo.
        assert worktree_dir == str(Path(config.target_repo) / ".worktrees")

    @patch("sortafit.runners.code.find_gh", return_value="gh")
    def test_unlabeled_card_uses_default_repo_segment(self, mock_find_gh, tmp_path):
        """A card without a ``repo:`` label routes to default_repo and
        produces the default repo's branch segment."""
        config = self._multi_repo_config(tmp_path)
        adapter = MagicMock()
        adapter.get_card_title.return_value = "No label"
        adapter.get_card_description.return_value = "Description"
        adapter.get_card_comments.return_value = ""
        adapter.get_card_labels.return_value = ["bug"]
        runner = CodeRunner(config, adapter)
        fake = FakeGit()

        with patch("sortafit.runners.code.setup_worktree") as mock_wt, \
             patch("sortafit.runners.code.resolve_chain_base", return_value=None), \
             patch.object(runner, "_check_dependencies", return_value=False), \
             patch.object(runner, "_render_and_run_claude", side_effect=fake.claude("impl")), \
             patch("sortafit.runners.code.subprocess.run", side_effect=fake), \
             patch.object(runner, "_handle_pr", return_value="https://x/pr/1"), \
             patch.object(runner, "_transition"), \
             patch.object(runner, "_remove_worktree"), \
             patch.object(runner, "_resolve_if_conflicting"), \
             patch("sortafit.runners.code.enforce_protected_paths", return_value=False), \
             patch("sortafit.runners.code.enforce_diff_limits", return_value=False):
            mock_wt.return_value = str(tmp_path / "worktree")
            runner.process_card("TEST-1")

        wt_call = mock_wt.call_args
        branch_name = wt_call[0][1]
        worktree_dir = wt_call[0][3]
        assert branch_name.startswith("claude/frontend/TEST-1-")
        assert worktree_dir == str(Path(config.target_repos["frontend"]) / ".worktrees")


class TestCodeRunnerApprovalGate:
    """SF-51: ``code:pre-pr`` approval gate stops PR creation until approved."""

    @patch("sortafit.runners.code.find_gh", return_value="gh")
    def test_pending_gate_returns_skipped_and_does_not_create_pr(
        self, mock_find_gh, tmp_path,
    ):
        config = _make_config(tmp_path)
        config.approval_gates = {"code": ["pre-pr"]}
        adapter = MagicMock()
        adapter.get_card_title.return_value = "Feature Title"
        adapter.get_card_description.return_value = "Description"
        adapter.get_card_comments.return_value = ""
        runner = CodeRunner(config, adapter)
        fake = FakeGit()

        with patch("sortafit.runners.code.setup_worktree") as mock_wt, \
             patch("sortafit.runners.code.resolve_chain_base", return_value=None), \
             patch.object(runner, "_render_and_run_claude") as mock_claude, \
             patch.object(runner, "_check_dependencies", return_value=False), \
             patch("subprocess.run", side_effect=fake), \
             patch("sortafit.runners.code.enforce_protected_paths", return_value=False), \
             patch("sortafit.runners.code.enforce_diff_limits", return_value=False), \
             patch.object(runner, "_handle_pr") as mock_pr, \
             patch.object(runner, "_transition") as mock_trans, \
             patch.object(runner, "_remove_worktree") as mock_rm, \
             patch.object(runner, "_check_approval_gate", return_value="pending"):
            mock_wt.return_value = str(tmp_path / "worktree")
            mock_claude.side_effect = fake.claude("implementation result")

            result = runner.process_card("TEST-1")

        assert result == "skipped"
        mock_pr.assert_not_called()
        mock_trans.assert_not_called()
        mock_rm.assert_called_once()

    @patch("sortafit.runners.code.find_gh", return_value="gh")
    def test_rejected_gate_returns_failed_and_does_not_create_pr(
        self, mock_find_gh, tmp_path,
    ):
        config = _make_config(tmp_path)
        config.approval_gates = {"code": ["pre-pr"]}
        adapter = MagicMock()
        adapter.get_card_title.return_value = "Feature Title"
        adapter.get_card_description.return_value = "Description"
        adapter.get_card_comments.return_value = ""
        runner = CodeRunner(config, adapter)
        fake = FakeGit()

        with patch("sortafit.runners.code.setup_worktree") as mock_wt, \
             patch("sortafit.runners.code.resolve_chain_base", return_value=None), \
             patch.object(runner, "_render_and_run_claude") as mock_claude, \
             patch.object(runner, "_check_dependencies", return_value=False), \
             patch("subprocess.run", side_effect=fake), \
             patch("sortafit.runners.code.enforce_protected_paths", return_value=False), \
             patch("sortafit.runners.code.enforce_diff_limits", return_value=False), \
             patch.object(runner, "_handle_pr") as mock_pr, \
             patch.object(runner, "_transition") as mock_trans, \
             patch.object(runner, "_remove_worktree") as mock_rm, \
             patch.object(runner, "_check_approval_gate", return_value="rejected"):
            mock_wt.return_value = str(tmp_path / "worktree")
            mock_claude.side_effect = fake.claude("implementation result")

            result = runner.process_card("TEST-1")

        assert result == "failed"
        mock_pr.assert_not_called()
        mock_trans.assert_not_called()
        mock_rm.assert_called_once()

    @patch("sortafit.runners.code.find_gh", return_value="gh")
    def test_approved_gate_continues_to_pr(self, mock_find_gh, tmp_path):
        config = _make_config(tmp_path)
        config.approval_gates = {"code": ["pre-pr"]}
        adapter = MagicMock()
        adapter.get_card_title.return_value = "Feature Title"
        adapter.get_card_description.return_value = "Description"
        adapter.get_card_comments.return_value = ""
        runner = CodeRunner(config, adapter)
        fake = FakeGit()

        with patch("sortafit.runners.code.setup_worktree") as mock_wt, \
             patch("sortafit.runners.code.resolve_chain_base", return_value=None), \
             patch.object(runner, "_render_and_run_claude") as mock_claude, \
             patch.object(runner, "_check_dependencies", return_value=False), \
             patch("subprocess.run", side_effect=fake), \
             patch("sortafit.runners.code.enforce_protected_paths", return_value=False), \
             patch("sortafit.runners.code.enforce_diff_limits", return_value=False), \
             patch.object(runner, "_handle_pr", return_value="https://example/pr/1") as mock_pr, \
             patch.object(runner, "_transition"), \
             patch.object(runner, "_remove_worktree"), \
             patch.object(runner, "_resolve_if_conflicting"), \
             patch.object(runner, "_check_approval_gate", return_value="approved"):
            mock_wt.return_value = str(tmp_path / "worktree")
            mock_claude.side_effect = fake.claude("implementation result")

            result = runner.process_card("TEST-1")

        assert result == "success"
        mock_pr.assert_called_once()

    @patch("sortafit.runners.code.find_gh", return_value="gh")
    def test_no_gate_configured_skips_check(self, mock_find_gh, tmp_path):
        """When ``approval_gates`` is empty, the gate helper is never invoked."""
        config = _make_config(tmp_path)
        # explicitly leave config.approval_gates as the default {}.
        adapter = MagicMock()
        adapter.get_card_title.return_value = "Feature Title"
        adapter.get_card_description.return_value = "Description"
        adapter.get_card_comments.return_value = ""
        runner = CodeRunner(config, adapter)
        fake = FakeGit()

        with patch("sortafit.runners.code.setup_worktree") as mock_wt, \
             patch("sortafit.runners.code.resolve_chain_base", return_value=None), \
             patch.object(runner, "_render_and_run_claude") as mock_claude, \
             patch.object(runner, "_check_dependencies", return_value=False), \
             patch("subprocess.run", side_effect=fake), \
             patch("sortafit.runners.code.enforce_protected_paths", return_value=False), \
             patch("sortafit.runners.code.enforce_diff_limits", return_value=False), \
             patch.object(runner, "_handle_pr", return_value="https://example/pr/1"), \
             patch.object(runner, "_transition"), \
             patch.object(runner, "_remove_worktree"), \
             patch.object(runner, "_resolve_if_conflicting"), \
             patch.object(runner, "_check_approval_gate") as mock_gate:
            mock_wt.return_value = str(tmp_path / "worktree")
            mock_claude.side_effect = fake.claude("implementation result")

            runner.process_card("TEST-1")

        mock_gate.assert_not_called()

    @patch("sortafit.runners.code.find_gh", return_value="gh")
    def test_pending_record_short_circuits_before_claude_runs(
        self, mock_find_gh, tmp_path,
    ):
        """When a previous cycle posted a pending pre-pr record and no
        decision has landed yet, the next cycle MUST skip without
        re-running Claude. Without this guard each polling cycle would
        burn API credits regenerating the same diff while waiting for
        approval.
        """
        from sortafit.approval_store import write_request

        config = _make_config(tmp_path)
        config.approval_gates = {"code": ["pre-pr"]}
        write_request(
            tmp_path, "TEST-1", "pre-pr",
            runner_name="code", correlation_id="abc12345",
        )
        adapter = MagicMock()
        adapter.get_card_title.return_value = "Feature Title"
        adapter.get_card_description.return_value = "Description"
        adapter.get_card_comments.return_value = ""
        runner = CodeRunner(config, adapter)

        with patch("sortafit.runners.code.setup_worktree") as mock_wt, \
             patch("sortafit.runners.code.resolve_chain_base", return_value=None), \
             patch.object(runner, "_render_and_run_claude") as mock_claude, \
             patch.object(runner, "_check_dependencies", return_value=False), \
             patch.object(runner, "_handle_pr") as mock_pr, \
             patch.object(runner, "_remove_worktree"):
            result = runner.process_card("TEST-1")

        assert result == "skipped"
        mock_claude.assert_not_called()
        mock_wt.assert_not_called()
        mock_pr.assert_not_called()

    @patch("sortafit.runners.code.find_gh", return_value="gh")
    def test_rejected_record_short_circuits_before_claude_runs(
        self, mock_find_gh, tmp_path,
    ):
        """A persisted rejected record must also short-circuit so the
        runner returns ``"failed"`` without re-running Claude.
        """
        from sortafit.approval_store import record_decision

        config = _make_config(tmp_path)
        config.approval_gates = {"code": ["pre-pr"]}
        record_decision(
            tmp_path, "TEST-1", "pre-pr",
            status="rejected", reason="not now",
            runner_name="code", correlation_id="abc12345",
        )
        adapter = MagicMock()
        adapter.get_card_title.return_value = "Feature Title"
        adapter.get_card_description.return_value = "Description"
        adapter.get_card_comments.return_value = ""
        runner = CodeRunner(config, adapter)

        with patch("sortafit.runners.code.setup_worktree") as mock_wt, \
             patch("sortafit.runners.code.resolve_chain_base", return_value=None), \
             patch.object(runner, "_render_and_run_claude") as mock_claude, \
             patch.object(runner, "_check_dependencies", return_value=False), \
             patch.object(runner, "_handle_pr") as mock_pr, \
             patch.object(runner, "_remove_worktree"):
            result = runner.process_card("TEST-1")

        assert result == "failed"
        mock_claude.assert_not_called()
        mock_wt.assert_not_called()
        mock_pr.assert_not_called()


# ---------------------------------------------------------------------------
# Helpers for the behavioural tests below
# ---------------------------------------------------------------------------

from sortafit.comment_thread import REWORK_PUSHED, format_thread  # noqa: E402
from sortafit.runner_lib import DETERMINISTIC_BLOCK_MARKER  # noqa: E402
from sortafit.runners.code import NO_REVIEW_FEEDBACK  # noqa: E402


def _thread_adapter(bodies=(), title="Feature Title", description="Description"):
    """Adapter whose ``get_card_comments`` honours ``for_prompt`` like the
    real adapters (Sorta's own comments are stripped from the prompt view)."""
    adapter = MagicMock()
    adapter.get_card_title.return_value = title
    adapter.get_card_description.return_value = description
    adapter.get_card_comments.side_effect = (
        lambda key, for_prompt=False: format_thread(list(bodies), for_prompt=for_prompt)
    )
    return adapter


REVIEW_COMMENT = (
    "Code Review — Changes Requested (https://github.com/o/r/pull/7)\n\n"
    "### 1. Empty list crashes\n- **Severity**: Critical\n"
    "- **What**: `total([])` raises IndexError"
)
BOUNCE_COMMENT = (
    "Bounced by Sorta.Fit on 2026-01-02 (attempt 1/3). Failure type: Test Failure. "
    "PR review requested changes.\n\nReview feedback:\n### 1. Empty list crashes"
    "\n\n<!-- sortafit-retry-category: test_failure -->"
)
PR_OPENED = "PR opened: https://github.com/o/r/pull/7 — Sorta.Fit 2026-01-01 10:00"


def _ship_patches(runner, fake, tmp_path, **extra):
    """Common patches for driving process_card to the shipping stage."""
    from contextlib import ExitStack
    stack = ExitStack()
    stack.enter_context(patch("sortafit.runners.code.setup_worktree",
                              return_value=str(tmp_path / "worktree")))
    stack.enter_context(patch("sortafit.runners.code.resolve_chain_base", return_value=None))
    stack.enter_context(patch.object(runner, "_check_dependencies", return_value=False))
    stack.enter_context(patch("sortafit.runners.code.subprocess.run", side_effect=fake))
    stack.enter_context(patch.object(runner, "_resolve_if_conflicting"))
    if not extra.get("real_guardrails"):
        stack.enter_context(patch("sortafit.runners.code.enforce_protected_paths", return_value=False))
        stack.enter_context(patch("sortafit.runners.code.enforce_diff_limits", return_value=False))
    return stack


class TestSmartRetryUsesUnfilteredThread:
    """Bug 1: the retry marker and review feedback live in Sorta's own
    comments, which the prompt view strips -- they must be read from the
    unfiltered thread."""

    @patch("sortafit.runners.code.find_gh", return_value="gh")
    def test_bounce_marker_triggers_smart_retry_with_feedback(self, _gh, tmp_path):
        config = _make_config(tmp_path)
        adapter = _thread_adapter([
            PR_OPENED, REVIEW_COMMENT, BOUNCE_COMMENT,
            "--- also handle None the same as []",
        ])
        runner = CodeRunner(config, adapter)
        fake = FakeGit(pr_list_url="https://github.com/o/r/pull/7")
        captured = {}

        def _retry(category, extra_vars, work_dir, card_key=""):
            captured["category"] = category
            captured["vars"] = extra_vars
            fake.commit(work_dir)
            return (0, "fixed")

        with _ship_patches(runner, fake, tmp_path), \
             patch.object(runner, "_render_and_run_claude_retry", side_effect=_retry), \
             patch.object(runner, "_render_and_run_claude") as mock_code_md, \
             patch.object(runner, "_transition"):
            result = runner.process_card("TEST-1")

        assert result == "success"
        mock_code_md.assert_not_called()
        assert captured["category"].value == "test_failure"
        feedback = captured["vars"]["REVIEW_FEEDBACK"]
        assert "total([])" in feedback
        assert "sortafit-retry-category" not in feedback
        # Human ``---`` answers reach the retry prompt.
        assert "--- also handle None" in captured["vars"]["CARD_COMMENTS"]

    @patch("sortafit.runners.code.find_gh", return_value="gh")
    def test_feedback_reaches_code_md_when_smart_retry_disabled(self, _gh, tmp_path):
        config = _make_config(tmp_path)
        config.smart_retry = False
        adapter = _thread_adapter([PR_OPENED, REVIEW_COMMENT, BOUNCE_COMMENT])
        runner = CodeRunner(config, adapter)
        fake = FakeGit(pr_list_url="https://github.com/o/r/pull/7")
        captured = {}

        def _claude(template, extra_vars, work_dir="", card_key=""):
            captured["template"] = template
            captured["vars"] = extra_vars
            fake.commit(work_dir)
            return (0, "fixed")

        with _ship_patches(runner, fake, tmp_path), \
             patch.object(runner, "_render_and_run_claude", side_effect=_claude), \
             patch.object(runner, "_transition"):
            runner.process_card("TEST-1")

        assert captured["template"] == "code.md"
        assert "total([])" in captured["vars"]["REVIEW_FEEDBACK"]

    @patch("sortafit.runners.code.find_gh", return_value="gh")
    def test_reworked_bounce_is_stale(self, _gh, tmp_path):
        config = _make_config(tmp_path)
        adapter = _thread_adapter([
            PR_OPENED, REVIEW_COMMENT, BOUNCE_COMMENT,
            f"PR updated: https://github.com/o/r/pull/7 — {REWORK_PUSHED} 2026",
        ])
        runner = CodeRunner(config, adapter)
        fake = FakeGit()
        captured = {}

        def _claude(template, extra_vars, work_dir="", card_key=""):
            captured["template"] = template
            captured["vars"] = extra_vars
            fake.commit(work_dir)
            return (0, "impl")

        with _ship_patches(runner, fake, tmp_path), \
             patch.object(runner, "_render_and_run_claude_retry") as mock_retry, \
             patch.object(runner, "_render_and_run_claude", side_effect=_claude), \
             patch.object(runner, "_transition"):
            runner.process_card("TEST-1")

        mock_retry.assert_not_called()
        assert captured["vars"]["REVIEW_FEEDBACK"] == NO_REVIEW_FEEDBACK


class TestNewCommitsRequired:
    """Bug 4: commits from an earlier attempt must not count as new work."""

    @patch("sortafit.runners.code.find_gh", return_value="gh")
    def test_noop_rework_fails_deterministically_without_pushing(self, _gh, tmp_path):
        config = _make_config(tmp_path)
        adapter = _thread_adapter([PR_OPENED, REVIEW_COMMENT, BOUNCE_COMMENT])
        runner = CodeRunner(config, adapter)
        fake = FakeGit(prior_commits=3, pr_list_url="https://github.com/o/r/pull/7")

        with _ship_patches(runner, fake, tmp_path), \
             patch.object(runner, "_render_and_run_claude_retry", return_value=(0, "nothing to do")), \
             patch.object(runner, "_handle_pr") as mock_pr, \
             patch.object(runner, "_transition") as mock_transition:
            result = runner.process_card("TEST-1")

        assert result == "failed"
        assert fake.cmds("push") == []
        mock_pr.assert_not_called()
        mock_transition.assert_not_called()
        posted = adapter.add_comment.call_args[0][1]
        assert "no new commits" in posted
        assert DETERMINISTIC_BLOCK_MARKER in posted

    @patch("sortafit.runners.code.find_gh", return_value="gh")
    def test_first_attempt_without_commits_fails(self, _gh, tmp_path):
        config = _make_config(tmp_path)
        adapter = _thread_adapter([])
        runner = CodeRunner(config, adapter)
        fake = FakeGit(prior_commits=0)

        with _ship_patches(runner, fake, tmp_path), \
             patch.object(runner, "_render_and_run_claude", return_value=(0, "")), \
             patch.object(runner, "_transition") as mock_transition:
            result = runner.process_card("TEST-1")

        assert result == "failed"
        assert fake.cmds("push") == []
        mock_transition.assert_not_called()
        assert "no commits produced" in adapter.add_comment.call_args[0][1]


class TestGuardrailsAreDeterministic:
    """Bug 7: protected-path / diff-limit violations repeat identically, so
    the card is parked with the block marker instead of rerunning Claude."""

    @pytest.mark.parametrize("which", ["enforce_protected_paths", "enforce_diff_limits"])
    @patch("sortafit.runners.code.find_gh", return_value="gh")
    def test_violation_posts_one_marker_comment(self, _gh, which, tmp_path):
        config = _make_config(tmp_path)
        adapter = _thread_adapter([])
        runner = CodeRunner(config, adapter)
        fake = FakeGit()

        def _violate(repo_root, base_ref, branch, cfg, adapter_arg, key, runner_name):
            adapter_arg.add_comment(key, "Sorta.Fit: PR blocked — touched .env")
            return True

        other = ({"enforce_protected_paths", "enforce_diff_limits"} - {which}).pop()
        with _ship_patches(runner, fake, tmp_path, real_guardrails=True), \
             patch(f"sortafit.runners.code.{which}", side_effect=_violate), \
             patch(f"sortafit.runners.code.{other}", return_value=False), \
             patch.object(runner, "_render_and_run_claude", side_effect=fake.claude()), \
             patch.object(runner, "_transition"):
            result = runner.process_card("TEST-1")

        assert result == "failed"
        assert fake.cmds("push") == []
        assert adapter.add_comment.call_count == 1
        posted = adapter.add_comment.call_args[0][1]
        assert "touched .env" in posted
        assert DETERMINISTIC_BLOCK_MARKER in posted


class TestRunnerPushesOnlyAfterChecks:
    """Bug 6: the runner's push happens after the guardrails (Claude is told
    not to push at all)."""

    @patch("sortafit.runners.code.find_gh", return_value="gh")
    def test_push_follows_guardrail_checks(self, _gh, tmp_path):
        config = _make_config(tmp_path)
        adapter = _thread_adapter([])
        runner = CodeRunner(config, adapter)
        fake = FakeGit()
        order = []

        def _check(name):
            def _inner(*args, **kwargs):
                order.append(name)
                return False
            return _inner

        real_call = fake.__call__

        def _tracking(cmd, **kwargs):
            if "push" in cmd:
                order.append("push")
            return real_call(cmd, **kwargs)

        with _ship_patches(runner, fake, tmp_path, real_guardrails=True), \
             patch("sortafit.runners.code.subprocess.run", side_effect=_tracking), \
             patch("sortafit.runners.code.enforce_protected_paths", side_effect=_check("protected")), \
             patch("sortafit.runners.code.enforce_diff_limits", side_effect=_check("diff")), \
             patch.object(runner, "_render_and_run_claude", side_effect=fake.claude()), \
             patch.object(runner, "_transition"):
            assert runner.process_card("TEST-1") == "success"

        assert order == ["protected", "diff", "push"]


class TestPrCreationFailure:
    """Bug 9: an empty PR URL is a failure; the card must not move to QA."""

    @patch("sortafit.runners.code.find_gh", return_value="gh")
    def test_empty_pr_url_fails_without_transition(self, _gh, tmp_path):
        config = _make_config(tmp_path)
        adapter = _thread_adapter([])
        runner = CodeRunner(config, adapter)
        fake = FakeGit()

        with _ship_patches(runner, fake, tmp_path), \
             patch.object(runner, "_render_and_run_claude", side_effect=fake.claude()), \
             patch.object(runner, "_handle_pr", return_value="") as mock_pr, \
             patch.object(runner, "_transition") as mock_transition:
            result = runner.process_card("TEST-1")

        assert result == "failed"
        mock_pr.assert_called_once()
        mock_transition.assert_not_called()


class TestReworkCommentWording:
    """Bug 10: both rework comments must match the review/bounce detector."""

    @pytest.mark.parametrize("edit_rc", [0, 1])
    @patch("sortafit.runners.code.find_gh", return_value="gh")
    def test_rework_comment_matches_shared_pattern(self, _gh, edit_rc, tmp_path):
        import re as _re
        from sortafit.comment_thread import REWORK_PUSHED_RE
        config = _make_config(tmp_path)
        adapter = MagicMock()
        runner = CodeRunner(config, adapter)
        with patch("sortafit.runners.code.subprocess.run",
                   return_value=MagicMock(returncode=edit_rc, stdout="", stderr="")):
            runner._update_existing_pr(
                "TEST-1", "https://github.com/o/r/pull/7",
                tmp_path / "body.md", str(tmp_path),
            )
        posted = adapter.add_comment.call_args[0][1]
        assert posted.startswith("PR updated: https://github.com/o/r/pull/7")
        assert REWORK_PUSHED_RE.search(posted)


class TestWorktreeLifecycle:
    @patch("sortafit.runners.code.find_gh", return_value="gh")
    def test_exception_still_removes_worktree(self, _gh, tmp_path):
        """Bug 15: an unexpected error must not leak the worktree."""
        config = _make_config(tmp_path)
        adapter = _thread_adapter([])
        runner = CodeRunner(config, adapter)
        fake = FakeGit()

        with _ship_patches(runner, fake, tmp_path), \
             patch.object(runner, "_render_and_run_claude", side_effect=RuntimeError("boom")), \
             patch.object(runner, "_remove_worktree") as mock_rm:
            with pytest.raises(RuntimeError):
                runner.process_card("TEST-1")

        mock_rm.assert_called_once_with(str(tmp_path / "worktree"), str(tmp_path))

    @patch("sortafit.runners.code.find_gh", return_value="gh")
    def test_worktree_failure_does_not_log_duplicate_event(self, _gh, tmp_path):
        """Bug 16: BaseRunner emits the failed card_processed event; the
        runner must not emit its own as well."""
        import json as _json
        config = _make_config(tmp_path)
        adapter = _thread_adapter([])
        runner = CodeRunner(config, adapter)
        fake = FakeGit()

        with patch("sortafit.runners.code.setup_worktree", return_value=None), \
             patch("sortafit.runners.code.resolve_chain_base", return_value=None), \
             patch.object(runner, "_check_dependencies", return_value=False), \
             patch("sortafit.runners.code.subprocess.run", side_effect=fake):
            assert runner.process_card("TEST-1") == "failed"

        events_file = tmp_path / ".sorta" / "events.jsonl"
        events = [
            _json.loads(line)["event"]
            for line in (events_file.read_text().splitlines() if events_file.exists() else [])
        ]
        assert "card_processed" not in events

    @patch("sortafit.runners.code.find_gh", return_value="gh")
    def test_worktree_failure_comment_not_reposted(self, _gh, tmp_path):
        """Bug 12: don't spam the same worktree-failure comment every cycle."""
        config = _make_config(tmp_path)
        adapter = _thread_adapter([
            "Sorta.Fit: worktree creation failed on 2026-01-01 10:00.",
        ])
        runner = CodeRunner(config, adapter)

        with patch("sortafit.runners.code.setup_worktree", return_value=None), \
             patch("sortafit.runners.code.resolve_chain_base", return_value=None), \
             patch.object(runner, "_check_dependencies", return_value=False), \
             patch("sortafit.runners.code.subprocess.run", side_effect=FakeGit()):
            assert runner.process_card("TEST-1") == "failed"

        adapter.add_comment.assert_not_called()


class TestParallelRepoIsolation:
    """Bug 2: with MAX_CONCURRENT_CARDS > 1 and multi-repo routing, every
    git/gh operation for a card must target that card's own repo, even when
    two cards for different repos are in flight at the same time."""

    @patch("sortafit.runners.code.find_gh", return_value="gh")
    def test_two_cards_two_repos_concurrently(self, _gh, tmp_path):
        frontend = str(tmp_path / "frontend")
        backend = str(tmp_path / "backend")
        config = _make_config(tmp_path)
        config.target_repos = {"frontend": frontend, "backend": backend}
        config.default_repo = "frontend"
        config.max_concurrent_cards = 2
        config.max_cards_code = 5
        config.max_skip_retries = 1

        cards = {
            "FE-1": ("repo:frontend", "## Relevant Files\n- web/app.ts -- ui\n"),
            "BE-1": ("repo:backend", "## Relevant Files\n- api/server.py -- api\n"),
        }
        adapter = MagicMock()
        adapter.get_cards_in_status.side_effect = [list(cards), []]
        adapter.get_card_key.side_effect = lambda i: i
        adapter.get_card_title.side_effect = lambda k: f"Title {k}"
        adapter.get_card_description.side_effect = lambda k: cards[k][1]
        adapter.get_card_comments.side_effect = lambda k, for_prompt=False: "No comments"
        adapter.get_card_labels.side_effect = lambda k: [cards[k][0]]
        runner = CodeRunner(config, adapter)
        fake = FakeGit()

        # Both cards must be past repo resolution (and inside Claude) before
        # either continues — the interleaving that corrupted shared state.
        barrier = threading.Barrier(2, timeout=10)

        def _claude(template, extra_vars, work_dir="", card_key=""):
            barrier.wait()
            fake.commit(work_dir)
            return (0, f"impl {card_key}")

        def _worktree(issue_key, branch, repo_root, worktree_dir, cfg, base_ref=None):
            return str(Path(worktree_dir) / issue_key)

        with patch("sortafit.runners.code.setup_worktree", side_effect=_worktree) as mock_wt, \
             patch("sortafit.runners.code.resolve_chain_base", return_value=None), \
             patch.object(runner, "_check_dependencies", return_value=False), \
             patch("sortafit.runners.code.subprocess.run", side_effect=fake), \
             patch("sortafit.runners.code.enforce_protected_paths", return_value=False), \
             patch("sortafit.runners.code.enforce_diff_limits", return_value=False), \
             patch.object(runner, "_render_and_run_claude", side_effect=_claude), \
             patch.object(runner, "_resolve_if_conflicting"), \
             patch.object(runner, "_transition"), \
             patch.object(runner, "_snapshot_prompts"):
            processed = runner.run()

        assert processed == 2
        expected = {"FE-1": frontend, "BE-1": backend}
        for key, repo in expected.items():
            wt_calls = [c for c in mock_wt.call_args_list if c[0][0] == key]
            assert wt_calls[0][0][2] == repo
            worktree = str(Path(repo) / ".worktrees" / key)
            # Push runs from the card's own worktree.
            pushes = [c for c in fake.cmds("push") if worktree in c]
            assert len(pushes) == 1, (key, fake.cmds("push"))
            # The PR for the card's branch is created from its own repo.
            creates = [
                (cmd, kw) for cmd, kw in fake.calls
                if "create" in cmd and any(key in part for part in cmd)
            ]
            assert creates and all(kw.get("cwd") == repo for _, kw in creates)
            # The worktree is removed from its own repo.
            removes = [c for c in fake.cmds("worktree", "remove") if worktree in c]
            assert removes and removes[0][2] == repo


class TestPrePrApprovalPinsCommit:
    """Bug 3a/3b: the PR must contain exactly the approved commit, approvals
    are single-use, and a moved branch needs a fresh approval."""

    BRANCH = "claude/TEST-1-feature-title"

    def _gated(self, tmp_path):
        config = _make_config(tmp_path)
        config.approval_gates = {"code": ["pre-pr"]}
        return config

    @patch("sortafit.runners.code.find_gh", return_value="gh")
    def test_first_request_pins_head_and_pushes_nothing(self, _gh, tmp_path):
        from sortafit.approval_store import read_decision
        config = self._gated(tmp_path)
        adapter = _thread_adapter([])
        runner = CodeRunner(config, adapter)
        fake = FakeGit()

        with _ship_patches(runner, fake, tmp_path), \
             patch.object(runner, "_render_and_run_claude", side_effect=fake.claude("did X")), \
             patch.object(runner, "_transition") as mock_transition:
            result = runner.process_card("TEST-1")

        assert result == "skipped"
        assert fake.cmds("push") == []
        mock_transition.assert_not_called()
        record = read_decision(tmp_path, "TEST-1", "pre-pr")
        assert record.status == "pending"
        assert record.head_sha == fake.head(str(tmp_path / "worktree"))
        assert record.context["branch"] == self.BRANCH
        assert record.context["summary"] == "did X"
        posted = " ".join(c[0][1] for c in adapter.add_comment.call_args_list)
        assert record.approval_code not in posted

    @patch("sortafit.runners.code.find_gh", return_value="gh")
    def test_approved_request_ships_recorded_commit_without_claude(self, _gh, tmp_path):
        from sortafit.approval_store import read_decision, record_decision, write_request
        config = self._gated(tmp_path)
        write_request(
            tmp_path, "TEST-1", "pre-pr", runner_name="code", correlation_id="c",
            approval_code="code", head_sha="sha-approved",
            context={"branch": self.BRANCH, "summary": "did X"},
        )
        record_decision(tmp_path, "TEST-1", "pre-pr", status="approved", decided_by="cli")
        adapter = _thread_adapter([])
        runner = CodeRunner(config, adapter)
        fake = FakeGit(branch_sha="sha-approved")

        with _ship_patches(runner, fake, tmp_path), \
             patch("sortafit.runners.code.setup_worktree") as mock_wt, \
             patch.object(runner, "_render_and_run_claude") as mock_claude, \
             patch.object(runner, "_transition") as mock_transition:
            result = runner.process_card("TEST-1")

        assert result == "success"
        mock_claude.assert_not_called()
        mock_wt.assert_not_called()
        pushes = fake.cmds("push")
        assert len(pushes) == 1
        assert f"sha-approved:refs/heads/{self.BRANCH}" in pushes[0]
        creates = [(c, kw) for c, kw in fake.calls if "create" in c]
        assert creates and creates[0][1]["cwd"] == str(tmp_path)
        assert self.BRANCH in creates[0][0]
        mock_transition.assert_called_once_with("TEST-1", "implemented")
        # Approvals are single-use.
        assert read_decision(tmp_path, "TEST-1", "pre-pr") is None

    @patch("sortafit.runners.code.find_gh", return_value="gh")
    def test_moved_branch_requests_fresh_approval(self, _gh, tmp_path):
        from sortafit.approval_store import read_decision, record_decision, write_request
        config = self._gated(tmp_path)
        write_request(
            tmp_path, "TEST-1", "pre-pr", runner_name="code", correlation_id="c",
            approval_code="code", head_sha="sha-old",
            context={"branch": self.BRANCH, "summary": "did X"},
        )
        record_decision(tmp_path, "TEST-1", "pre-pr", status="approved", decided_by="cli")
        adapter = _thread_adapter([])
        runner = CodeRunner(config, adapter)
        fake = FakeGit(branch_sha="sha-new")

        with _ship_patches(runner, fake, tmp_path), \
             patch.object(runner, "_render_and_run_claude") as mock_claude, \
             patch.object(runner, "_transition") as mock_transition:
            result = runner.process_card("TEST-1")

        assert result == "skipped"
        mock_claude.assert_not_called()
        mock_transition.assert_not_called()
        assert fake.cmds("push") == []
        record = read_decision(tmp_path, "TEST-1", "pre-pr")
        assert record.status == "pending"
        assert record.head_sha == "sha-new"
        assert record.approval_code != "code"

    @patch("sortafit.runners.code.find_gh", return_value="gh")
    def test_moved_branch_is_no_longer_a_conflict_fix(self, _gh, tmp_path):
        """Once the branch moves past the conflict fix, the fresh request
        covers more than the fix, so a rejection must not roll it back."""
        from sortafit.approval_store import read_decision, write_request
        config = self._gated(tmp_path)
        write_request(
            tmp_path, "TEST-1", "pre-pr", runner_name="code", correlation_id="c",
            approval_code="code", head_sha="sha-fix",
            context={"branch": self.BRANCH, "summary": "did X",
                     "conflict_fix": True, "pushed_sha": "sha-pushed"},
        )
        from sortafit.approval_store import record_decision
        record_decision(tmp_path, "TEST-1", "pre-pr", status="approved", decided_by="cli")
        runner = CodeRunner(config, _thread_adapter([]))
        fake = FakeGit(branch_sha="sha-later")

        with _ship_patches(runner, fake, tmp_path),              patch.object(runner, "_render_and_run_claude"):
            assert runner.process_card("TEST-1") == "skipped"

        record = read_decision(tmp_path, "TEST-1", "pre-pr")
        assert record.head_sha == "sha-later"
        assert record.context == {"branch": self.BRANCH, "summary": "did X"}

    @patch("sortafit.runners.code.find_gh", return_value="gh")
    def test_rejection_without_reply_fails_without_claude(self, _gh, tmp_path):
        from sortafit.approval_store import record_decision
        config = self._gated(tmp_path)
        record_decision(
            tmp_path, "TEST-1", "pre-pr", status="rejected", reason="too big",
            runner_name="code", correlation_id="c",
        )
        adapter = _thread_adapter([])
        runner = CodeRunner(config, adapter)

        with _ship_patches(runner, FakeGit(), tmp_path), \
             patch.object(runner, "_render_and_run_claude") as mock_claude:
            assert runner.process_card("TEST-1") == "failed"
        mock_claude.assert_not_called()

    @patch("sortafit.runners.code.find_gh", return_value="gh")
    def test_human_reply_after_rejection_reruns_and_rerequests(self, _gh, tmp_path):
        """Bug 3c: a rejection is not a dead end -- a human reply after the
        rejection notice re-implements with that reply and asks again."""
        from sortafit.approval_store import read_decision, record_decision
        config = self._gated(tmp_path)
        record_decision(
            tmp_path, "TEST-1", "pre-pr", status="rejected", reason="too big",
            runner_name="code", correlation_id="c",
        )
        adapter = _thread_adapter([
            "Sorta.Fit: pre-pr approval rejected — too big",
            "--- split the migration out; keep only the API change",
        ])
        runner = CodeRunner(config, adapter)
        fake = FakeGit()
        captured = {}

        def _claude(template, extra_vars, work_dir="", card_key=""):
            captured["comments"] = extra_vars["CARD_COMMENTS"]
            fake.commit(work_dir)
            return (0, "smaller change")

        with _ship_patches(runner, fake, tmp_path), \
             patch.object(runner, "_render_and_run_claude", side_effect=_claude):
            result = runner.process_card("TEST-1")

        assert result == "skipped"  # fresh request is pending
        assert "split the migration out" in captured["comments"]
        record = read_decision(tmp_path, "TEST-1", "pre-pr")
        assert record.status == "pending"
        assert fake.cmds("update-ref") == []  # not a conflict fix: nothing to drop

    @patch("sortafit.runners.code.find_gh", return_value="gh")
    def test_rejected_conflict_fix_is_dropped_before_rework(self, _gh, tmp_path):
        from sortafit.approval_store import record_decision, write_request
        config = self._gated(tmp_path)
        write_request(
            tmp_path, "TEST-1", "pre-pr", runner_name="code", correlation_id="c",
            approval_code="code", head_sha="sha-fix",
            context={"branch": self.BRANCH, "summary": "did X",
                     "conflict_fix": True, "pushed_sha": "sha-pushed"},
        )
        record_decision(tmp_path, "TEST-1", "pre-pr", status="rejected",
                        reason="wrong merge", decided_by="cli")
        adapter = _thread_adapter([
            "Sorta.Fit: pre-pr approval rejected — wrong merge",
            "--- keep main's version of a.txt",
        ])
        runner = CodeRunner(config, adapter)
        fake = FakeGit()

        with _ship_patches(runner, fake, tmp_path), \
             patch.object(runner, "_render_and_run_claude", side_effect=fake.claude()):
            runner.process_card("TEST-1")

        assert fake.cmds("update-ref") == [[
            "git", "-C", str(tmp_path), "update-ref",
            f"refs/heads/{self.BRANCH}", "sha-pushed", "sha-fix",
        ]]

    @patch("sortafit.runners.code.find_gh", return_value="gh")
    def test_opening_the_pr_clears_the_approval(self, _gh, tmp_path):
        config = self._gated(tmp_path)
        adapter = _thread_adapter([])
        runner = CodeRunner(config, adapter)
        fake = FakeGit()

        with _ship_patches(runner, fake, tmp_path), \
             patch.object(runner, "_render_and_run_claude", side_effect=fake.claude()), \
             patch.object(runner, "_check_approval_gate", return_value="approved"), \
             patch.object(runner, "_clear_approval") as mock_clear, \
             patch.object(runner, "_transition"):
            assert runner.process_card("TEST-1") == "success"

        mock_clear.assert_called_once_with("TEST-1", "pre-pr")
        assert len(fake.cmds("push")) == 1


class TestConflictResolutionVerification:
    """Bug 14: after Claude 'resolves' a conflict the runner verifies there
    are no unmerged entries, no leftover conflict markers, and a real new
    commit before pushing. Uses throwaway real git repos."""

    @staticmethod
    def _git(*args, cwd):
        import subprocess as sp
        return sp.run(["git", *args], cwd=cwd, check=True,
                      capture_output=True, text=True)

    def _setup(self, tmp_path):
        origin = tmp_path / "origin.git"
        repo = tmp_path / "repo"
        self._git("init", "--bare", "-q", str(origin), cwd=tmp_path)
        repo.mkdir()
        g = lambda *a: self._git(*a, cwd=repo)
        g("init", "-q")
        g("config", "user.email", "t@example.com")
        g("config", "user.name", "T")
        g("config", "commit.gpgsign", "false")
        (repo / "a.txt").write_text("base\n")
        g("add", "a.txt")
        g("commit", "-qm", "init")
        g("branch", "-M", "main")
        g("remote", "add", "origin", str(origin))
        g("push", "-q", "origin", "main")
        g("checkout", "-qb", "feature")
        (repo / "a.txt").write_text("feature\n")
        g("commit", "-qam", "feature change")
        g("push", "-q", "origin", "feature")
        g("checkout", "-q", "main")
        (repo / "a.txt").write_text("main\n")
        g("commit", "-qam", "main change")
        g("push", "-q", "origin", "main")
        wt = tmp_path / "wt"
        g("worktree", "add", "-q", str(wt), "feature")
        return repo, wt

    def _remote_feature(self, repo):
        return self._git("ls-remote", "origin", "refs/heads/feature", cwd=repo).stdout.split()[0]

    def _local_feature(self, repo):
        return self._git("rev-parse", "refs/heads/feature", cwd=repo).stdout.strip()

    def _run(self, tmp_path, claude_action, configure=None, pr_url="", summary=""):
        import subprocess as sp
        repo, wt = self._setup(tmp_path)
        before = self._remote_feature(repo)
        config = _make_config(tmp_path)
        if configure is not None:
            configure(config)
        self.adapter = MagicMock()
        with patch("sortafit.runners.code.find_gh", return_value="gh"):
            runner = CodeRunner(config, self.adapter)
        real_run = sp.run

        def _route(cmd, **kwargs):
            if cmd and cmd[0] == "gh":
                return MagicMock(returncode=0, stdout="CONFLICTING\n", stderr="")
            return real_run(cmd, **kwargs)

        def _claude(template, extra_vars, work_dir="", card_key=""):
            claude_action(Path(work_dir))
            return (0, "resolved")

        with patch("sortafit.runners.code.subprocess.run", side_effect=_route), \
             patch.object(runner, "_render_and_run_claude", side_effect=_claude):
            self.outcome = runner._resolve_if_conflicting(
                "TEST-1", "feature", "main", str(wt),
                repo_root=str(repo), pr_url=pr_url, summary=summary,
            )
        return repo, wt, before

    def test_clean_resolution_is_committed_and_pushed(self, tmp_path):
        def _resolve(wt):
            (wt / "a.txt").write_text("feature and main\n")
            self._git("add", "a.txt", cwd=wt)

        repo, wt, before = self._run(tmp_path, _resolve)
        after = self._remote_feature(repo)
        assert after != before
        parents = self._git("rev-list", "--parents", "-n", "1", after, cwd=repo).stdout.split()
        assert len(parents) == 3  # merge commit: itself + two parents
        assert self.outcome == "pushed"

    def test_resolution_touching_a_protected_path_is_not_pushed(self, tmp_path):
        def _resolve_and_touch_secret(wt):
            (wt / "a.txt").write_text("feature and main\n")
            (wt / "deploy.env").write_text("x\n")
            self._git("add", "a.txt", "deploy.env", cwd=wt)

        repo, wt, before = self._run(
            tmp_path, _resolve_and_touch_secret,
            configure=lambda c: setattr(c, "git_protected_paths", ["*.env"]),
        )
        assert self.outcome == "blocked"
        assert self._remote_feature(repo) == before
        # The unpushed merge commit is dropped: the local branch matches the PR.
        assert self._local_feature(repo) == before
        comment = self.adapter.add_comment.call_args[0][1]
        assert "deploy.env" in comment
        assert "conflict" in comment.lower()

    def test_resolution_over_the_diff_limit_is_not_pushed(self, tmp_path):
        def _resolve_and_add_a_file(wt):
            (wt / "a.txt").write_text("feature and main\n")
            (wt / "b.txt").write_text("extra\n")
            self._git("add", "a.txt", "b.txt", cwd=wt)

        repo, wt, before = self._run(
            tmp_path, _resolve_and_add_a_file,
            configure=lambda c: setattr(c, "max_diff_files", 1),
        )
        assert self.outcome == "blocked"
        assert self._remote_feature(repo) == before
        assert self._local_feature(repo) == before

    def test_gated_resolution_waits_for_approval(self, tmp_path):
        from sortafit.approval_store import read_decision

        def _resolve(wt):
            (wt / "a.txt").write_text("feature and main\n")
            self._git("add", "a.txt", cwd=wt)

        repo, wt, before = self._run(
            tmp_path, _resolve,
            configure=lambda c: setattr(c, "approval_gates", {"code": ["pre-pr"]}),
            pr_url="https://github.com/o/r/pull/1", summary="did X",
        )
        assert self.outcome == "pending"
        assert self._remote_feature(repo) == before
        # The merge commit waits on the local branch for the approved fast path.
        local = self._local_feature(repo)
        assert local != before
        record = read_decision(str(tmp_path), "TEST-1", "pre-pr")
        assert record.status == "pending"
        assert record.head_sha == local
        assert record.context == {
            "branch": "feature", "summary": "did X",
            "conflict_fix": True, "pushed_sha": before,
        }

    def test_leftover_markers_are_not_pushed(self, tmp_path):
        def _fake_resolve(wt):
            # Stages the file but leaves the conflict markers in place.
            self._git("add", "a.txt", cwd=wt)

        repo, wt, before = self._run(tmp_path, _fake_resolve)
        assert self._remote_feature(repo) == before
        # The in-progress merge was aborted, leaving the worktree clean.
        status = self._git("status", "--porcelain", cwd=wt).stdout
        assert status.strip() == ""

    def test_committed_markers_are_not_pushed(self, tmp_path):
        def _commit_markers(wt):
            self._git("add", "a.txt", cwd=wt)
            self._git("commit", "-qm", "resolve (badly)", cwd=wt)

        repo, wt, before = self._run(tmp_path, _commit_markers)
        assert self._remote_feature(repo) == before

    def test_no_resolution_at_all_is_not_pushed(self, tmp_path):
        repo, wt, before = self._run(tmp_path, lambda wt: None)
        assert self._remote_feature(repo) == before


class TestConflictFixOutcome:
    """What the card does after the PR's conflict check."""

    @patch("sortafit.runners.code.find_gh", return_value="gh")
    def test_pending_conflict_fix_keeps_the_card_in_its_lane(self, _gh, tmp_path):
        runner = CodeRunner(_make_config(tmp_path), _thread_adapter([]))
        fake = FakeGit()
        with _ship_patches(runner, fake, tmp_path), \
             patch.object(runner, "_render_and_run_claude", side_effect=fake.claude("did X")), \
             patch.object(runner, "_transition") as mock_transition:
            runner._resolve_if_conflicting.return_value = "pending"
            assert runner.process_card("TEST-1") == "skipped"
            kwargs = runner._resolve_if_conflicting.call_args.kwargs
        mock_transition.assert_not_called()
        assert len(fake.cmds("push")) == 1  # the implementation itself is up
        assert kwargs["pr_url"] == "https://github.com/o/r/pull/1"
        assert kwargs["summary"] == "did X"

    @pytest.mark.parametrize("outcome", ["none", "pushed", "blocked", "unresolved"])
    @patch("sortafit.runners.code.find_gh", return_value="gh")
    def test_other_outcomes_move_the_card_on(self, _gh, outcome, tmp_path):
        runner = CodeRunner(_make_config(tmp_path), _thread_adapter([]))
        fake = FakeGit()
        with _ship_patches(runner, fake, tmp_path), \
             patch.object(runner, "_render_and_run_claude", side_effect=fake.claude()), \
             patch.object(runner, "_transition") as mock_transition:
            runner._resolve_if_conflicting.return_value = outcome
            assert runner.process_card("TEST-1") == "success"
        mock_transition.assert_called_once_with("TEST-1", "implemented")


class TestRetryRunUsesRunnerCoreContract:
    """The smart-retry path calls ``run_claude`` itself, so it must apply the
    same timeout and pickup notification as ``_render_and_run_claude``."""

    @patch("sortafit.runners.code.find_gh", return_value="gh")
    def test_retry_passes_timeout_and_marks_card_started(self, _gh, tmp_path):
        from sortafit.failure_classifier import FailureCategory
        from sortafit.runner_lib import claude_timeout_seconds
        config = _make_config(tmp_path)
        (tmp_path / "prompts" / "retry_sections").mkdir()
        (tmp_path / "prompts" / "code_retry_base.md").write_text("Retry {{CARD_KEY}} {{CATEGORY_SECTION}}")
        (tmp_path / "prompts" / "retry_sections" / "unknown.md").write_text("Be careful.")
        runner = CodeRunner(config, MagicMock())
        order = []

        def _claude(prompt_file, result_file, work_dir="", agent="", api_key="", **kwargs):
            order.append(("claude", kwargs))
            return 0

        with patch("sortafit.claude.run_claude", side_effect=_claude), \
             patch.object(runner, "_mark_card_started",
                          side_effect=lambda key=None: order.append(("started", key))):
            rc, _ = runner._render_and_run_claude_retry(
                FailureCategory.UNKNOWN, {"CARD_KEY": "TEST-1"},
                work_dir=str(tmp_path), card_key="TEST-1",
            )

        assert rc == 0
        assert order[0] == ("started", "TEST-1")
        assert order[1][0] == "claude"
        assert order[1][1]["timeout_seconds"] == claude_timeout_seconds(config)


class TestWorktreeSetupErrors:
    """A ``WorktreeSetupError`` (e.g. ``BranchSyncError``) carries an
    actionable message; it must reach the card instead of a generic
    'worktree creation failed', and park the card."""

    @patch("sortafit.runners.code.find_gh", return_value="gh")
    def test_branch_sync_error_is_posted_and_deterministic(self, _gh, tmp_path):
        from sortafit.runner_lib import BranchSyncError
        config = _make_config(tmp_path)
        adapter = _thread_adapter([])
        runner = CodeRunner(config, adapter)

        with patch("sortafit.runners.code.setup_worktree",
                   side_effect=BranchSyncError("origin/claude/TEST-1-x has commits that conflict; resolve them")), \
             patch("sortafit.runners.code.resolve_chain_base", return_value=None), \
             patch.object(runner, "_check_dependencies", return_value=False), \
             patch("sortafit.runners.code.subprocess.run", side_effect=FakeGit()), \
             patch.object(runner, "_render_and_run_claude") as mock_claude:
            assert runner.process_card("TEST-1") == "failed"

        mock_claude.assert_not_called()
        posted = adapter.add_comment.call_args[0][1]
        assert "commits that conflict" in posted
        assert "worktree creation failed" not in posted
        assert DETERMINISTIC_BLOCK_MARKER in posted
        assert runner._last_failure_category == "branch_sync"


# ---------------------------------------------------------------------------
# Re-review fixes: serialized ref updates, unshipped work, approved-push sync,
# rejection pickup noise, Claude timeouts
# ---------------------------------------------------------------------------

from sortafit.runner_lib import repo_git_lock  # noqa: E402


class TestRefUpdatesAreSerializedPerRepo:
    """Item 1: parallel workers share one repository; concurrent ``git fetch``
    (and ``git push -u``, which also updates refs and config) collide, so all
    ref-updating git calls hold the per-repo lock."""

    @patch("sortafit.runners.code.find_gh", return_value="gh")
    def test_per_card_fetch_uses_serialized_helper(self, _gh, tmp_path):
        config = _make_config(tmp_path)
        runner = CodeRunner(config, _thread_adapter([]))
        fake = FakeGit()

        with _ship_patches(runner, fake, tmp_path), \
             patch("sortafit.runners.code.fetch_base_branch",
                   return_value=MagicMock(returncode=0, stdout="", stderr="")) as mock_fetch, \
             patch.object(runner, "_render_and_run_claude", side_effect=fake.claude()), \
             patch.object(runner, "_transition"):
            assert runner.process_card("TEST-1") == "success"

        mock_fetch.assert_called_once_with(str(tmp_path), "main")

    @patch("sortafit.runners.code.find_gh", return_value="gh")
    def test_fetch_and_push_hold_the_repo_lock(self, _gh, tmp_path):
        config = _make_config(tmp_path)
        runner = CodeRunner(config, _thread_adapter([]))
        fake = FakeGit()
        held = []
        fake.on_ref_update = lambda verb, cwd: held.append(
            (verb, repo_git_lock(str(tmp_path)).locked())
        )

        with _ship_patches(runner, fake, tmp_path), \
             patch.object(runner, "_render_and_run_claude", side_effect=fake.claude()), \
             patch.object(runner, "_transition"):
            assert runner.process_card("TEST-1") == "success"

        assert ("fetch", True) in held
        assert ("push", True) in held
        assert all(locked for _, locked in held), held

    @patch("sortafit.runners.code.find_gh", return_value="gh")
    def test_parallel_cards_in_one_repo_never_overlap_ref_updates(self, _gh, tmp_path):
        config = _make_config(tmp_path)
        config.max_concurrent_cards = 2
        config.max_cards_code = 5
        config.max_skip_retries = 1
        cards = {
            "A-1": "## Relevant Files\n- web/app.ts -- ui\n",
            "B-1": "## Relevant Files\n- api/server.py -- api\n",
        }
        adapter = MagicMock()
        adapter.get_cards_in_status.side_effect = [list(cards), []]
        adapter.get_card_key.side_effect = lambda i: i
        adapter.get_card_title.side_effect = lambda k: f"Title {k}"
        adapter.get_card_description.side_effect = lambda k: cards[k]
        adapter.get_card_comments.side_effect = lambda k, for_prompt=False: "No comments"
        runner = CodeRunner(config, adapter)
        fake = FakeGit()

        # Without serialization both workers reach the barrier together and
        # the overlap is recorded; with the lock the first one times out
        # alone and the second never overlaps it.
        barriers = {"fetch": threading.Barrier(2, timeout=0.5),
                    "push": threading.Barrier(2, timeout=0.5)}
        state = {"inflight": 0, "max": 0}
        guard = threading.Lock()

        def _ref_update(verb, cwd):
            with guard:
                state["inflight"] += 1
                state["max"] = max(state["max"], state["inflight"])
            try:
                barriers[verb].wait()
            except threading.BrokenBarrierError:
                pass
            finally:
                with guard:
                    state["inflight"] -= 1

        fake.on_ref_update = _ref_update

        def _worktree(issue_key, branch, repo_root, worktree_dir, cfg, base_ref=None):
            return str(Path(worktree_dir) / issue_key)

        with patch("sortafit.runners.code.setup_worktree", side_effect=_worktree), \
             patch("sortafit.runners.code.resolve_chain_base", return_value=None), \
             patch.object(runner, "_check_dependencies", return_value=False), \
             patch("sortafit.runners.code.subprocess.run", side_effect=fake), \
             patch("sortafit.runners.code.enforce_protected_paths", return_value=False), \
             patch("sortafit.runners.code.enforce_diff_limits", return_value=False), \
             patch.object(runner, "_render_and_run_claude", side_effect=fake.claude()), \
             patch.object(runner, "_resolve_if_conflicting"), \
             patch.object(runner, "_transition"), \
             patch.object(runner, "_snapshot_prompts"):
            processed = runner.run()

        assert processed == 2
        assert len(fake.cmds("fetch")) == 2
        assert len(fake.cmds("push")) == 2
        assert state["max"] == 1


class TestUnshippedEarlierWorkIsShipped:
    """Item 2: "no new commits" is only a deterministic no-op when the
    branch is already shipped (tip on origin + an open PR). Earlier commits
    that never got pushed (or never got a PR) are shipped instead of
    stranding the card."""

    @patch("sortafit.runners.code.find_gh", return_value="gh")
    def test_never_pushed_commits_are_pushed_and_pr_opened(self, _gh, tmp_path):
        config = _make_config(tmp_path)
        adapter = _thread_adapter([])
        runner = CodeRunner(config, adapter)
        # A dry-run (or failed-push) cycle left 2 commits on the local branch.
        fake = FakeGit(prior_commits=2, remote_branch=False)

        with _ship_patches(runner, fake, tmp_path), \
             patch.object(runner, "_render_and_run_claude", return_value=(0, "nothing new")), \
             patch.object(runner, "_transition") as mock_transition:
            result = runner.process_card("TEST-1")

        assert result == "success"
        assert len(fake.cmds("push")) == 1
        assert [c for c, _ in fake.calls if "create" in c]
        mock_transition.assert_called_once_with("TEST-1", "implemented")
        posted = " ".join(c[0][1] for c in adapter.add_comment.call_args_list)
        assert "no new commits" not in posted
        assert DETERMINISTIC_BLOCK_MARKER not in posted

    @patch("sortafit.runners.code.find_gh", return_value="gh")
    def test_pushed_branch_without_open_pr_gets_a_pr(self, _gh, tmp_path):
        config = _make_config(tmp_path)
        adapter = _thread_adapter([
            "Sorta.Fit: branch pushed but PR creation failed on 2026-01-01 10:00. "
            "Branch: claude/TEST-1-feature-title",
        ])
        runner = CodeRunner(config, adapter)
        fake = FakeGit(prior_commits=2, remote_branch=True, unshipped=0, pr_list_url="")

        with _ship_patches(runner, fake, tmp_path), \
             patch.object(runner, "_render_and_run_claude", return_value=(0, "")), \
             patch.object(runner, "_transition") as mock_transition:
            result = runner.process_card("TEST-1")

        assert result == "success"
        assert [c for c, _ in fake.calls if "create" in c]
        mock_transition.assert_called_once()

    @patch("sortafit.runners.code.find_gh", return_value="gh")
    def test_committed_but_unpushed_rework_updates_the_open_pr(self, _gh, tmp_path):
        config = _make_config(tmp_path)
        adapter = _thread_adapter([PR_OPENED, REVIEW_COMMENT, BOUNCE_COMMENT])
        runner = CodeRunner(config, adapter)
        # Claude committed the rework last cycle, then timed out / the push
        # failed: one commit is on the branch but not on origin.
        fake = FakeGit(prior_commits=3, unshipped=1,
                       pr_list_url="https://github.com/o/r/pull/7")

        with _ship_patches(runner, fake, tmp_path), \
             patch.object(runner, "_render_and_run_claude_retry", return_value=(0, "")), \
             patch.object(runner, "_transition") as mock_transition:
            result = runner.process_card("TEST-1")

        assert result == "success"
        assert len(fake.cmds("push")) == 1
        posted = " ".join(c[0][1] for c in adapter.add_comment.call_args_list)
        assert "PR updated: https://github.com/o/r/pull/7" in posted
        mock_transition.assert_called_once()

    @patch("sortafit.runners.code.find_gh", return_value="gh")
    def test_shipped_branch_with_open_pr_is_a_genuine_noop(self, _gh, tmp_path):
        config = _make_config(tmp_path)
        adapter = _thread_adapter([PR_OPENED, REVIEW_COMMENT, BOUNCE_COMMENT])
        runner = CodeRunner(config, adapter)
        fake = FakeGit(prior_commits=3, remote_branch=True, unshipped=0,
                       pr_list_url="https://github.com/o/r/pull/7")

        with _ship_patches(runner, fake, tmp_path), \
             patch.object(runner, "_render_and_run_claude_retry", return_value=(0, "")), \
             patch.object(runner, "_transition") as mock_transition:
            result = runner.process_card("TEST-1")

        assert result == "failed"
        assert fake.cmds("push") == []
        mock_transition.assert_not_called()
        posted = adapter.add_comment.call_args[0][1]
        assert "no new commits" in posted
        assert DETERMINISTIC_BLOCK_MARKER in posted

    @patch("sortafit.runners.code.find_gh", return_value="gh")
    def test_unshipped_commits_still_pass_guardrails_first(self, _gh, tmp_path):
        config = _make_config(tmp_path)
        adapter = _thread_adapter([])
        runner = CodeRunner(config, adapter)
        fake = FakeGit(prior_commits=2, remote_branch=False)

        def _violate(repo_root, base_ref, branch, cfg, adapter_arg, key, runner_name):
            adapter_arg.add_comment(key, "Sorta.Fit: PR blocked — touched .env")
            return True

        with _ship_patches(runner, fake, tmp_path, real_guardrails=True), \
             patch("sortafit.runners.code.enforce_protected_paths", side_effect=_violate), \
             patch("sortafit.runners.code.enforce_diff_limits", return_value=False), \
             patch.object(runner, "_render_and_run_claude", return_value=(0, "")), \
             patch.object(runner, "_transition"):
            assert runner.process_card("TEST-1") == "failed"

        assert fake.cmds("push") == []


class TestApprovedPushSyncsWithOrigin:
    """Item 3: the approved-commit push must not loop forever when someone
    pushed to the PR branch meanwhile, must not spam its failure comment, and
    only ever targets ``claude/...`` branches."""

    BRANCH = "claude/TEST-1-feature-title"
    NFF = (
        "To github.com:o/r.git\n"
        " ! [rejected]        sha-approved -> claude/TEST-1-feature-title (non-fast-forward)\n"
        "error: failed to push some refs\n"
    )

    def _approved(self, tmp_path, branch=None):
        from sortafit.approval_store import record_decision, write_request
        config = _make_config(tmp_path)
        config.approval_gates = {"code": ["pre-pr"]}
        write_request(
            tmp_path, "TEST-1", "pre-pr", runner_name="code", correlation_id="c",
            approval_code="code", head_sha="sha-approved",
            context={"branch": branch or self.BRANCH, "summary": "did X"},
        )
        record_decision(tmp_path, "TEST-1", "pre-pr", status="approved", decided_by="cli")
        return config

    @patch("sortafit.runners.code.find_gh", return_value="gh")
    def test_non_fast_forward_clears_approval_and_takes_normal_path(self, _gh, tmp_path):
        from sortafit.approval_store import read_decision
        config = self._approved(tmp_path)
        adapter = _thread_adapter([])
        runner = CodeRunner(config, adapter)
        fake = FakeGit(branch_sha="sha-approved", push_rc=1, push_stderr=self.NFF)

        with _ship_patches(runner, fake, tmp_path) as _stack, \
             patch.object(runner, "_render_and_run_claude",
                          side_effect=fake.claude("re-synced")) as mock_claude, \
             patch.object(runner, "_transition") as mock_transition:
            result = runner.process_card("TEST-1")

        # setup_worktree (which merges origin/<branch>) + guardrails ran and
        # a fresh approval is pending for the new head.
        assert result == "skipped"
        mock_claude.assert_called_once()
        mock_transition.assert_not_called()
        assert len(fake.cmds("push")) == 1  # only the rejected approved push
        record = read_decision(tmp_path, "TEST-1", "pre-pr")
        assert record.status == "pending"
        assert record.head_sha == fake.head(str(tmp_path / "worktree"))
        posted = " ".join(c[0][1] for c in adapter.add_comment.call_args_list)
        assert "push failed" not in posted

    @patch("sortafit.runners.code.find_gh", return_value="gh")
    def test_other_push_failure_is_reported_once_and_keeps_approval(self, _gh, tmp_path):
        from sortafit.approval_store import read_decision
        config = self._approved(tmp_path)
        denied = "remote: Permission to o/r.git denied.\nfatal: unable to access"

        adapter = _thread_adapter([])
        runner = CodeRunner(config, adapter)
        fake = FakeGit(branch_sha="sha-approved", push_rc=1, push_stderr=denied)
        with _ship_patches(runner, fake, tmp_path), \
             patch.object(runner, "_render_and_run_claude") as mock_claude:
            assert runner.process_card("TEST-1") == "failed"
        mock_claude.assert_not_called()
        first = adapter.add_comment.call_args[0][1]
        assert first.startswith("Sorta.Fit: push failed")
        assert self.BRANCH in first

        # Next cycle: the same failure is not posted again.
        adapter2 = _thread_adapter([first])
        runner2 = CodeRunner(config, adapter2)
        fake2 = FakeGit(branch_sha="sha-approved", push_rc=1, push_stderr=denied)
        with _ship_patches(runner2, fake2, tmp_path), \
             patch.object(runner2, "_render_and_run_claude"):
            assert runner2.process_card("TEST-1") == "failed"
        adapter2.add_comment.assert_not_called()
        assert read_decision(tmp_path, "TEST-1", "pre-pr").status == "approved"

    @patch("sortafit.runners.code.find_gh", return_value="gh")
    def test_refuses_to_push_a_non_claude_branch(self, _gh, tmp_path):
        from sortafit.approval_store import read_decision
        config = self._approved(tmp_path, branch="main")
        adapter = _thread_adapter([])
        runner = CodeRunner(config, adapter)
        fake = FakeGit(branch_sha="sha-approved")

        with _ship_patches(runner, fake, tmp_path), \
             patch.object(runner, "_render_and_run_claude") as mock_claude, \
             patch.object(runner, "_transition") as mock_transition:
            result = runner.process_card("TEST-1")

        assert result == "failed"
        assert fake.cmds("push") == []
        mock_claude.assert_not_called()
        mock_transition.assert_not_called()
        assert read_decision(tmp_path, "TEST-1", "pre-pr") is None
        posted = adapter.add_comment.call_args[0][1]
        assert "main" in posted
        assert DETERMINISTIC_BLOCK_MARKER in posted

    @patch("sortafit.runners.code.find_gh", return_value="gh")
    def test_approved_push_holds_the_repo_lock(self, _gh, tmp_path):
        config = self._approved(tmp_path)
        runner = CodeRunner(config, _thread_adapter([]))
        fake = FakeGit(branch_sha="sha-approved")
        held = []
        fake.on_ref_update = lambda verb, cwd: held.append(
            (verb, repo_git_lock(str(tmp_path)).locked())
        )

        with _ship_patches(runner, fake, tmp_path), \
             patch.object(runner, "_transition"):
            assert runner.process_card("TEST-1") == "success"

        assert held == [("push", True)]


class TestRejectedGateDoesNotReannouncePickup:
    """Item 4: a rejection already notified on the card is "skipped" (no
    pickup notice, no failed event) -- only the cycle that first records it
    returns "failed"."""

    @patch("sortafit.runners.code.find_gh", return_value="gh")
    def test_first_cycle_fails_then_later_cycles_skip(self, _gh, tmp_path):
        from sortafit.approval_store import read_decision, record_decision
        config = _make_config(tmp_path)
        config.approval_gates = {"code": ["pre-pr"]}
        record_decision(
            tmp_path, "TEST-1", "pre-pr", status="rejected", reason="too big",
            runner_name="code", correlation_id="c",
        )
        adapter = _thread_adapter([])
        runner = CodeRunner(config, adapter)

        with _ship_patches(runner, FakeGit(), tmp_path), \
             patch.object(runner, "_render_and_run_claude") as mock_claude:
            assert runner.process_card("TEST-1") == "failed"
        assert adapter.add_comment.call_count == 1
        assert read_decision(tmp_path, "TEST-1", "pre-pr").notified

        notice = adapter.add_comment.call_args[0][1]
        adapter2 = _thread_adapter([notice])
        runner2 = CodeRunner(config, adapter2)
        with _ship_patches(runner2, FakeGit(), tmp_path), \
             patch.object(runner2, "_render_and_run_claude") as mock_claude2:
            assert runner2.process_card("TEST-1") == "skipped"
        adapter2.add_comment.assert_not_called()
        mock_claude.assert_not_called()
        mock_claude2.assert_not_called()

    @patch("sortafit.runners.code.find_gh", return_value="gh")
    def test_notified_rejection_sends_no_pickup_notice(self, _gh, tmp_path):
        from sortafit.approval_store import mark_notified, record_decision
        config = _make_config(tmp_path)
        config.approval_gates = {"code": ["pre-pr"]}
        config.max_skip_retries = 1
        record_decision(
            tmp_path, "TEST-1", "pre-pr", status="rejected", reason="too big",
            runner_name="code", correlation_id="c",
        )
        mark_notified(tmp_path, "TEST-1", "pre-pr")
        adapter = _thread_adapter(["Sorta.Fit: pre-pr approval rejected — too big"])
        adapter.get_cards_in_status.side_effect = [["TEST-1"], []]
        adapter.get_card_key.side_effect = lambda i: i
        runner = CodeRunner(config, adapter)

        with _ship_patches(runner, FakeGit(), tmp_path), \
             patch.object(runner, "_notify_card_picked_up") as mock_pickup, \
             patch.object(runner, "_snapshot_prompts"):
            runner.run()

        mock_pickup.assert_not_called()


class TestClaudeTimeoutIsDeterministic:
    """Item 5: a run killed by CLAUDE_TIMEOUT_MINUTES would be killed again
    next cycle, so the card is parked with an actionable message."""

    TIMEOUT_STDERR = "Claude timed out after 60m and was killed (CLAUDE_TIMEOUT_MINUTES)."

    @patch("sortafit.runners.code.find_gh", return_value="gh")
    def test_timeout_on_first_attempt_parks_the_card(self, _gh, tmp_path):
        config = _make_config(tmp_path)
        adapter = _thread_adapter([])
        runner = CodeRunner(config, adapter)
        fake = FakeGit()

        with _ship_patches(runner, fake, tmp_path), \
             patch("sortafit.runners.code.get_last_stderr", return_value=self.TIMEOUT_STDERR), \
             patch.object(runner, "_render_and_run_claude", return_value=(1, "")), \
             patch.object(runner, "_transition") as mock_transition:
            result = runner.process_card("TEST-1")

        assert result == "failed"
        assert fake.cmds("push") == []
        mock_transition.assert_not_called()
        posted = adapter.add_comment.call_args[0][1]
        assert "CLAUDE_TIMEOUT_MINUTES" in posted
        assert "`---`" in posted
        assert DETERMINISTIC_BLOCK_MARKER in posted
        assert runner._last_failure_category == "timeout"

    @patch("sortafit.runners.code.find_gh", return_value="gh")
    def test_timeout_on_smart_retry_parks_the_card(self, _gh, tmp_path):
        config = _make_config(tmp_path)
        adapter = _thread_adapter([PR_OPENED, REVIEW_COMMENT, BOUNCE_COMMENT])
        runner = CodeRunner(config, adapter)
        fake = FakeGit(prior_commits=2, pr_list_url="https://github.com/o/r/pull/7")

        with _ship_patches(runner, fake, tmp_path), \
             patch("sortafit.runners.code.get_last_stderr", return_value=self.TIMEOUT_STDERR), \
             patch.object(runner, "_render_and_run_claude_retry", return_value=(1, "")), \
             patch.object(runner, "_render_and_run_claude") as mock_code_md:
            result = runner.process_card("TEST-1")

        assert result == "failed"
        mock_code_md.assert_not_called()
        assert fake.cmds("push") == []
        posted = adapter.add_comment.call_args[0][1]
        assert "CLAUDE_TIMEOUT_MINUTES" in posted
        assert DETERMINISTIC_BLOCK_MARKER in posted

    @patch("sortafit.runners.code.find_gh", return_value="gh")
    def test_other_failures_stay_retryable(self, _gh, tmp_path):
        config = _make_config(tmp_path)
        adapter = _thread_adapter([])
        runner = CodeRunner(config, adapter)

        with _ship_patches(runner, FakeGit(), tmp_path), \
             patch("sortafit.runners.code.get_last_stderr", return_value="API error 500"), \
             patch.object(runner, "_render_and_run_claude", return_value=(1, "")):
            assert runner.process_card("TEST-1") == "failed"

        posted = adapter.add_comment.call_args[0][1]
        assert "implementation failed" in posted
        assert DETERMINISTIC_BLOCK_MARKER not in posted
