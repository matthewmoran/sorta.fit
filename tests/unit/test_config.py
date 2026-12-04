"""Unit tests for sortafit.config — port of tests/unit/config.bats"""
import subprocess
from unittest.mock import patch

import pytest

from sortafit.config import Config, ConfigError, load_config, parse_env_file



def _make_git_repo(path):
    """Create a minimal git repository at the given path.

    The initial branch is forced to ``main`` so the SF-38 base-branch
    validator is satisfied on git versions that default to ``master``
    (e.g. the CI runner's git 2.53.0 without ``init.defaultBranch``
    configured).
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


def _write_valid_env(sorta_root, target_repo):
    """Write a minimal valid .env file."""
    env = sorta_root / ".env"
    env.write_text(
        f'BOARD_ADAPTER=jira\n'
        f'BOARD_DOMAIN=test.atlassian.net\n'
        f'BOARD_API_TOKEN=test-token-do-not-use\n'
        f'BOARD_PROJECT_KEY=TEST\n'
        f'BOARD_EMAIL=test@example.com\n'
        f'TARGET_REPO={target_repo}\n'
    )
    # Create adapter config
    (sorta_root / "adapters").mkdir(exist_ok=True)
    (sorta_root / "adapters" / "jira.config.sh").write_text("")
    return env


class TestParseEnvFile:
    def test_basic_key_value(self, tmp_path):
        f = tmp_path / ".env"
        f.write_text("KEY=value\n")
        assert parse_env_file(f) == {"KEY": "value"}

    def test_strips_quotes(self, tmp_path):
        f = tmp_path / ".env"
        f.write_text('KEY="quoted value"\n')
        assert parse_env_file(f) == {"KEY": "quoted value"}

    def test_skips_comments_and_blanks(self, tmp_path):
        f = tmp_path / ".env"
        f.write_text("# comment\n\nKEY=val\n")
        assert parse_env_file(f) == {"KEY": "val"}

    def test_strips_single_quotes(self, tmp_path):
        f = tmp_path / ".env"
        f.write_text("KEY='single quoted'\n")
        assert parse_env_file(f) == {"KEY": "single quoted"}

    def test_inline_comment_stripped_from_unquoted_value(self, tmp_path):
        f = tmp_path / ".env"
        f.write_text("POLL_INTERVAL_ACTIVE=300  # 5 minutes\n")
        assert parse_env_file(f) == {"POLL_INTERVAL_ACTIVE": "300"}

    def test_hash_without_leading_space_is_kept(self, tmp_path):
        f = tmp_path / ".env"
        f.write_text("URL=https://example.com/page#frag\nTAG=#1\n")
        assert parse_env_file(f) == {"URL": "https://example.com/page#frag", "TAG": "#1"}

    def test_empty_value_followed_by_comment(self, tmp_path):
        f = tmp_path / ".env"
        f.write_text("DEPS_DONE_STATUSES= # fill me in\n")
        assert parse_env_file(f) == {"DEPS_DONE_STATUSES": ""}

    def test_quoted_value_keeps_hash_and_drops_trailing_comment(self, tmp_path):
        f = tmp_path / ".env"
        f.write_text('NAME="Team #1"  # display name\nOTHER=\'a # b\'\n')
        assert parse_env_file(f) == {"NAME": "Team #1", "OTHER": "a # b"}

    def test_utf8_bom_from_powershell(self, tmp_path):
        f = tmp_path / ".env"
        f.write_bytes("\ufeffBOARD_ADAPTER=jira\nX=1\n".encode("utf-8"))
        assert parse_env_file(f) == {"BOARD_ADAPTER": "jira", "X": "1"}

    def test_crlf_line_endings(self, tmp_path):
        f = tmp_path / ".env"
        f.write_bytes(b"A=1\r\nB=\"two\"\r\nC=3 # c\r\n")
        assert parse_env_file(f) == {"A": "1", "B": "two", "C": "3"}

    def test_export_prefix(self, tmp_path):
        f = tmp_path / ".env"
        f.write_text("export KEY=value\n")
        assert parse_env_file(f) == {"KEY": "value"}

    def test_unbalanced_quote_kept_verbatim(self, tmp_path):
        f = tmp_path / ".env"
        f.write_text('KEY="abc\n')
        assert parse_env_file(f) == {"KEY": '"abc'}


class TestParseInt:
    def test_missing_key_returns_default(self):
        from sortafit.config import _parse_int
        assert _parse_int({}, "MAX_CARDS_CODE", 2) == 2

    def test_empty_value_returns_default(self):
        from sortafit.config import _parse_int
        assert _parse_int({"MAX_CARDS_CODE": ""}, "MAX_CARDS_CODE", 2) == 2
        assert _parse_int({"MAX_CARDS_CODE": "   "}, "MAX_CARDS_CODE", 2) == 2

    def test_parses_value(self):
        from sortafit.config import _parse_int
        assert _parse_int({"MAX_CARDS_CODE": " 7 "}, "MAX_CARDS_CODE", 2) == 7

    def test_invalid_value_names_the_key(self):
        from sortafit.config import _parse_int
        with pytest.raises(ConfigError, match="MAX_CARDS_CODE"):
            _parse_int({"MAX_CARDS_CODE": "two"}, "MAX_CARDS_CODE", 2)

    def test_below_minimum_names_the_key(self):
        from sortafit.config import _parse_int
        with pytest.raises(ConfigError, match="MAX_BOUNCES"):
            _parse_int({"MAX_BOUNCES": "-1"}, "MAX_BOUNCES", 3, minimum=0)


class TestIntegerSettings:
    """Integer env vars: blank -> default, inline comments OK, junk -> ConfigError."""

    def _load_with(self, test_env, test_git_repo, extra):
        env = _write_valid_env(test_env, str(test_git_repo))
        env.write_text(env.read_text().rstrip() + "\n" + extra)
        return load_config(env, test_env)

    @pytest.mark.parametrize("key", [
        "POLL_INTERVAL", "POLL_INTERVAL_ACTIVE", "POLL_INTERVAL_IDLE",
        "MAX_SKIP_RETRIES", "MAX_CARDS_REFINE", "MAX_CARDS_ARCHITECT",
        "MAX_CARDS_CODE", "MAX_CARDS_REVIEW", "MAX_CARDS_TRIAGE",
        "MAX_CARDS_BOUNCE", "MAX_CARDS_MERGE", "MAX_CARDS_DOCUMENTER",
        "MAX_BOUNCES", "MAX_CONFLICT_BOUNCES", "MAX_DIFF_FILES",
        "MAX_DIFF_LINES", "REVIEW_MAX_DIFF_CHARS", "CLAUDE_TIMEOUT_MINUTES",
    ])
    def test_blank_value_uses_default(self, test_env, test_git_repo, key):
        baseline = load_config(_write_valid_env(test_env, str(test_git_repo)), test_env)
        config = self._load_with(test_env, test_git_repo, f"{key}=\n")
        attr = key.lower()
        assert getattr(config, attr) == getattr(baseline, attr)

    @pytest.mark.parametrize("key", [
        "POLL_INTERVAL_ACTIVE", "MAX_CARDS_CODE", "MAX_SKIP_RETRIES",
        "MAX_BOUNCES", "MAX_DIFF_LINES", "REVIEW_MAX_DIFF_CHARS",
        "CLAUDE_TIMEOUT_MINUTES",
    ])
    def test_invalid_value_raises_config_error_naming_key(self, test_env, test_git_repo, key):
        with pytest.raises(ConfigError, match=key):
            self._load_with(test_env, test_git_repo, f"{key}=lots\n")

    def test_negative_value_rejected(self, test_env, test_git_repo):
        with pytest.raises(ConfigError, match="MAX_CARDS_CODE"):
            self._load_with(test_env, test_git_repo, "MAX_CARDS_CODE=-2\n")

    def test_inline_comment_after_number(self, test_env, test_git_repo):
        config = self._load_with(
            test_env, test_git_repo,
            "POLL_INTERVAL_ACTIVE=120  # 2 minutes\nMAX_CARDS_CODE=4 # four\n",
        )
        assert config.poll_interval_active == 120
        assert config.max_cards_code == 4

    def test_claude_timeout_default(self, test_env, test_git_repo):
        config = load_config(_write_valid_env(test_env, str(test_git_repo)), test_env)
        assert config.claude_timeout_minutes == 60

    def test_claude_timeout_from_env(self, test_env, test_git_repo):
        config = self._load_with(test_env, test_git_repo, "CLAUDE_TIMEOUT_MINUTES=15\n")
        assert config.claude_timeout_minutes == 15

    def test_claude_timeout_zero_means_no_limit(self, test_env, test_git_repo):
        config = self._load_with(test_env, test_git_repo, "CLAUDE_TIMEOUT_MINUTES=0\n")
        assert config.claude_timeout_minutes == 0

    def test_config_dataclass_default_timeout(self):
        assert Config().claude_timeout_minutes == 60


class TestDepsDoneStatusesFallback:
    def _load_with(self, test_env, test_git_repo, extra):
        env = _write_valid_env(test_env, str(test_git_repo))
        env.write_text(env.read_text().rstrip() + "\n" + extra)
        return load_config(env, test_env)

    def test_blank_value_falls_back_to_merge_to(self, test_env, test_git_repo):
        """The wizard always writes ``DEPS_DONE_STATUSES=``; it must still fall back."""
        config = self._load_with(
            test_env, test_git_repo,
            "RUNNER_MERGE_TO=10002\nDEPS_CHECK_ENABLED=true\nDEPS_DONE_STATUSES=\n",
        )
        assert config.deps_done_statuses == "10002"

    def test_absent_value_falls_back_to_merge_to(self, test_env, test_git_repo):
        config = self._load_with(test_env, test_git_repo, "RUNNER_MERGE_TO=10002\n")
        assert config.deps_done_statuses == "10002"

    def test_explicit_value_wins(self, test_env, test_git_repo):
        config = self._load_with(
            test_env, test_git_repo,
            "RUNNER_MERGE_TO=10002\nDEPS_DONE_STATUSES=10002,10038\n",
        )
        assert config.deps_done_statuses == "10002,10038"

    def test_warns_when_deps_enabled_without_done_list(self, test_env, test_git_repo, capsys):
        self._load_with(
            test_env, test_git_repo,
            "DEPS_CHECK_ENABLED=true\nDEPS_DONE_STATUSES=\nRUNNER_MERGE_TO=\n",
        )
        err = capsys.readouterr().err
        assert "DEPS_DONE_STATUSES" in err

    def test_no_warning_when_deps_disabled(self, test_env, test_git_repo, capsys):
        self._load_with(test_env, test_git_repo, "DEPS_DONE_STATUSES=\n")
        assert "DEPS_DONE_STATUSES" not in capsys.readouterr().err


class TestBlankValueUsesDefault:
    """``KEY=`` (blank) means "use the default", as ``.env.example`` promises.

    Covers every setting whose default is not empty: a blank line written by
    the wizard or left in a hand-edited ``.env`` must not silently switch a
    feature off (``PERMISSION_PRECHECK=``) or empty a required value
    (``GIT_BASE_BRANCH=``).
    """

    def _load_with(self, test_env, test_git_repo, extra):
        env = _write_valid_env(test_env, str(test_git_repo))
        env.write_text(env.read_text().rstrip() + "\n" + extra)
        return load_config(env, test_env)

    BOOLEAN_KEYS = [
        # default true
        "PERMISSION_PRECHECK", "BYOK_USAGE_TRACKING_ENABLED",
        "TEAM_ANALYTICS_ENABLED", "DASHBOARD_ENABLED", "PROMPT_VERSIONING",
        "SMART_RETRY", "CONFLICT_PREVENTION", "TEAM_DASHBOARD_ENABLED",
        # default false
        "DEPS_CHECK_ENABLED", "DEPS_CHAIN_ENABLED", "DEPS_CHECK_PARENTS",
        "DRY_RUN", "TEAM_CONFIG_ENABLED", "PARALLEL_QUEUE_ENABLED",
        "QUEUE_VERBOSE_LOGGING",
    ]

    @pytest.mark.parametrize("key", BOOLEAN_KEYS)
    @pytest.mark.parametrize("blank", ["", '"  "'])
    def test_blank_boolean_uses_default(self, test_env, test_git_repo, key, blank):
        config = self._load_with(test_env, test_git_repo, f"{key}={blank}\n")
        attr = key.lower()
        assert getattr(config, attr) is getattr(Config(), attr)

    @pytest.mark.parametrize("key", BOOLEAN_KEYS)
    def test_explicit_boolean_still_wins(self, test_env, test_git_repo, key):
        attr = key.lower()
        flipped = "false" if getattr(Config(), attr) else "true"
        config = self._load_with(test_env, test_git_repo, f"{key}={flipped}\n")
        assert getattr(config, attr) is (flipped == "true")

    @pytest.mark.parametrize("key,default", [
        ("GIT_BASE_BRANCH", "main"),
        ("MERGE_STRATEGY", "merge"),
        ("DOCS_DIR", "docs"),
        ("DOCS_ORGANIZE_BY", "feature"),
        ("EVENT_LOGGING", "on"),
        ("DEPS_COMMENT_MODE", "first"),
    ])
    def test_blank_string_uses_default(self, test_env, test_git_repo, key, default):
        config = self._load_with(test_env, test_git_repo, f"{key}=\n")
        attr = key.lower()
        assert getattr(Config(), attr) == default
        assert getattr(config, attr) == default

    def test_blank_triage_filter_means_all_types(self, test_env, test_git_repo):
        """An empty type filter has always meant "triage every card type"
        (``matches_type_filter`` matches everything for ""), so a blank
        RUNNER_TRIAGE_FILTER_TYPE keeps that meaning; only an absent key uses
        the ``Bug`` default."""
        assert self._load_with(test_env, test_git_repo, "").runner_triage_filter_type == "Bug"
        config = self._load_with(test_env, test_git_repo, "RUNNER_TRIAGE_FILTER_TYPE=\n")
        assert config.runner_triage_filter_type == ""

    def test_blank_event_logging_keeps_events_on(self, test_env, test_git_repo):
        config = self._load_with(test_env, test_git_repo, "EVENT_LOGGING=\n")
        assert config.event_logging == "on"
        config = self._load_with(test_env, test_git_repo, "EVENT_LOGGING=off\n")
        assert config.event_logging == "off"

    def test_explicit_string_still_wins(self, test_env, test_git_repo):
        config = self._load_with(
            test_env, test_git_repo,
            "MERGE_STRATEGY=squash\nDOCS_DIR=documentation\nDEPS_COMMENT_MODE=never\n",
        )
        assert config.merge_strategy == "squash"
        assert config.docs_dir == "documentation"
        assert config.deps_comment_mode == "never"

    def test_blank_runners_enabled_uses_default(self, test_env, test_git_repo):
        config = self._load_with(test_env, test_git_repo, "RUNNERS_ENABLED=\n")
        assert config.runners_enabled == ["refine", "code"]
        assert config.runners_enabled == Config().runners_enabled

    def test_runners_enabled_default_is_shared(self):
        """The dashboard reads the same default the runner uses."""
        from sortafit.config import DEFAULT_RUNNERS_ENABLED, runners_enabled_from_env
        assert runners_enabled_from_env({}) == Config().runners_enabled
        assert runners_enabled_from_env({"RUNNERS_ENABLED": ""}) == Config().runners_enabled
        assert DEFAULT_RUNNERS_ENABLED.split(",") == Config().runners_enabled
        assert runners_enabled_from_env({"RUNNERS_ENABLED": " merge , review "}) == [
            "merge", "review",
        ]

    # QUEUE_PRIORITY_LABELS= is the documented exception (an empty list turns
    # label scoring off): see TestQueueConfig.

    def test_env_bool_helper(self):
        from sortafit.config import env_bool
        assert env_bool({}, "X", True) is True
        assert env_bool({"X": ""}, "X", True) is True
        assert env_bool({"X": "  "}, "X", False) is False
        assert env_bool({"X": "TRUE"}, "X", False) is True
        assert env_bool({"X": "false"}, "X", True) is False
        assert env_bool({"X": "nonsense"}, "X", True) is False


class TestGitBashPathConversion:
    def test_converted_on_windows(self):
        from sortafit.config import _git_bash_to_windows
        assert _git_bash_to_windows("/c/Repos/project", is_windows=True) == "C:/Repos/project"

    def test_left_alone_off_windows(self):
        """``TARGET_REPO=/w/project`` on Linux is a real POSIX path."""
        from sortafit.config import _git_bash_to_windows
        assert _git_bash_to_windows("/w/project", is_windows=False) == "/w/project"

    def test_non_bash_paths_untouched(self):
        from sortafit.config import _git_bash_to_windows
        assert _git_bash_to_windows("C:/Repos/x", is_windows=True) == "C:/Repos/x"
        assert _git_bash_to_windows("/home/me/x", is_windows=True) == "/home/me/x"


class TestValidationModelSetting:
    def test_default_empty(self, test_env, test_git_repo):
        config = load_config(_write_valid_env(test_env, str(test_git_repo)), test_env)
        assert config.anthropic_validation_model == ""

    def test_read_from_env_file(self, test_env, test_git_repo):
        env = _write_valid_env(test_env, str(test_git_repo))
        env.write_text(env.read_text() + "ANTHROPIC_VALIDATION_MODEL=claude-haiku-4-5\n")
        config = load_config(env, test_env)
        assert config.anthropic_validation_model == "claude-haiku-4-5"


class TestAdapterConfigViaLoadConfig:
    def test_hand_edited_adapter_config_is_loaded(self, test_env, test_git_repo):
        env = _write_valid_env(test_env, str(test_git_repo))
        (test_env / "adapters" / "jira.config.sh").write_bytes(
            b"#!/usr/bin/env bash\r\n"
            b"export STATUS_10000=\"To Do\"   # first lane\r\n"
            b"STATUS_10002='Done'\r\n"
            b"TRANSITION_TO_10002=31 # move to done\r\n"
        )
        config = load_config(env, test_env)
        assert config.adapter_statuses == {"STATUS_10000": "To Do", "STATUS_10002": "Done"}
        assert config.adapter_transitions == {"TRANSITION_TO_10002": "31"}

    def test_single_loader_implementation(self):
        from sortafit import config as config_mod
        from sortafit.adapters import config_loader
        assert config_mod.load_adapter_config is config_loader.load_adapter_config


class TestEnvExample:
    """.env.example must parse cleanly and agree with the code defaults."""

    def _example(self):
        from pathlib import Path
        return parse_env_file(Path(__file__).resolve().parents[2] / ".env.example")

    def test_poll_defaults_match_code(self):
        env = self._example()
        assert int(env["POLL_INTERVAL_ACTIVE"]) == Config().poll_interval_active == 300
        assert int(env["POLL_INTERVAL_IDLE"]) == Config().poll_interval_idle == 900

    def test_claude_timeout_documented(self):
        assert int(self._example()["CLAUDE_TIMEOUT_MINUTES"]) == Config().claude_timeout_minutes

    def test_lane_ids_are_consistent(self):
        env = self._example()
        done = env["RUNNER_MERGE_TO"]
        assert done != env["RUNNER_REFINE_TO"], "merge must not move cards back to Refined"
        assert env["RUNNER_DOCUMENTER_FROM"] == done
        assert env["RUNNER_DOCUMENTER_TO"] == done
        assert env["RUNNER_ARCHITECT_FROM"] == env["RUNNER_REFINE_TO"]
        assert env["RUNNER_REVIEW_FROM"] == env["RUNNER_CODE_TO"] == env["RUNNER_MERGE_FROM"]

    def test_integer_settings_parse(self):
        from sortafit.config import _parse_int
        env = self._example()
        for key in ("MAX_CARDS_REFINE", "MAX_CARDS_CODE", "MAX_SKIP_RETRIES",
                    "MAX_BOUNCES", "MAX_CONFLICT_BOUNCES", "MAX_CARDS_DOCUMENTER"):
            assert _parse_int(env, key, -1, minimum=0) >= 0, key

    def test_every_key_load_config_reads_is_documented(self, test_env, test_git_repo):
        """Each setting ``load_config`` reads has a ``KEY=`` or ``# KEY=`` line."""
        import re
        from pathlib import Path

        from sortafit import config as config_mod

        read: set[str] = set()

        class RecordingEnv(dict):
            def get(self, key, default=None):
                read.add(key)
                return super().get(key, default)

            def __getitem__(self, key):
                read.add(key)
                return super().__getitem__(key)

        env_path = _write_valid_env(test_env, str(test_git_repo))
        parsed = parse_env_file(env_path)
        with patch.object(config_mod, "parse_env_file", lambda _path: RecordingEnv(parsed)):
            load_config(env_path, test_env)

        assert "RUNNER_REVIEW_TO_REJECTED" in read
        text = (Path(__file__).resolve().parents[2] / ".env.example").read_text(encoding="utf-8")
        undocumented = sorted(
            key for key in read
            if not re.search(rf"^#?\s*{re.escape(key)}=", text, re.M)
        )
        assert undocumented == []

    @pytest.mark.parametrize("key,default", [
        ("DASHBOARD_ENABLED", "true"),
        ("PROMPT_VERSIONING", "true"),
        ("SMART_RETRY", "true"),
        ("RUNNER_TRIAGE_FILTER_TYPE", "Bug"),
    ])
    def test_newly_documented_defaults_match_code(self, key, default):
        """The example line for these settings shows the code default."""
        import re
        from pathlib import Path

        text = (Path(__file__).resolve().parents[2] / ".env.example").read_text(encoding="utf-8")
        match = re.search(rf"^#?\s*{key}=(.*)$", text, re.M)
        assert match, key
        assert match.group(1).strip() == default
        attr_default = getattr(Config(), key.lower())
        assert str(attr_default).lower() == default.lower()


