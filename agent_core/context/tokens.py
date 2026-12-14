"""Token budget estimation and context truncation strategies.

The model context is built from: system instructions (kept separate) plus the
session transcript (oldest → newest).  Truncation strategies are explicit and
deterministic:

* ``drop_oldest`` — remove the oldest messages until the budget fits.
* ``drop_oldest_user`` — drop the oldest messages but keep a recent window
  of the latest N messages as long as it fits (keeps the newest turn).
* ``error`` — never truncate; raise ``ContextOverflowError`` when the budget
  is exceeded.

The budget is configurable (``AGENT_CORE_CONTEXT_MAX_TOKENS``); token counts
are deterministic estimates from :func:`agent_core.providers.base.estimate_tokens`.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from ..errors import ConfigError
from ..providers.base import ModelMessage, ToolDefinition, estimate_tokens


class TruncationStrategy(StrEnum):
    DROP_OLDEST = "drop_oldest"
    DROP_OLDEST_USER = "drop_oldest_user"
    ERROR = "error"

    @classmethod
    def parse(cls, value: str | None) -> TruncationStrategy:
        if value is None:
            return cls.DROP_OLDEST
        normalized = value.strip().lower()
        for member in cls:
            if member.value == normalized:
                return member
        raise ConfigError(
            f"unknown context truncation strategy: {value!r}",
            details={"allowed": [m.value for m in cls]},
        )


@dataclass(frozen=True, slots=True)
class ContextBudget:
    max_context_tokens: int = 8000
    reserve_output_tokens: int = 1024
    strategy: TruncationStrategy = TruncationStrategy.DROP_OLDEST

    @property
    def prompt_budget(self) -> int:
        return max(1, self.max_context_tokens - self.reserve_output_tokens)

    def validate(self) -> None:
        if self.max_context_tokens < 64:
            raise ConfigError("context max_context_tokens must be >= 64")
        if self.reserve_output_tokens < 1:
            raise ConfigError("context reserve_output_tokens must be >= 1")
        if self.reserve_output_tokens >= self.max_context_tokens:
            raise ConfigError(
                "context reserve_output_tokens must be smaller than max_context_tokens"
            )


def message_tokens(message: ModelMessage) -> int:
    """Estimated token cost of one message (framing + content + tool calls)."""
    total = 4 + estimate_tokens(message.content)
    for call in message.tool_calls:
        total += estimate_tokens(call.tool_name) + 4 + estimate_tokens(str(call.arguments))
    return total


def system_tokens(system: str | None) -> int:
    return estimate_tokens(system or "")


def tools_tokens(tools: tuple[ToolDefinition, ...]) -> int:
    total = 0
    for tool in tools:
        total += estimate_tokens(tool.name) + estimate_tokens(tool.description)
        total += estimate_tokens(str(tool.input_schema))
    return total


__all__ = [
    "ContextBudget",
    "TruncationStrategy",
    "message_tokens",
    "system_tokens",
    "tools_tokens",
]
