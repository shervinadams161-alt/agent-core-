# Distributed work transport and node dispatch

Status: **local adapter implemented, tested with separate OS processes on one host.** Mission
steps can be delivered to bound worker nodes through the durable transport, with fenced,
single-commit results. The HTTP surface for nodes, a remote artifact store, and production
broker or database adapters are **not built**. See [Not yet built](#not-yet-built). Nothing here
has been run against a production broker, a network filesystem, or more than one host.

## Components

| Piece | Location | Purpose |
|---|---|---|
| `SqlTransport` | `agent_core/distributed/transport.py` | Enqueue, lease, renew, complete, nack, reap, dead-letter, node registry, node-to-agent bindings |
| `DistributedMissionDispatch` | `agent_core/distributed/mission_dispatch.py` | Delivers open mission assignments to nodes; fences and commits their results |
| `worker_nodes` | migration 18 | Node registry with hashed credentials, capacity, and state |
| `transport_messages` | migration 18 | Durable deliveries with state, attempts, fence, and lease |
| `worker_node_agents` | migration 20 | Operator bindings: which agents a node may execute for |

The transport uses the same database as the rest of Agent Core. It adds no second store and no
second scheduler. The mission assignment in `mission_requests` stays the single source of truth
for who holds a step and what it reported. A delivery is a view on that assignment.

Dispatch is off by default. Set `AGENT_CORE_DISTRIBUTED_DISPATCH_ENABLED=true` to route new
assignments through the transport. With it off, local execution is unchanged.

## Dispatch path

1. The supervisor opens an assignment. In distributed mode, `DistributedMissionDispatch`
   opens it **and** enqueues its delivery in one `BEGIN IMMEDIATE` transaction. There is no
   assignment without a delivery, and no delivery for an assignment that was never opened.
2. The delivery's `message_id` is the assignment's `request_id`. Enqueueing it again is a no-op.
3. A node leases a delivery. The claim is filtered to agents bound to that node, and capacity is
   checked, both inside the claim transaction.
4. The delivery carries the mission, step, agent, `idempotency_key` (the assignment's
   `request_id`), the artifact references granted to that agent, and the exact serialized
   step `definition` (including generated review/revision input).
5. The node commits a result with its lease fence. The result write and the `done` transition
   share one transaction. If either fails, both roll back.
6. The scheduler's tick runs node-loss maintenance (see [Node loss](#node-loss-and-recovery)).

A delivery whose assignment has moved on (re-dispatched, completed, or expired), whose body was
tampered with, or whose approval binding is no longer valid is closed under the lease that claimed
it. It is never returned to a node.

## Guarantees

All of the following hold inside `BEGIN IMMEDIATE` transactions, so they hold across independent
processes that share one database file.

- **Atomic dispatch.** Opening an assignment and enqueueing its delivery succeed or fail
  together. Tested by forcing the enqueue to fail and checking that no assignment was left.
- **Exact input.** New deliveries include `definition`. A legacy or incomplete message without
  it is refused as an integration error; the dispatcher never invents or reconstructs a
  different review/revision request from the assignment payload.
- **Dedupe.** `message_id` is the primary key. A second enqueue of the same assignment is a no-op.
- **Single lease.** Two nodes racing for one delivery: exactly one lease is granted.
- **Fencing.** Each lease increments the fence. `renew`, `nack`, and `complete` must present the
  current owner, fence, and an unexpired lease. Otherwise they raise `StaleLeaseError` and write
  nothing. The fence, not only the owner, is what refuses an old handle from the **same** node
  after it re-leases the message (tested by a mutation that removes the fence check).
- **Assignment lease is the second fence.** A worker's result is refused once its assignment
  lease has lapsed, even before the lease sweep has run. Before this change a lapsed worker could
  still commit until the sweep ran. See the regression test in
  `tests/unit/test_distributed_fencing.py`.
- **Single commit.** `complete(..., apply=...)` runs the result write inside the same transaction
  as the `done` transition. A stale holder fails the fence check before `apply` runs.
- **Duplicate completion.** The same node and fence completing twice returns `duplicate` and writes
  nothing. A superseded delivery returns `superseded` and writes nothing.
- **Capacity.** A node's in-flight deliveries never exceed its `capacity`, and the optional
  `global_limit` is never exceeded. Draining and unavailable nodes receive no new work.
- **Binding.** A node can lease, heartbeat, complete, and fail only for agents bound to it.
  Unbinding stops it at the next claim, heartbeat, result, or failure. Every operation also
  rechecks the current assignment and, when present, its exact consumed approval binding.
- **Superseded failure.** `fail` applies the same current-delivery check as `complete`. A stale or
  tampered failure closes only the delivery and returns `superseded`; it cannot fail the assignment
  named by the original request id. Only a current exhausted delivery fails its assignment.
- **Retries.** Idempotent deliveries retry with exponential backoff until `max_attempts`, then
  dead-letter. Backoff counts from when the lease expired.
- **Non-idempotent steps are never redelivered.** Their messages get `max_attempts=1`. If the
  lease expires, the message dead-letters. The assignment then expires through the existing
  sweep and becomes an **unknown outcome**, not a second attempt.

## Delivery semantics (claim boundary)

**At-least-once delivery, not exactly-once execution.**

- An **idempotent** step may run more than once. Redelivery happens after a lease expires, and a
  node can crash after its side effect and before its commit. The `idempotency_key` is stable
  across redelivery, so an external system **must enforce it** for the side effect to be applied
  once. Agent Core does not enforce it on external systems.
- A **non-idempotent** step runs at most once from the transport's point of view. Its outcome may
  be unknown, and it is reconciled, never retried.
- The result commit is single and fenced. Within Agent Core, a stale holder's result is never
  recorded.

## Node credentials and security

- `generate_node_token()` returns a random 256-bit credential. Give it to the node once. Only its
  SHA-256 digest is stored. Registering a node again rotates the credential, and the old one stops
  working. Credentials must be at least 32 characters.
- Authentication failures return the same message for an unknown node and a wrong token, so node
  IDs cannot be enumerated.
- A node receives only deliveries for agents bound to it. The binding is checked in the claim
  transaction, so the node never receives another agent's work or artifact references.
- Artifact references travel in the delivery. They are the references the supervisor granted to
  that agent. The bytes are not transferred (see below).
- Operator actions (register, bind, drain, retire) are operator-only at the library level. No HTTP
  route exposes them.

## Node loss and recovery

- A node is marked `unavailable` when its last heartbeat is older than
  `AGENT_CORE_DISTRIBUTED_NODE_TIMEOUT_SECONDS`. The scheduler's tick runs this check, through
  `DistributedMissionDispatch.maintain()`.
- Marking a node unavailable expires its leases at once. Idempotent work is reclaimed and
  redelivered to another bound node with fence + 1. Non-idempotent work dead-letters, and its
  assignment later becomes an unknown outcome.
- A node that was marked unavailable and then heartbeats again becomes `active`. Its old
  deliveries are still fenced: it cannot commit them.
- Recovery after a **Supervisor** restart is designed to use the existing mission recovery: state
  and deliveries are in the database, and the scheduler resumes from them. This path is **not
  separately tested** for deliveries in this release.

## Operational notes

- Every process must use the same database file, on a **local filesystem**. SQLite locking is not
  reliable over network filesystems such as NFS.
- Clocks must be roughly in sync across nodes. Lease expiry and heartbeat staleness are computed
  from each process's clock. Use a lease duration well above the expected clock skew.
- `AGENT_CORE_DISTRIBUTED_LEASE_SECONDS` must comfortably exceed the longest expected attempt, or
  the work is reclaimed while it is still running. A node renews with heartbeats.
- Node processes need read access to the artifact root (a shared filesystem). Delivery carries
  references, not content.

## Configuration

| Variable | Default | Meaning |
|---|---|---|
| `AGENT_CORE_DISTRIBUTED_DISPATCH_ENABLED` | `false` | Route new assignments through the transport |
| `AGENT_CORE_DISTRIBUTED_LEASE_SECONDS` | `30` | Lease on a delivered step (`1..3600`) |
| `AGENT_CORE_DISTRIBUTED_MAX_ATTEMPTS` | `3` | Attempts for an idempotent step (`1..100`) |
| `AGENT_CORE_DISTRIBUTED_NODE_TIMEOUT_SECONDS` | `30` | Heartbeat staleness before a node is unavailable (`1..86400`) |

Full list in [CONFIGURATION.md](CONFIGURATION.md).

## Tested environments

| Environment | What is covered | Result |
|---|---|---|
| In-process, SQLite, manual clock | Dispatch atomicity, dedupe, node/agent binding, capacity, fencing, single commit, non-idempotent no-redelivery, node loss, heartbeat, tampered/unbound failure refusal, superseded closure, independent-store approval authorization, scheduler maintenance, end-to-end completion | `tests/unit/test_distributed_dispatch.py` |
| Separate OS processes, one host, shared SQLite file | Crash holding an idempotent delivery (redelivered once), crash holding a non-idempotent delivery (never redelivered), concurrent nodes (each assignment committed once), slow holder past its lease (refused) | `tests/integration/test_distributed_mission_process.py` |
| Same, under two CPU-bound processes | Repeated runs of the process tests (3 normal, 2 under load) | all passed |

Python 3.11 is tested locally. Python 3.12 runs in CI.

## Not yet built

- **HTTP endpoints for nodes** (registration, heartbeat, lease, complete, fail). Nodes are driven
  through the Python API in this release. An HTTP surface needs route specs, scope mappings, and
  authorization entries, and is a separate change.
- **A remote `BlobBackend` for artifacts.** Node processes share the local artifact root. Each
  read is not authorized again on a remote store.
- **Production broker adapters** (for example Redis Streams, SQS, or RabbitMQ). The transport is
  the only queue. There is no broker interface yet.
- **A shared production database adapter** (for example PostgreSQL). Only SQLite is implemented.
- **Agent and provider capacity reservations shared across nodes.** Only node and global
  in-flight limits exist. Agent-level capacity is not reserved across nodes.
- **Multi-host deployment and its tests.** Clock skew, network partitions, and NFS are not tested.
- **Exactly-once effects.** Not provided, and not claimed. The external system must enforce the
  idempotency key.
