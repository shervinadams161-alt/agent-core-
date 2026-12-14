"""Public memory API: legacy key/value operations and layered memory contracts.

The implementation is split into types, storage, retrieval, auditing, and
consolidation modules. This module remains the stable import path for existing
``from agent_core.memory import MemoryManager`` callers.
"""

from agent_core.errors import MemoryConflictError
from agent_core.memory_audit import MemoryAuditEvent, MemoryAuditLog, MemoryAuditSink
from agent_core.memory_consolidation import (
    DeterministicMemorySummarizer,
    DuplicateGroup,
    MemoryConsolidator,
    MemoryFactConflict,
    MemorySummarizer,
)
from agent_core.memory_manager import MemoryManager, RetentionPolicy
from agent_core.memory_retrieval import (
    DeterministicHashEmbedding,
    EmbeddingProvider,
    HybridMemoryRetriever,
    MemoryRetriever,
)
from agent_core.memory_storage import (
    FileMemoryStorage,
    InMemoryMemoryStorage,
    MemoryStorage,
    MemoryWriteResult,
    migrate_memory_snapshot,
)
from agent_core.memory_types import (
    ConflictPolicy,
    MemoryContext,
    MemoryEvent,
    MemoryLayer,
    MemoryQuery,
    MemoryRecord,
    MemoryRelation,
    MemorySearchResult,
)

__all__ = [
    "ConflictPolicy",
    "DeterministicHashEmbedding",
    "DeterministicMemorySummarizer",
    "DuplicateGroup",
    "EmbeddingProvider",
    "FileMemoryStorage",
    "HybridMemoryRetriever",
    "InMemoryMemoryStorage",
    "MemoryAuditEvent",
    "MemoryAuditLog",
    "MemoryAuditSink",
    "MemoryConsolidator",
    "MemoryConflictError",
    "MemoryContext",
    "MemoryEvent",
    "MemoryFactConflict",
    "MemoryLayer",
    "MemoryManager",
    "MemoryQuery",
    "MemoryRecord",
    "MemoryRelation",
    "MemoryRetriever",
    "MemorySearchResult",
    "MemoryStorage",
    "MemorySummarizer",
    "MemoryWriteResult",
    "RetentionPolicy",
    "migrate_memory_snapshot",
]
