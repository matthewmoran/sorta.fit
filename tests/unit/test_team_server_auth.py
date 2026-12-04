"""Unit tests for sortafit.team_server.auth — shared-token bearer authentication."""
import hashlib

import pytest

from sortafit.team_server import auth as auth_module
from sortafit.team_server.auth import (
    DEFAULT_TEAM_ID,
    authenticate,
    extract_bearer,
    load_tokens,
    parse_tokens,
)


CORE_TOKEN = "test-token-core-do-not-use"
MOBILE_TOKEN = "test-token-mobile-do-not-use"
TOKENS = {"core": CORE_TOKEN, "mobile": MOBILE_TOKEN}


def _bearer(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


class TestExtractBearer:
    def test_missing_header_returns_none(self):
        assert extract_bearer({}) is None

    def test_empty_value_returns_none(self):
        assert extract_bearer({"Authorization": ""}) is None

    def test_no_bearer_scheme_returns_none(self):
        assert extract_bearer({"Authorization": "Basic abc123"}) is None

    def test_bearer_with_no_token_returns_none(self):
        assert extract_bearer({"Authorization": "Bearer "}) is None

    def test_extracts_token_case_insensitive(self):
        assert extract_bearer({"authorization": "bearer abc.def.ghi"}) == "abc.def.ghi"
        assert extract_bearer({"Authorization": "Bearer abc.def.ghi"}) == "abc.def.ghi"
        assert extract_bearer({"Authorization": "BEARER abc.def.ghi"}) == "abc.def.ghi"


class TestAuthenticate:
    def test_valid_token_returns_200_and_team_id(self):
        status, team_id = authenticate(_bearer(CORE_TOKEN), TOKENS)
        assert status == 200
        assert team_id == "core"

    def test_second_team_token_maps_to_its_team(self):
        status, team_id = authenticate(_bearer(MOBILE_TOKEN), TOKENS)
        assert status == 200
        assert team_id == "mobile"

    def test_wrong_token_returns_401(self):
        status, team_id = authenticate(_bearer("wrong-token-do-not-use"), TOKENS)
        assert status == 401
        assert team_id is None

    def test_token_prefix_is_not_accepted(self):
        status, team_id = authenticate(_bearer(CORE_TOKEN[:-1]), TOKENS)
        assert status == 401
        assert team_id is None

    def test_missing_header_returns_401(self):
        status, team_id = authenticate({}, TOKENS)
        assert status == 401
        assert team_id is None

    def test_malformed_bearer_returns_401(self):
        status, team_id = authenticate({"Authorization": "NotBearer abc"}, TOKENS)
        assert status == 401
        assert team_id is None

    def test_team_id_is_not_a_valid_token(self):
        """Presenting a team id instead of its token must not authenticate."""
        status, team_id = authenticate(_bearer("core"), TOKENS)
        assert status == 401
        assert team_id is None

    def test_no_configured_tokens_fails_closed(self):
        status, team_id = authenticate(_bearer(CORE_TOKEN), {})
        assert status == 401
        assert team_id is None

    def test_none_token_map_fails_closed(self):
        status, team_id = authenticate(_bearer(CORE_TOKEN), None)
        assert status == 401
        assert team_id is None

    def test_non_ascii_token_returns_401_without_raising(self):
        status, team_id = authenticate(_bearer("töken"), TOKENS)
        assert status == 401
        assert team_id is None

    def test_compares_every_configured_token(self, monkeypatch):
        """No short-circuit on first match: every token is compared so the
        response time doesn't reveal which position matched."""
        compared = []
        real = auth_module.secrets.compare_digest

        def recording(a, b):
            compared.append(b)
            return real(a, b)

        monkeypatch.setattr(auth_module.secrets, "compare_digest", recording)
        tokens = {"a": "test-token-a", "b": "test-token-b", "c": "test-token-c"}
        status, team_id = authenticate(_bearer("test-token-a"), tokens)
        assert status == 200
        assert team_id == "a"
        # The matching token is first; the later ones must still be compared.
        for token in tokens.values():
            digest = hashlib.sha256(token.encode("utf-8")).digest()
            assert compared.count(digest) == 1


class TestParseTokens:
    def test_single_pair(self):
        assert parse_tokens("core:abc123") == {"core": "abc123"}

    def test_multiple_pairs(self):
        assert parse_tokens("core:abc123,mobile:def456") == {
            "core": "abc123",
            "mobile": "def456",
        }

    def test_whitespace_and_empty_entries_ignored(self):
        assert parse_tokens(" core : abc123 , ,mobile:def456, ") == {
            "core": "abc123",
            "mobile": "def456",
        }

    def test_empty_spec_returns_empty_map(self):
        assert parse_tokens("") == {}
        assert parse_tokens("  ,  ") == {}

    def test_token_may_contain_colon(self):
        assert parse_tokens("core:abc:def") == {"core": "abc:def"}

    def test_missing_separator_rejected(self):
        with pytest.raises(ValueError):
            parse_tokens("justatoken")

    def test_empty_team_id_rejected(self):
        with pytest.raises(ValueError):
            parse_tokens(":abc123")

    def test_empty_token_rejected(self):
        with pytest.raises(ValueError):
            parse_tokens("core:")

    def test_invalid_team_id_characters_rejected(self):
        with pytest.raises(ValueError):
            parse_tokens("core team:abc123")

    def test_duplicate_team_id_rejected(self):
        with pytest.raises(ValueError):
            parse_tokens("core:abc123,core:def456")

    def test_duplicate_token_rejected(self):
        """The same token for two teams would make scoping ambiguous."""
        with pytest.raises(ValueError):
            parse_tokens("core:abc123,mobile:abc123")

    def test_error_message_never_echoes_token(self):
        secret = "super-secret-token-do-not-use"
        with pytest.raises(ValueError) as excinfo:
            parse_tokens(f"core:{secret},mobile:{secret}")
        assert secret not in str(excinfo.value)
        with pytest.raises(ValueError) as excinfo:
            parse_tokens(secret)
        assert secret not in str(excinfo.value)


class TestLoadTokens:
    def test_nothing_configured_returns_empty(self):
        assert load_tokens(None, {}) == {}

    def test_multi_team_env(self):
        env = {"TEAM_SERVER_TOKENS": "core:abc123,mobile:def456"}
        assert load_tokens(None, env) == {"core": "abc123", "mobile": "def456"}

    def test_single_token_env_maps_to_default_team(self):
        env = {"TEAM_SERVER_TOKEN": "abc123"}
        assert load_tokens(None, env) == {DEFAULT_TEAM_ID: "abc123"}
        assert DEFAULT_TEAM_ID == "default"

    def test_single_token_env_is_stripped(self):
        assert load_tokens(None, {"TEAM_SERVER_TOKEN": "  abc123  "}) == {
            "default": "abc123"
        }

    def test_blank_single_token_ignored(self):
        assert load_tokens(None, {"TEAM_SERVER_TOKEN": "   "}) == {}

    def test_both_env_vars_are_merged(self):
        env = {
            "TEAM_SERVER_TOKENS": "core:abc123",
            "TEAM_SERVER_TOKEN": "def456",
        }
        assert load_tokens(None, env) == {"core": "abc123", "default": "def456"}

    def test_both_env_vars_defining_default_rejected(self):
        env = {
            "TEAM_SERVER_TOKENS": "default:abc123",
            "TEAM_SERVER_TOKEN": "def456",
        }
        with pytest.raises(ValueError):
            load_tokens(None, env)

    def test_single_token_reusing_multi_team_token_rejected(self):
        env = {
            "TEAM_SERVER_TOKENS": "core:abc123",
            "TEAM_SERVER_TOKEN": "abc123",
        }
        with pytest.raises(ValueError):
            load_tokens(None, env)

    def test_cli_spec_overrides_env(self):
        env = {
            "TEAM_SERVER_TOKENS": "core:abc123",
            "TEAM_SERVER_TOKEN": "def456",
        }
        assert load_tokens("cli:ghi789", env) == {"cli": "ghi789"}

    def test_malformed_env_raises(self):
        with pytest.raises(ValueError):
            load_tokens(None, {"TEAM_SERVER_TOKENS": "no-separator"})
