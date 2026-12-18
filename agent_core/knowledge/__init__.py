"""Scoped knowledge ingestion, retrieval, citation-checked RAG and research."""

from ..memory.embeddings import EmbeddingProvider
from .chunking import FixedWindowChunker, ParagraphChunker
from .models import (
    Chunk,
    Chunker,
    Document,
    KnowledgeIndex,
    KnowledgeRetriever,
    KnowledgeScope,
    ParsedDocument,
    Parser,
    Scope,
    SearchHit,
    SearchQuery,
)
from .parsers import CSVParser, JSONParser, MarkdownParser, ParserRegistry, TextParser
from .rag import (
    AnswerClaim,
    AnswerEvaluation,
    AnswerEvaluator,
    AnswerGenerator,
    Citation,
    DraftAnswer,
    EvidenceExcerpt,
    RAGPipeline,
    RAGResult,
    SourceAttribution,
    assemble_context,
    evaluate_answer,
)
from .research import (
    QuestionDecomposer,
    ResearchOrchestrator,
    ResearchStore,
    RuleBasedDecomposer,
    SQLiteResearchStore,
    SqliteResearchStore,
    find_contradictions,
)
from .retrieval import HybridKnowledgeRetriever
from .service import KnowledgeService
from .store import SQLiteKnowledgeIndex, SqliteKnowledgeIndex

__all__ = [
    "AnswerClaim",
    "AnswerEvaluation",
    "AnswerEvaluator",
    "AnswerGenerator",
    "CSVParser",
    "Chunk",
    "Chunker",
    "Citation",
    "Document",
    "DraftAnswer",
    "EmbeddingProvider",
    "EvidenceExcerpt",
    "FixedWindowChunker",
    "HybridKnowledgeRetriever",
    "JSONParser",
    "KnowledgeIndex",
    "KnowledgeRetriever",
    "KnowledgeScope",
    "KnowledgeService",
    "MarkdownParser",
    "ParagraphChunker",
    "ParsedDocument",
    "Parser",
    "ParserRegistry",
    "QuestionDecomposer",
    "RAGPipeline",
    "RAGResult",
    "ResearchOrchestrator",
    "ResearchStore",
    "RuleBasedDecomposer",
    "SQLiteKnowledgeIndex",
    "SQLiteResearchStore",
    "Scope",
    "SearchHit",
    "SearchQuery",
    "SourceAttribution",
    "SqliteKnowledgeIndex",
    "SqliteResearchStore",
    "TextParser",
    "assemble_context",
    "evaluate_answer",
    "find_contradictions",
]