class TestUnusedConfigRemoved:
    def test_team_server_port_not_a_runner_setting(self):
        """The team server reads TEAM_SERVER_PORT from its own environment."""
        assert not hasattr(Config(), "team_server_port")


class TestLoadConfig:
    def test_valid_config_loads(self, test_env, test_git_repo):
        _write_valid_env(test_env, str(test_git_repo))
        config = load_config(test_env / ".env", test_env)
        assert config.board_adapter == "jira"
        assert config.board_domain == "test.atlassian.net"

    def test_missing_board_adapter(self, test_env, test_git_repo):
        env = _write_valid_env(test_env, str(test_git_repo))
        text = env.read_text().replace("BOARD_ADAPTER=jira\n", "")
        env.write_text(text)
        with pytest.raises(ConfigError, match="BOARD_ADAPTER"):
            load_config(env, test_env)

    def test_invalid_board_adapter(self, test_env, test_git_repo):
        env = _write_valid_env(test_env, str(test_git_repo))
        text = env.read_text().replace("BOARD_ADAPTER=jira", "BOARD_ADAPTER=dropbox")
        env.write_text(text)
        with pytest.raises(ConfigError, match="Unknown adapter"):
            load_config(env, test_env)

    def test_domain_with_protocol_fails(self, test_env, test_git_repo):
        env = _write_valid_env(test_env, str(test_git_repo))
        text = env.read_text().replace("BOARD_DOMAIN=test.atlassian.net", "BOARD_DOMAIN=https://foo.atlassian.net")
        env.write_text(text)
        with pytest.raises(ConfigError, match="Invalid BOARD_DOMAIN"):
            load_config(env, test_env)

    def test_domain_with_trailing_slash_fails(self, test_env, test_git_repo):
        env = _write_valid_env(test_env, str(test_git_repo))
        text = env.read_text().replace("BOARD_DOMAIN=test.atlassian.net", "BOARD_DOMAIN=foo.atlassian.net/")
        env.write_text(text)
        with pytest.raises(ConfigError, match="Invalid BOARD_DOMAIN"):
            load_config(env, test_env)

    def test_domain_single_char_fails(self, test_env, test_git_repo):
        env = _write_valid_env(test_env, str(test_git_repo))
        text = env.read_text().replace("BOARD_DOMAIN=test.atlassian.net", "BOARD_DOMAIN=x")
        env.write_text(text)
        with pytest.raises(ConfigError, match="Invalid BOARD_DOMAIN"):
            load_config(env, test_env)

    def test_missing_board_api_token(self, test_env, test_git_repo):
        env = _write_valid_env(test_env, str(test_git_repo))
        text = env.read_text().replace("BOARD_API_TOKEN=test-token-do-not-use\n", "")
        env.write_text(text)
        with pytest.raises(ConfigError, match="BOARD_API_TOKEN"):
            load_config(env, test_env)

    def test_missing_board_project_key(self, test_env, test_git_repo):
        env = _write_valid_env(test_env, str(test_git_repo))
        text = env.read_text().replace("BOARD_PROJECT_KEY=TEST\n", "")
        env.write_text(text)
        with pytest.raises(ConfigError, match="BOARD_PROJECT_KEY"):
            load_config(env, test_env)

    def test_target_repo_relative_path_fails(self, test_env):
        env = _write_valid_env(test_env, "./repo")
        with pytest.raises(ConfigError, match="absolute path"):
            load_config(env, test_env)

    def test_target_repo_nonexistent_fails(self, test_env, tmp_path):
        # Use an absolute path that doesn't exist (works on both Unix and Windows)
        nonexistent = str(tmp_path / "nonexistent" / "path" / "to" / "repo")
        env = _write_valid_env(test_env, nonexistent)
        with pytest.raises(ConfigError, match="does not exist"):
            load_config(env, test_env)

    def test_target_repo_non_git_fails(self, test_env, tmp_path):
        non_git = tmp_path / "not-a-repo"
        non_git.mkdir()
        env = _write_valid_env(test_env, str(non_git))
        with pytest.raises(ConfigError, match="not a git repository"):
            load_config(env, test_env)

    def test_valid_adapter_names(self, test_env, test_git_repo):
        for adapter in ["jira", "linear", "github-issues"]:
            env = _write_valid_env(test_env, str(test_git_repo))
            text = env.read_text().replace("BOARD_ADAPTER=jira", f"BOARD_ADAPTER={adapter}")
            env.write_text(text)
            (test_env / "adapters" / f"{adapter}.config.sh").write_text("")
            config = load_config(env, test_env)
            assert config.board_adapter == adapter

    def test_github_issues_empty_token_succeeds(self, test_env, test_git_repo):
        env = _write_valid_env(test_env, str(test_git_repo))
        text = env.read_text()
        text = text.replace("BOARD_ADAPTER=jira", "BOARD_ADAPTER=github-issues")
        text = text.replace("BOARD_DOMAIN=test.atlassian.net", "BOARD_DOMAIN=github.com")
        text = text.replace("BOARD_API_TOKEN=test-token-do-not-use\n", "")
        env.write_text(text)
        (test_env / "adapters" / "github-issues.config.sh").write_text("")
        config = load_config(env, test_env)
        assert config.board_adapter == "github-issues"

    def test_linear_empty_token_fails(self, test_env, test_git_repo):
        env = _write_valid_env(test_env, str(test_git_repo))
        text = env.read_text()
        text = text.replace("BOARD_ADAPTER=jira", "BOARD_ADAPTER=linear")
        text = text.replace("BOARD_DOMAIN=test.atlassian.net", "BOARD_DOMAIN=api.linear.app")
        text = text.replace("BOARD_API_TOKEN=test-token-do-not-use\n", "")
        env.write_text(text)
        (test_env / "adapters" / "linear.config.sh").write_text("")
        with pytest.raises(ConfigError, match="BOARD_API_TOKEN"):
            load_config(env, test_env)

    def test_deps_chain_enabled_true(self, test_env, test_git_repo):
        env = _write_valid_env(test_env, str(test_git_repo))
        text = env.read_text().rstrip() + "\nDEPS_CHAIN_ENABLED=true\n"
        env.write_text(text)
        config = load_config(env, test_env)
        assert config.deps_chain_enabled is True

    def test_deps_chain_enabled_false(self, test_env, test_git_repo):
        env = _write_valid_env(test_env, str(test_git_repo))
        text = env.read_text().rstrip() + "\nDEPS_CHAIN_ENABLED=false\n"
        env.write_text(text)
        config = load_config(env, test_env)
        assert config.deps_chain_enabled is False

    def test_deps_chain_enabled_default(self, test_env, test_git_repo):
        env = _write_valid_env(test_env, str(test_git_repo))
        config = load_config(env, test_env)
        assert config.deps_chain_enabled is False

    def test_dry_run_default_false(self, test_env, test_git_repo):
        env = _write_valid_env(test_env, str(test_git_repo))
        config = load_config(env, test_env)
        assert config.dry_run is False

    def test_dry_run_true(self, test_env, test_git_repo):
        env = _write_valid_env(test_env, str(test_git_repo))
        text = env.read_text().rstrip() + "\nDRY_RUN=true\n"
        env.write_text(text)
        config = load_config(env, test_env)
        assert config.dry_run is True

    def test_dry_run_false_explicit(self, test_env, test_git_repo):
        env = _write_valid_env(test_env, str(test_git_repo))
        text = env.read_text().rstrip() + "\nDRY_RUN=false\n"
        env.write_text(text)
        config = load_config(env, test_env)
        assert config.dry_run is False

    def test_runner_bounce_to_architect_loaded(self, test_env, test_git_repo):
        env = _write_valid_env(test_env, str(test_git_repo))
        text = env.read_text().rstrip() + "\nRUNNER_BOUNCE_TO_ARCHITECT=10071\n"
        env.write_text(text)
        config = load_config(env, test_env)
        assert config.runner_bounce_to_architect == "10071"

    def test_runner_bounce_to_architect_default_empty(self, test_env, test_git_repo):
        _write_valid_env(test_env, str(test_git_repo))
        config = load_config(test_env / ".env", test_env)
        assert config.runner_bounce_to_architect == ""


