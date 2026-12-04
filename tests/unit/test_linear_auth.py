"""Tests for sortafit.adapters.linear_auth -- the Linear Authorization header."""
from sortafit.adapters.linear_auth import linear_auth_header


class TestLinearAuthHeader:
    def test_personal_api_key_is_sent_without_bearer(self):
        # Linear rejects a personal API key sent as a Bearer token.
        assert linear_auth_header("lin_api_test-key-do-not-use") == "lin_api_test-key-do-not-use"

    def test_oauth_token_uses_bearer(self):
        assert (
            linear_auth_header("lin_oauth_test-token-do-not-use")
            == "Bearer lin_oauth_test-token-do-not-use"
        )

    def test_unrecognized_token_keeps_bearer(self):
        assert linear_auth_header("test-token-do-not-use") == "Bearer test-token-do-not-use"

    def test_surrounding_whitespace_is_ignored(self):
        assert linear_auth_header("  lin_api_test-key  ") == "lin_api_test-key"

    def test_pasted_bearer_prefix_is_normalized(self):
        assert linear_auth_header("Bearer lin_api_test-key") == "lin_api_test-key"
        assert linear_auth_header("bearer lin_oauth_test-token") == "Bearer lin_oauth_test-token"
