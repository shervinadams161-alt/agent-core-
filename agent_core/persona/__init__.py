"""Additive Persona Layer for Agent Core.

Separates immutable server-side core identity (:class:`CorePersona`) from
bounded per-user adaptive behavior memory (:class:`AdaptiveBehaviorStore`),
and provides deterministic role/UI formatting and task-based model routing.
"""

from .adaptive_memory import (
    ALLOWED_BEHAVIOR_KEYS,
    FORBIDDEN_IDENTITY_KEYS,
    AdaptiveBehaviorSnapshot,
    AdaptiveBehaviorStore,
    PersonaBoundaryError,
)
from .core import DEFAULT_ROLE_LABELS, CorePersona, is_identity_override_attempt
from .routing import (
    DEFAULT_DEEP_MODELS,
    DEFAULT_FAST_FLASH_MODELS,
    DEFAULT_GENERAL_MODELS,
    DEFAULT_TASK_MODEL_MAP,
    TaskModelPolicy,
)
from .ui_formatter import (
    DEFAULT_UI_TEMPLATES,
    LIFECYCLE_STAGES,
    AgentHierarchyView,
    HierarchyMember,
    PersonaUIFormatter,
    PolishFn,
)

__all__ = [
    "ALLOWED_BEHAVIOR_KEYS",
    "DEFAULT_DEEP_MODELS",
    "DEFAULT_FAST_FLASH_MODELS",
    "DEFAULT_GENERAL_MODELS",
    "DEFAULT_ROLE_LABELS",
    "DEFAULT_TASK_MODEL_MAP",
    "DEFAULT_UI_TEMPLATES",
    "FORBIDDEN_IDENTITY_KEYS",
    "LIFECYCLE_STAGES",
    "AdaptiveBehaviorSnapshot",
    "AdaptiveBehaviorStore",
    "AgentHierarchyView",
    "CorePersona",
    "HierarchyMember",
    "PersonaBoundaryError",
    "PersonaUIFormatter",
    "PolishFn",
    "TaskModelPolicy",
    "is_identity_override_attempt",
]
