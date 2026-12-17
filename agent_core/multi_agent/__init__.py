"""Multi-agent coordination: capability discovery, capacity-aware delegation, and verification.

Durable missions, budgets, approval gates, clarification/handoff, shared memory and
artifacts are exported here as well as available from their own modules.
"""

from .approval_gate import DelegationApprovalGate, GateDecision
from .artifacts import ArtifactRecord, ArtifactStore
from .bus import AgentMessageBus, DeliveryStatus
from .contracts import (
    AgentHealth,
    AgentMessage,
    AgentProfile,
    AgentRole,
    ClarificationRequested,
    DelegatedStep,
    DelegationPolicy,
    DelegationRecord,
    DelegationResult,
    DelegationState,
    HandoffRequested,
    MessageType,
    OutputContract,
    PreExecutionError,
    TerminalDelegationError,
    is_terminal_state,
)
from .durable import Mission, MissionStatus, MissionStore
from .registry import SELECTION_ORDER, CapabilityRegistry, SelectionCandidate
from .shared_memory import SharedEntry, SharedMemoryHub
from .supervisor import (
    CoordinationBudget,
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
    "ArtifactRecord",
    "ArtifactStore",
    "CapabilityRegistry",
    "ClarificationRequested",
    "CoordinationBudget",
    "CoordinationLimits",
    "CoordinationReport",
    "DelegatedStep",
    "DelegationApprovalGate",
    "DelegationPolicy",
    "DelegationRecord",
    "DelegationResult",
    "DelegationState",
    "DeliveryStatus",
    "GateDecision",
    "HandoffRequested",
    "MessageType",
    "Mission",
    "MissionStatus",
    "MissionStore",
    "OutputContract",
    "PreExecutionError",
    "SelectionCandidate",
    "SharedEntry",
    "SharedMemoryHub",
    "SupervisorAgent",
    "TeamPlan",
    "TerminalDelegationError",
    "is_terminal_state",
]
