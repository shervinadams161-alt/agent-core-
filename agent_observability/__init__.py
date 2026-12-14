"""Content-minimizing observability, deterministic evaluation and analytics."""
from .core import Scope, Span, TelemetryStore, TraceContext, Tracer, classify_failure, redact
from .store import SQLiteTelemetryStore
from .analytics import failure_analytics, summarize
from .evaluation import DeterministicEvaluator, EvaluationCase, EvaluationResult, Evaluator
from .benchmark import compare_baseline, run_benchmark
from .integrations import (ObservedKnowledgeIndex, ObservedKnowledgeRetriever, ObservedMemoryRetriever, ObservedMemoryStore,
                           ObservedModelRouter, ObservedProviderAdapter, ObservedRAGPipeline, ObservedResearchOrchestrator,
                           ObservedResearchStore, ObservedTaskExecutor, ObservedToolEngine, ObservedWorkflowEngine)

__all__ = ['Scope','Span','TelemetryStore','TraceContext','Tracer','classify_failure','redact','SQLiteTelemetryStore',
           'failure_analytics','summarize','DeterministicEvaluator','EvaluationCase','EvaluationResult','Evaluator',
           'compare_baseline','run_benchmark','ObservedKnowledgeIndex','ObservedKnowledgeRetriever','ObservedMemoryRetriever',
           'ObservedMemoryStore','ObservedModelRouter','ObservedProviderAdapter','ObservedRAGPipeline','ObservedResearchOrchestrator',
           'ObservedResearchStore','ObservedTaskExecutor','ObservedToolEngine','ObservedWorkflowEngine']
