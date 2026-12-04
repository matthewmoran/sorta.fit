"""Unit tests for sortafit.cloud_config_sync — SF-52 / TEAM-19."""
from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest
import requests
import responses

from sortafit.cloud_config_sync import (
    _ALLOWED_KEYS,
    _MAX_PAYLOAD_BYTES,
    _PROMPT_CACHE_DIR,
    SyncResult,
    sync_team_config,
)
from sortafit.config import Config


COMPANION_HOST = "https://companion.example.com"
ENDPOINT = f"{COMPANION_HOST}/api/v1/team-config"
TOKEN = "team-companion-token-do-not-use"


def _make_config(tmp_path: Path, **overrides) -> Config:
    """Build a Config wired for the team-config sync tests.

    Defaults to the feature enabled, the companion URL/token populated,
    and an empty explicit_env_keys set so payload values are accepted.
    """
    cfg = Config(
        board_adapter="jira",
        board_domain="test.atlassian.net",
        board_project_key="TEST",
        target_repo=str(tmp_path),
        sorta_root=str(tmp_path),
        team_config_enabled=True,
        cloud_companion_url=COMPANION_HOST,
        cloud_companion_token=TOKEN,
        team_config_sync_timeout=5,
    )
    for key, value in overrides.items():
        setattr(cfg, key, value)
    return cfg


class TestEarlyReturn:
    def test_disabled_short_circuits(self, tmp_path):
        cfg = _make_config(tmp_path, team_config_enabled=False)
        with patch("sortafit.cloud_config_sync.requests.get") as mock_get:
            result = sync_team_config(cfg)
        assert result.ok is True
        assert result.reason == "disabled"
        mock_get.assert_not_called()

    def test_missing_url_short_circuits(self, tmp_path):
        cfg = _make_config(tmp_path, cloud_companion_url="")
        with patch("sortafit.cloud_config_sync.requests.get") as mock_get:
            result = sync_team_config(cfg)
        assert result.ok is True
        assert result.reason == "not_configured"
        mock_get.assert_not_called()

    def test_missing_token_short_circuits(self, tmp_path):
        cfg = _make_config(tmp_path, cloud_companion_token="")
        with patch("sortafit.cloud_config_sync.requests.get") as mock_get:
            result = sync_team_config(cfg)
        assert result.ok is True
        assert result.reason == "not_configured"
        mock_get.assert_not_called()


class TestSuccessfulSync:
    @responses.activate
    def test_overrides_allowed_field(self, tmp_path):
        responses.add(
            responses.GET, ENDPOINT,
            json={"max_cards_code": 7},
            status=200,
        )
        cfg = _make_config(tmp_path)
        result = sync_team_config(cfg)
        assert result.ok is True
        assert "max_cards_code" in result.overridden
        assert cfg.max_cards_code == 7

    @responses.activate
    def test_overrides_multiple_fields(self, tmp_path):
        responses.add(
            responses.GET, ENDPOINT,
            json={
                "runner_refine_from": "10001",
                "max_cards_code": 3,
                "merge_strategy": "squash",
            },
            status=200,
        )
        cfg = _make_config(tmp_path)
        sync_team_config(cfg)
        assert cfg.runner_refine_from == "10001"
        assert cfg.max_cards_code == 3
        assert cfg.merge_strategy == "squash"

    @responses.activate
    def test_runners_enabled_list_is_replaced(self, tmp_path):
        responses.add(
            responses.GET, ENDPOINT,
            json={"runners_enabled": ["refine", "review"]},
            status=200,
        )
        cfg = _make_config(tmp_path)
        cfg.runners_enabled = ["refine", "code", "merge"]
        sync_team_config(cfg)
        assert cfg.runners_enabled == ["refine", "review"]

    @responses.activate
    def test_runners_enabled_csv_string_is_split(self, tmp_path):
        responses.add(
            responses.GET, ENDPOINT,
            json={"runners_enabled": "refine,code,review"},
            status=200,
        )
        cfg = _make_config(tmp_path)
        sync_team_config(cfg)
        assert cfg.runners_enabled == ["refine", "code", "review"]

    @responses.activate
    def test_authorization_header_is_sent(self, tmp_path):
        responses.add(
            responses.GET, ENDPOINT,
            json={},
            status=200,
        )
        cfg = _make_config(tmp_path)
        sync_team_config(cfg)
        assert responses.calls[0].request.headers.get("Authorization") == f"Bearer {TOKEN}"

    @responses.activate
    def test_empty_payload_is_clean_no_op(self, tmp_path):
        responses.add(responses.GET, ENDPOINT, json={}, status=200)
        cfg = _make_config(tmp_path)
        original = cfg.max_cards_code
        result = sync_team_config(cfg)
        assert result.ok is True
        assert result.overridden == []
        assert cfg.max_cards_code == original


