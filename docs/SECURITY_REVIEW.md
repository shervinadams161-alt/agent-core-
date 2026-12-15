# Security & Isolation Review

## Implemented Controls
1. **Default-Deny Tool Governance**: `agent_core/permissions/policy.py` enforces explicit `allowed_tools` grants and argument-bound one-use approvals.
2. **Per-Agent Scoped Identity (`agent_core/permissions/identity.py`)**: `TokenAuthority` issues and verifies HMAC-SHA256 signed, expiring, per-agent scoped tokens (`AgentIdentity`) alongside existing operator/API token checks.
3. **Cross-Agent Isolation**: `AgentMessage` rejects credential/secret payload keys (`api_key`, `secret`, `password`, `bearer_token`) and `AgentMessageBus` enforces explicit route policies.
4. **Memory Isolation**: `MemoryService` enforces `MemoryPermissions` (`shared_requires_operator` verified in tests).
5. **Secret Redaction**: `observability/redaction.py` redacts registered secrets from logs and error contexts.

## Remaining Security Boundaries
- Local Python tool/extension execution runs in-process without OS container/cgroups sandboxing.
- SQLite storage does not implement application-level encryption at rest.
