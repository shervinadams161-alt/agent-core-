# Multi-Agent Intelligence & Supervisor Coordination

## Modules (`agent_core/multi_agent/`)
- `contracts.py`: `AgentRole`, `AgentProfile`, `AgentHealth`, `AgentMessage`, `MessageType`, `DelegationPolicy`, `DelegationResult`.
- `registry.py`: `CapabilityRegistry` for thread-safe capability discovery and health-ranked agent selection (`healthy` -> `degraded`, excluding `unhealthy`).
- `bus.py`: `AgentMessageBus` enforcing route authorization, blocking sensitive keys (`api_key`, `secret`, `password`, `bearer_token`) in cross-agent payloads, and emitting audit events to `EventBus`.
- `supervisor.py`: `SupervisorAgent` coordinating `DelegatedStep` batches in parallel with `ResultVerifier` checks and automatic failover to backup agents.