class TestLocalOverridesWin:
    @responses.activate
    def test_explicit_env_key_blocks_cloud_value(self, tmp_path):
        responses.add(
            responses.GET, ENDPOINT,
            json={"max_cards_code": 9, "merge_strategy": "rebase"},
            status=200,
        )
        cfg = _make_config(tmp_path)
        # Operator wrote MAX_CARDS_CODE in their .env explicitly.
        cfg.explicit_env_keys = frozenset({"MAX_CARDS_CODE"})
        cfg.max_cards_code = 2  # local explicit value
        result = sync_team_config(cfg)
        # Local wins for max_cards_code; merge_strategy still synced.
        assert cfg.max_cards_code == 2
        assert "max_cards_code" in result.skipped_locally
        assert cfg.merge_strategy == "rebase"
        assert "merge_strategy" in result.overridden


class TestWizardWrittenEnv:
    """A wizard-made ``.env`` must leave room for team defaults.

    The wizard writes ~50 keys on every save, many of them blank
    (``RUNNER_*_AGENT=``, ``DEPS_DONE_STATUSES=``, ``CLAUDE_AGENT=``). Blank
    means "use the default", so those must not count as local overrides, and
    settings the wizard has no field for (``MERGE_STRATEGY``, ``MAX_BOUNCES``)
    must not be pinned to their defaults.
    """

    @responses.activate
    def test_team_values_fill_blank_and_unset_wizard_keys(self, test_env, test_git_repo):
        from sortafit.config import load_config
        from sortafit.setup.server import _handle_save_config

        (test_env / ".env").write_text(
            "TEAM_CONFIG_ENABLED=true\n"
            f"CLOUD_COMPANION_URL={COMPANION_HOST}\n"
            f"CLOUD_COMPANION_TOKEN={TOKEN}\n",
            encoding="utf-8",
        )
        (test_env / "adapters" / "jira.config.sh").write_text("", encoding="utf-8")
        wizard_env = {
            "BOARD_ADAPTER": "jira",
            "BOARD_DOMAIN": "test.atlassian.net",
            "BOARD_API_TOKEN": "test-token-do-not-use",
            "BOARD_PROJECT_KEY": "TEST",
            "BOARD_EMAIL": "test@example.com",
            "TARGET_REPO": str(test_git_repo),
            "RUNNERS_ENABLED": "refine,code",
            "RUNNER_CODE_FROM": "10001",
            "RUNNER_CODE_AGENT": "",
            "CLAUDE_AGENT": "",
            "DEPS_DONE_STATUSES": "",
        }
        status, resp = _handle_save_config(
            {"adapter": "jira", "env": wizard_env, "adapterConfig": {}}, test_env,
        )
        assert status == 200, resp

        cfg = load_config(test_env / ".env", test_env)
        assert cfg.team_config_enabled is True

        responses.add(responses.GET, ENDPOINT, json={
            "merge_strategy": "squash",
            "max_bounces": 5,
            "runner_code_agent": "team-coder",
            "claude_agent": "team-agent",
            "deps_done_statuses": "10002",
            "runner_code_from": "99999",
        }, status=200)
        result = sync_team_config(cfg)

        assert result.ok is True
        assert set(result.overridden) == {
            "merge_strategy", "max_bounces", "runner_code_agent",
            "claude_agent", "deps_done_statuses",
        }
        assert result.skipped_locally == ["runner_code_from"]
        assert cfg.merge_strategy == "squash"
        assert cfg.max_bounces == 5
        assert cfg.runner_code_agent == "team-coder"
        assert cfg.runner_code_from == "10001"


