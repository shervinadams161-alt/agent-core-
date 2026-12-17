"""Multi-agent coordination, capability discovery, and supervisor orchestration."""

from .bus import AgentMessageBus
from .contracts import (
    AgentHealth,
    AgentMessage,
    AgentProfile,
    AgentRole,
    DelegationPolicy,
    DelegationResult,
    MessageType,
)
from .registry import CapabilityRegistry
from .supervisor import (
    CoordinationReport,
    DelegatedStep,
    SupervisorAgent,
    TerminalDelegationError,
)

__all__ = [
    "AgentHealth",
    "AgentMessage",
    "AgentMessageBus",
    "AgentProfile",
    "AgentRole",
    "CapabilityRegistry",
    "CoordinationReport",
    "DelegatedStep",
    "DelegationPolicy",
    "DelegationResult",
    "MessageType",
    "SupervisorAgent",
    "TerminalDelegationError",
]
