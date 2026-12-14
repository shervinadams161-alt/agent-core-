"""Scoped, local knowledge ingestion, retrieval and research."""
from .models import (Chunk, Chunker, Document, EmbeddingProvider, KnowledgeIndex, KnowledgeRetriever,
                     ParsedDocument, Parser, Scope, SearchHit, SearchQuery)
from .parsers import CSVParser, JSONParser, MarkdownParser, ParserRegistry, TextParser
from .chunking import FixedWindowChunker, ParagraphChunker
from .index import SQLiteKnowledgeIndex
from .retrieval import HybridKnowledgeRetriever
from .rag import (AnswerClaim, AnswerEvaluation, AnswerEvaluator, AnswerGenerator, Citation, DraftAnswer, EvidenceExcerpt,
                  RAGPipeline, RAGResult, SourceAttribution, assemble_context, evaluate_answer)
from .research import (QuestionDecomposer, ResearchOrchestrator, ResearchStore, RuleBasedDecomposer,
                       SQLiteResearchStore, find_contradictions)

__all__ = ['Chunk', 'Chunker', 'Document', 'EmbeddingProvider', 'KnowledgeIndex', 'KnowledgeRetriever', 'ParsedDocument',
           'Parser', 'Scope', 'SearchHit', 'SearchQuery', 'CSVParser', 'JSONParser', 'MarkdownParser', 'ParserRegistry',
           'TextParser', 'FixedWindowChunker', 'ParagraphChunker', 'SQLiteKnowledgeIndex', 'HybridKnowledgeRetriever',
           'AnswerClaim', 'AnswerEvaluation', 'AnswerEvaluator', 'AnswerGenerator', 'Citation', 'DraftAnswer', 'EvidenceExcerpt', 'RAGPipeline',
           'RAGResult', 'SourceAttribution', 'assemble_context', 'evaluate_answer', 'QuestionDecomposer', 'ResearchOrchestrator',
           'ResearchStore', 'RuleBasedDecomposer', 'SQLiteResearchStore', 'find_contradictions']
