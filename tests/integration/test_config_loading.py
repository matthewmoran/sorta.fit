"""Integration tests for config loading defaults -- port of config-loading.bats"""
import subprocess
import sys

import pytest
from sortafit.config import load_config



def _write_env(sorta_root, target_repo, extras=""):
    env = sorta_root / ".env"
    env.write_text(
        f'BOARD_ADAPTER=jira\n'
        f'BOARD_DOMAIN=test.atlassian.net\n'
        f'BOARD_API_TOKEN=test-token\n'
        f'BOARD_PROJECT_KEY=TEST\n'
        f'BOARD_EMAIL=test@example.com\n'
        f'TARGET_REPO={target_repo}\n'
        f'{extras}'
    )
    (sorta_root / "adapters").mkdir(exist_ok=True)
    (sorta_root / "adapters" / "jira.config.sh").write_text("")
    return env


class TestConfigDefaults:
    def test_default_git_base_branch(self, test_env, test_git_repo):
        _write_env(test_env, str(test_git_repo))
        config = load_config(test_env / ".env", test_env)
        assert config.git_base_branch == "main"

    def test_default_poll_interval(self, test_env, test_git_repo):
        _write_env(test_env, str(test_git_repo))
        config = load_config(test_env / ".env", test_env)
        assert config.poll_interval == 3600

    def test_default_runners_enabled(self, test_env, test_git_repo):
        _write_env(test_env, str(test_git_repo))
        config = load_config(test_env / ".env", test_env)
        assert config.runners_enabled == ["refine", "code"]

    def test_default_poll_interval_active_idle(self, test_env, test_git_repo):
        _write_env(test_env, str(test_git_repo))
        config = load_config(test_env / ".env", test_env)
        assert config.poll_interval_active == 300
        assert config.poll_interval_idle == 900

    def test_poll_interval_fallback_sets_both(self, test_env, test_git_repo):
        """Legacy POLL_INTERVAL sets both active and idle when the new vars are absent."""
        _write_env(test_env, str(test_git_repo), "POLL_INTERVAL=600\n")
        config = load_config(test_env / ".env", test_env)
        assert config.poll_interval == 600
        assert config.poll_interval_active == 600
        assert config.poll_interval_idle == 600

    def test_explicit_active_idle_override_fallback(self, test_env, test_git_repo):
        """Explicit active/idle vars take precedence over POLL_INTERVAL."""
        _write_env(test_env, str(test_git_repo),
                   "POLL_INTERVAL=600\nPOLL_INTERVAL_ACTIVE=120\nPOLL_INTERVAL_IDLE=1800\n")
        config = load_config(test_env / ".env", test_env)
        assert config.poll_interval_active == 120
        assert config.poll_interval_idle == 1800

    def test_custom_values_override(self, test_env, test_git_repo):
        _write_env(test_env, str(test_git_repo),
                   "GIT_BASE_BRANCH=develop\nPOLL_INTERVAL=600\nRUNNERS_ENABLED=review,merge\n")
        config = load_config(test_env / ".env", test_env)
        assert config.git_base_branch == "develop"
        assert config.poll_interval == 600
        assert config.runners_enabled == ["review", "merge"]

    def test_default_slack_webhook_url(self, test_env, test_git_repo):
        _write_env(test_env, str(test_git_repo))
        config = load_config(test_env / ".env", test_env)
        assert config.slack_webhook_url == ""

    def test_default_team_config_sync_fields(self, test_env, test_git_repo):
        _write_env(test_env, str(test_git_repo))
        config = load_config(test_env / ".env", test_env)
        assert config.team_config_enabled is False
        assert config.cloud_companion_url == ""
        assert config.cloud_companion_token == ""
        assert config.team_config_sync_timeout == 10

    def test_team_config_sync_fields_parse_from_env(
        self, test_env, test_git_repo
    ):
        _write_env(
            test_env, str(test_git_repo),
            "TEAM_CONFIG_ENABLED=true\n"
            "CLOUD_COMPANION_URL=https://companion.example.com\n"
            "CLOUD_COMPANION_TOKEN=team-companion-token-do-not-use\n"
            "TEAM_CONFIG_SYNC_TIMEOUT=20\n",
        )
        config = load_config(test_env / ".env", test_env)
        assert config.team_config_enabled is True
        assert config.cloud_companion_url == "https://companion.example.com"
        assert config.cloud_companion_token == "team-companion-token-do-not-use"
        assert config.team_config_sync_timeout == 20

    def test_team_config_sync_timeout_invalid_falls_back_to_default(
        self, test_env, test_git_repo
    ):
        _write_env(
            test_env, str(test_git_repo),
            "TEAM_CONFIG_SYNC_TIMEOUT=not-a-number\n",
        )
        config = load_config(test_env / ".env", test_env)
        assert config.team_config_sync_timeout == 10

    def test_explicit_env_keys_includes_written_keys(self, test_env, test_git_repo):
        _write_env(test_env, str(test_git_repo), "MAX_CARDS_CODE=3\n")
        config = load_config(test_env / ".env", test_env)
        assert "MAX_CARDS_CODE" in config.explicit_env_keys
        assert "BOARD_ADAPTER" in config.explicit_env_keys
        # A var that wasn't in the .env should not be present.
        assert "RUNNER_DOCUMENTER_AGENT" not in config.explicit_env_keys

    def test_blank_values_are_not_explicit(self, test_env, test_git_repo):
        """``KEY=`` means "use the default", so it is not a local override:
        the wizard writes many blank keys and team config sync must still be
        able to fill them in."""
        _write_env(
            test_env, str(test_git_repo),
            "MERGE_STRATEGY=squash\n"
            "DEPS_DONE_STATUSES=\n"
            "RUNNER_CODE_AGENT=\n"
            'CLAUDE_AGENT="   "\n'
            "MAX_CARDS_CODE=\n",
        )
        config = load_config(test_env / ".env", test_env)
        assert "MERGE_STRATEGY" in config.explicit_env_keys
        for key in ("DEPS_DONE_STATUSES", "RUNNER_CODE_AGENT", "CLAUDE_AGENT", "MAX_CARDS_CODE"):
            assert key not in config.explicit_env_keys, key

    def test_slack_webhook_url_round_trips(self, test_env, test_git_repo):
        _write_env(
            test_env, str(test_git_repo),
            "SLACK_WEBHOOK_URL=https://hooks.slack.com/services/T0/B0/xxx\n",
        )
        config = load_config(test_env / ".env", test_env)
        assert config.slack_webhook_url == "https://hooks.slack.com/services/T0/B0/xxx"

    def test_default_teams_webhook_url(self, test_env, test_git_repo):
        _write_env(test_env, str(test_git_repo))
        config = load_config(test_env / ".env", test_env)
        assert config.teams_webhook_url == ""

    def test_teams_webhook_url_round_trips(self, test_env, test_git_repo):
        _write_env(
            test_env, str(test_git_repo),
            "TEAMS_WEBHOOK_URL=https://outlook.office.com/webhook/abc\n",
        )
        config = load_config(test_env / ".env", test_env)
        assert config.teams_webhook_url == "https://outlook.office.com/webhook/abc"


