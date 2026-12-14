"""Context construction for task execution.

Phase 1 builds the *structural* context an agent needs to act: identity,
session, task, granted tools and tool schemas.  Model prompts and conversation
memory are deliberately out of scope (that belongs to the model-router phase).
"""

from .builder import ContextBuilder, ExecutionContext
from .model_context import ModelContext, ModelContextBuilder, SecretRedactor
from .tokens import ContextBudget, TruncationStrategy

__all__ = [
    "ContextBudget",
    "ContextBuilder",
    "ExecutionContext",
    "ModelContext",
    "ModelContextBuilder",
    "SecretRedactor",
    "TruncationStrategy",
]