class TestProtectedKeys:
    @responses.activate
    def test_board_credentials_never_synced(self, tmp_path):
        responses.add(
            responses.GET, ENDPOINT,
            json={
                "board_api_token": "leaked-token-do-not-use",
                "target_repo": "/leaked/path",
                "gh_app_id": "999",
                "team_server_token": "leaked-team-token-do-not-use",
                "cloud_companion_token": "leaked-companion-token-do-not-use",
                "max_cards_code": 4,
            },
            status=200,
        )
        cfg = _make_config(tmp_path)
        original_token = cfg.board_api_token = "local-token-do-not-use"
        original_repo = cfg.target_repo
        result = sync_team_config(cfg)
        assert cfg.board_api_token == original_token
        assert cfg.target_repo == original_repo
        # Allowed key still merged.
        assert cfg.max_cards_code == 4
        # Protected keys were rejected (not on the allowlist).
        assert cfg.cloud_companion_token == TOKEN
        assert cfg.team_server_token == ""
        for protected in ("board_api_token", "target_repo", "gh_app_id",
                          "team_server_token", "cloud_companion_token"):
            assert protected in result.rejected_keys

    def test_allowlist_excludes_secrets(self):
        """Belt-and-suspenders: the allowlist must not contain any
        protected attribute name."""
        protected = {
            "board_adapter", "board_domain", "board_project_key",
            "board_api_token", "board_email",
            "target_repo", "target_repos", "default_repo",
            "gh_app_id", "gh_app_installation_id",
            "gh_app_private_key_path", "gh_app_token",
            "anthropic_api_key",
            "team_config_enabled", "cloud_companion_url",
            "cloud_companion_token", "team_config_sync_timeout",
            "team_server_url", "team_server_token", "team_server_enabled",
            "team_server_port",
            "machine_id", "sorta_root",
        }
        assert _ALLOWED_KEYS.isdisjoint(protected)


class TestFailureModes:
    @responses.activate
    def test_non_200_logs_warning_and_leaves_config(self, tmp_path, capsys):
        responses.add(responses.GET, ENDPOINT, json={"detail": "no"}, status=503)
        cfg = _make_config(tmp_path)
        original = cfg.max_cards_code
        result = sync_team_config(cfg)
        assert result.ok is False
        assert "HTTP 503" in result.reason
        assert cfg.max_cards_code == original
        err = capsys.readouterr().err
        assert "Team config sync failed" in err

    @responses.activate
    def test_html_response_rejected(self, tmp_path):
        responses.add(
            responses.GET, ENDPOINT,
            body="<html><body>oops</body></html>",
            status=200,
            content_type="text/html",
        )
        cfg = _make_config(tmp_path)
        result = sync_team_config(cfg)
        assert result.ok is False
        assert "HTML" in result.reason

    @responses.activate
    def test_malformed_json_rejected(self, tmp_path):
        responses.add(
            responses.GET, ENDPOINT,
            body="{not json",
            status=200,
            content_type="application/json",
        )
        cfg = _make_config(tmp_path)
        result = sync_team_config(cfg)
        assert result.ok is False
        assert "malformed JSON" in result.reason or "JSON" in result.reason

    def test_timeout_handled(self, tmp_path):
        cfg = _make_config(tmp_path)
        with patch(
            "sortafit.cloud_config_sync.requests.get",
            side_effect=requests.Timeout("read timeout"),
        ):
            result = sync_team_config(cfg)
        assert result.ok is False
        assert "network" in result.reason

    def test_connection_error_handled(self, tmp_path):
        cfg = _make_config(tmp_path)
        with patch(
            "sortafit.cloud_config_sync.requests.get",
            side_effect=requests.ConnectionError("refused"),
        ):
            result = sync_team_config(cfg)
        assert result.ok is False
        assert "network" in result.reason

    @responses.activate
    def test_non_object_json_rejected(self, tmp_path):
        responses.add(responses.GET, ENDPOINT, json=[1, 2, 3], status=200)
        cfg = _make_config(tmp_path)
        result = sync_team_config(cfg)
        assert result.ok is False
        assert "JSON object" in result.reason

    @responses.activate
    def test_oversized_payload_rejected(self, tmp_path):
        big = "x" * (_MAX_PAYLOAD_BYTES + 100)
        responses.add(
            responses.GET, ENDPOINT,
            json={"merge_strategy": big},
            status=200,
        )
        cfg = _make_config(tmp_path)
        result = sync_team_config(cfg)
        assert result.ok is False
        assert "too large" in result.reason


