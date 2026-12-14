"""Model context construction: system instructions + budgeted conversation.

Responsibilities
----------------
* Load a session's persisted conversation history (ordered oldest → newest).
* Apply the token budget with a configurable truncation strategy.
* Keep system instructions **separate** from user/assistant messages.
* Redact secrets from every string before it can reach a model: environment
  variable *values* that look secret (API keys/tokens), and any value of
  known secret configuration fields, are replaced with ``[redacted]``.
* Never include the runtime's own configuration values or environment
  variables in a request.

The builder is pure with respect to its inputs; persistence lives in
:class:`agent_core.sessions.conversation.ConversationService`.
"""

from __future__ import annotations

import os
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

from ..errors import ContextOverflowError
from ..providers.base import ModelMessage, ToolCallProposal, ToolDefinition
from .tokens import ContextBudget, TruncationStrategy, message_tokens, system_tokens, tools_tokens

_REDACTED = "[redacted]"

# Environment variable names whose values must never be sent to a model.
# ``GEMINI_API_KEY`` matches API_KEY; the Gemini provider configuration is also
# passed explicitly as an extra secret by the composition root.
_SECRET_NAME_RE = re.compile(
    r"(?:API_?KEY|SECRET|TOKEN|PASSWORD|PASSWD|CREDENTIAL|PRIVATE_?KEY|OPERATOR_KEY)", re.IGNORECASE
)
# Bare credential-looking strings as a second line of defense.
_SECRET_VALUE_PATTERNS = (
    re.compile(r"sk-[A-Za-z0-9_-]{16,}"),  # OpenAI-style
    re.compile(r"sk-ant-[A-Za-z0-9_-]{16,}"),  # Anthropic-style
    re.compile(r"gh[pousr]_[A-Za-z0-9]{30,}"),  # GitHub
    re.compile(r"xox[baprs]-[0-9A-Za-z-]{10,}"),  # Slack
    re.compile(r"AKIA[0-9A-Z]{16}"),  # AWS
    re.compile(r"\bAIza[0-9A-Za-z_\-]{30,}\b"),  # Google standard API keys
    re.compile(r"\bAQ\.[0-9A-Za-z_\-]{20,}\b"),  # Google authorization (auth) keys
    re.compile(r"Bearer\s+[A-Za-z0-9._\-]{20,}"),  # Authorization headers
)


@dataclass(frozen=True, slots=True)
class SecretRedactor:
    """Replaces known secret values and credential-shaped strings with ``[redacted]``."""

    secrets: tuple[str, ...] = ()

    @classmethod
    def from_env(
        cls,
        env: Mapping[str, str] | None = None,
        *,
        extra_secrets: Iterable[str | None] = (),
    ) -> SecretRedactor:
        source = os.environ if env is None else env
        found: list[str] = []
        for key, value in source.items():
            if not value or len(value) < 6:
                continue
            if _SECRET_NAME_RE.search(key):
                found.append(value)
        for extra in extra_secrets:
            if extra and len(extra) >= 6:
                found.append(extra)
        # longest first so a longer secret is replaced before its substring
        unique = tuple(sorted(set(found), key=len, reverse=True))
        return cls(secrets=unique)

    def redact_text(self, text: str) -> str:
        if not text:
            return text
        result = text
        for secret in self.secrets:
            if secret in result:
                result = result.replace(secret, _REDACTED)
        for pattern in _SECRET_VALUE_PATTERNS:
            result = pattern.sub(_REDACTED, result)
        return result

    def redact_arguments(self, arguments: Mapping[str, Any]) -> dict[str, Any]:
        return _redact_value(dict(arguments), self)


def _redact_value(value: Any, redactor: SecretRedactor) -> Any:
    if isinstance(value, str):
        return redactor.redact_text(value)
    if isinstance(value, dict):
        return {str(k): _redact_value(v, redactor) for k, v in value.items()}
    if isinstance(value, list):
        return [_redact_value(v, redactor) for v in value]
    return value


@dataclass(frozen=True, slots=True)
class ModelContext:
    """The assembled context for one model call, with construction metadata."""

    system: str | None
    messages: tuple[ModelMessage, ...]
    tools: tuple[ToolDefinition, ...] = ()
    estimated_tokens: int = 0
    dropped_messages: int = 0
    total_history_messages: int = 0
    truncated: bool = False
    strategy: str = "drop_oldest"
    metadata: dict[str, Any] = field(default_factory=dict)

    def describe(self) -> dict[str, Any]:
        return {
            "estimated_tokens": self.estimated_tokens,
            "message_count": len(self.messages),
            "dropped_messages": self.dropped_messages,
            "total_history_messages": self.total_history_messages,
            "truncated": self.truncated,
            "strategy": self.strategy,
            "has_system": bool(self.system),
            "tool_count": len(self.tools),
        }


