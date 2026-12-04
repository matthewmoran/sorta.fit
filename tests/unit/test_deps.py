"""Unit tests for sortafit.deps — dependency detection and branch chaining."""
import json
import subprocess
from unittest.mock import MagicMock, call, patch

import pytest

from sortafit.config import Config
from sortafit.deps import (
    _iter_blocking_deps,
    check_dependencies,
    has_label_blockers,
    is_card_blocked,
    resolve_dependency_branch,
)


def _make_config(tmp_path, chain_enabled=False, check_enabled=True, check_parents=False):
    config = Config(
        board_adapter="jira",
        board_domain="test.atlassian.net",
        board_project_key="TEST",
        board_api_token="test-token-do-not-use",
        target_repo=str(tmp_path),
        event_logging="on",
        deps_check_enabled=check_enabled,
        deps_chain_enabled=chain_enabled,
        deps_check_parents=check_parents,
        deps_done_statuses="10037",
        deps_comment_mode="first",
        sorta_root=str(tmp_path),
    )
    (tmp_path / ".sorta").mkdir(exist_ok=True)
    return config


class TestResolveDependencyBranch:
    """Tests for resolve_dependency_branch() — finds dependency PR branches."""

    def test_returns_none_when_chain_disabled(self, tmp_path):
        config = _make_config(tmp_path, chain_enabled=False)
        adapter = MagicMock()
        result = resolve_dependency_branch("TEST-2", adapter, config)
        assert result is None
        adapter.get_card_links.assert_not_called()

    def test_returns_none_when_deps_check_disabled(self, tmp_path):
        config = _make_config(tmp_path, chain_enabled=True, check_enabled=False)
        adapter = MagicMock()
        result = resolve_dependency_branch("TEST-2", adapter, config)
        assert result is None

    def test_returns_none_when_no_deps(self, tmp_path):
        config = _make_config(tmp_path, chain_enabled=True)
        adapter = MagicMock()
        adapter.get_card_links.return_value = ""
        result = resolve_dependency_branch("TEST-2", adapter, config)
        assert result is None

    def test_returns_none_when_dep_has_no_pr(self, tmp_path):
        config = _make_config(tmp_path, chain_enabled=True)
        adapter = MagicMock()
        adapter.get_card_links.return_value = "blocks|inward|TEST-1|In Progress|10069"

        with patch("sortafit.deps.subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(
                returncode=0, stdout="[]", stderr=""
            )
            result = resolve_dependency_branch("TEST-2", adapter, config)
        assert result is None

    def test_returns_branch_when_dep_has_open_pr(self, tmp_path):
        config = _make_config(tmp_path, chain_enabled=True)
        adapter = MagicMock()
        adapter.get_card_links.return_value = "blocks|inward|TEST-1|In Progress|10069"

        with patch("sortafit.deps.subprocess.run") as mock_run:
            gh_result = MagicMock(
                returncode=0,
                stdout='[{"headRefName":"claude/TEST-1-feature","updatedAt":"2026-04-09T10:00:00Z"}]',
                stderr=""
            )
            ls_result = MagicMock(returncode=0, stdout="abc123\trefs/heads/claude/TEST-1-feature\n", stderr="")
            mock_run.side_effect = [gh_result, ls_result]

            result = resolve_dependency_branch("TEST-2", adapter, config)

        assert result == "claude/TEST-1-feature"

    def test_returns_none_when_dep_branch_deleted(self, tmp_path):
        config = _make_config(tmp_path, chain_enabled=True)
        adapter = MagicMock()
        adapter.get_card_links.return_value = "blocks|inward|TEST-1|In Progress|10069"

        with patch("sortafit.deps.subprocess.run") as mock_run:
            gh_result = MagicMock(
                returncode=0,
                stdout='[{"headRefName":"claude/TEST-1-feature","updatedAt":"2026-04-09T10:00:00Z"}]',
                stderr=""
            )
            ls_result = MagicMock(returncode=0, stdout="", stderr="")
            mock_run.side_effect = [gh_result, ls_result]

            result = resolve_dependency_branch("TEST-2", adapter, config)

        assert result is None

    def test_multiple_deps_all_have_prs_picks_most_recent(self, tmp_path):
        config = _make_config(tmp_path, chain_enabled=True)
        adapter = MagicMock()
        adapter.get_card_links.return_value = (
            "blocks|inward|TEST-1|In Progress|10069\n"
            "blocks|inward|TEST-3|In Progress|10069"
        )

        with patch("sortafit.deps.subprocess.run") as mock_run, \
             patch("sortafit.deps.log_warn") as mock_warn:
            gh_result_1 = MagicMock(
                returncode=0,
                stdout='[{"headRefName":"claude/TEST-1-feature","updatedAt":"2026-04-08T10:00:00Z"}]',
                stderr=""
            )
            gh_result_2 = MagicMock(
                returncode=0,
                stdout='[{"headRefName":"claude/TEST-3-other","updatedAt":"2026-04-09T10:00:00Z"}]',
                stderr=""
            )
            ls_result = MagicMock(returncode=0, stdout="abc123\trefs/heads/claude/TEST-3-other\n", stderr="")
            mock_run.side_effect = [gh_result_1, gh_result_2, ls_result]

            result = resolve_dependency_branch("TEST-2", adapter, config)

        assert result == "claude/TEST-3-other"
        mock_warn.assert_any_call(
            "Multiple dependency branches found for TEST-2. Using most recent: claude/TEST-3-other"
        )

    def test_multiple_deps_one_has_no_pr_returns_none(self, tmp_path):
        """When multiple deps exist but not all have open PRs, returns None."""
        config = _make_config(tmp_path, chain_enabled=True)
        adapter = MagicMock()
        adapter.get_card_links.return_value = (
            "blocks|inward|TEST-1|In Progress|10069\n"
            "blocks|inward|TEST-3|In Progress|10069"
        )

        with patch("sortafit.deps.subprocess.run") as mock_run:
            gh_result_1 = MagicMock(
                returncode=0,
                stdout='[{"headRefName":"claude/TEST-1-feature","updatedAt":"2026-04-08T10:00:00Z"}]',
                stderr=""
            )
            gh_result_2 = MagicMock(
                returncode=0, stdout="[]", stderr=""
            )
            mock_run.side_effect = [gh_result_1, gh_result_2]

            result = resolve_dependency_branch("TEST-2", adapter, config)

        assert result is None

    def test_skips_outward_blocks(self, tmp_path):
        config = _make_config(tmp_path, chain_enabled=True)
        adapter = MagicMock()
        adapter.get_card_links.return_value = "blocks|outward|TEST-1|In Progress|10069"
        result = resolve_dependency_branch("TEST-2", adapter, config)
        assert result is None

    def test_skips_subtask_links(self, tmp_path):
        config = _make_config(tmp_path, chain_enabled=True)
        adapter = MagicMock()
        adapter.get_card_links.return_value = "subtask|inward|TEST-1|In Progress|10069"
        result = resolve_dependency_branch("TEST-2", adapter, config)
        assert result is None

    def test_skips_parent_links_when_not_enabled(self, tmp_path):
        config = _make_config(tmp_path, chain_enabled=True, check_parents=False)
        adapter = MagicMock()
        adapter.get_card_links.return_value = "parent|inward|TEST-1|In Progress|10069"
        result = resolve_dependency_branch("TEST-2", adapter, config)
        assert result is None

    def test_includes_parent_links_when_enabled(self, tmp_path):
        config = _make_config(tmp_path, chain_enabled=True, check_parents=True)
        adapter = MagicMock()
        adapter.get_card_links.return_value = "parent|inward|TEST-1|In Progress|10069"

        with patch("sortafit.deps.subprocess.run") as mock_run:
            gh_result = MagicMock(
                returncode=0,
                stdout='[{"headRefName":"claude/TEST-1-parent","updatedAt":"2026-04-09T10:00:00Z"}]',
                stderr=""
            )
            ls_result = MagicMock(returncode=0, stdout="abc123\trefs/heads/claude/TEST-1-parent\n", stderr="")
            mock_run.side_effect = [gh_result, ls_result]

            result = resolve_dependency_branch("TEST-2", adapter, config)

        assert result == "claude/TEST-1-parent"

    def test_skips_done_deps(self, tmp_path):
        config = _make_config(tmp_path, chain_enabled=True)
        adapter = MagicMock()
        adapter.get_card_links.return_value = "blocks|inward|TEST-1|Done|10037"
        result = resolve_dependency_branch("TEST-2", adapter, config)
        assert result is None

    def test_logs_event_on_successful_resolution(self, tmp_path):
        config = _make_config(tmp_path, chain_enabled=True)
        adapter = MagicMock()
        adapter.get_card_links.return_value = "blocks|inward|TEST-1|In Progress|10069"

        with patch("sortafit.deps.subprocess.run") as mock_run:
            gh_result = MagicMock(
                returncode=0,
                stdout='[{"headRefName":"claude/TEST-1-feature","updatedAt":"2026-04-09T10:00:00Z"}]',
                stderr=""
            )
            ls_result = MagicMock(returncode=0, stdout="abc123\trefs/heads/claude/TEST-1-feature\n", stderr="")
            mock_run.side_effect = [gh_result, ls_result]

            resolve_dependency_branch("TEST-2", adapter, config)

        events_file = tmp_path / ".sorta" / "events.jsonl"
        assert events_file.exists()
        lines = events_file.read_text().strip().split("\n")
        found = any(
            json.loads(l)["event"] == "dep_chain_branched"
            and json.loads(l)["data"]["card_key"] == "TEST-2"
            and json.loads(l)["data"]["dep_branch"] == "claude/TEST-1-feature"
            for l in lines
        )
        assert found

    def test_handles_get_card_links_exception(self, tmp_path):
        config = _make_config(tmp_path, chain_enabled=True)
        adapter = MagicMock()
        adapter.get_card_links.side_effect = Exception("API error")
        result = resolve_dependency_branch("TEST-2", adapter, config)
        assert result is None

    def test_handles_gh_command_failure(self, tmp_path):
        config = _make_config(tmp_path, chain_enabled=True)
        adapter = MagicMock()
        adapter.get_card_links.return_value = "blocks|inward|TEST-1|In Progress|10069"

        with patch("sortafit.deps.subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(returncode=1, stdout="", stderr="error")
            result = resolve_dependency_branch("TEST-2", adapter, config)

        assert result is None

    def test_chain_depth_two_resolves_direct_dep(self, tmp_path):
        """Chain A -> B -> C: C should resolve B's branch, not A's."""
        config = _make_config(tmp_path, chain_enabled=True)
        adapter = MagicMock()
        adapter.get_card_links.return_value = "blocks|inward|TEST-B|In Progress|10069"

        with patch("sortafit.deps.subprocess.run") as mock_run:
            gh_result = MagicMock(
                returncode=0,
                stdout='[{"headRefName":"claude/TEST-B-impl","updatedAt":"2026-04-09T10:00:00Z"}]',
                stderr=""
            )
            ls_result = MagicMock(returncode=0, stdout="abc123\trefs/heads/claude/TEST-B-impl\n", stderr="")
            mock_run.side_effect = [gh_result, ls_result]

            result = resolve_dependency_branch("TEST-C", adapter, config)

        assert result == "claude/TEST-B-impl"

    def test_cross_project_dep_skipped(self, tmp_path):
        config = _make_config(tmp_path, chain_enabled=True)
        adapter = MagicMock()
        adapter.get_card_links.return_value = "blocks|inward|OTHER-1|In Progress|10069"
        result = resolve_dependency_branch("TEST-2", adapter, config)
        assert result is None

    def test_gh_pr_list_passes_cwd(self, tmp_path):
        """Verify gh pr list is called with cwd=config.target_repo."""
        config = _make_config(tmp_path, chain_enabled=True)
        adapter = MagicMock()
        adapter.get_card_links.return_value = "blocks|inward|TEST-1|In Progress|10069"

        with patch("sortafit.deps.subprocess.run") as mock_run:
            gh_result = MagicMock(
                returncode=0,
                stdout='[{"headRefName":"claude/TEST-1-feature","updatedAt":"2026-04-09T10:00:00Z"}]',
                stderr=""
            )
            ls_result = MagicMock(returncode=0, stdout="abc123\trefs/heads/claude/TEST-1-feature\n", stderr="")
            mock_run.side_effect = [gh_result, ls_result]

            resolve_dependency_branch("TEST-2", adapter, config)

        gh_call = mock_run.call_args_list[0]
        assert gh_call[1].get("cwd") == str(tmp_path)

    def test_repo_root_param_overrides_target_repo(self, tmp_path):
        """When ``repo_root`` is passed, ``gh pr list`` and ``git ls-remote``
        run against it instead of ``config.target_repo``. This is what
        multi-repo callers rely on so chain detection runs against the
        per-card resolved repo."""
        config = _make_config(tmp_path, chain_enabled=True)
        adapter = MagicMock()
        adapter.get_card_links.return_value = "blocks|inward|TEST-1|In Progress|10069"

        backend_repo = str(tmp_path / "backend")

        with patch("sortafit.deps.subprocess.run") as mock_run:
            gh_result = MagicMock(
                returncode=0,
                stdout='[{"headRefName":"claude/TEST-1-feature","updatedAt":"2026-04-09T10:00:00Z"}]',
                stderr=""
            )
            ls_result = MagicMock(returncode=0, stdout="abc123\trefs/heads/claude/TEST-1-feature\n", stderr="")
            mock_run.side_effect = [gh_result, ls_result]

            resolve_dependency_branch(
                "TEST-2", adapter, config, repo_root=backend_repo,
            )

        gh_call = mock_run.call_args_list[0]
        assert gh_call[1].get("cwd") == backend_repo
        # ``git ls-remote`` is invoked with -C <backend_repo> for branch verification.
        ls_call = mock_run.call_args_list[1]
        ls_cmd = ls_call[0][0]
        assert ls_cmd[0:3] == ["git", "-C", backend_repo]

    def test_repo_root_none_falls_back_to_target_repo(self, tmp_path):
        """When ``repo_root`` is omitted, behaviour is unchanged: cwd is
        ``config.target_repo`` and ``git ls-remote`` runs against it. This
        preserves single-repo behaviour for callers that haven't been
        updated yet."""
        config = _make_config(tmp_path, chain_enabled=True)
        adapter = MagicMock()
        adapter.get_card_links.return_value = "blocks|inward|TEST-1|In Progress|10069"

        with patch("sortafit.deps.subprocess.run") as mock_run:
            gh_result = MagicMock(
                returncode=0,
                stdout='[{"headRefName":"claude/TEST-1-feature","updatedAt":"2026-04-09T10:00:00Z"}]',
                stderr=""
            )
            ls_result = MagicMock(returncode=0, stdout="abc123\trefs/heads/claude/TEST-1-feature\n", stderr="")
            mock_run.side_effect = [gh_result, ls_result]

            resolve_dependency_branch("TEST-2", adapter, config)

        gh_call = mock_run.call_args_list[0]
        assert gh_call[1].get("cwd") == str(tmp_path)

    def test_gh_search_uses_trailing_hyphen(self, tmp_path):
        """Verify gh pr list search includes trailing hyphen to prevent prefix matches.

        Without the hyphen, searching for 'head:claude/TEST-1' would also match
        'claude/TEST-10-something' and 'claude/TEST-100-other'.
        """
        config = _make_config(tmp_path, chain_enabled=True)
        adapter = MagicMock()
        adapter.get_card_links.return_value = "blocks|inward|TEST-1|In Progress|10069"

        with patch("sortafit.deps.subprocess.run") as mock_run:
            gh_result = MagicMock(
                returncode=0,
                stdout='[{"headRefName":"claude/TEST-1-feature","updatedAt":"2026-04-09T10:00:00Z"}]',
                stderr=""
            )
            ls_result = MagicMock(returncode=0, stdout="abc123\trefs/heads/claude/TEST-1-feature\n", stderr="")
            mock_run.side_effect = [gh_result, ls_result]

            resolve_dependency_branch("TEST-2", adapter, config)

        gh_call = mock_run.call_args_list[0]
        search_args = [a for a in gh_call[0][0] if a.startswith("head:")]
        assert len(search_args) == 1
        assert search_args[0] == "head:claude/TEST-1-"

    def test_repo_label_segments_search_prefix(self, tmp_path):
        """SF-38: search prefix becomes ``claude/{repo_label}/`` in multi-repo mode."""
        config = _make_config(tmp_path, chain_enabled=True)
        adapter = MagicMock()
        adapter.get_card_links.return_value = "blocks|inward|TEST-1|In Progress|10069"

        with patch("sortafit.deps.subprocess.run") as mock_run:
            gh_result = MagicMock(
                returncode=0,
                stdout='[{"headRefName":"claude/backend/TEST-1-feature","updatedAt":"2026-04-09T10:00:00Z"}]',
                stderr="",
            )
            ls_result = MagicMock(
                returncode=0,
                stdout="abc123\trefs/heads/claude/backend/TEST-1-feature\n",
                stderr="",
            )
            mock_run.side_effect = [gh_result, ls_result]

            result = resolve_dependency_branch(
                "TEST-2", adapter, config,
                repo_root="/repos/backend", repo_label="backend",
            )

        assert result == "claude/backend/TEST-1-feature"
        gh_call = mock_run.call_args_list[0]
        search_args = [a for a in gh_call[0][0] if a.startswith("head:")]
        assert search_args == ["head:claude/backend/TEST-1-"]
        assert gh_call[1].get("cwd") == "/repos/backend"
        # ls-remote also targets the resolved repo, not config.target_repo.
        ls_call = mock_run.call_args_list[1]
        assert "/repos/backend" in ls_call[0][0]

    def test_repo_label_blank_uses_legacy_prefix(self, tmp_path):
        """Empty repo_label preserves legacy single-repo branch search."""
        config = _make_config(tmp_path, chain_enabled=True)
        adapter = MagicMock()
        adapter.get_card_links.return_value = "blocks|inward|TEST-1|In Progress|10069"

        with patch("sortafit.deps.subprocess.run") as mock_run:
            gh_result = MagicMock(
                returncode=0,
                stdout='[{"headRefName":"claude/TEST-1-feature","updatedAt":"2026-04-09T10:00:00Z"}]',
                stderr="",
            )
            ls_result = MagicMock(
                returncode=0,
                stdout="abc123\trefs/heads/claude/TEST-1-feature\n",
                stderr="",
            )
            mock_run.side_effect = [gh_result, ls_result]

            resolve_dependency_branch(
                "TEST-2", adapter, config,
                repo_root=str(tmp_path), repo_label="",
            )

        gh_call = mock_run.call_args_list[0]
        search_args = [a for a in gh_call[0][0] if a.startswith("head:")]
        assert search_args == ["head:claude/TEST-1-"]


class TestCheckDependenciesWithChaining:
    """Tests verifying check_dependencies does NOT handle chaining.

    Chaining is handled by resolve_chain_base in runner_lib, not by
    check_dependencies. These tests confirm that check_dependencies
    returns the card as blocked regardless of chaining config.
    """

    def test_blocked_card_stays_blocked_regardless_of_chaining(self, tmp_path):
        """check_dependencies returns blocked even when chaining is enabled."""
        config = _make_config(tmp_path, chain_enabled=True)
        adapter = MagicMock()
        adapter.get_card_links.return_value = "blocks|inward|TEST-1|In Progress|10069"
        adapter.get_card_comments.return_value = ""

        result = check_dependencies("TEST-2", adapter, config)

        assert result is True

    def test_blocked_card_stays_blocked_when_chaining_disabled(self, tmp_path):
        config = _make_config(tmp_path, chain_enabled=False)
        adapter = MagicMock()
        adapter.get_card_links.return_value = "blocks|inward|TEST-1|In Progress|10069"
        adapter.get_card_comments.return_value = ""

        result = check_dependencies("TEST-2", adapter, config)

        assert result is True

    def test_unblocked_card_proceeds(self, tmp_path):
        config = _make_config(tmp_path, chain_enabled=True)
        adapter = MagicMock()
        adapter.get_card_links.return_value = "blocks|inward|TEST-1|Done|10037"
        adapter.get_card_comments.return_value = ""

        result = check_dependencies("TEST-2", adapter, config)

        assert result is False


class TestIterBlockingDeps:
    """Tests for _iter_blocking_deps() — shared link-parsing helper."""

    def test_extracts_inward_blocks(self, tmp_path):
        config = _make_config(tmp_path)
        links = "blocks|inward|TEST-1|In Progress|10069"
        result = _iter_blocking_deps(links, config)
        assert len(result) == 1
        assert result[0][0] == "TEST-1"

    def test_skips_outward_blocks(self, tmp_path):
        config = _make_config(tmp_path)
        links = "blocks|outward|TEST-1|In Progress|10069"
        result = _iter_blocking_deps(links, config)
        assert len(result) == 0

    def test_skips_subtasks(self, tmp_path):
        config = _make_config(tmp_path)
        links = "subtask|inward|TEST-1|In Progress|10069"
        result = _iter_blocking_deps(links, config)
        assert len(result) == 0

    def test_skips_labels(self, tmp_path):
        config = _make_config(tmp_path)
        links = "label|inward|TEST-1|In Progress|10069"
        result = _iter_blocking_deps(links, config)
        assert len(result) == 0

    def test_skips_parents_when_disabled(self, tmp_path):
        config = _make_config(tmp_path, check_parents=False)
        links = "parent|inward|TEST-1|In Progress|10069"
        result = _iter_blocking_deps(links, config)
        assert len(result) == 0

    def test_includes_parents_when_enabled(self, tmp_path):
        config = _make_config(tmp_path, check_parents=True)
        links = "parent|inward|TEST-1|In Progress|10069"
        result = _iter_blocking_deps(links, config)
        assert len(result) == 1
        assert result[0][0] == "TEST-1"

    def test_skips_cross_project_deps(self, tmp_path):
        config = _make_config(tmp_path)
        links = "blocks|inward|OTHER-1|In Progress|10069"
        result = _iter_blocking_deps(links, config)
        assert len(result) == 0

    def test_skips_done_deps(self, tmp_path):
        config = _make_config(tmp_path)
        links = "blocks|inward|TEST-1|Done|10037"
        result = _iter_blocking_deps(links, config)
        assert len(result) == 0

    def test_returns_tuple_with_four_fields(self, tmp_path):
        config = _make_config(tmp_path)
        links = "blocks|inward|TEST-1|In Progress|10069"
        result = _iter_blocking_deps(links, config)
        key, status, status_id, link_type = result[0]
        assert key == "TEST-1"
        assert status == "In Progress"
        assert status_id == "10069"
        assert link_type == "blocks"

    def test_multiple_deps(self, tmp_path):
        config = _make_config(tmp_path)
        links = (
            "blocks|inward|TEST-1|In Progress|10069\n"
            "blocks|inward|TEST-3|In Review|10070"
        )
        result = _iter_blocking_deps(links, config)
        assert len(result) == 2
        assert result[0][0] == "TEST-1"
        assert result[1][0] == "TEST-3"

    def test_handles_empty_links(self, tmp_path):
        config = _make_config(tmp_path)
        result = _iter_blocking_deps("", config)
        assert len(result) == 0

    def test_handles_malformed_lines(self, tmp_path):
        config = _make_config(tmp_path)
        links = "bad|data\nblocks|inward|TEST-1|In Progress|10069"
        result = _iter_blocking_deps(links, config)
        assert len(result) == 1

    def test_logs_warning_for_cross_project_deps(self, tmp_path):
        """Cross-project deps should be skipped with a warning logged."""
        config = _make_config(tmp_path)
        links = "blocks|inward|OTHER-1|In Progress|10069"
        with patch("sortafit.deps.log_warn") as mock_warn:
            result = _iter_blocking_deps(links, config, issue_key="TEST-2")
        assert len(result) == 0
        mock_warn.assert_called_once()
        assert "Cross-project" in mock_warn.call_args[0][0]
        assert "TEST-2" in mock_warn.call_args[0][0]
        assert "OTHER-1" in mock_warn.call_args[0][0]

    def test_no_cross_project_warning_without_issue_key(self, tmp_path):
        """When issue_key is not provided, cross-project deps are still skipped silently."""
        config = _make_config(tmp_path)
        links = "blocks|inward|OTHER-1|In Progress|10069"
        with patch("sortafit.deps.log_warn") as mock_warn:
            result = _iter_blocking_deps(links, config)
        assert len(result) == 0
        mock_warn.assert_not_called()


class TestHasLabelBlockers:
    """Tests for has_label_blockers() — checks only label-type blocking links."""

    def test_returns_true_when_label_blocker_exists(self, tmp_path):
        config = _make_config(tmp_path)
        adapter = MagicMock()
        adapter.get_card_links.return_value = "label|inward|TEST-1|In Progress|10069"
        adapter.get_card_status.return_value = "In Progress|10069"
        result = has_label_blockers("TEST-2", adapter, config)
        assert result is True

    def test_returns_false_when_no_label_links(self, tmp_path):
        config = _make_config(tmp_path)
        adapter = MagicMock()
        adapter.get_card_links.return_value = "blocks|inward|TEST-1|In Progress|10069"
        result = has_label_blockers("TEST-2", adapter, config)
        assert result is False

    def test_returns_false_when_no_links(self, tmp_path):
        config = _make_config(tmp_path)
        adapter = MagicMock()
        adapter.get_card_links.return_value = ""
        result = has_label_blockers("TEST-2", adapter, config)
        assert result is False

    def test_returns_false_when_label_dep_is_done(self, tmp_path):
        config = _make_config(tmp_path)
        adapter = MagicMock()
        adapter.get_card_links.return_value = "label|inward|TEST-1|Done|10037"
        adapter.get_card_status.return_value = "Done|10037"
        result = has_label_blockers("TEST-2", adapter, config)
        assert result is False

    def test_returns_false_on_get_card_links_error(self, tmp_path):
        config = _make_config(tmp_path)
        adapter = MagicMock()
        adapter.get_card_links.side_effect = Exception("API error")
        result = has_label_blockers("TEST-2", adapter, config)
        assert result is False

    def test_skips_cross_project_label_deps(self, tmp_path):
        config = _make_config(tmp_path)
        adapter = MagicMock()
        adapter.get_card_links.return_value = "label|inward|OTHER-1|In Progress|10069"
        result = has_label_blockers("TEST-2", adapter, config)
        assert result is False

    def test_only_checks_labels_ignores_standard_deps(self, tmp_path):
        """has_label_blockers only checks label links, not standard blocks/parents."""
        config = _make_config(tmp_path)
        adapter = MagicMock()
        adapter.get_card_links.return_value = (
            "blocks|inward|TEST-1|In Progress|10069\n"
            "parent|inward|TEST-3|In Progress|10069"
        )
        result = has_label_blockers("TEST-2", adapter, config)
        assert result is False
        adapter.get_card_status.assert_not_called()

    def test_detects_label_among_mixed_dep_types(self, tmp_path):
        """has_label_blockers catches label blockers even when mixed with standard deps."""
        config = _make_config(tmp_path)
        adapter = MagicMock()
        adapter.get_card_links.return_value = (
            "blocks|inward|TEST-1|In Progress|10069\n"
            "label|inward|TEST-3|In Progress|10069"
        )
        adapter.get_card_status.return_value = "In Progress|10069"
        result = has_label_blockers("TEST-2", adapter, config)
        assert result is True


class TestGetCardLinksFailuresAreLogged:
    """A board API error while reading links must be visible, not silent."""

    def _failing_adapter(self):
        adapter = MagicMock()
        adapter.get_card_links.side_effect = RuntimeError("Jira returned HTTP 503")
        return adapter

    def test_is_card_blocked_warns_and_fails_open(self, tmp_path, capsys):
        config = _make_config(tmp_path)
        blocked, blockers = is_card_blocked("TEST-5", self._failing_adapter(), config)
        assert (blocked, blockers) == (False, "")
        err = capsys.readouterr().err
        assert "TEST-5" in err
        assert "HTTP 503" in err

    def test_has_label_blockers_warns(self, tmp_path, capsys):
        config = _make_config(tmp_path)
        assert has_label_blockers("TEST-6", self._failing_adapter(), config) is False
        err = capsys.readouterr().err
        assert "TEST-6" in err and "HTTP 503" in err

    def test_resolve_dependency_branch_warns(self, tmp_path, capsys):
        config = _make_config(tmp_path, chain_enabled=True)
        assert resolve_dependency_branch("TEST-7", self._failing_adapter(), config) is None
        err = capsys.readouterr().err
        assert "TEST-7" in err and "HTTP 503" in err

    def test_build_dependency_graph_warns(self, tmp_path, capsys):
        from sortafit.deps import build_dependency_graph
        config = _make_config(tmp_path)
        assert build_dependency_graph(["TEST-8"], self._failing_adapter(), config) == []
        err = capsys.readouterr().err
        assert "TEST-8" in err and "HTTP 503" in err


class TestCrossProjectDetection:
    """GitHub Issues keys are ``GH-<n>`` while BOARD_PROJECT_KEY is ``owner/repo``.

    Comparing the ``GH`` prefix with ``owner/repo`` marked every GitHub
    dependency as cross-project, so GitHub blockers never blocked anything.
    """

    def _gh_config(self, tmp_path):
        config = _make_config(tmp_path)
        config.board_adapter = "github-issues"
        config.board_project_key = "octo/widgets"
        return config

    def test_github_same_repo_dependency_blocks(self, tmp_path):
        config = self._gh_config(tmp_path)
        links = "blocks|inward|GH-12|Agent|status:agent"
        result = _iter_blocking_deps(links, config)
        assert [r[0] for r in result] == ["GH-12"]

    def test_jira_other_project_still_skipped(self, tmp_path):
        config = _make_config(tmp_path)
        links = "blocks|inward|OTHER-5|In Progress|10069"
        assert _iter_blocking_deps(links, config) == []

    def test_jira_same_project_blocks(self, tmp_path):
        config = _make_config(tmp_path)
        links = "blocks|inward|TEST-5|In Progress|10069"
        assert [r[0] for r in _iter_blocking_deps(links, config)] == ["TEST-5"]


class TestLabelDependenciesClearWhenDone:
    """Regression: the cross-project refactor left the ``get_card_status``
    lookup for ``depends-on:`` labels unreachable, so label dependencies
    blocked forever even after the blocker reached a done status."""

    def test_done_label_dependency_does_not_block(self, tmp_path):
        config = _make_config(tmp_path)
        adapter = MagicMock()
        adapter.get_card_links.return_value = "label|inward|TEST-2|Unknown|"
        adapter.get_card_status.return_value = "Done|10037"
        blocked, blockers = is_card_blocked("TEST-1", adapter, config)
        assert (blocked, blockers) == (False, "")
        adapter.get_card_status.assert_called_once_with("TEST-2")

    def test_open_label_dependency_still_blocks(self, tmp_path):
        config = _make_config(tmp_path)
        adapter = MagicMock()
        adapter.get_card_links.return_value = "label|inward|TEST-2|Unknown|"
        adapter.get_card_status.return_value = "In Progress|10069"
        blocked, blockers = is_card_blocked("TEST-1", adapter, config)
        assert blocked is True
        assert "TEST-2" in blockers


class TestDependencyCommentsRespectDryRun:
    """Re-review: dry run still posted "blocked by" comments to the board."""

    def test_blocked_comment_is_logged_not_posted(self, tmp_path):
        config = _make_config(tmp_path)
        config.dry_run = True
        adapter = MagicMock()
        adapter.get_card_links.return_value = "blocks|inward|TEST-9|In Progress|10069"
        adapter.get_card_comments.return_value = ""
        assert check_dependencies("TEST-1", adapter, config) is True
        adapter.add_comment.assert_not_called()
        report = (tmp_path / ".sorta" / "dry-run-report.jsonl").read_text(encoding="utf-8")
        assert "blocked by unresolved dependencies" in report

    def test_resolved_comment_is_logged_not_posted(self, tmp_path):
        config = _make_config(tmp_path)
        config.dry_run = True
        adapter = MagicMock()
        adapter.get_card_links.return_value = ""
        adapter.get_card_comments.return_value = "Sorta.Fit: blocked by unresolved dependencies: X"
        assert check_dependencies("TEST-1", adapter, config) is False
        adapter.add_comment.assert_not_called()
