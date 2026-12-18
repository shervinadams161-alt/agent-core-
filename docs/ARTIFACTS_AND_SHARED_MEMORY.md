# Artifacts and Shared Memory

Status: library-level, offline-tested. The shared-memory hub has no generic HTTP namespace
API; artifact metadata/content and grant/revoke routes are available under `/v1/artifacts*`.
Both are wired into the container (`container.shared_memory`, `container.artifacts`), and the
supervisor uses the artifact store when it is configured.

This document states what is guaranteed, what is not, and where the boundaries are.

## 1. Components

| Component | Module | Role |
|---|---|---|
| `SharedMemoryHub` | `agent_core/multi_agent/shared_memory.py` | Namespaces, membership and roles, publish/read/delete, audit events. Layered over `MemoryService`. |
| `namespace_read_gate` | same | Gate that `MemoryService` consults on every read and search of a namespace-bound `SHARED` record. |
| `ArtifactStore` | `agent_core/multi_agent/artifacts.py` | Artifact metadata, access control, versions, grants, pins, lineage, expiry, purge, streaming reads. |
| `BlobBackend` / `LocalBlobBackend` | same | Byte storage interface and its filesystem implementation. |
| Supervisor hooks | `agent_core/multi_agent/supervisor.py` | Registers step outputs, attaches artifact ids to results, forwards references to dependents, grants access before dispatch. |

Metadata lives in `coordination_artifacts`, `artifact_grants`, `artifact_pins`, and
`artifact_lineage`. Namespace metadata lives in `shared_memory_namespaces`,
`shared_memory_members`, and `shared_memory_entries`. Memory versions live in `memories`.
The database is the source of truth. Blob files are derived from it.

## 2. Storage contracts

### 2.1 Shared memory

* **Namespace:** name of 1 to 64 characters from `[A-Za-z0-9-_.:]`, an owner, a `kind`
  (`team`, `mission`, `task`, `private`), and an optional `scope_id`. The kind is metadata
  only. It does not change access rules.
* **Membership:** one row per (namespace, agent) with role `reader`, `writer`, or `admin`.
  The owner is always an admin, and the owner cannot be removed or demoted.
* **Entry:** a `MemoryService` `SHARED` record plus a binding row. The binding stores the real
  publisher in `written_by`. `status` is `active` or `deleted`.
* **Key uniqueness:** at most one `active` binding per (namespace, key). This is a unique
  partial index, so it holds even under concurrency. Keys are unique within a namespace, not
  across agents.
* **Versioning:** a publish to an existing key updates the record in place through
  `MemoryService.update`, which bumps `version`. Compare-and-swap uses `expected_version`.
  A stale writer gets `ConflictError` and the stored value is unchanged.
* **Transactions:** publish, member changes, and delete each run in one `BEGIN IMMEDIATE`
  transaction. The memory write and the binding write commit together or not at all.
* **Audit:** `shared_memory.namespace_created`, `published`, `conflict_resolved` (with
  `superseded`, `rejected`, or `stale_rejected`), `deleted`, `member_changed`, and
  `access_denied`. Denial and conflict events are committed before the error is raised.

### 2.2 Artifacts

* **Identity:** `artifact_id` (random, opaque). Content identity is the sha256 of the bytes.
* **Immutability:** a row's content (`sha256`, `size_bytes`, `media_type`, `produced_by`,
  `created_at`) never changes. The only mutable fields are `status` and `deleted_at`. A new
  version of a named artifact is a new row with `version = max + 1` for
  (`mission_id`, `name`). A unique index enforces this.
* **Blobs:** stored by digest, `root/<sha[:2]>/<sha>`, written to a temp file and renamed
  atomically. Identical bytes are stored once. The blob backend is an interface
  (`BlobBackend`) so that another backend can be added later.
* **Integrity:** every read (`read`, `stream`, `verify`) re-hashes the bytes. A mismatch raises
  `ArtifactIntegrityError`. `stream` checks the digest after the last chunk, so a caller that
  stops early has not verified the rest.
* **Size:** `max_bytes` per artifact (default 256 KiB, configurable up to 64 MiB through
  `AGENT_CORE_ARTIFACT_MAX_BYTES`). Only three text media types are accepted.
* **Expiry:** `expires_at` must be a timezone-aware ISO-8601 time in the future.

### 2.3 Large artifacts (what is and is not handled)

* Storage: a blob of up to the configured cap is written in one call, so memory use is bounded
  by that cap.
* Reads: `stream(artifact_id, actor, chunk_bytes)` yields chunks and verifies the digest as it
  goes. `read()` joins the stream and therefore loads the whole artifact into memory.