class TestUnknownKeys:
    @responses.activate
    def test_unknown_keys_are_recorded_not_errors(self, tmp_path):
        responses.add(
            responses.GET, ENDPOINT,
            json={"made_up_field": 1, "also_invented": "x", "max_cards_code": 5},
            status=200,
        )
        cfg = _make_config(tmp_path)
        result = sync_team_config(cfg)
        assert result.ok is True
        assert "made_up_field" in result.rejected_keys
        assert "also_invented" in result.rejected_keys
        assert cfg.max_cards_code == 5

    @responses.activate
    def test_type_mismatch_skipped(self, tmp_path):
        responses.add(
            responses.GET, ENDPOINT,
            json={"max_cards_code": "not-an-int"},
            status=200,
        )
        cfg = _make_config(tmp_path)
        original = cfg.max_cards_code
        result = sync_team_config(cfg)
        assert "max_cards_code" in result.rejected_keys
        assert cfg.max_cards_code == original


class TestClaudeTimeoutMinutes:
    """``claude_timeout_minutes`` (CLAUDE_TIMEOUT_MINUTES; 0 = no limit) can
    be set team-wide, with the same validation as ``.env``."""

    def test_is_allowlisted(self):
        assert "claude_timeout_minutes" in _ALLOWED_KEYS

    @responses.activate
    @pytest.mark.parametrize("raw, expected", [(90, 90), ("45", 45), (0, 0)])
    def test_synced_and_coerced_to_int(self, tmp_path, raw, expected):
        responses.add(responses.GET, ENDPOINT,
                      json={"claude_timeout_minutes": raw}, status=200)
        cfg = _make_config(tmp_path)
        result = sync_team_config(cfg)
        assert "claude_timeout_minutes" in result.overridden
        assert cfg.claude_timeout_minutes == expected

    @responses.activate
    @pytest.mark.parametrize("raw", [-5, "-1", True, "soon", 1.5])
    def test_invalid_values_rejected(self, tmp_path, raw):
        responses.add(responses.GET, ENDPOINT,
                      json={"claude_timeout_minutes": raw}, status=200)
        cfg = _make_config(tmp_path)
        original = cfg.claude_timeout_minutes
        result = sync_team_config(cfg)
        assert "claude_timeout_minutes" in result.rejected_keys
        assert cfg.claude_timeout_minutes == original


class TestIntMinimumsMatchEnvValidation:
    """``load_config`` rejects negative counts/intervals in ``.env``; a team
    config must not be able to push values ``.env`` would refuse."""

    @responses.activate
    @pytest.mark.parametrize("key", ["max_cards_code", "poll_interval_idle",
                                     "max_bounces", "max_skip_retries"])
    def test_negative_rejected(self, tmp_path, key):
        responses.add(responses.GET, ENDPOINT, json={key: -1}, status=200)
        cfg = _make_config(tmp_path)
        original = getattr(cfg, key)
        result = sync_team_config(cfg)
        assert key in result.rejected_keys
        assert getattr(cfg, key) == original

    @responses.activate
    def test_review_max_diff_chars_must_be_positive(self, tmp_path):
        responses.add(responses.GET, ENDPOINT,
                      json={"review_max_diff_chars": 0}, status=200)
        cfg = _make_config(tmp_path)
        result = sync_team_config(cfg)
        assert "review_max_diff_chars" in result.rejected_keys


