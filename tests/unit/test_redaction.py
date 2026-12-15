"""Shared redaction: sensitive field names, credential-shaped values, registered secrets.

The redactor is the single place every text that leaves the process passes
through (JSON logs, model context, diagnostics).  These tests pin both layers —
key-based and value-based — and the properties that must *not* be redacted.
"""

from __future__ import annotations

import io
import json

import pytest

from agent_core.observability.context import bind_request_id, reset_request_id
from agent_core.observability.logging import JsonLogger, LogLevel
from agent_core.observability.redaction import (
    REDACTED,
    clear_secrets,
    is_sensitive_key,
    normalize_key,
    redact_fields,
    redact_text,
    redact_text_with,
    redact_value,
    register_secrets,
    registered_secrets,
)


@pytest.fixture(autouse=True)
def _clean_registry():
    clear_secrets()
    yield
    clear_secrets()


class TestSensitiveKeys:
    @pytest.mark.parametrize(
        "name",
        [
            "api_key",
            "API_KEY",
            "x-goog-api-key",
            "anthropic_api_key",
            "token",
            "access_token",
            "refresh_token",
            "approval_token",
            "secret",
            "client_secret",
            "password",
            "passwd",
            "passphrase",
            "credentials",
            "authorization",
            "Authorization",
            "cookie",
            "set-cookie",
            "private_key",
            "operator_key",
            "encryption_key",
            "access_key",
            "session_key",
        ],
    )
    def test_credential_names_are_sensitive(self, name: str) -> None:
        assert is_sensitive_key(name) is True

    @pytest.mark.parametrize(
        "name",
        [
            "key",  # memory records have a ``key`` field
            "keys",
            "max_output_tokens",
            "token_count",
            "total_tokens",
            "input_tokens",
            "monkey",
            "secretary",
            "author",
            "message",
            "content",
        ],
    )
    def test_ordinary_names_are_not_sensitive(self, name: str) -> None:
        assert is_sensitive_key(name) is False

    def test_normalisation_is_case_and_punctuation_insensitive(self) -> None:
        assert normalize_key("X-Api-Key") == "x_api_key"
        assert normalize_key("  Set.Cookie ") == "set_cookie"


class TestValuePatterns:
    @pytest.mark.parametrize(
        "text",
        [
            "sk-ant-api03-abcdefghijklmnop",
            "sk-proj-abcdefghijklmnopqrstuvwx",
            "ghp_abcdefghijklmnopqrstuvwxyz0123456789",
            "xoxb-123456789012-abcdefghij",
            "AKIAIOSFODNN7EXAMPLE",
            "AIzaSyA1234567890abcdefghijklmnopqrstuv",
            "AQ.Ab8RN6JxYz0123456789abcdefghij",
            "Authorization: Bearer abcdefghijklmnopqrstuvwx123456",
            "Authorization: Basic YWxhZGRpbjpvcGVuc2VzYW1l",
        ],
    )
    def test_credential_shaped_values_are_replaced(self, text: str) -> None:
        redacted = redact_text(text)
        assert REDACTED in redacted
        secret = text.split(":")[-1].strip().split()[-1]
        assert secret not in redacted

    def test_url_credentials_keep_the_user_and_drop_the_password(self) -> None:
        redacted = redact_text("postgres://svc:hunter2hunter2@db.internal:5432/app")
        assert "hunter2hunter2" not in redacted
        assert "postgres://svc:" in redacted
        assert "@db.internal:5432/app" in redacted

    def test_url_query_secrets_are_replaced(self) -> None:
        redacted = redact_text("GET /v1/models?api_key=abc123def456&limit=10")
        assert "abc123def456" not in redacted
        assert "limit=10" in redacted

    def test_ordinary_text_is_untouched(self) -> None:
        text = "task tsk_1 finished in 12ms with 3 tool calls"
        assert redact_text(text) == text
        assert redact_text("") == ""

    def test_short_credential_like_strings_are_not_over_redacted(self) -> None:
        # The patterns require a realistic length; ordinary words survive.
        assert redact_text("sk-ant-x") == "sk-ant-x"
        assert redact_text("Bearer nope") == "Bearer nope"


