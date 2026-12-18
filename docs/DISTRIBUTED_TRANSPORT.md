# Distributed work transport

Status: **foundation only.** The durable transport and node registry are implemented and
tested with separate OS processes sharing one database file. The items listed under
[Not yet built](#not-yet-built) are not implemented, and nothing here has been verified
against a production broker or cloud storage.

## Components

| Piece | Location | Purpose |
|---|---|---|
| `SqlTransport` | `agent_core/distributed/transport.py` | Enqueue, lease, renew, complete, nack, reap, dead-letter |
| `worker_nodes` | migration 18 | Node registry with hashed credentials, capacity, and state |
| `transport_messages` | migration 18 | Durable messages with state, attempts, fence, and lease |

The transport uses the same database as the rest of Agent Core. It adds no second store.

## Guarantees

All of the following are enforced inside `BEGIN IMMEDIATE` transactions, so they hold
across independent processes that share the database file.

- **Dedupe.** `message_id` is the primary key. Enqueueing it again is a no-op.
- **Fencing.** Each lease increments the message's `fence`. `renew`, `nack`, and `complete`
  must present the current owner, fence, and an unexpired lease. Otherwise they raise
  `StaleLeaseError` and write nothing.
- **One commit path.** `complete(..., apply=...)` runs the result write in the same
  transaction as the `done` transition. A stale holder fails the fence check before `apply`
  runs. If `apply` raises, the completion rolls back and the message stays leased.
- **Duplicate delivery.** Completing a message again with the same owner and fence returns
  `"duplicate"` and runs nothing.
- **Capacity.** `lease` refuses to exceed the node's `capacity` or the `global_limit` of
  in-flight leases. Draining and unavailable nodes receive no new work.
- **Retries.** A failed or expired attempt retries with exponential backoff, measured from
  when the attempt failed or its lease expired. After `max_attempts` the message is
  dead-lettered.
- **Node failure.** `mark_unavailable_nodes` expires the leases of nodes whose heartbeat is
  stale, so the work can be reclaimed at once. The old holder cannot commit, because its
  fence no longer matches an unexpired lease. A node that heartbeats again becomes active.

## Node credentials

`generate_node_token()` returns a random 256-bit credential. Give it to the node once.
Only its SHA-256 digest is stored. Registering a node again rotates the credential, and the
old one stops working. Credentials must be at least 32 characters.

## Operational notes

- Every process must use the same database file, on a local filesystem. SQLite locking is
  not reliable over network filesystems such as NFS.
- Clocks must be roughly in sync across nodes. Lease expiry and heartbeat staleness are
  computed from each process's clock. Use a lease duration well above the expected clock
  skew.
- `lease_seconds` must comfortably exceed the longest expected attempt, or the work will be
  reclaimed while it is still running. Renew long attempts.
- Expiry ensures at-least-once execution. It does not make external side effects
  exactly-once. Exactly-once effects require the external system to enforce idempotency
  (see `docs/MISSION_WORKERS.md`).

## Not yet built

- A broker adapter (for example Redis Streams, SQS, or RabbitMQ). Local development uses
  the SQLite transport.
- A remote `BlobBackend` for artifacts, with cross-node authorization on each read.
- A shared production database adapter (for example PostgreSQL). Today only SQLite is
  implemented.
- Routing mission dispatch through the transport. Missions still execute through the
  in-process supervisor.
- Agent and provider capacity reservations shared across nodes. Only node and global
  in-flight limits exist.
- HTTP endpoints for node registration and heartbeat, and their OpenAPI and authorization
  entries.
- Configuration settings for the transport.