class TestPromptCache:
    @responses.activate
    def test_prompts_written_to_cache(self, tmp_path):
        responses.add(
            responses.GET, ENDPOINT,
            json={"prompts": {"refine.md": "team refine prompt"}},
            status=200,
        )
        cfg = _make_config(tmp_path)
        result = sync_team_config(cfg)
        assert result.ok is True
        assert result.prompts_written == 1
        cached = tmp_path / _PROMPT_CACHE_DIR / "refine.md"
        assert cached.exists()
        assert cached.read_text(encoding="utf-8") == "team refine prompt"

    @responses.activate
    def test_stale_prompts_removed(self, tmp_path):
        cache_dir = tmp_path / _PROMPT_CACHE_DIR
        cache_dir.mkdir(parents=True)
        stale = cache_dir / "old.md"
        stale.write_text("stale", encoding="utf-8")
        responses.add(
            responses.GET, ENDPOINT,
            json={"prompts": {"refine.md": "fresh"}},
            status=200,
        )
        cfg = _make_config(tmp_path)
        sync_team_config(cfg)
        assert (cache_dir / "refine.md").exists()
        assert not stale.exists()

    @responses.activate
    def test_unsafe_filename_rejected(self, tmp_path):
        responses.add(
            responses.GET, ENDPOINT,
            json={"prompts": {"../escape.md": "x", "ok.md": "ok"}},
            status=200,
        )
        cfg = _make_config(tmp_path)
        result = sync_team_config(cfg)
        cache_dir = tmp_path / _PROMPT_CACHE_DIR
        assert (cache_dir / "ok.md").exists()
        # The traversal attempt must not have written outside the cache.
        assert not (tmp_path.parent / "escape.md").exists()
        assert result.prompts_written == 1

    @responses.activate
    def test_empty_prompts_block_clears_cache(self, tmp_path):
        cache_dir = tmp_path / _PROMPT_CACHE_DIR
        cache_dir.mkdir(parents=True)
        (cache_dir / "stale.md").write_text("stale", encoding="utf-8")
        responses.add(responses.GET, ENDPOINT, json={"prompts": {}}, status=200)
        cfg = _make_config(tmp_path)
        sync_team_config(cfg)
        assert not (cache_dir / "stale.md").exists()


class TestUrlNormalization:
    @responses.activate
    def test_trailing_slash_handled(self, tmp_path):
        responses.add(responses.GET, ENDPOINT, json={}, status=200)
        cfg = _make_config(tmp_path, cloud_companion_url=f"{COMPANION_HOST}/")
        result = sync_team_config(cfg)
        assert result.ok is True

    @responses.activate
    def test_missing_scheme_gets_https(self, tmp_path):
        responses.add(
            responses.GET,
            "https://companion.example.com/api/v1/team-config",
            json={},
            status=200,
        )
        cfg = _make_config(tmp_path, cloud_companion_url="companion.example.com")
        result = sync_team_config(cfg)
        assert result.ok is True


class TestEvents:
    @responses.activate
    def test_started_and_completed_events(self, tmp_path):
        responses.add(
            responses.GET, ENDPOINT,
            json={"max_cards_code": 5},
            status=200,
        )
        cfg = _make_config(tmp_path)
        sync_team_config(cfg)
        events_path = tmp_path / ".sorta" / "events.jsonl"
        assert events_path.exists()
        lines = [json.loads(line) for line in events_path.read_text().splitlines()]
        types = [entry["event"] for entry in lines]
        assert "team_config_sync_started" in types
        assert "team_config_sync_completed" in types

    @responses.activate
    def test_failed_event_on_http_error(self, tmp_path):
        responses.add(responses.GET, ENDPOINT, json={"err": "x"}, status=500)
        cfg = _make_config(tmp_path)
        sync_team_config(cfg)
        events_path = tmp_path / ".sorta" / "events.jsonl"
        lines = [json.loads(line) for line in events_path.read_text().splitlines()]
        types = [entry["event"] for entry in lines]
        assert "team_config_sync_failed" in types

    @responses.activate
    def test_completed_event_includes_counts(self, tmp_path):
        responses.add(
            responses.GET, ENDPOINT,
            json={
                "max_cards_code": 6,
                "merge_strategy": "squash",
                "made_up": "x",
            },
            status=200,
        )
        cfg = _make_config(tmp_path)
        sync_team_config(cfg)
        events_path = tmp_path / ".sorta" / "events.jsonl"
        lines = [json.loads(line) for line in events_path.read_text().splitlines()]
        completed = [entry for entry in lines if entry["event"] == "team_config_sync_completed"]
        assert completed
        data = completed[0]["data"]
        assert data["overridden_count"] == "2"
        assert data["rejected_keys_count"] == "1"


