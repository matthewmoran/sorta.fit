"""Unit tests for sortafit.byok — Anthropic API key validator."""
from __future__ import annotations

import pytest
import responses

import json

import requests

from sortafit.byok import (
    ANTHROPIC_API_HOST,
    DEFAULT_VALIDATION_MODEL,
    KEY_INVALID,
    KEY_UNVERIFIED,
    KEY_VALID,
    check_anthropic_key,
    validate_anthropic_key,
)

TEST_KEY = "sk-ant-test-do-not-use"
ENDPOINT = f"{ANTHROPIC_API_HOST}/v1/messages"


class TestCheckAnthropicKeyTriState:
    """Only a definite 401/403 is ``invalid``; transient trouble is ``unverified``."""

    @responses.activate
    def test_200_is_valid(self):
        responses.add(responses.POST, ENDPOINT, json={"id": "msg_1"}, status=200)
        status, message = check_anthropic_key(TEST_KEY)
        assert status == KEY_VALID
        assert message == "ok"

    @pytest.mark.parametrize("code", [401, 403])
    @responses.activate
    def test_auth_errors_are_invalid(self, code):
        responses.add(responses.POST, ENDPOINT, json={"error": {}}, status=code)
        status, message = check_anthropic_key(TEST_KEY)
        assert status == KEY_INVALID
        assert str(code) in message
        assert TEST_KEY not in message

    @pytest.mark.parametrize("code", [429, 500, 502, 503, 529])
    @responses.activate
    def test_transient_http_errors_are_unverified(self, code):
        responses.add(responses.POST, ENDPOINT, json={"error": {}}, status=code)
        status, message = check_anthropic_key(TEST_KEY)
        assert status == KEY_UNVERIFIED
        assert str(code) in message
        assert TEST_KEY not in message

    @responses.activate
    def test_connection_error_is_unverified(self):
        status, message = check_anthropic_key(TEST_KEY)
        assert status == KEY_UNVERIFIED
        assert "Could not reach" in message

    @responses.activate
    def test_timeout_is_unverified(self):
        responses.add(responses.POST, ENDPOINT, body=requests.exceptions.ReadTimeout())
        status, message = check_anthropic_key(TEST_KEY)
        assert status == KEY_UNVERIFIED
        assert "timed out" in message

    def test_empty_key_is_invalid(self):
        status, _ = check_anthropic_key("  ")
        assert status == KEY_INVALID

    @responses.activate
    def test_model_alias_error_is_valid(self):
        responses.add(
            responses.POST, ENDPOINT,
            json={"type": "error", "error": {"type": "not_found_error",
                                             "message": "model: x not found"}},
            status=404,
        )
        status, _ = check_anthropic_key(TEST_KEY)
        assert status == KEY_VALID


class TestValidationModel:
    def test_default_model_is_current(self):
        assert DEFAULT_VALIDATION_MODEL == "claude-haiku-4-5"
        assert "3-5" not in DEFAULT_VALIDATION_MODEL

    @responses.activate
    def test_default_model_sent(self, monkeypatch):
        monkeypatch.delenv("ANTHROPIC_VALIDATION_MODEL", raising=False)
        captured = {}

        def _capture(request):
            captured["body"] = json.loads(request.body)
            return (200, {}, '{"id":"msg_1"}')

        responses.add_callback(responses.POST, ENDPOINT, callback=_capture)
        check_anthropic_key(TEST_KEY)
        assert captured["body"]["model"] == "claude-haiku-4-5"
        assert captured["body"]["max_tokens"] == 1

    @responses.activate
    def test_model_argument_from_dotenv_wins_over_process_env(self, monkeypatch):
        """``.env`` values never reach os.environ, so config passes the model in."""
        monkeypatch.setenv("ANTHROPIC_VALIDATION_MODEL", "from-process-env")
        captured = {}

        def _capture(request):
            captured["body"] = json.loads(request.body)
            return (200, {}, '{"id":"msg_1"}')

        responses.add_callback(responses.POST, ENDPOINT, callback=_capture)
        validate_anthropic_key(TEST_KEY, model="from-dotenv")
        assert captured["body"]["model"] == "from-dotenv"

    @responses.activate
    def test_blank_model_argument_falls_back(self, monkeypatch):
        monkeypatch.delenv("ANTHROPIC_VALIDATION_MODEL", raising=False)
        captured = {}

        def _capture(request):
            captured["body"] = json.loads(request.body)
            return (200, {}, '{"id":"msg_1"}')

        responses.add_callback(responses.POST, ENDPOINT, callback=_capture)
        check_anthropic_key(TEST_KEY, model="  ")
        assert captured["body"]["model"] == DEFAULT_VALIDATION_MODEL


