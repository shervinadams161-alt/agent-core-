"""Memory core: durable records, explicit permissions, lexical retrieval."""

from .permissions import MemoryAction, MemoryActor, can_read, check_memory_access
from .retrieval import ScoredMemory, ScoringWeights, rank_memories
from .service import KIND_DEFAULT_TTL_SECONDS, MemoryService, MemoryWriteResult
from .store import InMemoryMemoryStore, MemoryStore

__all__ = [
    "KIND_DEFAULT_TTL_SECONDS",
    "InMemoryMemoryStore",
    "MemoryAction",
    "MemoryActor",
    "MemoryService",
    "MemoryStore",
    "MemoryWriteResult",
    "ScoredMemory",
    "ScoringWeights",
    "can_read",
    "check_memory_access",
    "rank_memories",
]
