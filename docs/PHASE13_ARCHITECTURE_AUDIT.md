# Phase 13 architecture audit

## Method and package graph

`python scripts/audit_imports.py` parses all first-party package Python files using `ast`, inventories absolute `import`/`from` declarations (including those inside functions), and computes cross-package strongly connected groups. Result:

| Package | Direct first-party package imports |
| --- | --- |
| agent_memory | none |
| agent_tools | none |
| agent_workflow | agent_tools |
| agent_knowledge | agent_memory, agent_tools |
| agent_models | agent_knowledge, agent_tools |
| agent_observability | agent_tools |

No cross-package cycles are found in this static inventory. The script does not inspect module-level cycles within a package, dynamic imports, runtime object dependencies or external packages; this is not a proof of architectural independence. CI runs the check. The `agent_models` dependency on `agent_knowledge` arises from its optional RAG bridge; importing the model package thus also imports knowledge abstractions. Knowledge depends on memory's embedding protocol, and workflow/models/knowledge share tool JSON validation. Observability wrappers depend on component interfaces and host-supplied instances despite few static imports. These are real coupling points even when acyclic.

## Findings and required resolutions

1. **Critical for the requested platform:** there is no objective decomposition/reasoning, actual agent supervisor, typed peer bus or integrated lifecycle. Implement and security-review these with concrete contracts and integration tests; test adapters cannot substitute.
2. **Critical for multi-tenant deployment:** no authenticated API or shared authorization/delegation context, no per-agent isolation. Owner/project/principal inputs are host assertions and scope wrappers are opt-in. Define authenticated identity, authorization propagation, trust boundaries and adversarial cross-tenant/agent tests before exposure. Do not treat workflow or telemetry scopes as authentication.
3. **High:** independent workflow and model deadlines, cooperative cancellation and trusted in-process adapters leave resource and side-effect risks. Define a shared deadline/cancellation contract and enforce it via isolated infrastructure; reconcile uncertain outcomes. A timed-out worker may continue.
4. **High:** separate SQLite stores, process-local governance/budget state and no cross-store atomicity or exactly-once guarantees. Define durable audit/approval/idempotency/budget, reconciliation, backup and recovery policies, including failure injection across store boundaries.
5. **High:** source/model output and task adapters cross trust boundaries. Documents are not instructions; tool authorization depends on host policy and isolated runtime, not descriptions or an agent's claims. Citation matching is not factual entailment.
6. **Medium:** observability is explicit opt-in and best-effort, traces across resumed runs are not automatically correlated, retention needs scheduling and scope hashing is pseudonymization. It is not a tamper-proof security audit.
7. **Medium:** no unified configuration contract; scope, policy, timeout and resource limits must be aligned manually. Provider capabilities and pricing must be explicitly supplied and real integrations independently verified.

## Interface, compatibility and consistency

Workflow definitions are separate from execution and validate schemas/dependencies; tool and model adapters use typed Python contracts. These do not create a cross-subsystem identity or a shared agent message protocol. No existing subsystem API or memory data format is changed by this audit. SQLite checkpoints and other stores are individually persisted, not transactionally coordinated. Owner scoping and negative access tests validate specific component calls, not independent authentication or complete agent isolation. Shared abstractions and coupling above warrant architectural review; no refactor was justified solely to reduce static edges.