class TestConflictPreventionParsing:
    """CONFLICT_PREVENTION env parsing — defaults to True, explicit values respected."""

    def test_default_is_true(self, test_env, test_git_repo):
        _write_valid_env(test_env, str(test_git_repo))
        config = load_config(test_env / ".env", test_env)
        assert config.conflict_prevention is True

    def test_explicit_true(self, test_env, test_git_repo):
        env = _write_valid_env(test_env, str(test_git_repo))
        env.write_text(env.read_text().rstrip() + "\nCONFLICT_PREVENTION=true\n")
        config = load_config(env, test_env)
        assert config.conflict_prevention is True

    def test_explicit_false(self, test_env, test_git_repo):
        env = _write_valid_env(test_env, str(test_git_repo))
        env.write_text(env.read_text().rstrip() + "\nCONFLICT_PREVENTION=false\n")
        config = load_config(env, test_env)
        assert config.conflict_prevention is False

    def test_max_diff_files_loads_from_env(self, test_env, test_git_repo):
        env = _write_valid_env(test_env, str(test_git_repo))
        text = env.read_text().rstrip() + "\nMAX_DIFF_FILES=50\n"
        env.write_text(text)
        config = load_config(env, test_env)
        assert config.max_diff_files == 50

    def test_max_diff_lines_loads_from_env(self, test_env, test_git_repo):
        env = _write_valid_env(test_env, str(test_git_repo))
        text = env.read_text().rstrip() + "\nMAX_DIFF_LINES=2000\n"
        env.write_text(text)
        config = load_config(env, test_env)
        assert config.max_diff_lines == 2000

    def test_max_diff_defaults_to_zero(self, test_env, test_git_repo):
        env = _write_valid_env(test_env, str(test_git_repo))
        config = load_config(env, test_env)
        assert config.max_diff_files == 0
        assert config.max_diff_lines == 0

    def test_setup_cmd_defaults_empty(self, test_env, test_git_repo):
        env = _write_valid_env(test_env, str(test_git_repo))
        config = load_config(env, test_env)
        assert config.setup_cmd == ""

    def test_setup_cmd_loads_from_env(self, test_env, test_git_repo):
        env = _write_valid_env(test_env, str(test_git_repo))
        text = env.read_text().rstrip() + "\nSETUP_CMD=cd frontend/app && npm ci\n"
        env.write_text(text)
        config = load_config(env, test_env)
        assert config.setup_cmd == "cd frontend/app && npm ci"

    def test_permission_precheck_defaults_true(self, test_env, test_git_repo):
        env = _write_valid_env(test_env, str(test_git_repo))
        config = load_config(env, test_env)
        assert config.permission_precheck is True

    def test_permission_precheck_explicit_false(self, test_env, test_git_repo):
        env = _write_valid_env(test_env, str(test_git_repo))
        text = env.read_text().rstrip() + "\nPERMISSION_PRECHECK=false\n"
        env.write_text(text)
        config = load_config(env, test_env)
        assert config.permission_precheck is False

    def test_machine_id_populated(self, test_env, test_git_repo):
        import re
        _write_valid_env(test_env, str(test_git_repo))
        config = load_config(test_env / ".env", test_env)
        assert config.machine_id != ""
        assert re.match(r"^[0-9a-f]{32}$", config.machine_id)

    def test_team_analytics_default_true(self, test_env, test_git_repo):
        _write_valid_env(test_env, str(test_git_repo))
        config = load_config(test_env / ".env", test_env)
        assert config.team_analytics_enabled is True

    def test_team_analytics_explicit_false(self, test_env, test_git_repo):
        env = _write_valid_env(test_env, str(test_git_repo))
        env.write_text(env.read_text().rstrip() + "\nTEAM_ANALYTICS_ENABLED=false\n")
        config = load_config(env, test_env)
        assert config.team_analytics_enabled is False

    def test_sprint_length_days_default(self, test_env, test_git_repo):
        _write_valid_env(test_env, str(test_git_repo))
        config = load_config(test_env / ".env", test_env)
        assert config.sprint_length_days == 14

    def test_sprint_length_days_from_env(self, test_env, test_git_repo):
        env = _write_valid_env(test_env, str(test_git_repo))
        env.write_text(env.read_text().rstrip() + "\nSPRINT_LENGTH_DAYS=7\n")
        config = load_config(env, test_env)
        assert config.sprint_length_days == 7

    def test_sprint_length_days_invalid_falls_back_to_default(self, test_env, test_git_repo):
        env = _write_valid_env(test_env, str(test_git_repo))
        env.write_text(env.read_text().rstrip() + "\nSPRINT_LENGTH_DAYS=not-a-number\n")
        config = load_config(env, test_env)
        assert config.sprint_length_days == 14

    def test_sprint_length_days_clamped_to_minimum(self, test_env, test_git_repo):
        env = _write_valid_env(test_env, str(test_git_repo))
        env.write_text(env.read_text().rstrip() + "\nSPRINT_LENGTH_DAYS=0\n")
        config = load_config(env, test_env)
        assert config.sprint_length_days == 1

    def test_slack_webhook_url_default_empty(self, test_env, test_git_repo):
        _write_valid_env(test_env, str(test_git_repo))
        config = load_config(test_env / ".env", test_env)
        assert config.slack_webhook_url == ""

    def test_slack_webhook_url_from_env(self, test_env, test_git_repo):
        env = _write_valid_env(test_env, str(test_git_repo))
        text = env.read_text().rstrip() + (
            "\nSLACK_WEBHOOK_URL=https://hooks.slack.com/services/T0/B0/xxx\n"
        )
        env.write_text(text)
        config = load_config(env, test_env)
        assert config.slack_webhook_url == "https://hooks.slack.com/services/T0/B0/xxx"

    def test_slack_webhook_url_strips_whitespace(self, test_env, test_git_repo):
        env = _write_valid_env(test_env, str(test_git_repo))
        text = env.read_text().rstrip() + (
            '\nSLACK_WEBHOOK_URL="  https://hooks.slack.com/services/T0/B0/xxx  "\n'
        )
        env.write_text(text)
        config = load_config(env, test_env)
        assert config.slack_webhook_url == "https://hooks.slack.com/services/T0/B0/xxx"

    def test_teams_webhook_url_default_empty(self, test_env, test_git_repo):
        _write_valid_env(test_env, str(test_git_repo))
        config = load_config(test_env / ".env", test_env)
        assert config.teams_webhook_url == ""

    def test_teams_webhook_url_from_env(self, test_env, test_git_repo):
        env = _write_valid_env(test_env, str(test_git_repo))
        text = env.read_text().rstrip() + (
            "\nTEAMS_WEBHOOK_URL=https://outlook.office.com/webhook/abc\n"
        )
        env.write_text(text)
        config = load_config(env, test_env)
        assert config.teams_webhook_url == "https://outlook.office.com/webhook/abc"

    def test_teams_webhook_url_strips_whitespace(self, test_env, test_git_repo):
        env = _write_valid_env(test_env, str(test_git_repo))
        text = env.read_text().rstrip() + (
            '\nTEAMS_WEBHOOK_URL="  https://outlook.office.com/webhook/abc  "\n'
        )
        env.write_text(text)
        config = load_config(env, test_env)
        assert config.teams_webhook_url == "https://outlook.office.com/webhook/abc"

    def test_anthropic_api_key_default_empty(self, test_env, test_git_repo):
        _write_valid_env(test_env, str(test_git_repo))
        config = load_config(test_env / ".env", test_env)
        assert config.anthropic_api_key == ""

    def test_anthropic_api_key_loaded_from_env(self, test_env, test_git_repo):
        env = _write_valid_env(test_env, str(test_git_repo))
        text = env.read_text().rstrip() + "\nANTHROPIC_API_KEY=sk-ant-test-do-not-use\n"
        env.write_text(text)
        config = load_config(env, test_env)
        assert config.anthropic_api_key == "sk-ant-test-do-not-use"

    def test_anthropic_api_key_whitespace_treated_as_empty(self, test_env, test_git_repo):
        env = _write_valid_env(test_env, str(test_git_repo))
        text = env.read_text().rstrip() + '\nANTHROPIC_API_KEY="   "\n'
        env.write_text(text)
        config = load_config(env, test_env)
        assert config.anthropic_api_key == ""

    def test_anthropic_api_key_padding_stripped(self, test_env, test_git_repo):
        env = _write_valid_env(test_env, str(test_git_repo))
        text = env.read_text().rstrip() + '\nANTHROPIC_API_KEY="  sk-ant-padded  "\n'
        env.write_text(text)
        config = load_config(env, test_env)
        assert config.anthropic_api_key == "sk-ant-padded"

