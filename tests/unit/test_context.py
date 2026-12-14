"""Context budget, truncation strategy and secret redaction tests."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import pytest

from agent_core.context.model_context import ModelContextBuilder, SecretRedactor
from agent_core.context.tokens import (
    ContextBudget,
    TruncationStrategy,
    message_tokens,
    system_tokens,
    tools_tokens,
)
from agent_core.errors import ConfigError, ContextOverflowError
from agent_core.providers.base import ModelMessage, ToolDefinition


@dataclass
class FakeRecord:
    role: str
    content: str
    tool_calls: list[dict[str, Any]] | None = None
    tool_call_id: str | None = None


def _history(*pairs: tuple[str, str]) -> list[FakeRecord]:
    return [FakeRecord(role=role, content=content) for role, content in pairs]


class TestContextBudget:
    def test_prompt_budget_subtracts_reserve(self) -> None:
        budget = ContextBudget(max_context_tokens=1000, reserve_output_tokens=200)
        assert budget.prompt_budget == 800

    def test_validation_rejects_invalid_values(self) -> None:
        with pytest.raises(ConfigError):
            ContextBudget(max_context_tokens=10).validate()
        with pytest.raises(ConfigError):
            ContextBudget(max_context_tokens=100, reserve_output_tokens=0).validate()
        with pytest.raises(ConfigError):
            ContextBudget(max_context_tokens=100, reserve_output_tokens=100).validate()

    def test_strategy_parse_and_reject_unknown(self) -> None:
        assert TruncationStrategy.parse(None) is TruncationStrategy.DROP_OLDEST
        assert TruncationStrategy.parse("DROP_OLDEST_USER") is TruncationStrategy.DROP_OLDEST_USER
        assert TruncationStrategy.parse(" error ") is TruncationStrategy.ERROR
        with pytest.raises(ConfigError):
            TruncationStrategy.parse("summarize")

    def test_token_estimators_are_monotonic(self) -> None:
        short = ModelMessage(role="user", content="short")
        long = ModelMessage(role="user", content="x" * 4000)
        assert message_tokens(long) > message_tokens(short)
        assert system_tokens(None) == 0
        assert system_tokens("a" * 400) == 100
        tools = (ToolDefinition(name="echo", description="d", input_schema={"type": "object"}),)
        assert tools_tokens(tools) > 0


class TestModelContextBuilder:
    def test_system_prompt_is_kept_separate_from_messages(self) -> None:
        builder = ModelContextBuilder(ContextBudget(max_context_tokens=8000))
        context = builder.build(
            system_prompt="You are a careful assistant.",
            history=_history(("user", "hello")),
        )
        assert context.system == "You are a careful assistant."
        assert all("careful assistant" not in m.content for m in context.messages)
        assert [m.role for m in context.messages] == ["user"]

    def test_message_order_is_preserved(self) -> None:
        builder = ModelContextBuilder(ContextBudget(max_context_tokens=8000))
        context = builder.build(
            system_prompt=None,
            history=_history(
                ("user", "one"), ("assistant", "two"), ("user", "three"), ("assistant", "four")
            ),
        )
        assert [m.content for m in context.messages] == ["one", "two", "three", "four"]
        assert not context.truncated

    def test_invalid_roles_are_skipped(self) -> None:
        builder = ModelContextBuilder(ContextBudget(max_context_tokens=8000))
        context = builder.build(
            system_prompt=None,
            history=[
                FakeRecord(role="system", content="should not pass"),
                FakeRecord(role="user", content="ok"),
            ],
        )
        assert [m.content for m in context.messages] == ["ok"]

    def test_drop_oldest_keeps_newest_messages(self) -> None:
        budget = ContextBudget(
            max_context_tokens=400,
            reserve_output_tokens=100,
            strategy=TruncationStrategy.DROP_OLDEST,
        )
        builder = ModelContextBuilder(budget)
        history = _history(*[("user", f"message-{i}-" + "x" * 200) for i in range(10)])
        context = builder.build(system_prompt=None, history=history)
        assert context.truncated is True
        assert context.dropped_messages > 0
        assert context.total_history_messages == 10
        assert len(context.messages) == 10 - context.dropped_messages
        # newest message is always kept, oldest dropped
        assert context.messages[-1].content.startswith("message-9-")
        assert context.messages[0].content.startswith(f"message-{10 - len(context.messages)}-")

    def test_drop_oldest_user_preserves_newest_user_message(self) -> None:
        budget = ContextBudget(
            max_context_tokens=400,
            reserve_output_tokens=100,
            strategy=TruncationStrategy.DROP_OLDEST_USER,
        )
        builder = ModelContextBuilder(budget)
        history = _history(
            ("user", "old question " + "x" * 800),
            ("assistant", "old answer " + "y" * 800),
            ("user", "newest question " + "z" * 200),
        )
        context = builder.build(system_prompt=None, history=history)
        assert context.truncated is True
        assert context.messages[-1].content.startswith("newest question")
        assert all("old question" not in m.content for m in context.messages)

    def test_error_strategy_raises_instead_of_truncating(self) -> None:
        budget = ContextBudget(
            max_context_tokens=200,
            reserve_output_tokens=50,
            strategy=TruncationStrategy.ERROR,
        )
        builder = ModelContextBuilder(budget)
        history = _history(("user", "x" * 4000))
        with pytest.raises(ContextOverflowError) as info:
            builder.build(system_prompt=None, history=history)
        assert info.value.details["strategy"] == "error"

    def test_oversized_single_message_raises_overflow(self) -> None:
        budget = ContextBudget(max_context_tokens=200, reserve_output_tokens=50)
        builder = ModelContextBuilder(budget)
        with pytest.raises(ContextOverflowError):
            builder.build(system_prompt=None, history=_history(("user", "x" * 4000)))

    def test_oversized_system_prompt_raises_overflow(self) -> None:
        budget = ContextBudget(max_context_tokens=200, reserve_output_tokens=50)
        builder = ModelContextBuilder(budget)
        with pytest.raises(ContextOverflowError) as info:
            builder.build(system_prompt="s" * 4000, history=_history(("user", "hi")))
        assert info.value.details["fixed_tokens"] > info.value.details["prompt_budget"]

    def test_max_output_tokens_narrows_prompt_budget(self) -> None:
        budget = ContextBudget(max_context_tokens=1000, reserve_output_tokens=100)
        builder = ModelContextBuilder(budget)
        # With max_output_tokens=900 the prompt budget shrinks to 100 tokens.
        with pytest.raises(ContextOverflowError):
            builder.build(
                system_prompt=None,
                history=_history(("user", "y" * 2000)),
                max_output_tokens=900,
            )

    def test_tools_are_counted_against_budget(self) -> None:
        budget = ContextBudget(max_context_tokens=300, reserve_output_tokens=50)
        builder = ModelContextBuilder(budget)
        tools = tuple(
            ToolDefinition(
                name=f"tool_{i}",
                description="d" * 200,
                input_schema={"type": "object", "properties": {"a": {"type": "string"}}},
            )
            for i in range(5)
        )
        with pytest.raises(ContextOverflowError):
            builder.build(system_prompt=None, history=_history(("user", "hi")), tools=tools)

    def test_context_exposes_describe_metadata(self) -> None:
        builder = ModelContextBuilder(ContextBudget(max_context_tokens=8000))
        context = builder.build(
            system_prompt="sys",
            history=_history(("user", "hello")),
            tools=(ToolDefinition(name="echo", description="d", input_schema={}),),
        )
        described = context.describe()
        assert described["has_system"] is True
        assert described["tool_count"] == 1
        assert described["message_count"] == 1
        assert described["truncated"] is False
        assert described["estimated_tokens"] == context.estimated_tokens


class TestSecretRedaction:
    def test_env_secrets_are_redacted_from_text(self) -> None:
        redactor = SecretRedactor.from_env(
            {"OPENAI_API_KEY": "sk-live-1234567890abcdef", "NORMAL_VAR": "not-secret"}
        )
        text = "using key sk-live-1234567890abcdef and value not-secret"
        redacted = redactor.redact_text(text)
        assert "sk-live-1234567890abcdef" not in redacted
        assert "not-secret" in redacted
        assert "[redacted]" in redacted

    def test_secret_name_patterns_and_extra_secrets(self) -> None:
        redactor = SecretRedactor.from_env(
            {
                "DB_PASSWORD": "hunter2hunter2",
                "SOME_TOKEN": "tok-abcdef123456",
                "MY_SECRET": "secret-value-123",
                "AGENT_CORE_OPERATOR_KEY": "op-key-abcdef1234567",
            },
            extra_secrets=("explicit-secret-value", None, "tiny"),
        )
        for secret in (
            "hunter2hunter2",
            "tok-abcdef123456",
            "secret-value-123",
            "explicit-secret-value",
        ):
            assert secret not in redactor.redact_text(f"x {secret} y")

    def test_known_value_patterns_are_redacted_without_env(self) -> None:
        redactor = SecretRedactor()
        cases = [
            "sk-ant-api03-abcdefghijklmnop",
            "sk-proj-abcdefghijklmnopqrstuvwx",
            "ghp_abcdefghijklmnopqrstuvwxyz0123456789",
            "xoxb-123456789012-abcdefghij",
            "AKIAIOSFODNN7EXAMPLE",
            "AIzaSyA1234567890abcdefghijklmnopqrstuv",
            "AQ.Ab8RN6JxYz0123456789abcdefghij",
            "Authorization: Bearer abcdefghijklmnopqrstuvwx123456",
        ]
        for case in cases:
            redacted = redactor.redact_text(case)
            assert "[redacted]" in redacted, case
            assert case.split(":")[-1].strip() not in redacted

    def test_gemini_api_key_env_var_value_is_redacted(self) -> None:
        # A value that does not match a key-shape pattern is still redacted
        # because the variable name contains API_KEY.
        redactor = SecretRedactor.from_env({"GEMINI_API_KEY": "opaque-gemini-value-123456"})
        redacted = redactor.redact_text("key is opaque-gemini-value-123456 here")
        assert "opaque-gemini-value-123456" not in redacted
        assert "[redacted]" in redacted

    def test_redact_arguments_recurses_into_containers(self) -> None:
        redactor = SecretRedactor(secrets=("super-secret-value",))
        arguments = {
            "message": "token: super-secret-value",
            "nested": {"list": ["super-secret-value", 42, {"deep": "super-secret-value"}]},
            "count": 3,
        }
        redacted = redactor.redact_arguments(arguments)
        assert "super-secret-value" not in str(redacted)
        assert redacted["count"] == 3
        assert redacted["nested"]["list"][1] == 42

    def test_builder_redacts_history_and_system_prompt(self) -> None:
        redactor = SecretRedactor(secrets=("super-secret-value",))
        builder = ModelContextBuilder(ContextBudget(max_context_tokens=8000), redactor=redactor)
        context = builder.build(
            system_prompt="system knows super-secret-value",
            history=_history(("user", "my key is super-secret-value")),
        )
        assert "super-secret-value" not in (context.system or "")
        assert "super-secret-value" not in context.messages[0].content

    def test_builder_redacts_tool_call_arguments_in_history(self) -> None:
        redactor = SecretRedactor(secrets=("super-secret-value",))
        builder = ModelContextBuilder(ContextBudget(max_context_tokens=8000), redactor=redactor)
        record = FakeRecord(
            role="assistant",
            content="calling",
            tool_calls=[
                {
                    "id": "c1",
                    "tool_name": "echo",
                    "arguments": {"message": "super-secret-value"},
                }
            ],
        )
        context = builder.build(system_prompt=None, history=[record])
        call = context.messages[0].tool_calls[0]
        assert call.arguments == {"message": "[redacted]"}

    def test_short_values_are_not_treated_as_secrets(self) -> None:
        redactor = SecretRedactor.from_env({"API_KEY": "abc"})
        assert redactor.secrets == ()