class TestRegisteredSecrets:
    def test_registered_values_are_replaced_by_exact_match(self) -> None:
        register_secrets(["opaque-proxy-credential-123"])
        assert "opaque-proxy-credential-123" not in redact_text("x opaque-proxy-credential-123 y")

    def test_registration_is_additive_and_longest_first(self) -> None:
        register_secrets(["abcdef123456"])
        register_secrets(["abcdef1234567890", None, "tiny"])
        assert registered_secrets() == ("abcdef1234567890", "abcdef123456")
        redacted = redact_text("abcdef1234567890 and abcdef123456")
        assert redacted == f"{REDACTED} and {REDACTED}"

    def test_values_shorter_than_the_minimum_are_ignored(self) -> None:
        register_secrets(["ok", "dev", "12345"])
        assert registered_secrets() == ()
        assert redact_text("ok dev 12345") == "ok dev 12345"

    def test_clear_forgets_everything(self) -> None:
        register_secrets(["opaque-proxy-credential-123"])
        clear_secrets()
        assert registered_secrets() == ()
        assert "opaque-proxy-credential-123" in redact_text("opaque-proxy-credential-123")

    def test_explicit_secrets_argument_is_independent_of_the_registry(self) -> None:
        register_secrets(["registered-value-123"])
        text = "registered-value-123 explicit-value-456"
        assert redact_text_with(text, ["explicit-value-456"]) == (
            f"registered-value-123 {REDACTED}"
        )


class TestStructuredRedaction:
    def test_sensitive_keys_are_replaced_as_a_whole(self) -> None:
        value = {"api_key": "whatever", "nested": {"authorization": "Bearer x"}, "count": 1}
        redacted = redact_value(value)
        assert redacted == {
            "api_key": REDACTED,
            "nested": {"authorization": REDACTED},
            "count": 1,
        }

    def test_lists_and_tuples_are_traversed(self) -> None:
        redacted = redact_value([{"token": "t"}, ("sk-ant-abcdefghijklmnopqrst", 3)])
        assert redacted == [{"token": REDACTED}, [REDACTED, 3]]

    def test_non_string_scalars_pass_through(self) -> None:
        assert redact_value({"n": 1, "f": 1.5, "b": True, "none": None}) == {
            "n": 1,
            "f": 1.5,
            "b": True,
            "none": None,
        }

    def test_redact_fields_returns_a_dict(self) -> None:
        assert redact_fields({"password": "x", "user": "ada"}) == {
            "password": REDACTED,
            "user": "ada",
        }


class TestLoggerIntegration:
    def _logger(self) -> tuple[JsonLogger, io.StringIO]:
        stream = io.StringIO()
        return JsonLogger("test", level=LogLevel.DEBUG, stream=stream), stream

    def test_message_and_fields_are_redacted(self) -> None:
        log, stream = self._logger()
        log.info(
            "calling provider with sk-ant-abcdefghijklmnopqrst",
            api_key="plain-value",
            model="mock-fast",
        )
        record = json.loads(stream.getvalue())
        assert "sk-ant-abcdefghijklmnopqrst" not in record["message"]
        assert record["fields"]["api_key"] == REDACTED
        assert record["fields"]["model"] == "mock-fast"

    def test_registered_secrets_are_redacted_from_logs(self) -> None:
        register_secrets(["opaque-proxy-credential-123"])
        log, stream = self._logger()
        log.warning("upstream refused opaque-proxy-credential-123")
        assert "opaque-proxy-credential-123" not in stream.getvalue()

    def test_request_id_is_attached_while_bound_and_not_after(self) -> None:
        log, stream = self._logger()
        token = bind_request_id("req_abc123")
        try:
            log.info("inside")
        finally:
            reset_request_id(token)
        log.info("outside")
        inside, outside = (json.loads(line) for line in stream.getvalue().splitlines())
        assert inside["fields"]["request_id"] == "req_abc123"
        assert "request_id" not in outside["fields"]

    def test_explicit_request_id_field_is_not_overridden(self) -> None:
        log, stream = self._logger()
        token = bind_request_id("req_abc123")
        try:
            log.info("inside", request_id="explicit")
        finally:
            reset_request_id(token)
        assert json.loads(stream.getvalue())["fields"]["request_id"] == "explicit"