class TestSyncResultDataclass:
    def test_default_lists_independent(self):
        a = SyncResult()
        b = SyncResult()
        a.overridden.append("x")
        assert b.overridden == []


class TestNoOpWhenDisabled:
    def test_no_http_when_team_config_enabled_false(self, tmp_path):
        # Even when URL/token are set, team_config_enabled=False must
        # skip the HTTP call.
        cfg = _make_config(tmp_path)
        cfg.team_config_enabled = False
        with patch("sortafit.cloud_config_sync.requests.get") as mock_get:
            result = sync_team_config(cfg)
        assert result.ok is True
        mock_get.assert_not_called()


class TestRevertsRemovedKeys:
    """Keys the server stops sending must return to their pre-sync
    (baseline) value -- config is loaded once at startup, so without a
    revert a removed team setting would stick for the life of the process."""

    @responses.activate
    def test_key_removed_from_payload_reverts_to_baseline(self, tmp_path):
        responses.add(responses.GET, ENDPOINT, json={"max_cards_code": 7}, status=200)
        responses.add(responses.GET, ENDPOINT, json={}, status=200)
        cfg = _make_config(tmp_path, max_cards_code=2)

        sync_team_config(cfg)
        assert cfg.max_cards_code == 7

        result = sync_team_config(cfg)
        assert result.ok is True
        assert cfg.max_cards_code == 2
        assert result.reverted == ["max_cards_code"]

    @responses.activate
    def test_baseline_is_the_pre_sync_value_not_the_last_synced_one(self, tmp_path):
        responses.add(responses.GET, ENDPOINT, json={"max_cards_code": 7}, status=200)
        responses.add(responses.GET, ENDPOINT, json={"max_cards_code": 9}, status=200)
        responses.add(responses.GET, ENDPOINT, json={"merge_strategy": "squash"}, status=200)
        cfg = _make_config(tmp_path, max_cards_code=2)

        sync_team_config(cfg)
        sync_team_config(cfg)
        assert cfg.max_cards_code == 9
        result = sync_team_config(cfg)
        assert cfg.max_cards_code == 2
        assert cfg.merge_strategy == "squash"
        assert result.reverted == ["max_cards_code"]
        assert result.overridden == ["merge_strategy"]

    @responses.activate
    def test_list_value_restored(self, tmp_path):
        responses.add(
            responses.GET, ENDPOINT,
            json={"runners_enabled": ["refine"]}, status=200,
        )
        responses.add(responses.GET, ENDPOINT, json={}, status=200)
        cfg = _make_config(tmp_path)
        cfg.runners_enabled = ["refine", "code", "merge"]

        sync_team_config(cfg)
        assert cfg.runners_enabled == ["refine"]
        sync_team_config(cfg)
        assert cfg.runners_enabled == ["refine", "code", "merge"]

    @responses.activate
    def test_re_added_key_applies_again_after_revert(self, tmp_path):
        responses.add(responses.GET, ENDPOINT, json={"max_cards_code": 7}, status=200)
        responses.add(responses.GET, ENDPOINT, json={}, status=200)
        responses.add(responses.GET, ENDPOINT, json={"max_cards_code": 5}, status=200)
        responses.add(responses.GET, ENDPOINT, json={}, status=200)
        cfg = _make_config(tmp_path, max_cards_code=2)

        for expected in (7, 2, 5, 2):
            sync_team_config(cfg)
            assert cfg.max_cards_code == expected

    @responses.activate
    def test_failed_sync_keeps_previously_synced_values(self, tmp_path):
        responses.add(responses.GET, ENDPOINT, json={"max_cards_code": 7}, status=200)
        responses.add(responses.GET, ENDPOINT, status=503)
        cfg = _make_config(tmp_path, max_cards_code=2)

        sync_team_config(cfg)
        result = sync_team_config(cfg)
        assert result.ok is False
        assert cfg.max_cards_code == 7

    @responses.activate
    def test_key_that_now_fails_coercion_reverts(self, tmp_path):
        responses.add(responses.GET, ENDPOINT, json={"max_cards_code": 7}, status=200)
        responses.add(
            responses.GET, ENDPOINT, json={"max_cards_code": "lots"}, status=200,
        )
        cfg = _make_config(tmp_path, max_cards_code=2)

        sync_team_config(cfg)
        result = sync_team_config(cfg)
        assert cfg.max_cards_code == 2
        assert "max_cards_code" in result.rejected_keys
        assert result.reverted == ["max_cards_code"]

    @responses.activate
    def test_completed_event_includes_reverted_count(self, tmp_path):
        responses.add(responses.GET, ENDPOINT, json={"max_cards_code": 7}, status=200)
        responses.add(responses.GET, ENDPOINT, json={}, status=200)
        cfg = _make_config(tmp_path, max_cards_code=2)
        sync_team_config(cfg)
        sync_team_config(cfg)

        events_path = tmp_path / ".sorta" / "events.jsonl"
        lines = [json.loads(line) for line in events_path.read_text().splitlines()]
        completed = [e for e in lines if e["event"] == "team_config_sync_completed"]
        assert completed[0]["data"]["reverted_count"] == "0"
        assert completed[-1]["data"]["reverted_count"] == "1"

    @responses.activate
    def test_baseline_is_per_config_instance(self, tmp_path):
        responses.add(responses.GET, ENDPOINT, json={"max_cards_code": 7}, status=200)
        responses.add(responses.GET, ENDPOINT, json={}, status=200)
        first = _make_config(tmp_path, max_cards_code=2)
        second = _make_config(tmp_path, max_cards_code=4)

        sync_team_config(first)
        result = sync_team_config(second)
        assert result.reverted == []
        assert second.max_cards_code == 4
        assert first.max_cards_code == 7


