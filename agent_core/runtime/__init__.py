"""Agent execution abstractions.

``AgentRuntime`` is the execution contract independent of any AI model
provider.  ``SequentialRuntime`` is the Phase 1 implementation: it executes a
validated plan of tool steps with permission checks, approval gating, bounded
tool calls and full persistence of the execution history.
"""

from .base import AgentRuntime, ExecutionReport
from .executor import SequentialRuntime
from .model_executor import ModelTaskOptions, ModelTaskRunner
from .support import TERMINAL_TASK_STATUSES, RuntimeSupport

__all__ = [
    "TERMINAL_TASK_STATUSES",
    "AgentRuntime",
    "ExecutionReport",
    "ModelTaskOptions",
    "ModelTaskRunner",
    "RuntimeSupport",
    "SequentialRuntime",
]
