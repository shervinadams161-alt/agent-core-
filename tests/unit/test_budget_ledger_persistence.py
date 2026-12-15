"""SQLite durability, idempotency, rollback and concurrency tests for provider budgets."""

from __future__ import annotations

import threading
from pathlib import Path

import pytest

from agent_core.errors import BudgetExceededError
from agent_core.persistence.database import SqliteDatabase
from agent_core.persistence.migrations import apply_migrations
from agent_core.providers.intelligence import BudgetLedger, BudgetLimits, UsageRecord


def _database(path: Path) -> SqliteDatabase:
    db = SqliteDatabase(path)
    apply_migrations(db)
    return db


def test_persisted_reservation_settlement_and_usage_survive_restart(tmp_path: Path) -> None:
    path = tmp_path / "budget.db"
    limits = BudgetLimits(max_tokens=100, max_cost_usd=1.0)
    first_db = _database(path)
    first = BudgetLedger(limits, database=first_db)
    first.reserve("req-1", tokens=30, cost_usd=0.25)
    assert first.snapshot().reserved_tokens == 30

    first_db.close()
    second_db = _database(path)
    second = BudgetLedger(limits, database=second_db)
    assert second.snapshot().reserved_tokens == 30
    assert second.snapshot().reserved_cost_usd == 0.25
    assert second.snapshot().active_reservations == 1

    usage = UsageRecord(
        request_id="req-1",
        provider="mock",
        model="offline-model",
        input_tokens=12,
        output_tokens=8,
        cached_input_tokens=0,
        total_tokens=20,
        pricing_version="offline-v1",
        estimated_cost_usd=0.18,
        actual_cost_usd=None,
        cost_known=True,
        cost_status="estimated",
        agent_id="agent-budget-test",
    )
    second.commit(
        "req-1",
        actual_tokens=20,
        estimated_cost_usd=0.18,
        usage_record=usage,
    )
    second.commit("req-1", actual_tokens=90, actual_cost_usd=0.9)

    snapshot = second.snapshot()
    assert snapshot.used_tokens == 20
    assert snapshot.reserved_tokens == 0
    assert snapshot.used_cost_usd == 0.18
    assert snapshot.estimated_cost_usd == 0.18
    assert snapshot.reported_actual_cost_usd == 0
    assert snapshot.unknown_cost_requests == 0
    assert snapshot.active_reservations == 0
    assert second.usage_records() == (usage,)
    second_db.close()

    restarted_db = _database(path)
    restarted = BudgetLedger(limits, database=restarted_db)
    assert restarted.snapshot() == snapshot
    assert restarted.snapshot().active_reservations == 0
    assert restarted.usage_records() == (usage,)
    assert restarted.usage_records()[0].agent_id == "agent-budget-test"
    restarted_db.close()


def test_release_retry_and_uncertain_stream_reservations_are_explicit(tmp_path: Path) -> None:
    db = _database(tmp_path / "budget-states.db")
    ledger = BudgetLedger(BudgetLimits(max_tokens=100, max_cost_usd=1), database=db)
    ledger.reserve("retryable", tokens=10, cost_usd=0.2)
    ledger.release("retryable")
    assert ledger.snapshot().reserved_tokens == 0
    db.close()

    db = _database(tmp_path / "budget-states.db")
    ledger = BudgetLedger(BudgetLimits(max_tokens=100, max_cost_usd=1), database=db)
    assert ledger.snapshot().reserved_tokens == 0
    ledger.reserve("retryable", tokens=20, cost_usd=0.3)
    ledger.mark_uncertain("retryable")

    snapshot = ledger.snapshot()
    assert snapshot.reserved_tokens == 20
    assert snapshot.reserved_cost_usd == 0.3
    assert snapshot.uncertain_requests == 1
    assert snapshot.active_reservations == 1

    ledger.commit("retryable", actual_tokens=7, actual_cost_usd=0.1)
    settled = ledger.snapshot()
    assert settled.reserved_tokens == 0
    assert settled.uncertain_requests == 0
    assert settled.active_reservations == 0
    assert settled.used_tokens == 7
    assert settled.reported_actual_cost_usd == 0.1
    db.close()


def test_reservations_are_atomic_across_connections_and_transactions_rollback(
    tmp_path: Path,
) -> None:
    path = tmp_path / "budget-concurrency.db"
    limits = BudgetLimits(max_tokens=100, max_cost_usd=10)
    db1 = _database(path)
    db2 = _database(path)
    ledgers = [BudgetLedger(limits, database=db1), BudgetLedger(limits, database=db2)]
    barrier = threading.Barrier(2)
    outcomes: list[str] = []

    def reserve(ledger: BudgetLedger, reservation_id: str) -> None:
        barrier.wait()
        try:
            ledger.reserve(reservation_id, tokens=70, cost_usd=0.5)
        except BudgetExceededError:
            outcomes.append("denied")
        else:
            outcomes.append("reserved")

    workers = [
        threading.Thread(target=reserve, args=(ledgers[index], f"req-{index}"))
        for index in range(2)
    ]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(timeout=2)

    assert sorted(outcomes) == ["denied", "reserved"]
    assert ledgers[0].snapshot().reserved_tokens == 70

    with pytest.raises(RuntimeError, match="abort transaction"), db1.transaction():
        ledgers[0].reserve("rolled-back", tokens=10, cost_usd=0.1)
        raise RuntimeError("abort transaction")
    assert ledgers[0].snapshot().reserved_tokens == 70

    db1.close()
    db2.close()