class TestInactiveSyncClearsPromptCache:
    """Config loads once at startup, so turning sync off means restarting
    with TEAM_CONFIG_ENABLED=false. Cached team prompts would otherwise
    keep overriding the bundled prompts forever after."""

    def _seed_cache(self, tmp_path):
        cache_dir = tmp_path / _PROMPT_CACHE_DIR
        cache_dir.mkdir(parents=True)
        cached = cache_dir / "refine.md"
        cached.write_text("old team prompt", encoding="utf-8")
        return cached

    def test_disabled_removes_cached_team_prompts(self, tmp_path):
        cached = self._seed_cache(tmp_path)
        cfg = _make_config(tmp_path, team_config_enabled=False)
        with patch("sortafit.cloud_config_sync.requests.get") as mock_get:
            result = sync_team_config(cfg)
        assert result.reason == "disabled"
        mock_get.assert_not_called()
        assert not cached.exists()

    def test_not_configured_removes_cached_team_prompts(self, tmp_path):
        cached = self._seed_cache(tmp_path)
        cfg = _make_config(tmp_path, cloud_companion_token="")
        result = sync_team_config(cfg)
        assert result.reason == "not_configured"
        assert not cached.exists()

    def test_disabled_without_cache_dir_is_noop(self, tmp_path):
        cfg = _make_config(tmp_path, team_config_enabled=False)
        result = sync_team_config(cfg)
        assert result.ok is True
        assert not (tmp_path / _PROMPT_CACHE_DIR).exists()

    @responses.activate
    def test_failed_sync_keeps_cached_prompts(self, tmp_path):
        cached = self._seed_cache(tmp_path)
        responses.add(responses.GET, ENDPOINT, status=503)
        cfg = _make_config(tmp_path)
        result = sync_team_config(cfg)
        assert result.ok is False
        assert cached.exists()