class TestTargetReposParsing:
    """Tests for the TARGET_REPOS / DEFAULT_REPO multi-repo registry parser."""

    def test_no_target_repos_is_backward_compatible(self, test_env, test_git_repo):
        _write_valid_env(test_env, str(test_git_repo))
        config = load_config(test_env / ".env", test_env)
        assert config.target_repos == {}
        assert config.default_repo == ""
        assert config.target_repo == str(test_git_repo)

    def test_single_entry_resolves(self, test_env, test_git_repo):
        env = _write_valid_env(test_env, str(test_git_repo))
        text = env.read_text().rstrip() + (
            f"\nTARGET_REPOS=primary={test_git_repo}\nDEFAULT_REPO=primary\n"
        )
        env.write_text(text)
        config = load_config(env, test_env)
        assert config.target_repos == {"primary": str(test_git_repo)}
        assert config.default_repo == "primary"

    def test_two_entries_resolve(self, test_env, test_git_repo, tmp_path):
        repo_b = _make_git_repo(tmp_path / "repo-b")
        env = _write_valid_env(test_env, str(test_git_repo))
        text = env.read_text().rstrip() + (
            f"\nTARGET_REPOS=frontend={test_git_repo},backend={repo_b}\n"
            f"DEFAULT_REPO=frontend\n"
        )
        env.write_text(text)
        config = load_config(env, test_env)
        assert config.target_repos == {
            "frontend": str(test_git_repo),
            "backend": str(repo_b),
        }
        assert config.default_repo == "frontend"

    def test_whitespace_around_labels_and_paths_stripped(
        self, test_env, test_git_repo, tmp_path
    ):
        repo_b = _make_git_repo(tmp_path / "repo-b")
        env = _write_valid_env(test_env, str(test_git_repo))
        text = env.read_text().rstrip() + (
            f'\nTARGET_REPOS="  frontend  =  {test_git_repo}  ,  backend  =  {repo_b}  "\n'
            f"DEFAULT_REPO=frontend\n"
        )
        env.write_text(text)
        config = load_config(env, test_env)
        assert config.target_repos == {
            "frontend": str(test_git_repo),
            "backend": str(repo_b),
        }

    def test_relative_path_fails(self, test_env, test_git_repo):
        env = _write_valid_env(test_env, str(test_git_repo))
        text = env.read_text().rstrip() + (
            "\nTARGET_REPOS=frontend=./relative\n"
        )
        env.write_text(text)
        with pytest.raises(ConfigError, match="absolute path"):
            load_config(env, test_env)

    def test_nonexistent_path_fails(self, test_env, test_git_repo, tmp_path):
        nonexistent = str(tmp_path / "nonexistent" / "path")
        env = _write_valid_env(test_env, str(test_git_repo))
        text = env.read_text().rstrip() + (
            f"\nTARGET_REPOS=frontend={nonexistent}\n"
        )
        env.write_text(text)
        with pytest.raises(ConfigError, match="does not exist"):
            load_config(env, test_env)

    def test_non_git_path_fails(self, test_env, test_git_repo, tmp_path):
        non_git = tmp_path / "not-a-repo"
        non_git.mkdir()
        env = _write_valid_env(test_env, str(test_git_repo))
        text = env.read_text().rstrip() + (
            f"\nTARGET_REPOS=frontend={non_git}\n"
        )
        env.write_text(text)
        with pytest.raises(ConfigError, match="not a git repository"):
            load_config(env, test_env)

    def test_malformed_entry_no_equals_fails(self, test_env, test_git_repo):
        env = _write_valid_env(test_env, str(test_git_repo))
        text = env.read_text().rstrip() + f"\nTARGET_REPOS=frontend{test_git_repo}\n"
        env.write_text(text)
        with pytest.raises(ConfigError, match="malformed"):
            load_config(env, test_env)

    def test_empty_label_fails(self, test_env, test_git_repo):
        # Use leading whitespace before "=" so the structural empty-label
        # check fires regardless of platform path syntax (the previous
        # variant "==/<path>" was brittle on Windows).
        env = _write_valid_env(test_env, str(test_git_repo))
        text = env.read_text().rstrip() + '\nTARGET_REPOS="   = /tmp/repo"\n'
        env.write_text(text)
        with pytest.raises(ConfigError, match="empty label"):
            load_config(env, test_env)

    def test_empty_path_fails(self, test_env, test_git_repo):
        env = _write_valid_env(test_env, str(test_git_repo))
        text = env.read_text().rstrip() + "\nTARGET_REPOS=frontend=\n"
        env.write_text(text)
        with pytest.raises(ConfigError, match="empty path"):
            load_config(env, test_env)

    def test_invalid_label_character_fails(self, test_env, test_git_repo):
        env = _write_valid_env(test_env, str(test_git_repo))
        text = env.read_text().rstrip() + (
            f"\nTARGET_REPOS=front end={test_git_repo}\n"
        )
        env.write_text(text)
        with pytest.raises(ConfigError, match="label.*invalid"):
            load_config(env, test_env)

    def test_duplicate_label_fails(self, test_env, test_git_repo, tmp_path):
        repo_b = _make_git_repo(tmp_path / "repo-b")
        env = _write_valid_env(test_env, str(test_git_repo))
        text = env.read_text().rstrip() + (
            f"\nTARGET_REPOS=frontend={test_git_repo},frontend={repo_b}\n"
        )
        env.write_text(text)
        with pytest.raises(ConfigError, match="duplicate"):
            load_config(env, test_env)

    def test_default_repo_not_in_registry_fails(self, test_env, test_git_repo):
        env = _write_valid_env(test_env, str(test_git_repo))
        text = env.read_text().rstrip() + (
            f"\nTARGET_REPOS=frontend={test_git_repo}\nDEFAULT_REPO=backend\n"
        )
        env.write_text(text)
        with pytest.raises(ConfigError, match="DEFAULT_REPO"):
            load_config(env, test_env)

    def test_default_repo_empty_when_registry_present_is_allowed(
        self, test_env, test_git_repo
    ):
        """Empty DEFAULT_REPO is allowed (the registry can exist without a default)."""
        env = _write_valid_env(test_env, str(test_git_repo))
        text = env.read_text().rstrip() + (
            f"\nTARGET_REPOS=frontend={test_git_repo}\n"
        )
        env.write_text(text)
        config = load_config(env, test_env)
        assert config.target_repos == {"frontend": str(test_git_repo)}
        assert config.default_repo == ""

    def test_empty_target_repos_returns_empty_registry(self, test_env, test_git_repo):
        env = _write_valid_env(test_env, str(test_git_repo))
        text = env.read_text().rstrip() + "\nTARGET_REPOS=\n"
        env.write_text(text)
        config = load_config(env, test_env)
        assert config.target_repos == {}
        assert config.default_repo == ""

    def test_default_repo_without_target_repos_fails(self, test_env, test_git_repo):
        env = _write_valid_env(test_env, str(test_git_repo))
        text = env.read_text().rstrip() + "\nDEFAULT_REPO=frontend\n"
        env.write_text(text)
        with pytest.raises(ConfigError, match="TARGET_REPOS is empty"):
            load_config(env, test_env)