* Copying: sharing never copies content. A grant is a row, and a dependent receives only the
  artifact id. Content is copied once, when the output is stored.
* Not handled: resumable upload, multipart writes, and content addressed across machines.

## 3. Access model

### 3.1 Actors

`MemoryActor` identifies the caller: an agent (`MemoryActor.agent(id)`) or an operator
(`MemoryActor.operator()`). Every artifact call requires an explicit `actor` keyword. There
is no function that reads an artifact by id alone.

### 3.2 Shared memory permission matrix

| Action | Operator | Owner (admin) | Admin | Writer | Reader | Non-member |
|---|---|---|---|---|---|---|
| Read entries | yes | yes | yes | yes | yes | no |
| Publish | yes | yes | yes | yes | no | no |
| Delete own entry | yes | yes | yes | yes | no | no |
| Delete another's entry | yes | yes | yes | no | no | no |
| Manage members | yes | yes | yes | no | no | no |
| Read a namespace-bound record by id (`MemoryService.get`) | yes | member | member | member | member | denied |
| Write a `SHARED` record directly through `MemoryService` | yes | denied | denied | denied | denied | denied |

Direct agent writes to `SHARED` records are denied by the existing permission rules
(`shared_requires_operator`). Writes must go through the hub.

### 3.3 Artifact permission matrix

| Action | Operator | Producer | Granted agent | Other agent |
|---|---|---|---|---|
| Read metadata and bytes | yes | yes | yes | denied (`artifact.access_denied`) |
| Search and list (only readable results returned) | yes | yes | yes | not returned |
| Grant or revoke | yes | yes | no | denied |
| Pin | yes | yes | yes | denied |
| Soft-delete | yes | yes | no | denied |
| Derive a child (lineage parent must be readable) | yes | yes | yes | denied |

A soft-deleted artifact is invisible to everyone except an operator.

### 3.4 Generic SHARED records (documented exception)

A `SHARED` record with no namespace binding keeps the global shared scope from earlier
phases. Any agent may read it by id. This existed before Mission 3, and many existing tests
rely on it. Changing it would change product behavior beyond namespaces. It is therefore
kept. Team data that needs isolation must be published through a namespace. An operator
decision could tighten this, and it is listed under limitations.

## 4. Lifecycle

* **Pins:** a pin is a live reference (for example, a step result or a coordination). A pinned
  artifact cannot be soft-deleted (`ConflictError`) and cannot be purged. Expiry skips it.
* **Lineage:** `artifact_lineage` records what an artifact was derived from. A parent with a
  child cannot be soft-deleted or purged.
* **Soft delete:** `delete` sets `status='deleted'` and `deleted_at`. The row and the blob are
  kept, and reads return `NotFound` to non-operators.
* **Expiry:** `expire_due(now)` soft-deletes active, unpinned, unreferenced artifacts whose
  `expires_at` has passed. It does not remove rows.
* **Purge:** `purge()` removes soft-deleted, unreferenced rows (and their grants and lineage
  rows). It then removes a blob only when no row uses that digest. Shared blobs survive.
* **Orphan blobs:** `collect_orphan_blobs()` removes files on the backend that no row
  references. Use it after a crash between a blob write and its row commit.
* **Mission prune:** `MissionStore.prune` deletes a terminal mission's artifact rows. It skips
  the whole mission when any of its artifacts is pinned, or is a lineage parent of an artifact
  in another mission. Those rows are live references, and deleting them would break a
  reference or fail on a foreign key.

Concurrency note: writes are serialized by the database transaction (`BEGIN IMMEDIATE`) and
by an in-process lock around blob writes and purge. The lock is not cross-process. Two
processes that use the same `var/` directory must not run purge or orphan collection at the
same time. That is a limitation, not a guarantee.

## 5. Supervisor integration

1. A step succeeds with non-empty text output. `_register_output` calls `put` with
   `name=step_id`, `task_id=step_id`, `mission_id=coordination_id`,
   `produced_by=worker`, then pins the artifact to `("coordination", coordination_id)`.
   The id is appended to `DelegationResult.artifact_ids`.
2. If `put` refuses the output (too large, or a disallowed media type), no artifact is
   created. The output stays inline, and the step still succeeds.
3. Before dispatch, `_input_artifacts` collects the `artifact_ids` of completed dependencies.
   The executor payload gets `artifact_refs` only when there are inputs.
4. When a delegation is sent to a candidate, `_share_artifacts` grants that candidate read
   access to each input. A failed grant raises `DelegationError`, so the candidate is rejected
   and the supervisor fails over.