class TestValidateAnthropicKey:
    @responses.activate
    def test_success_returns_ok(self):
        responses.add(
            responses.POST, ENDPOINT,
            json={"id": "msg_1", "content": [{"type": "text", "text": "ok"}]},
            status=200,
        )
        ok, message = validate_anthropic_key(TEST_KEY)
        assert ok is True
        assert message == "ok"

    @responses.activate
    def test_401_invalid_key(self):
        responses.add(
            responses.POST, ENDPOINT,
            json={"error": {"type": "authentication_error"}},
            status=401,
        )
        ok, message = validate_anthropic_key(TEST_KEY)
        assert ok is False
        assert "Invalid" in message
        assert "401" in message
        assert TEST_KEY not in message

    @responses.activate
    def test_403_invalid_key(self):
        responses.add(
            responses.POST, ENDPOINT,
            json={"error": {"type": "permission_error"}},
            status=403,
        )
        ok, message = validate_anthropic_key(TEST_KEY)
        assert ok is False
        assert "Invalid" in message
        assert "403" in message

    @responses.activate
    def test_500_server_error_categorized(self):
        responses.add(
            responses.POST, ENDPOINT,
            json={"error": {"type": "server_error"}},
            status=500,
        )
        ok, message = validate_anthropic_key(TEST_KEY)
        assert ok is False
        assert "500" in message
        assert TEST_KEY not in message

    @responses.activate
    def test_429_categorized_as_failure(self):
        responses.add(
            responses.POST, ENDPOINT,
            json={"error": {"type": "rate_limit_error"}},
            status=429,
        )
        ok, message = validate_anthropic_key(TEST_KEY)
        assert ok is False
        assert "429" in message

    @responses.activate
    def test_connection_error_returns_friendly_message(self):
        # No mock added → responses will raise ConnectionError
        ok, message = validate_anthropic_key(TEST_KEY)
        assert ok is False
        assert "Could not reach" in message
        assert TEST_KEY not in message

    def test_empty_key_short_circuits(self):
        ok, message = validate_anthropic_key("")
        assert ok is False
        assert TEST_KEY not in message

    def test_whitespace_key_short_circuits(self):
        ok, message = validate_anthropic_key("   \t  ")
        assert ok is False

    @responses.activate
    def test_request_includes_x_api_key_header(self):
        captured = {}

        def _capture(request):
            captured["headers"] = dict(request.headers)
            return (200, {}, '{"id":"msg_1"}')

        responses.add_callback(responses.POST, ENDPOINT, callback=_capture)
        validate_anthropic_key(TEST_KEY)
        assert captured["headers"].get("x-api-key") == TEST_KEY
        assert "anthropic-version" in {k.lower() for k in captured["headers"]}

    @responses.activate
    def test_key_never_appears_in_log_messages(self, caplog):
        responses.add(responses.POST, ENDPOINT, json={"error": "x"}, status=401)
        caplog.set_level("ERROR")
        ok, message = validate_anthropic_key(TEST_KEY)
        assert ok is False
        # Sensitive-data invariant: the key value must never be logged
        for record in caplog.records:
            assert TEST_KEY not in record.getMessage()

    @responses.activate
    def test_strips_whitespace_before_sending(self):
        captured = {}

        def _capture(request):
            captured["headers"] = dict(request.headers)
            return (200, {}, '{"id":"msg_1"}')

        responses.add_callback(responses.POST, ENDPOINT, callback=_capture)
        validate_anthropic_key("  " + TEST_KEY + "  ")
        assert captured["headers"]["x-api-key"] == TEST_KEY


class TestValidationModelOverride:
    """Tests for ANTHROPIC_VALIDATION_MODEL override and stale-alias handling."""

    @responses.activate
    def test_env_override_changes_request_body(self, monkeypatch):
        captured = {}

        def _capture(request):
            captured["body"] = request.body.decode() if request.body else ""
            return (200, {}, '{"id":"msg_1"}')

        responses.add_callback(responses.POST, ENDPOINT, callback=_capture)
        monkeypatch.setenv("ANTHROPIC_VALIDATION_MODEL", "claude-some-future-model")
        validate_anthropic_key(TEST_KEY)
        assert "claude-some-future-model" in captured["body"]

    @responses.activate
    def test_model_not_found_treated_as_success_with_hint(self, caplog):
        """A model-alias rejection proves the key was accepted -- treat as
        success so a stale/retired validation model doesn't masquerade
        as an invalid-key verdict.
        """
        responses.add(
            responses.POST, ENDPOINT,
            json={
                "type": "error",
                "error": {
                    "type": "not_found_error",
                    "message": "model: claude-stale-alias not found",
                },
            },
            status=404,
        )
        caplog.set_level("WARNING")
        ok, message = validate_anthropic_key(TEST_KEY)
        assert ok is True
        assert "alias" in message.lower() or "ok" in message.lower()
        # Key must never leak into the warning log
        for record in caplog.records:
            assert TEST_KEY not in record.getMessage()

    @responses.activate
    def test_invalid_model_request_treated_as_success(self):
        responses.add(
            responses.POST, ENDPOINT,
            json={
                "type": "error",
                "error": {
                    "type": "invalid_request_error",
                    "message": "model_not_found: claude-bogus is not a valid model",
                },
            },
            status=400,
        )
        ok, _ = validate_anthropic_key(TEST_KEY)
        assert ok is True

    @responses.activate
    def test_real_auth_failure_still_returns_false(self):
        """A 401 with no model-error keywords must remain a failure."""
        responses.add(
            responses.POST, ENDPOINT,
            json={"type": "error", "error": {"type": "authentication_error",
                                             "message": "invalid x-api-key"}},
            status=401,
        )
        ok, message = validate_anthropic_key(TEST_KEY)
        assert ok is False
        assert "401" in message
