"""Ordered, idempotent schema migrations.

Migrations are append-only: never edit a shipped migration, add a new one.
``apply_migrations`` records each version in ``schema_migrations`` and applies
only the missing ones, so startup is safe to repeat and upgrades are auditable.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Migration:
    version: int
    name: str
    sql: tuple[str, ...]


MIGRATIONS: tuple[Migration, ...] = (
    Migration(
        version=1,
        name="initial_schema",
        sql=(
            """
            CREATE TABLE agents (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL UNIQUE,
                description TEXT NOT NULL,
                version TEXT NOT NULL,
                status TEXT NOT NULL,
                status_reason TEXT,
                capabilities TEXT NOT NULL,
                allowed_tools TEXT NOT NULL,
                max_tool_calls_per_task INTEGER NOT NULL,
                metadata TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE sessions (
                id TEXT PRIMARY KEY,
                agent_id TEXT NOT NULL REFERENCES agents(id) ON DELETE RESTRICT,
                status TEXT NOT NULL,
                status_reason TEXT,
                title TEXT NOT NULL,
                metadata TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                ended_at TEXT
            )
            """,
            """
            CREATE INDEX idx_sessions_agent ON sessions(agent_id)
            """,
            """
            CREATE TABLE tasks (
                id TEXT PRIMARY KEY,
                agent_id TEXT NOT NULL REFERENCES agents(id) ON DELETE RESTRICT,
                session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE RESTRICT,
                title TEXT NOT NULL,
                input TEXT NOT NULL,
                status TEXT NOT NULL,
                status_reason TEXT,
                result TEXT,
                error TEXT,
                tool_calls INTEGER NOT NULL DEFAULT 0,
                metadata TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                started_at TEXT,
                ended_at TEXT
            )
            """,
            """
            CREATE INDEX idx_tasks_agent ON tasks(agent_id)
            """,
            """
            CREATE INDEX idx_tasks_session ON tasks(session_id)
            """,
            """
            CREATE INDEX idx_tasks_status ON tasks(status)
            """,
            """
            CREATE TABLE task_transitions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
                from_status TEXT,
                to_status TEXT NOT NULL,
                reason TEXT,
                actor TEXT NOT NULL,
                trace_id TEXT,
                occurred_at TEXT NOT NULL
            )
            """,
            """
            CREATE INDEX idx_task_transitions_task ON task_transitions(task_id)
            """,
            """
            CREATE TABLE approvals (
                id TEXT PRIMARY KEY,
                agent_id TEXT NOT NULL REFERENCES agents(id) ON DELETE RESTRICT,
                task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
                session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE RESTRICT,
                tool_name TEXT NOT NULL,
                arguments TEXT NOT NULL,
                status TEXT NOT NULL,
                reason TEXT NOT NULL,
                requested_at TEXT NOT NULL,
                expires_at TEXT NOT NULL,
                decided_at TEXT,
                decided_by TEXT,
                decision_reason TEXT
            )
            """,
            """
            CREATE INDEX idx_approvals_task ON approvals(task_id)
            """,
            """
            CREATE TABLE tool_executions (
                id TEXT PRIMARY KEY,
                task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
                agent_id TEXT NOT NULL REFERENCES agents(id) ON DELETE RESTRICT,
                tool_name TEXT NOT NULL,
                arguments TEXT NOT NULL,
                ok INTEGER NOT NULL,
                output TEXT,
                error TEXT,
                duration_ms REAL NOT NULL,
                approval_id TEXT,
                trace_id TEXT,
                created_at TEXT NOT NULL
            )
            """,
            """
            CREATE INDEX idx_tool_executions_task ON tool_executions(task_id)
            """,
            """
            CREATE TABLE events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                event_type TEXT NOT NULL,
                aggregate_type TEXT NOT NULL,
                aggregate_id TEXT NOT NULL,
                payload TEXT NOT NULL,
                trace_id TEXT,
                occurred_at TEXT NOT NULL
            )
            """,
            """
            CREATE INDEX idx_events_aggregate ON events(aggregate_type, aggregate_id)
            """,
            """
            CREATE INDEX idx_events_type ON events(event_type)
            """,
        ),
    ),
    Migration(
        version=2,
        name="model_router_and_providers",
        sql=(
            # Agent-level model configuration: system instructions are kept
            # separate from conversation messages, plus optional model prefs.
            "ALTER TABLE agents ADD COLUMN system_prompt TEXT NOT NULL DEFAULT ''",
            "ALTER TABLE agents ADD COLUMN preferred_provider TEXT",
            "ALTER TABLE agents ADD COLUMN preferred_model TEXT",
            # Conversation transcript. System instructions are NOT stored here.
            """
            CREATE TABLE messages (
                id TEXT PRIMARY KEY,
                session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE RESTRICT,
                task_id TEXT,
                role TEXT NOT NULL,
                content TEXT NOT NULL,
                tool_calls TEXT NOT NULL,
                metadata TEXT NOT NULL,
                dedupe_key TEXT,
                created_at TEXT NOT NULL
            )
            """,
            """
            CREATE INDEX idx_messages_session ON messages(session_id)
            """,
            """
            CREATE UNIQUE INDEX idx_messages_dedupe
                ON messages(session_id, dedupe_key) WHERE dedupe_key IS NOT NULL
            """,
            # Model invocation metadata only: no prompt/response text, no secrets.
            """
            CREATE TABLE model_invocations (
                id TEXT PRIMARY KEY,
                request_id TEXT NOT NULL,
                task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
                session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE RESTRICT,
                agent_id TEXT NOT NULL REFERENCES agents(id) ON DELETE RESTRICT,
                provider TEXT NOT NULL,
                model TEXT NOT NULL,
                status TEXT NOT NULL,
                request_status TEXT NOT NULL,
                response_status TEXT NOT NULL,
                finish_reason TEXT,
                provider_request_id TEXT,
                usage TEXT,
                latency_ms REAL NOT NULL,
                attempts INTEGER NOT NULL,
                retry_count INTEGER NOT NULL,
                error_code TEXT,
                error_classification TEXT,
                error_message TEXT,
                routing TEXT NOT NULL,
                streamed INTEGER NOT NULL,
                created_at TEXT NOT NULL
            )
            """,
            """
            CREATE INDEX idx_model_invocations_task ON model_invocations(task_id)
            """,
            """
            CREATE INDEX idx_model_invocations_session ON model_invocations(session_id)
            """,
            # Model-generated tool-call proposals, gated by permissions/approvals.
            """
            CREATE TABLE tool_proposals (
                id TEXT PRIMARY KEY,
                task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
                session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE RESTRICT,
                agent_id TEXT NOT NULL REFERENCES agents(id) ON DELETE RESTRICT,
                model_invocation_id TEXT,
                position INTEGER NOT NULL,
                tool_name TEXT NOT NULL,
                arguments TEXT NOT NULL,
                status TEXT NOT NULL,
                approval_id TEXT,
                execution_id TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """,
            """
            CREATE INDEX idx_tool_proposals_task ON tool_proposals(task_id)
            """,
        ),
    ),
    Migration(
        version=3,
        name="task_scheduling_and_orchestration",
        sql=(
            # Scheduling / dependency / timeout / retry columns.  Existing rows
            # keep working: normal priority, no dependencies, one attempt.
            "ALTER TABLE tasks ADD COLUMN priority TEXT NOT NULL DEFAULT 'normal'",
            "ALTER TABLE tasks ADD COLUMN depends_on TEXT NOT NULL DEFAULT '[]'",
            "ALTER TABLE tasks ADD COLUMN timeout_seconds REAL",
            "ALTER TABLE tasks ADD COLUMN max_attempts INTEGER NOT NULL DEFAULT 1",
            "ALTER TABLE tasks ADD COLUMN attempt INTEGER NOT NULL DEFAULT 0",
            "ALTER TABLE tasks ADD COLUMN next_attempt_at TEXT",
            "ALTER TABLE tasks ADD COLUMN not_before TEXT",
            """
            CREATE INDEX idx_tasks_queue ON tasks(status, priority, created_at)
            """,
            # One row per execution attempt (retry history).
            """
            CREATE TABLE task_attempts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
                attempt INTEGER NOT NULL,
                status TEXT NOT NULL,
                reason TEXT,
                error TEXT,
                result TEXT,
                started_at TEXT NOT NULL,
                ended_at TEXT,
                UNIQUE(task_id, attempt)
            )
            """,
            """
            CREATE INDEX idx_task_attempts_task ON task_attempts(task_id)
            """,
            # One row per plan step: the orchestration checkpoint.
            """
            CREATE TABLE task_steps (
                id TEXT PRIMARY KEY,
                task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
                position INTEGER NOT NULL,
                step_id TEXT,
                tool TEXT NOT NULL,
                arguments TEXT NOT NULL,
                depends_on TEXT NOT NULL DEFAULT '[]',
                status TEXT NOT NULL,
                attempt INTEGER NOT NULL DEFAULT 0,
                approval_id TEXT,
                execution_id TEXT,
                output TEXT,
                error TEXT,
                started_at TEXT,
                ended_at TEXT,
                updated_at TEXT NOT NULL,
                UNIQUE(task_id, position)
            )
            """,
            """
            CREATE INDEX idx_task_steps_task ON task_steps(task_id)
            """,
        ),
    ),
    Migration(
        version=4,
        name="memory_and_session_expiry",
        sql=(
            # Session expiry: an absolute deadline plus a last-activity stamp.
            # Existing sessions never expire (NULL).
            "ALTER TABLE sessions ADD COLUMN expires_at TEXT",
            "ALTER TABLE sessions ADD COLUMN last_activity_at TEXT",
            # Durable memory records.  ``key_namespace`` is the key space of a
            # keyed record (scope + session); the partial unique index keeps at
            # most one *active* record per key while history stays intact.
            """
            CREATE TABLE memories (
                id TEXT PRIMARY KEY,
                agent_id TEXT NOT NULL REFERENCES agents(id) ON DELETE RESTRICT,
                session_id TEXT REFERENCES sessions(id) ON DELETE RESTRICT,
                scope TEXT NOT NULL,
                kind TEXT NOT NULL,
                key TEXT,
                key_namespace TEXT NOT NULL,
                content TEXT NOT NULL,
                data TEXT NOT NULL,
                tags TEXT NOT NULL,
                importance REAL NOT NULL,
                confidence REAL NOT NULL,
                source TEXT NOT NULL,
                status TEXT NOT NULL,
                version INTEGER NOT NULL,
                supersedes_id TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                expires_at TEXT
            )
            """,
            """
            CREATE INDEX idx_memories_agent ON memories(agent_id, status)
            """,
            """
            CREATE INDEX idx_memories_session ON memories(session_id)
            """,
            """
            CREATE UNIQUE INDEX idx_memories_key
                ON memories(agent_id, key_namespace, key)
                WHERE key IS NOT NULL AND status = 'active'
            """,
        ),
    ),
    Migration(
        version=5,
        name="approval_risk_level",
        sql=(
            # Risk level of the tool an approval was requested for.  Rows
            # created before risk levels existed were all for ``sensitive``
            # tools, whose precise level is unknown: they backfill to the
            # conservative ``high``.
            "ALTER TABLE approvals ADD COLUMN risk TEXT NOT NULL DEFAULT 'high'",
        ),
    ),
    Migration(
        version=6,
        name="deep_integration_persistence",
        sql=(
            """
            CREATE TABLE tool_idempotency (
                scope_key TEXT PRIMARY KEY,
                tool_name TEXT NOT NULL,
                result_json TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE workflows (
                id TEXT PRIMARY KEY,
                version TEXT NOT NULL,
                status TEXT NOT NULL,
                outputs_json TEXT NOT NULL,
                records_json TEXT NOT NULL,
                error TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE goals (
                id TEXT PRIMARY KEY,
                description TEXT NOT NULL,
                priority INTEGER NOT NULL,
                parent_id TEXT,
                status TEXT NOT NULL,
                result TEXT,
                error TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """,
        ),
    ),
    Migration(
        version=7,
        name="persistent_provider_budget_ledger",
        sql=(
            """
            CREATE TABLE provider_budget_ledger (
                reservation_id TEXT PRIMARY KEY,
                state TEXT NOT NULL CHECK (
                    state IN ('reserved', 'settled', 'released', 'uncertain')
                ),
                reserved_tokens INTEGER NOT NULL CHECK (reserved_tokens >= 0),
                estimated_cost_usd REAL CHECK (
                    estimated_cost_usd IS NULL OR estimated_cost_usd >= 0
                ),
                actual_tokens INTEGER CHECK (actual_tokens IS NULL OR actual_tokens >= 0),
                actual_cost_usd REAL CHECK (actual_cost_usd IS NULL OR actual_cost_usd >= 0),
                usage_json TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """,
            "CREATE INDEX idx_provider_budget_state ON provider_budget_ledger(state)",
        ),
    ),
    Migration(
        version=8,
        name="multi_step_plans",
        sql=(
            """
            CREATE TABLE plans (
                id TEXT PRIMARY KEY,
                goal TEXT NOT NULL,
                status TEXT NOT NULL,
                revision INTEGER NOT NULL CHECK (revision >= 1),
                strategy TEXT NOT NULL,
                steps_json TEXT NOT NULL,
                verification_json TEXT NOT NULL,
                history_json TEXT NOT NULL,
                owner_agent_id TEXT,
                agent_id TEXT,
                session_id TEXT,
                task_id TEXT,
                pending_approval_id TEXT,
                error TEXT,
                result TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """,
            "CREATE INDEX idx_plans_status ON plans(status)",
            "CREATE INDEX idx_plans_owner ON plans(owner_agent_id)",
            "CREATE INDEX idx_plans_agent ON plans(agent_id)",
            "CREATE INDEX idx_plans_task ON plans(task_id)",
        ),
    ),
    Migration(
        version=9,
        name="advanced_planning_state",
        sql=(
            # Plan-level execution/replanning/evaluation state.  Existing rows
            # keep deterministic defaults and remain backward compatible.
            "ALTER TABLE plans ADD COLUMN execution_mode TEXT NOT NULL DEFAULT 'sequential'",
            "ALTER TABLE plans ADD COLUMN max_concurrent INTEGER NOT NULL DEFAULT 1",
            "ALTER TABLE plans ADD COLUMN replanning_count INTEGER NOT NULL DEFAULT 0",
            "ALTER TABLE plans ADD COLUMN evaluation_json TEXT",
            "ALTER TABLE plans ADD COLUMN budget_json TEXT NOT NULL DEFAULT '{}'",
            "ALTER TABLE plans ADD COLUMN deadline_at TEXT",
            "ALTER TABLE plans ADD COLUMN goal_spec_json TEXT NOT NULL DEFAULT '{}'",
            "ALTER TABLE plans ADD COLUMN auto_replan INTEGER NOT NULL DEFAULT 0",
            """
            CREATE TABLE plan_steps (
                plan_id TEXT NOT NULL REFERENCES plans(id) ON DELETE CASCADE,
                revision INTEGER NOT NULL,
                step_id TEXT NOT NULL,
                status TEXT NOT NULL,
                task_id TEXT,
                agent_id TEXT,
                approval_id TEXT,
                output_json TEXT,
                error_json TEXT,
                attempts INTEGER NOT NULL DEFAULT 0,
                started_at TEXT,
                ended_at TEXT,
                preserved INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (plan_id, revision, step_id)
            )
            """,
            "CREATE INDEX idx_plan_steps_plan_revision ON plan_steps(plan_id, revision)",
            "CREATE INDEX idx_plan_steps_status ON plan_steps(status)",
            "CREATE INDEX idx_plan_steps_task ON plan_steps(task_id)",
            "CREATE INDEX idx_plans_replanning ON plans(replanning_count)",
        ),
    ),
    Migration(
        version=10,
        name="plan_delegation_authority",
        sql=(
            # Authority is a first-class plan attribute, not advisory goal
            # metadata: automatic replanning must not widen it.
            "ALTER TABLE plans ADD COLUMN delegation_allowed INTEGER NOT NULL DEFAULT 1",
        ),
    ),
    Migration(
        version=11,
        name="multi_agent_durable_state",
        sql=(
            # One versioned row per coordination mission. Updates use
            # compare-and-swap on ``version`` so two writers cannot both win.
            """
            CREATE TABLE IF NOT EXISTS coordination_missions (
                mission_id TEXT PRIMARY KEY,
                trace_id TEXT NOT NULL,
                status TEXT NOT NULL,
                version INTEGER NOT NULL DEFAULT 1 CHECK (version >= 1),
                state_json TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """,
            # Append-only checkpoints. Each stores a sha256 of its payload so a
            # corrupted or tampered checkpoint is detected before resume.
            """
            CREATE TABLE IF NOT EXISTS coordination_checkpoints (
                checkpoint_id TEXT PRIMARY KEY,
                mission_id TEXT NOT NULL REFERENCES coordination_missions(mission_id),
                seq INTEGER NOT NULL CHECK (seq >= 1),
                mission_version INTEGER NOT NULL,
                payload_json TEXT NOT NULL,
                payload_sha256 TEXT NOT NULL,
                created_at TEXT NOT NULL,
                UNIQUE (mission_id, seq)
            )
            """,
            # Shared memory namespaces: a namespace names a set of memory
            # records that several agents may read; ownership stays in
            # MemoryService.
            """
            CREATE TABLE IF NOT EXISTS shared_memory_namespaces (
                namespace TEXT PRIMARY KEY,
                owner_agent_id TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS shared_memory_entries (
                namespace TEXT NOT NULL REFERENCES shared_memory_namespaces(namespace),
                memory_id TEXT NOT NULL,
                written_by TEXT NOT NULL,
                trace_id TEXT,
                created_at TEXT NOT NULL,
                PRIMARY KEY (namespace, memory_id)
            )
            """,
            # Namespace membership: only listed agents may publish to a namespace.
            """
            CREATE TABLE IF NOT EXISTS shared_memory_members (
                namespace TEXT NOT NULL REFERENCES shared_memory_namespaces(namespace),
                agent_id TEXT NOT NULL,
                PRIMARY KEY (namespace, agent_id)
            )
            """,
            # Content-addressed artifacts: metadata only; bytes live in the
            # artifact store backend keyed by sha256.
            """
            CREATE TABLE IF NOT EXISTS coordination_artifacts (
                artifact_id TEXT PRIMARY KEY,
                mission_id TEXT NOT NULL,
                sha256 TEXT NOT NULL,
                size_bytes INTEGER NOT NULL CHECK (size_bytes >= 0),
                media_type TEXT NOT NULL,
                produced_by TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
            """,
            "CREATE INDEX IF NOT EXISTS ix_coordination_artifacts_mission "
            "ON coordination_artifacts(mission_id)",
        ),
    ),
    Migration(
        version=12,
        name="scoped_budget_accounting",
        # Additive only: legacy REAL cost columns stay readable.  New exact cost
        # values are kept as decimal TEXT alongside them.  Rows written before this
        # migration have NULL/0 defaults and are read as "split unknown".
        sql=(
            "ALTER TABLE provider_budget_ledger ADD COLUMN reserved_input_tokens "
            "INTEGER NOT NULL DEFAULT 0 CHECK (reserved_input_tokens >= 0)",
            "ALTER TABLE provider_budget_ledger ADD COLUMN reserved_output_tokens "
            "INTEGER NOT NULL DEFAULT 0 CHECK (reserved_output_tokens >= 0)",
            "ALTER TABLE provider_budget_ledger ADD COLUMN reserved_split_known "
            "INTEGER NOT NULL DEFAULT 0 CHECK (reserved_split_known IN (0, 1))",
            "ALTER TABLE provider_budget_ledger ADD COLUMN reserved_cost_text TEXT",
            "ALTER TABLE provider_budget_ledger ADD COLUMN estimated_cost_text TEXT",
            "ALTER TABLE provider_budget_ledger ADD COLUMN actual_input_tokens INTEGER "
            "CHECK (actual_input_tokens IS NULL OR actual_input_tokens >= 0)",
            "ALTER TABLE provider_budget_ledger ADD COLUMN actual_output_tokens INTEGER "
            "CHECK (actual_output_tokens IS NULL OR actual_output_tokens >= 0)",
            "ALTER TABLE provider_budget_ledger ADD COLUMN actual_cost_text TEXT",
            "ALTER TABLE provider_budget_ledger ADD COLUMN cached_input_tokens "
            "INTEGER NOT NULL DEFAULT 0 CHECK (cached_input_tokens >= 0)",
            "ALTER TABLE provider_budget_ledger ADD COLUMN usage_source TEXT "
            "CHECK (usage_source IS NULL OR usage_source IN ('provider', 'estimated', 'unknown'))",
            "ALTER TABLE provider_budget_ledger ADD COLUMN pricing_version TEXT",
            "ALTER TABLE provider_budget_ledger ADD COLUMN pricing_status TEXT",
            "ALTER TABLE provider_budget_ledger ADD COLUMN overrun INTEGER NOT NULL DEFAULT 0",
            "ALTER TABLE provider_budget_ledger ADD COLUMN cost_known INTEGER NOT NULL DEFAULT 1",
            "ALTER TABLE provider_budget_ledger ADD COLUMN provider TEXT",
            "ALTER TABLE provider_budget_ledger ADD COLUMN model TEXT",
            # Budget scopes attached to each reservation (agent, task, role, ...).
            """
            CREATE TABLE IF NOT EXISTS provider_budget_scopes (
                reservation_id TEXT NOT NULL,
                scope_key TEXT NOT NULL,
                PRIMARY KEY (reservation_id, scope_key)
            )
            """,
            "CREATE INDEX IF NOT EXISTS ix_provider_budget_scopes_key "
            "ON provider_budget_scopes(scope_key)",
            # Per-scope hard limits; any NULL dimension is unlimited.
            """
            CREATE TABLE IF NOT EXISTS budget_scope_limits (
                scope_key TEXT PRIMARY KEY,
                max_total_tokens INTEGER CHECK (max_total_tokens IS NULL OR max_total_tokens >= 0),
                max_input_tokens INTEGER CHECK (max_input_tokens IS NULL OR max_input_tokens >= 0),
                max_output_tokens INTEGER CHECK (
                    max_output_tokens IS NULL OR max_output_tokens >= 0
                ),
                max_cost_text TEXT,
                warn_fraction REAL NOT NULL CHECK (warn_fraction > 0 AND warn_fraction <= 1),
                updated_at TEXT NOT NULL
            )
            """,
            # Append-only trail of limit changes, reallocations, resets and ignored
            # conflicting settlements.
            """
            CREATE TABLE IF NOT EXISTS budget_audit (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                at TEXT NOT NULL,
                action TEXT NOT NULL,
                scope_key TEXT,
                actor TEXT NOT NULL,
                reason TEXT NOT NULL,
                detail_json TEXT NOT NULL
            )
            """,
        ),
    ),
    Migration(
        version=13,
        name="shared_memory_and_artifact_security",
        # Additive only. Shared memory gains namespace kinds, member roles and a
        # namespace-unique active key (versions live in memory_records). Artifacts gain
        # names, versions, task association, expiry and soft deletion, plus grant, pin
        # and lineage tables.
        sql=(
            "ALTER TABLE shared_memory_namespaces ADD COLUMN kind TEXT NOT NULL DEFAULT 'team' "
            "CHECK (kind IN ('team', 'mission', 'task', 'private'))",
            "ALTER TABLE shared_memory_namespaces ADD COLUMN scope_id TEXT",
            "ALTER TABLE shared_memory_members ADD COLUMN role TEXT NOT NULL DEFAULT 'writer' "
            "CHECK (role IN ('reader', 'writer', 'admin'))",
            "ALTER TABLE shared_memory_entries ADD COLUMN key TEXT",
            "ALTER TABLE shared_memory_entries ADD COLUMN status TEXT NOT NULL DEFAULT 'active' "
            "CHECK (status IN ('active', 'deleted'))",
            # Backfill legacy rows before the unique index exists. Owners become admins
            # (the column default is writer); each binding takes its record's key.
            "UPDATE shared_memory_members SET role = 'admin' WHERE EXISTS (SELECT 1 FROM "
            "shared_memory_namespaces n WHERE n.namespace = shared_memory_members.namespace "
            "AND n.owner_agent_id = shared_memory_members.agent_id)",
            "UPDATE shared_memory_entries SET key = (SELECT m.key FROM memories m "
            "WHERE m.id = shared_memory_entries.memory_id)",
            "CREATE UNIQUE INDEX ux_shared_memory_active_key "
            "ON shared_memory_entries(namespace, key) "
            "WHERE status = 'active' AND key IS NOT NULL",
            "ALTER TABLE coordination_artifacts ADD COLUMN name TEXT",
            "ALTER TABLE coordination_artifacts ADD COLUMN version INTEGER NOT NULL DEFAULT 1 "
            "CHECK (version >= 1)",
            "ALTER TABLE coordination_artifacts ADD COLUMN task_id TEXT",
            "ALTER TABLE coordination_artifacts ADD COLUMN status TEXT NOT NULL DEFAULT 'active' "
            "CHECK (status IN ('active', 'deleted'))",
            "ALTER TABLE coordination_artifacts ADD COLUMN expires_at TEXT",
            "ALTER TABLE coordination_artifacts ADD COLUMN deleted_at TEXT",
            "ALTER TABLE coordination_artifacts ADD COLUMN storage_backend TEXT NOT NULL "
            "DEFAULT 'local'",
            "CREATE UNIQUE INDEX ux_coordination_artifacts_version ON "
            "coordination_artifacts(mission_id, name, version) WHERE name IS NOT NULL",
            "CREATE INDEX ix_coordination_artifacts_task ON coordination_artifacts(task_id)",
            "CREATE INDEX ix_coordination_artifacts_sha ON coordination_artifacts(sha256)",
            # Read access granted to one agent by the artifact's owner or an operator.
            """
            CREATE TABLE artifact_grants (
                artifact_id TEXT NOT NULL REFERENCES coordination_artifacts(artifact_id)
                    ON DELETE CASCADE,
                agent_id TEXT NOT NULL,
                granted_by TEXT NOT NULL,
                created_at TEXT NOT NULL,
                PRIMARY KEY (artifact_id, agent_id)
            )
            """,
            # A pin is a live reference (task result, checkpoint, memory). Pinned
            # artifacts are never purged.
            """
            CREATE TABLE artifact_pins (
                artifact_id TEXT NOT NULL REFERENCES coordination_artifacts(artifact_id),
                holder_kind TEXT NOT NULL,
                holder_id TEXT NOT NULL,
                created_at TEXT NOT NULL,
                PRIMARY KEY (artifact_id, holder_kind, holder_id)
            )
            """,
            # child was derived from parent. A parent with children is not purged.
            """
            CREATE TABLE artifact_lineage (
                child_id TEXT NOT NULL REFERENCES coordination_artifacts(artifact_id)
                    ON DELETE CASCADE,
                parent_id TEXT NOT NULL REFERENCES coordination_artifacts(artifact_id),
                PRIMARY KEY (child_id, parent_id)
            )
            """,
            "CREATE INDEX ix_artifact_lineage_parent ON artifact_lineage(parent_id)",
        ),
    ),
    Migration(
        version=14,
        name="mission_recovery_history",
        # Append-only record of resumes, reconciliations and failed recovery attempts.
        sql=(
            """
            CREATE TABLE coordination_recovery_events (
                event_id TEXT PRIMARY KEY,
                mission_id TEXT NOT NULL REFERENCES coordination_missions(mission_id),
                seq INTEGER NOT NULL CHECK (seq >= 1),
                action TEXT NOT NULL,
                detail_json TEXT NOT NULL,
                actor TEXT NOT NULL,
                created_at TEXT NOT NULL,
                UNIQUE (mission_id, seq)
            )
            """,
        ),
    ),
    Migration(
        version=15,
        name="mission_requests",
        # Durable worker assignments, clarification requests and handoffs, plus an
        # append-only history of their state transitions.
        sql=(
            """
            CREATE TABLE mission_requests (
                request_id TEXT PRIMARY KEY,
                mission_id TEXT NOT NULL REFERENCES coordination_missions(mission_id),
                step_id TEXT NOT NULL,
                kind TEXT NOT NULL CHECK (kind IN ('assignment', 'clarification', 'handoff')),
                state TEXT NOT NULL CHECK (state IN (
                    'open', 'answered', 'delivered', 'accepted', 'assigned',
                    'completed', 'failed', 'cancelled', 'expired', 'handed_off'
                )),
                agent_id TEXT NOT NULL,
                to_agent_id TEXT,
                correlation_id TEXT NOT NULL,
                request_hash TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                expires_at TEXT NOT NULL,
                version INTEGER NOT NULL DEFAULT 1 CHECK (version >= 1),
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                UNIQUE (mission_id, correlation_id)
            )
            """,
            "CREATE INDEX ix_mission_requests_step ON mission_requests(mission_id, step_id, "
            "kind, state)",
            """
            CREATE TABLE mission_steps (
                mission_id TEXT NOT NULL REFERENCES coordination_missions(mission_id),
                step_id TEXT NOT NULL,
                definition_json TEXT NOT NULL,
                PRIMARY KEY (mission_id, step_id)
            )
            """,
            """
            CREATE TABLE mission_gate_contexts (
                mission_id TEXT PRIMARY KEY REFERENCES coordination_missions(mission_id),
                requester_agent_id TEXT NOT NULL,
                session_id TEXT NOT NULL,
                task_id TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE mission_request_events (
                event_id TEXT PRIMARY KEY,
                request_id TEXT NOT NULL REFERENCES mission_requests(request_id),
                seq INTEGER NOT NULL CHECK (seq >= 1),
                from_state TEXT,
                to_state TEXT NOT NULL,
                actor TEXT NOT NULL,
                detail_json TEXT NOT NULL,
                created_at TEXT NOT NULL,
                UNIQUE (request_id, seq)
            )
            """,
            """
            CREATE TRIGGER mission_request_events_no_update
            BEFORE UPDATE ON mission_request_events
            BEGIN
                SELECT RAISE(ABORT, 'mission_request_events is append-only');
            END
            """,
            """
            CREATE TABLE mission_history_purge (
                request_id TEXT PRIMARY KEY REFERENCES mission_requests(request_id)
            )
            """,
            """
            CREATE TRIGGER mission_request_events_no_delete
            BEFORE DELETE ON mission_request_events
            WHEN NOT EXISTS (
                SELECT 1 FROM mission_history_purge WHERE request_id = OLD.request_id
            )
            BEGIN
                SELECT RAISE(ABORT, 'mission_request_events is append-only');
            END
            """,
        ),
    ),
    Migration(
        version=16,
        name="mission_scheduler_and_leases",
        # Autonomous scheduling: one schedule row per active mission (due time, claim
        # lease, backoff counters), worker leases on assignments, and worker health.
        sql=(
            """
            CREATE TABLE mission_schedule (
                mission_id TEXT PRIMARY KEY,
                priority INTEGER NOT NULL DEFAULT 0 CHECK (priority BETWEEN 0 AND 100),
                due_at TEXT NOT NULL,
                deadline_at TEXT,
                wake_seq INTEGER NOT NULL DEFAULT 0,
                attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
                poll_count INTEGER NOT NULL DEFAULT 0 CHECK (poll_count >= 0),
                claim_owner TEXT,
                claim_token TEXT,
                claim_expires_at TEXT,
                last_advanced_at TEXT,
                last_error TEXT,
                updated_at TEXT NOT NULL
            )
            """,
            "CREATE INDEX mission_schedule_due ON mission_schedule (due_at)",
            "ALTER TABLE mission_requests ADD COLUMN lease_expires_at TEXT",
            "ALTER TABLE mission_requests ADD COLUMN last_heartbeat_at TEXT",
            "CREATE INDEX mission_requests_lease ON mission_requests (state, lease_expires_at)",
            """
            CREATE TABLE worker_health (
                agent_id TEXT PRIMARY KEY,
                last_heartbeat_at TEXT,
                heartbeats INTEGER NOT NULL DEFAULT 0 CHECK (heartbeats >= 0),
                lease_expiries INTEGER NOT NULL DEFAULT 0 CHECK (lease_expiries >= 0),
                last_expired_at TEXT,
                updated_at TEXT NOT NULL
            )
            """,
        ),
    ),
    Migration(
        version=17,
        name="agent_conversations_and_grant_scopes",
        # Peer collaboration: bounded conversations with explicit participants, a persisted
        # message log (dedupe and history survive restarts), and temporary, scoped artifact
        # grants that expire and are revoked when their mission ends.
        sql=(
            """
            CREATE TABLE agent_conversations (
                conversation_id TEXT PRIMARY KEY,
                mission_id TEXT,
                created_by TEXT NOT NULL,
                participants TEXT NOT NULL,
                max_turns INTEGER NOT NULL CHECK (max_turns BETWEEN 1 AND 200),
                turns_used INTEGER NOT NULL DEFAULT 0 CHECK (turns_used >= 0),
                status TEXT NOT NULL CHECK (status IN ('open', 'closed')),
                deadline_at TEXT,
                close_reason TEXT,
                trace_id TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE agent_messages (
                message_id TEXT PRIMARY KEY,
                conversation_id TEXT REFERENCES agent_conversations(conversation_id)
                    ON DELETE CASCADE,
                sender_id TEXT NOT NULL,
                recipient_id TEXT NOT NULL,
                message_type TEXT NOT NULL,
                correlation_id TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                status TEXT NOT NULL,
                reply_json TEXT,
                deadline_at TEXT,
                trace_id TEXT,
                created_at TEXT NOT NULL
            )
            """,
            "CREATE INDEX agent_messages_sender ON agent_messages(sender_id, created_at)",
            "CREATE INDEX agent_messages_conversation "
            "ON agent_messages(conversation_id, created_at)",
            "CREATE INDEX agent_messages_created ON agent_messages(created_at)",
            "ALTER TABLE artifact_grants ADD COLUMN expires_at TEXT",
            "ALTER TABLE artifact_grants ADD COLUMN scope_id TEXT",
            "CREATE INDEX artifact_grants_scope ON artifact_grants(scope_id)",
        ),
    ),
    Migration(
        version=18,
        name="distributed_transport",
        # Durable work transport and node registry for distributed workers. Timestamps are
        # fixed-width UTC strings (%Y-%m-%dT%H:%M:%S.%fZ) so they compare correctly in SQL.
        sql=(
            """
            CREATE TABLE transport_messages (
                message_id TEXT PRIMARY KEY,
                queue TEXT NOT NULL,
                body_json TEXT NOT NULL,
                state TEXT NOT NULL CHECK (state IN ('ready', 'leased', 'done', 'dead')),
                priority INTEGER NOT NULL DEFAULT 0,
                attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
                max_attempts INTEGER NOT NULL CHECK (max_attempts >= 1),
                fence INTEGER NOT NULL DEFAULT 0 CHECK (fence >= 0),
                lease_owner TEXT,
                lease_expires_at TEXT,
                visible_at TEXT NOT NULL,
                last_error TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """,
            "CREATE INDEX transport_messages_ready ON transport_messages(queue, state, visible_at)",
            "CREATE INDEX transport_messages_owner ON transport_messages(lease_owner, state)",
            """
            CREATE TABLE worker_nodes (
                node_id TEXT PRIMARY KEY,
                token_hash TEXT NOT NULL,
                capacity INTEGER NOT NULL CHECK (capacity >= 0),
                state TEXT NOT NULL CHECK (
                    state IN ('active', 'draining', 'unavailable', 'retired')
                ),
                last_heartbeat_at TEXT NOT NULL,
                registered_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """,
        ),
    ),
    Migration(
        version=19,
        name="plan_missions",
        # Links one plan revision to the durable mission that executes it. One mission per
        # (plan, revision) is the duplicate-execution guard; mission_id is unique so the
        # reverse lookup from a mission advance is unambiguous.
        sql=(
            """
            CREATE TABLE plan_missions (
                plan_id TEXT NOT NULL,
                revision INTEGER NOT NULL CHECK (revision >= 1),
                mission_id TEXT NOT NULL UNIQUE,
                created_at TEXT NOT NULL,
                PRIMARY KEY (plan_id, revision)
            )
            """,
        ),
    ),
    Migration(
        version=20,
        name="distributed_node_bindings",
        # Which agents a node may execute for. A node can lease only transport messages whose
        # agent is bound to it, enforced inside the same claim transaction.
        sql=(
            """
            CREATE TABLE worker_node_agents (
                node_id TEXT NOT NULL REFERENCES worker_nodes(node_id),
                agent_id TEXT NOT NULL,
                bound_at TEXT NOT NULL,
                PRIMARY KEY (node_id, agent_id)
            )
            """,
            "CREATE INDEX worker_node_agents_agent ON worker_node_agents(agent_id)",
        ),
    ),
    Migration(
        version=21,
        name="knowledge_ingestion_and_research",
        # Versioned, owner/project-scoped documents and evidence-backed research. The
        # knowledge service uses this same database transaction as the rest of the runtime.
        sql=(
            """
            CREATE TABLE knowledge_documents (
                id TEXT PRIMARY KEY,
                owner TEXT NOT NULL,
                project TEXT NOT NULL,
                source_id TEXT NOT NULL,
                created_at TEXT NOT NULL,
                UNIQUE(owner, project, source_id)
            )
            """,
            "CREATE INDEX knowledge_documents_scope ON knowledge_documents(owner, project)",
            """
            CREATE TABLE knowledge_versions (
                doc_id TEXT NOT NULL REFERENCES knowledge_documents(id) ON DELETE CASCADE,
                version INTEGER NOT NULL CHECK (version >= 1),
                source_uri TEXT NOT NULL,
                format TEXT NOT NULL,
                raw_sha256 TEXT NOT NULL,
                content_sha256 TEXT NOT NULL,
                fingerprint TEXT NOT NULL,
                metadata TEXT NOT NULL,
                extracted_metadata TEXT NOT NULL,
                created_at TEXT NOT NULL,
                PRIMARY KEY (doc_id, version)
            )
            """,
            "CREATE INDEX knowledge_versions_doc ON knowledge_versions(doc_id, version)",
            """
            CREATE TABLE knowledge_chunks (
                id TEXT PRIMARY KEY,
                doc_id TEXT NOT NULL,
                version INTEGER NOT NULL,
                ordinal INTEGER NOT NULL,
                start_offset INTEGER NOT NULL,
                end_offset INTEGER NOT NULL,
                text TEXT NOT NULL,
                UNIQUE(doc_id, version, ordinal),
                FOREIGN KEY(doc_id, version) REFERENCES knowledge_versions(doc_id, version)
                    ON DELETE CASCADE
            )
            """,
            "CREATE INDEX knowledge_chunks_version ON knowledge_chunks(doc_id, version)",
            """
            CREATE TABLE knowledge_metadata (
                doc_id TEXT NOT NULL,
                version INTEGER NOT NULL,
                key TEXT NOT NULL,
                value TEXT NOT NULL,
                PRIMARY KEY (doc_id, version, key),
                FOREIGN KEY(doc_id, version) REFERENCES knowledge_versions(doc_id, version)
                    ON DELETE CASCADE
            )
            """,
            "CREATE INDEX knowledge_metadata_lookup "
            "ON knowledge_metadata(key, value, doc_id, version)",
            """
            CREATE TABLE knowledge_research_plans (
                id TEXT PRIMARY KEY,
                owner TEXT NOT NULL,
                project TEXT NOT NULL,
                objective TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
            """,
            "CREATE INDEX knowledge_research_plans_scope "
            "ON knowledge_research_plans(owner, project)",
            """
            CREATE TABLE knowledge_research_questions (
                id TEXT PRIMARY KEY,
                plan_id TEXT NOT NULL REFERENCES knowledge_research_plans(id) ON DELETE CASCADE,
                ordinal INTEGER NOT NULL,
                question TEXT NOT NULL,
                status TEXT NOT NULL CHECK (status IN ('open', 'answered')),
                UNIQUE(plan_id, ordinal)
            )
            """,
            "CREATE INDEX knowledge_research_questions_plan "
            "ON knowledge_research_questions(plan_id, ordinal)",
            """
            CREATE TABLE knowledge_research_evidence (
                id TEXT PRIMARY KEY,
                plan_id TEXT NOT NULL REFERENCES knowledge_research_plans(id) ON DELETE CASCADE,
                question_id TEXT NOT NULL
                    REFERENCES knowledge_research_questions(id) ON DELETE CASCADE,
                chunk_id TEXT NOT NULL REFERENCES knowledge_chunks(id) ON DELETE RESTRICT,
                quote TEXT NOT NULL,
                quality TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
            """,
            "CREATE INDEX knowledge_research_evidence_question "
            "ON knowledge_research_evidence(plan_id, question_id)",
            """
            CREATE TABLE knowledge_research_claims (
                id TEXT PRIMARY KEY,
                plan_id TEXT NOT NULL REFERENCES knowledge_research_plans(id) ON DELETE CASCADE,
                question_id TEXT NOT NULL
                    REFERENCES knowledge_research_questions(id) ON DELETE CASCADE,
                subject TEXT NOT NULL,
                predicate TEXT NOT NULL,
                value TEXT NOT NULL,
                uncertainty TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
            """,
            "CREATE INDEX knowledge_research_claims_question "
            "ON knowledge_research_claims(plan_id, question_id)",
            """
            CREATE TABLE knowledge_research_claim_evidence (
                claim_id TEXT NOT NULL REFERENCES knowledge_research_claims(id) ON DELETE CASCADE,
                evidence_id TEXT NOT NULL
                    REFERENCES knowledge_research_evidence(id) ON DELETE CASCADE,
                PRIMARY KEY (claim_id, evidence_id)
            )
            """,
            "CREATE INDEX knowledge_research_claim_evidence_evidence "
            "ON knowledge_research_claim_evidence(evidence_id)",
        ),
    ),
    Migration(
        version=22,
        name="approval_binding_and_dispatch_tokens",
        # Approvals retain their legacy task/tool/arguments fields for compatibility.  The
        # canonical binding document adds mission/step/agent/tool/exact-argument identity for
        # delegated work.  A consumption token is a one-time capability for a durable dispatch;
        # it is never serialized through the public approval API.
        sql=(
            "ALTER TABLE approvals ADD COLUMN binding_json TEXT",
            "ALTER TABLE approvals ADD COLUMN consumption_token TEXT",
            "ALTER TABLE mission_requests ADD COLUMN approval_id TEXT",
            "ALTER TABLE mission_requests ADD COLUMN approval_binding_json TEXT",
            "CREATE INDEX idx_approvals_binding ON approvals(task_id, tool_name)",
            "CREATE INDEX idx_mission_requests_approval ON mission_requests(approval_id)",
        ),
    ),
    Migration(
        version=23,
        name="coordination_gate_contexts",
        sql=(
            """
            CREATE TABLE IF NOT EXISTS coordination_gate_contexts (
                coordination_id TEXT PRIMARY KEY,
                requester_agent_id TEXT NOT NULL,
                session_id TEXT NOT NULL,
                task_id TEXT NOT NULL
            )
            """,
        ),
    ),
    Migration(
        version=24,
        name="reasoning_sessions",
        sql=(
            """
            CREATE TABLE IF NOT EXISTS reasoning_sessions (
                session_id TEXT PRIMARY KEY,
                task_id TEXT NOT NULL,
                agent_id TEXT NOT NULL,
                conversation_session_id TEXT,
                state TEXT NOT NULL,
                outcome TEXT,
                iteration INTEGER NOT NULL DEFAULT 0,
                revision INTEGER NOT NULL DEFAULT 1,
                active_attempt_id TEXT,
                cancel_requested INTEGER NOT NULL DEFAULT 0,
                deadline_at REAL,
                snapshot_json TEXT NOT NULL,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL,
                completed_at REAL
            )
            """,
            "CREATE INDEX IF NOT EXISTS idx_reasoning_sessions_task ON reasoning_sessions(task_id)",
            (
                "CREATE INDEX IF NOT EXISTS idx_reasoning_sessions_agent "
                "ON reasoning_sessions(agent_id)"
            ),
            "CREATE INDEX IF NOT EXISTS idx_reasoning_sessions_state ON reasoning_sessions(state)",
        ),
    ),
    Migration(
        version=25,
        name="revoked_tokens",
        sql=(
            """
            CREATE TABLE IF NOT EXISTS revoked_tokens (
                token_hash TEXT PRIMARY KEY,
                token_family TEXT,
                revoked_at INTEGER NOT NULL,
                expires_at INTEGER,
                reason TEXT NOT NULL DEFAULT '',
                actor TEXT NOT NULL DEFAULT '',
                metadata_json TEXT NOT NULL DEFAULT '{}'
            )
            """,
            "CREATE INDEX IF NOT EXISTS idx_revoked_tokens_expires ON revoked_tokens(expires_at)",
            "CREATE INDEX IF NOT EXISTS idx_revoked_tokens_family ON revoked_tokens(token_family)",
        ),
    ),
)


def current_schema_version(db: object) -> int:
    """Return the highest applied migration version (0 when none applied).

    ``db`` is duck-typed to avoid an import cycle with :mod:`.database`.
    """
    row = db.query_one(  # type: ignore[attr-defined]
        "SELECT name FROM sqlite_master WHERE type='table' AND name='schema_migrations'"
    )
    if row is None:
        return 0
    version_row = db.query_one("SELECT MAX(version) AS v FROM schema_migrations")  # type: ignore[attr-defined]
    if version_row is None or version_row["v"] is None:
        return 0
    return int(version_row["v"])


def apply_migrations(db: object) -> int:
    """Apply every pending migration in order. Returns the resulting version.

    Idempotent: running this on an up-to-date database applies nothing.
    """
    db.execute(  # type: ignore[attr-defined]
        """
        CREATE TABLE IF NOT EXISTS schema_migrations (
            version INTEGER PRIMARY KEY,
            name TEXT NOT NULL,
            applied_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
        )
        """
    )
    for migration in sorted(MIGRATIONS, key=lambda m: m.version):
        with db.transaction() as conn:  # type: ignore[attr-defined]
            already_applied = conn.execute(
                "SELECT 1 FROM schema_migrations WHERE version = ?", (migration.version,)
            ).fetchone()
            if already_applied is not None:
                continue
            for statement in migration.sql:
                conn.execute(statement)
            conn.execute(
                "INSERT INTO schema_migrations (version, name) VALUES (?, ?)",
                (migration.version, migration.name),
            )
    return current_schema_version(db)