def _message_from_history(history: Iterable[Any], redactor: SecretRedactor) -> list[ModelMessage]:
    """Convert persisted message records to model messages (redacting content)."""
    messages: list[ModelMessage] = []
    for record in history:
        role = record.role
        if role not in ("user", "assistant", "tool"):
            continue
        calls = tuple(
            ToolCallProposal(
                id=str(call.get("id", "")),
                tool_name=str(call.get("tool_name", "")),
                arguments=redactor.redact_arguments(call.get("arguments", {}) or {}),
            )
            for call in (record.tool_calls or [])
            if isinstance(call, dict)
        )
        messages.append(
            ModelMessage(
                role=role,
                content=redactor.redact_text(record.content or ""),
                tool_calls=calls,
                tool_call_id=getattr(record, "tool_call_id", None),
            )
        )
    return messages


class ModelContextBuilder:
    """Builds a budgeted :class:`ModelContext` from system text + transcript."""

    def __init__(
        self,
        budget: ContextBudget | None = None,
        *,
        redactor: SecretRedactor | None = None,
    ) -> None:
        self._budget = budget or ContextBudget()
        self._budget.validate()
        self._redactor = redactor or SecretRedactor.from_env(extra_secrets=())

    @property
    def budget(self) -> ContextBudget:
        return self._budget

    @property
    def redactor(self) -> SecretRedactor:
        return self._redactor

    def build(
        self,
        *,
        system_prompt: str | None,
        history: Iterable[Any],
        tools: tuple[ToolDefinition, ...] = (),
        max_output_tokens: int | None = None,
    ) -> ModelContext:
        system = self._redactor.redact_text(system_prompt) if system_prompt else None
        all_messages = _message_from_history(history, self._redactor)
        total_history = len(all_messages)
        budget = self._budget
        prompt_budget = budget.prompt_budget
        if max_output_tokens is not None and max_output_tokens > 0:
            # A request may cap output below the budget reserve; never widen the
            # prompt budget beyond what the context window allows.
            prompt_budget = max(1, budget.max_context_tokens - max_output_tokens)

        fixed = system_tokens(system) + tools_tokens(tools)
        if fixed > prompt_budget:
            raise ContextOverflowError(
                "system prompt and tool definitions alone exceed the context budget",
                details={
                    "fixed_tokens": fixed,
                    "prompt_budget": prompt_budget,
                    "max_context_tokens": budget.max_context_tokens,
                },
            )

        available = prompt_budget - fixed
        messages, dropped = self._fit(all_messages, available)
        estimated = fixed + sum(message_tokens(m) for m in messages)
        return ModelContext(
            system=system,
            messages=tuple(messages),
            tools=tools,
            estimated_tokens=estimated,
            dropped_messages=dropped,
            total_history_messages=total_history,
            truncated=dropped > 0,
            strategy=budget.strategy.value,
        )

    def _fit(self, messages: list[ModelMessage], available: int) -> tuple[list[ModelMessage], int]:
        total = sum(message_tokens(m) for m in messages)
        if total <= available:
            return messages, 0
        strategy = self._budget.strategy
        if strategy is TruncationStrategy.ERROR:
            raise ContextOverflowError(
                "conversation exceeds the configured context budget",
                details={
                    "conversation_tokens": total,
                    "available_tokens": available,
                    "strategy": strategy.value,
                },
            )
        kept = list(messages)
        dropped = 0
        if strategy is TruncationStrategy.DROP_OLDEST:
            while kept and total > available:
                removed = kept.pop(0)
                total -= message_tokens(removed)
                dropped += 1
        elif strategy is TruncationStrategy.DROP_OLDEST_USER:
            # Preserve the newest user turn: drop older messages from the front
            # but never drop past the last user message.  Context before the
            # latest user request is expendable; the request itself is not.
            last_user_index = max((i for i, m in enumerate(kept) if m.role == "user"), default=0)
            while last_user_index > 0 and total > available:
                removed = kept.pop(0)
                total -= message_tokens(removed)
                dropped += 1
                last_user_index -= 1
        if kept and total > available:
            # Even the newest message does not fit: truncated content is empty
            # and we fail explicitly rather than send an oversized prompt.
            raise ContextOverflowError(
                "most recent message exceeds the remaining context budget",
                details={
                    "conversation_tokens": total,
                    "available_tokens": available,
                    "strategy": strategy.value,
                    "remaining_messages": len(kept),
                },
            )
        if not kept and messages:
            raise ContextOverflowError(
                "context budget does not fit any message",
                details={"available_tokens": available, "strategy": strategy.value},
            )
        return kept, dropped


__all__ = [
    "ModelContext",
    "ModelContextBuilder",
    "SecretRedactor",
]
