"""Agent execution abstractions.

``AgentRuntime`` is the execution contract independent of any AI model
provider.  ``SequentialRuntime`` is the Phase 1 implementation: it executes a
validated plan of tool steps with permission checks, approval gating, bounded
tool calls and full persistence of the execution history.
"""

from .base import AgentRuntime, ExecutionReport
from .executor import SequentialRuntime

__all__ = ["AgentRuntime", "ExecutionReport", "SequentialRuntime"]
