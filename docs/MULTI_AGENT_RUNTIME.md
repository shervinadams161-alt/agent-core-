# Multi-Agent Runtime Integration

## Overview

`CapabilityRegistry`, `AgentMessageBus`, and `SupervisorAgent` (`agent_core/multi_agent/`) are connected to the canonical `AgentService`, `SessionService`, `TaskService`, and `SequentialRuntime`.

- **Capability Discovery (`CapabilityRegistry.sync_from_agent_service`)**: Discovers registered agents from `AgentService`, maps `AgentStatus` (`ARCHIVED`/`SUSPENDED`/`FAILED` -> `UNHEALTHY`, `BUSY` -> `DEGRADED`, others -> `HEALTHY`), and populates capabilities from `agent.capabilities | agent.allowed_tools`.
- **Canonical Runtime Delegation (`SupervisorAgent.coordinate_runtime`)**: Routes each `DelegatedStep` to a healthy capable agent, creates/activates a session via `SessionService`, creates and enqueues a canonical task via `TaskService`, and executes it through `SequentialRuntime.execute(task.id)`.
- **API Exposure**: `POST /v1/supervisor/coordinate` exposes multi-agent runtime coordination over `/v1`.