class TestBaseBranchValidation:
    """SF-38: ``git_base_branch`` must exist in every registered repo."""

    def _make_repo_with_branch(self, path, branch_name):
        """Make a git repo and rename its initial branch to ``branch_name``."""
        path.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "init", "--quiet"], cwd=path, check=True)
        subprocess.run(["git", "config", "user.email", "t@t.com"], cwd=path, check=True)
        subprocess.run(["git", "config", "user.name", "t"], cwd=path, check=True)
        (path / ".gitkeep").touch()
        subprocess.run(["git", "add", "."], cwd=path, check=True)
        subprocess.run(["git", "commit", "-qm", "init"], cwd=path, check=True)
        # Rename whatever the default initial branch is to the target name.
        subprocess.run(
            ["git", "branch", "-M", branch_name],
            cwd=path, check=True,
        )
        return path

    def _make_repo_without_target_branch(self, path):
        """Make a git repo whose only branch is named ``other-branch``."""
        return self._make_repo_with_branch(path, "other-branch")

    def test_passes_when_branch_exists_in_every_repo(
        self, test_env, tmp_path,
    ):
        repo_a = self._make_repo_with_branch(tmp_path / "repo-a", "main")
        repo_b = self._make_repo_with_branch(tmp_path / "repo-b", "main")
        env = _write_valid_env(test_env, str(repo_a))
        env.write_text(
            env.read_text().rstrip() + (
                f"\nGIT_BASE_BRANCH=main"
                f"\nTARGET_REPOS=frontend={repo_a},backend={repo_b}\n"
            )
        )
        config = load_config(env, test_env)
        assert config.git_base_branch == "main"
        assert config.target_repos == {
            "frontend": str(repo_a),
            "backend": str(repo_b),
        }

    def test_fails_when_branch_missing_in_one_repo(
        self, test_env, tmp_path,
    ):
        repo_a = self._make_repo_with_branch(tmp_path / "repo-a", "main")
        repo_b = self._make_repo_without_target_branch(tmp_path / "repo-b")
        env = _write_valid_env(test_env, str(repo_a))
        env.write_text(
            env.read_text().rstrip() + (
                f"\nGIT_BASE_BRANCH=main"
                f"\nTARGET_REPOS=frontend={repo_a},backend={repo_b}\n"
            )
        )
        with pytest.raises(ConfigError, match="Base branch 'main'"):
            load_config(env, test_env)

    def test_error_lists_every_offending_repo(
        self, test_env, tmp_path,
    ):
        """The error must aggregate every failing repo, not stop at the first."""
        repo_a = self._make_repo_without_target_branch(tmp_path / "repo-a")
        repo_b = self._make_repo_without_target_branch(tmp_path / "repo-b")
        env = _write_valid_env(test_env, str(repo_a))
        env.write_text(
            env.read_text().rstrip() + (
                f"\nGIT_BASE_BRANCH=main"
                f"\nTARGET_REPOS=frontend={repo_a},backend={repo_b}\n"
            )
        )
        with pytest.raises(ConfigError) as excinfo:
            load_config(env, test_env)
        message = str(excinfo.value)
        assert "frontend" in message
        assert "backend" in message

    def test_single_repo_skips_base_branch_validation(
        self, test_env, test_git_repo,
    ):
        """When TARGET_REPOS is empty, the new validation must not run.

        ``test_git_repo`` may not have a ``main`` branch (the fixture's
        default branch can vary by git version), so this also documents
        that single-repo deployments aren't subject to the new check.
        """
        env = _write_valid_env(test_env, str(test_git_repo))
        text = env.read_text() + "\nGIT_BASE_BRANCH=does-not-exist\n"
        env.write_text(text)
        # Must NOT raise, even though the branch doesn't exist locally.
        config = load_config(env, test_env)
        assert config.git_base_branch == "does-not-exist"

    def test_branch_only_on_origin_passes(
        self, test_env, tmp_path,
    ):
        """``origin/<branch>`` is sufficient even if there's no local branch."""
        repo_a = self._make_repo_with_branch(tmp_path / "repo-a", "main")
        env = _write_valid_env(test_env, str(repo_a))
        env.write_text(
            env.read_text().rstrip() + (
                f"\nGIT_BASE_BRANCH=main-from-remote"
                f"\nTARGET_REPOS=frontend={repo_a}\n"
            )
        )
        # Mock subprocess.run for ``rev-parse`` so we can simulate the
        # case where the local branch is missing but origin/<branch>
        # resolves. We have to be careful not to break the other git
        # invocations that happen earlier in load_config.
        from sortafit import config as config_module
        real_run = subprocess.run

        def _fake_run(cmd, *args, **kwargs):
            # Only intercept ``rev-parse --verify`` calls to the registered
            # repo; let everything else pass through.
            if (
                len(cmd) >= 5
                and cmd[0] == "git"
                and cmd[1] == "-C"
                and cmd[3] == "rev-parse"
                and cmd[4] == "--verify"
            ):
                target = cmd[5] if len(cmd) > 5 else ""
                if target == "main-from-remote":
                    return MagicMock(returncode=1, stdout="", stderr="")
                if target == "origin/main-from-remote":
                    return MagicMock(returncode=0, stdout="abc123", stderr="")
            return real_run(cmd, *args, **kwargs)

        from unittest.mock import MagicMock
        with patch.object(config_module.subprocess, "run", side_effect=_fake_run):
            config = load_config(env, test_env)
        assert config.git_base_branch == "main-from-remote"


