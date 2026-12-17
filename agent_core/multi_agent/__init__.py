"""Multi-agent coordination: capability discovery, capacity-aware delegation, and verification."""

from .bus import AgentMessageBus, DeliveryStatus
from .contracts import (
    AgentHealth,
    AgentMessage,
    AgentProfile,
    AgentRole,
    DelegatedStep,
    DelegationPolicy,
    DelegationRecord,
    DelegationResult,
    DelegationState,
    MessageType,
    OutputContract,
    PreExecutionError,
    TerminalDelegationError,
    is_terminal_state,
)
from .registry import SELECTION_ORDER, CapabilityRegistry, SelectionCandidate
from .supervisor import (
    CoordinationLimits,
    CoordinationReport,
    SupervisorAgent,
    TeamPlan,
)

__all__ = [
    "SELECTION_ORDER",
    "AgentHealth",
    "AgentMessage",
    "AgentMessageBus",
    "AgentProfile",
    "AgentRole",
    "CapabilityRegistry",
    "CoordinationLimits",
    "CoordinationReport",
    "DelegatedStep",
    "DelegationPolicy",
    "DelegationRecord",
    "DelegationResult",
    "DelegationState",
    "DeliveryStatus",
    "MessageType",
    "OutputContract",
    "PreExecutionError",
    "SelectionCandidate",
    "SupervisorAgent",
    "TeamPlan",
    "TerminalDelegationError",
    "is_terminal_state",
]