5. Results persist `artifact_ids` in the checkpoint. On resume, dependents get the same
   references again, and access is checked by the store as usual.

The supervisor acts with operator authority for grants. Grants record `granted_by="operator"`,
not the supervisor id. A future change could attribute grants to the supervisor.

## 6. Migration 13 (`shared_memory_and_artifact_security`)

Additive, and it runs in one transaction. Migration 12 is untouched.

* `shared_memory_namespaces`: `kind` (default `team`), `scope_id`.
* `shared_memory_members`: `role` (default `writer`). A backfill sets the owner of each
  namespace to `admin`.
* `shared_memory_entries`: `key` (backfilled from `memories.key`), `status` (default `active`).
  The unique partial index on (namespace, key) is created after the backfill.
* `coordination_artifacts`: `name`, `version` (default 1), `task_id`, `status` (default
  `active`), `expires_at`, `deleted_at`, `storage_backend` (default `local`). Unique index on
  (mission_id, name, version). Indexes on task and sha256.
* New tables: `artifact_grants`, `artifact_pins`, `artifact_lineage`.

Upgrade risk: a legacy namespace in which two writers hold the same key cannot satisfy the new
unique index. The migration then fails with `IntegrityError`, the schema stays at version 12,
and the operator must resolve the duplicates first. This is tested. Legacy artifact rows
become version 1, unnamed, and `active`, with the local backend. No content is rewritten.

Configuration: `AGENT_CORE_ARTIFACT_ROOT` (default `var/artifacts`, git-ignored) and
`AGENT_CORE_ARTIFACT_MAX_BYTES` (default 262144).

## 7. Security tests

`tests/unit/test_shared_memory_artifact_security.py` and
`tests/unit/test_multi_agent_artifact_sharing.py` cover:

* Namespace isolation, including an entry bound to two namespaces (needs membership in both).
* Memory-id bypass: `MemoryService.get` and `search` deny outsiders for namespace-bound entries.
* Roles: a reader cannot publish, a writer cannot manage members or delete others' entries,
  an author can delete their own, and an admin can delete any entry.
* Removed members lose read access immediately. The owner cannot be removed or demoted.
* Direct agent writes to `SHARED` records are refused.
* Versioning, CAS, stale writes, `on_conflict="error"`, and a 3-thread race in which exactly
  one stale writer wins.
* Artifact read, grant, revoke, search, and list rules, and that denials are audited.
* Lineage requires readable parents.
* Integrity: a tampered blob fails both `read` and `verify`. Streaming reads match the content.
* Retention: pinned artifacts are not deleted or purged. Delete-then-purge removes row and
  blob. A shared blob survives while any row uses it. Expiry skips pinned artifacts. Orphan
  blobs are collected without touching referenced ones.
* Supervisor: output registration, pinning, dependent reference and read through the grant,
  rejection of a non-granted agent, no references for steps without dependencies, oversize
  output kept inline, and a durable round trip of `artifact_ids`.
* Migration 13: upgrade from a legacy database, and a refused upgrade with duplicate keys.

## 8. Acceptance matrix

Status key: **Done** (implemented and tested), **Partial** (implemented with a stated limit),
**Not done**.