class TestQueueConfig:
    """Tests for the Pro card queue env-var parsing."""

    def test_defaults_when_unset(self, test_env, test_git_repo):
        _write_valid_env(test_env, str(test_git_repo))
        config = load_config(test_env / ".env", test_env)
        assert config.parallel_queue_enabled is False
        assert config.queue_priority_labels == [
            "priority", "urgent", "p0", "priority:high",
        ]
        assert config.queue_label_weight == 1000.0
        assert config.queue_priority_field_weight == 100.0
        assert config.queue_age_weight == 1.0
        assert config.queue_bounce_penalty == 50.0

    def test_parallel_queue_enabled_preserved(
        self, test_env, test_git_repo,
    ):
        env = _write_valid_env(test_env, str(test_git_repo))
        text = env.read_text().rstrip() + "\nPARALLEL_QUEUE_ENABLED=true\n"
        env.write_text(text)
        config = load_config(env, test_env)
        assert config.parallel_queue_enabled is True

    def test_queue_priority_labels_parsed(self, test_env, test_git_repo):
        env = _write_valid_env(test_env, str(test_git_repo))
        text = env.read_text().rstrip() + (
            "\nQUEUE_PRIORITY_LABELS=foo, bar ,baz\n"
        )
        env.write_text(text)
        config = load_config(env, test_env)
        assert config.queue_priority_labels == ["foo", "bar", "baz"]

    def test_queue_priority_labels_empty_disables_label_scoring(self, test_env, test_git_repo):
        env = _write_valid_env(test_env, str(test_git_repo))
        text = env.read_text().rstrip() + "\nQUEUE_PRIORITY_LABELS=\n"
        env.write_text(text)
        config = load_config(env, test_env)
        # Setting ``QUEUE_PRIORITY_LABELS=`` (empty value) is a deliberate
        # opt-out: an empty list disables the label-match signal entirely
        # rather than silently snapping back to defaults. Operators who
        # want defaults should remove the line, not set it empty.
        assert config.queue_priority_labels == []

    def test_queue_weight_overrides(self, test_env, test_git_repo):
        env = _write_valid_env(test_env, str(test_git_repo))
        text = env.read_text().rstrip() + (
            "\nQUEUE_LABEL_WEIGHT=2500"
            "\nQUEUE_PRIORITY_FIELD_WEIGHT=250"
            "\nQUEUE_AGE_WEIGHT=2.5"
            "\nQUEUE_BOUNCE_PENALTY=75\n"
        )
        env.write_text(text)
        config = load_config(env, test_env)
        assert config.queue_label_weight == 2500.0
        assert config.queue_priority_field_weight == 250.0
        assert config.queue_age_weight == 2.5
        assert config.queue_bounce_penalty == 75.0

    def test_queue_weight_invalid_falls_back_to_default(self, test_env, test_git_repo):
        env = _write_valid_env(test_env, str(test_git_repo))
        text = env.read_text().rstrip() + "\nQUEUE_LABEL_WEIGHT=not-a-number\n"
        env.write_text(text)
        config = load_config(env, test_env)
        assert config.queue_label_weight == 1000.0


