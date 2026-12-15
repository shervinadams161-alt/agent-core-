# Agent Core — Advanced Unified Architecture

## Overview
`agent_core` consolidates the canonical management foundation (`arena/769e6526-agent-core`, commit `ceddf1acd7627b1140113f000c04e0d86354c501`) with goal-oriented reasoning (`arena/ad77635c-agent-core`), layered hybrid memory, multi-agent supervisor coordination, parallel DAG workflow orchestration, provider circuit breaking & budget management, and scoped per-agent identity (`arena/9a0b2d66-agent-core`, `arena/e1ce0f85-agent-core`).

## Composition Root (`agent_core/bootstrap.py`)
`build_container()` wires all subsystems into a single `Container` without circular dependencies:
- **Identity & Permissions**: `TokenAuthority` (`permissions/identity.py`), `Policy` (`permissions/policy.py`)
- **Core Services**: `AgentService`, `AgentLifecycleService`, `SessionService`, `TaskService`, `StepService`, `ApprovalService`, `ProposalService`
- **Reasoning**: `GoalManager`, `PlanningEngine`, `GoalRunner`, `ThreadPoolPlanOrchestrator`, `ReasoningOrchestrationBridge`
- **Workflow**: `WorkflowEngine` (`workflow/engine.py`), `plan_to_workflow` (`workflow/spec.py`)
- **Multi-Agent**: `CapabilityRegistry`, `AgentMessageBus`, `SupervisorAgent` (`multi_agent/`)
- **Memory**: `SqliteMemoryStore`, `MemoryService`, `HybridMemoryRetriever`, `MemoryConsolidator`, `ContextOptimizer`
- **Providers & Tools**: `ProviderRegistry`, `ModelRouter`, `CircuitBreaker`, `BudgetLedger`, `ProviderPerformanceTracker`, `ToolRegistry`, `ToolGovernanceService`, `ToolIdempotencyStore`, `ToolHealthMonitor`
- **Observability**: `EventBus`, `Tracer`, `MetricsRegistry`, `PersistedStatistics`, `Diagnostics`, `SystemEvaluator`, `RegressionDetector`