| # | Requirement | Status | Evidence / limit |
|---|---|---|---|
| A1 | Namespace isolation | Done | Entries are per namespace. Tests in the security suite. |
| A2 | Explicit membership | Done | `shared_memory_members` role rows. Gate on every memory read/search of bound records. |
| A3 | Role-based read/write/delete | Done | Section 3.2 matrix. Denials are audited. |
| A4 | Mission-scoped and task-scoped memory | Partial | Namespace `kind` (`mission`, `task`) and `scope_id` are stored. Access rules do not depend on the kind, and nothing creates mission or task namespaces automatically. |
| A5 | Shared team and private agent memory | Partial | Team namespaces are done. Private agent memory is the existing `AGENT` scope and is unchanged. |
| A6 | Explicit authorization on every access path | Partial | Hub and `MemoryService` paths are checked. Generic `SHARED` records are the documented exception (section 3.4). |
| A7 | No ID-only bypass of namespace or membership | Partial | Holds for namespace-bound entries. Generic unbound `SHARED` records are readable by id (section 3.4). |
| A8 | Memory versioning | Done | `MemoryService` versions, bumped by hub updates. |
| A9 | Conflict detection and concurrent-update protection | Done | Unique active key, CAS on `expected_version`, `BEGIN IMMEDIATE`, race test. |
| A10 | Provenance and timestamps | Done | `written_by`, `trace_id`, `created_at`, memory `version`, audit events with the actor. |
| A11 | Configurable retention | Partial | Existing `MemoryService` TTL and per-agent cap apply. Namespace-level retention is not implemented. |
| A12 | Safe deletion and expiration | Done | Hub delete with role checks, `MemoryService` delete, binding marked `deleted`. |
| A13 | Audit events | Done | Section 2.1 event list, under the `memory` and `artifacts` audit categories. |
| B1 | Metadata and immutable references | Done | Section 2.2. |
| B2 | Content hashing and integrity validation | Done | sha256, verified on every read path. |
| B3 | Ownership and access permissions | Done | Section 3.3 matrix. |
| B4 | Mission and task associations | Done | `mission_id`, `task_id`, and `name` columns; search by each. |
| B5 | Versioning | Done | Per (mission, name), unique index. |
| B6 | Lifecycle and retention policies | Partial | Expiry, soft delete, purge, orphan collection. No per-mission or per-kind retention policy. |
| B7 | Metadata search | Partial | Filters on mission, task, name, media type, producer. Filtering after the SQL match, so it is not indexed by grant. |
| B8 | Large-artifact handling | Partial | Bounded write, streaming reads, no copy on share. Cap is 64 MiB at most, and `read()` loads the whole artifact. |
| B9 | Configurable local storage backend | Done | `AGENT_CORE_ARTIFACT_ROOT`, `BlobBackend`, `LocalBlobBackend`. |
| B10 | Backend abstraction for remote storage | Partial | Interface defined. No remote backend exists, and none is claimed. |
| B11 | Safe cleanup that never deletes referenced artifacts | Done | Pins, lineage, shared-blob check, and prune skipping. Tested. |
| C1 | Register task artifacts | Done | Supervisor `_register_output`. |
| C2 | Attach artifact references to task results | Done | `DelegationResult.artifact_ids`, persisted. |
| C3 | Share authorized references with dependent workers | Done | `artifact_refs`, grants before dispatch. |
| C4 | Retrieve relevant artifacts in resumed missions | Partial | References survive resume. Retrieval is by reference only. There is no search-by-relevance. |
| C5 | Preserve artifact lineage | Done | `artifact_lineage` rows. The supervisor does not create lineage automatically. |
| C6 | Block unauthorized artifact access | Done | Store checks, and a failed grant rejects the candidate. |
| C7 | Avoid unnecessary copying of large contents | Done | Sharing is by reference. Content is copied once at storage. |
| D | Test coverage of the listed areas | Done | Section 7. |
| E | Docs, contracts, security, migration, acceptance matrix | Done | This document, plus `MULTI_AGENT_ARCHITECTURE.md`, `CONFIGURATION.md`, `.env.example`. |

## 9. Limitations

* The shared-memory hub has no generic HTTP namespace API. Artifact metadata/content and
  grant/revoke routes are available under `/v1/artifacts*`; the Python API and supervisor
  remain the primary execution paths.
* No remote or distributed storage. The only backend is local.
* Generic `SHARED` records (no namespace) are readable by any agent by id. This is kept on
  purpose, and it is the largest exception to "no ID-only access".
* Purge and orphan collection are protected by an in-process lock only. Do not run them
  concurrently across processes that share a directory.
* `read()` loads the whole artifact into memory. Use `stream()` for large content.
* Search filters in Python after the SQL match.
* Grants are recorded as `granted_by="operator"` for supervisor-initiated shares.
* Namespace-level and per-kind retention policies are not implemented.
* Mission and task namespaces are not created automatically.
* Artifact `produced_by` is trusted attribution from the caller. The store does not
  authenticate the caller; the surrounding API or supervisor must.

## Sharing across a conversation (Mission 4)

- **Artifact grants** are the only way an agent reads another agent's artifact. A grant has an
  optional `expires_at` and an optional `scope_id`. An expired grant grants nothing, even before
  the sweep removes it. Routes: `POST /v1/artifacts/{id}/grants`,
  `DELETE /v1/artifacts/{id}/grants/{agent_id}`, `GET /v1/artifacts/{id}`,
  `GET /v1/artifacts/{id}/content`.
- **Handoff context** goes through `POST /v1/conversations/{id}/handoffs`. The sender must be able
  to read each artifact it names. The recipient then receives a grant that ends at the earlier of
  one hour or the conversation deadline, and ends when the conversation closes
  (`scope_id = conversation:<id>`). If the handoff message is refused, the grants made for it are
  revoked.
- **Shared-memory references** in a handoff are checked against the sender's namespace membership.
  They grant nothing. The recipient reads through the namespace only if it is a member.
- **Clock**: the artifact store now follows the runtime clock, so grant expiry is tested by moving
  time, not by sleeping.
