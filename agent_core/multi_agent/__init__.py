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
    EvidenceItem,
    EvidenceKind,
    HandoffRequested,
    MessageType,
    OutputContract,
    PreExecutionError,
    SpecialistReport,
    Stance,
    TerminalDelegationError,
    WorkerCrashedError,
    is_terminal_state,
)
from .decision import (
    DecisionPolicy,
    DecisionRecord,
    SpecialistOutcome,
    Verdict,
    evaluate_decision,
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
    "DecisionPolicy",
    "DecisionRecord",
    "DelegatedStep",
    "DelegationApprovalGate",
    "DelegationPolicy",
    "DelegationRecord",
    "DelegationResult",
    "DelegationState",
    "DeliveryStatus",
    "EvidenceItem",
    "EvidenceKind",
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
    "SpecialistOutcome",
    "SpecialistReport",
    "Stance",
    "SupervisorAgent",
    "TeamPlan",
    "TerminalDelegationError",
    "Verdict",
    "WorkerCrashedError",
    "evaluate_decision",
    "is_terminal_state",
]