class TestMaxConcurrentCards:
    def test_default_is_one(self, test_env, test_git_repo):
        _write_valid_env(test_env, str(test_git_repo))
        config = load_config(test_env / ".env", test_env)
        assert config.max_concurrent_cards == 1

    def test_parses_integer(self, test_env, test_git_repo):
        env = _write_valid_env(test_env, str(test_git_repo))
        text = env.read_text().rstrip() + "\nMAX_CONCURRENT_CARDS=4\n"
        env.write_text(text)
        config = load_config(env, test_env)
        assert config.max_concurrent_cards == 4

    def test_zero_coerced_to_one(self, test_env, test_git_repo):
        env = _write_valid_env(test_env, str(test_git_repo))
        text = env.read_text().rstrip() + "\nMAX_CONCURRENT_CARDS=0\n"
        env.write_text(text)
        config = load_config(env, test_env)
        assert config.max_concurrent_cards == 1

    def test_negative_coerced_to_one(self, test_env, test_git_repo):
        env = _write_valid_env(test_env, str(test_git_repo))
        text = env.read_text().rstrip() + "\nMAX_CONCURRENT_CARDS=-3\n"
        env.write_text(text)
        config = load_config(env, test_env)
        assert config.max_concurrent_cards == 1

    def test_non_numeric_falls_back_to_default(self, test_env, test_git_repo):
        env = _write_valid_env(test_env, str(test_git_repo))
        text = env.read_text().rstrip() + "\nMAX_CONCURRENT_CARDS=abc\n"
        env.write_text(text)
        config = load_config(env, test_env)
        assert config.max_concurrent_cards == 1

    def test_empty_value_falls_back_to_default(self, test_env, test_git_repo):
        env = _write_valid_env(test_env, str(test_git_repo))
        text = env.read_text().rstrip() + "\nMAX_CONCURRENT_CARDS=\n"
        env.write_text(text)
        config = load_config(env, test_env)
        assert config.max_concurrent_cards == 1