def _make_git_repo(path):
    """Make a git repo with ``main`` as the initial branch.

    Forces the branch name so the SF-38 base-branch validator passes
    on git versions that default to ``master``.
    """
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "--quiet"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.email", "t@t.com"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.name", "t"], cwd=path, check=True)
    (path / ".gitkeep").touch()
    subprocess.run(["git", "add", "."], cwd=path, check=True)
    subprocess.run(["git", "commit", "-qm", "init"], cwd=path, check=True)
    subprocess.run(["git", "branch", "-M", "main"], cwd=path, check=True)
    return path


class TestMultiRepoRegistry:
    def test_two_repo_registry_loads(
        self, test_env, test_git_repo, tmp_path
    ):
        repo_b = _make_git_repo(tmp_path / "repo-b")
        _write_env(
            test_env,
            str(test_git_repo),
            f"TARGET_REPOS=frontend={test_git_repo},backend={repo_b}\n"
            f"DEFAULT_REPO=frontend\n",
        )
        config = load_config(test_env / ".env", test_env)
        assert config.target_repos == {
            "frontend": str(test_git_repo),
            "backend": str(repo_b),
        }
        assert config.default_repo == "frontend"
        # TARGET_REPO continues to resolve independently.
        assert config.target_repo == str(test_git_repo)

    def test_no_target_repos_keeps_single_repo_behavior(self, test_env, test_git_repo):
        _write_env(test_env, str(test_git_repo))
        config = load_config(test_env / ".env", test_env)
        assert config.target_repos == {}
        assert config.default_repo == ""
        assert config.target_repo == str(test_git_repo)

    @pytest.mark.skipif(sys.platform != "win32", reason="Git Bash path conversion is Windows-only")
    def test_git_bash_path_converted(
        self, test_env, test_git_repo, tmp_path
    ):
        repo_b = _make_git_repo(tmp_path / "repo-b-bash")
        # Synthesize a Git-Bash-style path: /c/Users/... from C:/Users/...
        win_path = str(repo_b)
        if len(win_path) > 2 and win_path[1] == ":":
            bash_style = f"/{win_path[0].lower()}{win_path[2:].replace(chr(92), '/')}"
        else:
            pytest.skip("path is not in drive-letter form")
        _write_env(
            test_env,
            str(test_git_repo),
            f"TARGET_REPOS=backend={bash_style}\nDEFAULT_REPO=backend\n",
        )
        config = load_config(test_env / ".env", test_env)
        assert "backend" in config.target_repos
        # The converted path should be absolute and point at the same repo.
        resolved = config.target_repos["backend"]
        assert resolved.upper().startswith(win_path[0].upper() + ":")