class TestParseApprovalGates:
    """Unit tests for ``_parse_approval_gates``."""

    def test_empty_returns_empty_dict(self):
        from sortafit.config import _parse_approval_gates
        assert _parse_approval_gates("") == {}
        assert _parse_approval_gates("   ") == {}

    def test_single_gate(self):
        from sortafit.config import _parse_approval_gates
        assert _parse_approval_gates("code:pre-pr") == {"code": ["pre-pr"]}

    def test_multiple_gates(self):
        from sortafit.config import _parse_approval_gates
        result = _parse_approval_gates("code:pre-pr,merge:pre-merge")
        assert result == {"code": ["pre-pr"], "merge": ["pre-merge"]}

    def test_whitespace_tolerated(self):
        from sortafit.config import _parse_approval_gates
        result = _parse_approval_gates("  code : pre-pr ,  merge:pre-merge  ")
        assert result == {"code": ["pre-pr"], "merge": ["pre-merge"]}

    def test_blank_segments_dropped(self):
        from sortafit.config import _parse_approval_gates
        assert _parse_approval_gates(",,code:pre-pr,,") == {"code": ["pre-pr"]}

    def test_malformed_pair_dropped_with_warning(self, capsys):
        from sortafit.config import _parse_approval_gates
        result = _parse_approval_gates("malformed,code:pre-pr")
        assert result == {"code": ["pre-pr"]}
        captured = capsys.readouterr()
        assert "malformed" in captured.err.lower() or "expected" in captured.err.lower()

    def test_unknown_runner_dropped(self, capsys):
        from sortafit.config import _parse_approval_gates
        result = _parse_approval_gates("ghost:pre-pr,code:pre-pr")
        assert result == {"code": ["pre-pr"]}
        captured = capsys.readouterr()
        assert "ghost" in captured.err

    def test_unknown_checkpoint_dropped(self, capsys):
        from sortafit.config import _parse_approval_gates
        result = _parse_approval_gates("code:post-merge,code:pre-pr")
        assert result == {"code": ["pre-pr"]}
        captured = capsys.readouterr()
        assert "post-merge" in captured.err

    def test_duplicate_checkpoint_deduplicated(self):
        from sortafit.config import _parse_approval_gates
        result = _parse_approval_gates("code:pre-pr,code:pre-pr")
        assert result == {"code": ["pre-pr"]}

    def test_empty_runner_or_checkpoint_dropped(self, capsys):
        from sortafit.config import _parse_approval_gates
        result = _parse_approval_gates(":pre-pr,code:")
        assert result == {}


class TestLoadApprovalGates:
    """Integration with ``load_config`` for ``APPROVAL_GATES``."""

    def test_default_empty(self, test_env, test_git_repo):
        env = _write_valid_env(test_env, str(test_git_repo))
        config = load_config(env, test_env)
        assert config.approval_gates == {}

    def test_gates_loaded(self, test_env, test_git_repo):
        env = _write_valid_env(test_env, str(test_git_repo))
        text = env.read_text().rstrip() + "\nAPPROVAL_GATES=code:pre-pr,merge:pre-merge\n"
        env.write_text(text)
        config = load_config(env, test_env)
        assert config.approval_gates == {
            "code": ["pre-pr"],
            "merge": ["pre-merge"],
        }

class TestTeamDashboardEnabledParsing:
    """SF-49 / TEAM-16: TEAM_DASHBOARD_ENABLED env parsing.

    Defaults to True.
    """

    def test_default_is_true(self, test_env, test_git_repo):
        _write_valid_env(test_env, str(test_git_repo))
        config = load_config(test_env / ".env", test_env)
        assert config.team_dashboard_enabled is True

    def test_explicit_true(self, test_env, test_git_repo):
        env = _write_valid_env(test_env, str(test_git_repo))
        env.write_text(env.read_text().rstrip() + "\nTEAM_DASHBOARD_ENABLED=true\n")
        config = load_config(env, test_env)
        assert config.team_dashboard_enabled is True

    def test_explicit_false(self, test_env, test_git_repo):
        env = _write_valid_env(test_env, str(test_git_repo))
        env.write_text(env.read_text().rstrip() + "\nTEAM_DASHBOARD_ENABLED=false\n")
        config = load_config(env, test_env)
        assert config.team_dashboard_enabled is False

class TestUserIdentityParsing:
    """SF-49 / TEAM-16: USER_DISPLAY_NAME and USER_EMAIL parse from .env.

    The local instance stamps these onto outgoing events so the cloud
    multi-user view can attribute activity to a person rather than a
    machine_id. Empty strings keep the existing
    "Unknown" bucket behavior on the cloud side.
    """

    def test_user_display_name_default_empty(self, test_env, test_git_repo):
        _write_valid_env(test_env, str(test_git_repo))
        config = load_config(test_env / ".env", test_env)
        assert config.user_display_name == ""

    def test_user_display_name_loaded_from_env(self, test_env, test_git_repo):
        env = _write_valid_env(test_env, str(test_git_repo))
        env.write_text(env.read_text().rstrip() + "\nUSER_DISPLAY_NAME=Test User\n")
        config = load_config(env, test_env)
        assert config.user_display_name == "Test User"

    def test_user_display_name_strips_whitespace(self, test_env, test_git_repo):
        env = _write_valid_env(test_env, str(test_git_repo))
        env.write_text(env.read_text().rstrip() + '\nUSER_DISPLAY_NAME="  Test User  "\n')
        config = load_config(env, test_env)
        assert config.user_display_name == "Test User"

    def test_user_email_default_empty(self, test_env, test_git_repo):
        _write_valid_env(test_env, str(test_git_repo))
        config = load_config(test_env / ".env", test_env)
        assert config.user_email == ""

    def test_user_email_loaded_from_env(self, test_env, test_git_repo):
        env = _write_valid_env(test_env, str(test_git_repo))
        env.write_text(env.read_text().rstrip() + "\nUSER_EMAIL=test@example.com\n")
        config = load_config(env, test_env)
        assert config.user_email == "test@example.com"


class TestNoLicenseGating:
    """Every feature is available without a license key: nothing is gated off."""

    def test_config_has_no_license_fields(self):
        cfg = Config()
        for attr in ("license", "license_key", "seat_stale_days", "pro_loaded",
                     "disabled_features", "priority_support_contact"):
            assert not hasattr(cfg, attr), attr

    def test_all_features_survive_load_without_license(self, test_env, test_git_repo):
        env = _write_valid_env(test_env, str(test_git_repo))
        env.write_text(env.read_text().rstrip() + (
            "\nDRY_RUN=true"
            "\nMAX_CONCURRENT_CARDS=3"
            "\nPARALLEL_QUEUE_ENABLED=true"
            "\nSLACK_WEBHOOK_URL=https://hooks.example.com/test-do-not-use"
            "\nTEAMS_WEBHOOK_URL=https://teams.example.com/test-do-not-use"
            "\nANTHROPIC_API_KEY=sk-ant-test-do-not-use"
            "\nAPPROVAL_GATES=code:pre-pr"
            f"\nTARGET_REPOS=primary={test_git_repo}\nDEFAULT_REPO=primary\n"
        ))
        config = load_config(env, test_env)
        assert config.dry_run is True
        assert config.max_concurrent_cards == 3
        assert config.parallel_queue_enabled is True
        assert config.slack_webhook_url
        assert config.teams_webhook_url
        assert config.anthropic_api_key == "sk-ant-test-do-not-use"
        assert config.approval_gates == {"code": ["pre-pr"]}
        assert list(config.target_repos) == ["primary"]
        assert config.prompt_versioning is True
        assert config.smart_retry is True
        assert config.conflict_prevention is True
        assert config.team_analytics_enabled is True

    def test_team_server_token_loaded(self, test_env, test_git_repo):
        env = _write_valid_env(test_env, str(test_git_repo))
        env.write_text(env.read_text().rstrip() + (
            "\nSORTA_TEAM_SERVER_URL=https://team.example.com"
            "\nSORTA_TEAM_SERVER_TOKEN=  test-token-do-not-use  \n"
        ))
        config = load_config(env, test_env)
        assert config.team_server_enabled is True
        assert config.team_server_token == "test-token-do-not-use"
