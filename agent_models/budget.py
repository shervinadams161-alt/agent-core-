"""Thread-safe per-account and per-task budget reservations and accounting."""
from __future__ import annotations

import threading
import uuid
from dataclasses import dataclass
from decimal import Decimal
from typing import Protocol

from .contracts import Usage


def _money(value: Decimal | None) -> bool:
    return value is None or isinstance(value, Decimal) and value.is_finite() and value >= 0


@dataclass(frozen=True)
class BudgetLimits:
    max_requests: int | None = None
    max_tokens: int | None = None
    max_cost: Decimal | None = None

    def __post_init__(self):
        for value in (self.max_requests, self.max_tokens):
            if value is not None and (not isinstance(value,int) or isinstance(value,bool) or value < 0): raise ValueError('invalid budget')
        if not _money(self.max_cost): raise ValueError('cost budget must be a nonnegative finite Decimal')


@dataclass(frozen=True)
class BudgetSnapshot:
    requests: int
    spent_tokens: int
    reserved_tokens: int
    spent_cost: Decimal
    reserved_cost: Decimal
    unknown_cost_attempts: int
    pending_attempts: int


@dataclass(frozen=True)
class Reservation:
    id: str
    account: str
    task_id: str
    tokens: int
    estimated_cost: Decimal | None


class BudgetExceeded(ValueError): pass


class BudgetLedger(Protocol):
    def reserve(self, account: str, task_id: str, tokens: int, estimated_cost: Decimal | None) -> Reservation: ...
    def settle(self, reservation: Reservation, usage: Usage | None, actual_cost: Decimal | None) -> bool: ...
    def snapshot(self, account: str, task_id: str | None = None) -> BudgetSnapshot: ...


class _Counter:
    def __init__(self):
        self.requests = self.spent_tokens = self.reserved_tokens = self.unknown_cost_attempts = self.pending_attempts = 0
        self.spent_cost = self.reserved_cost = Decimal(0)
    def snapshot(self): return BudgetSnapshot(self.requests,self.spent_tokens,self.reserved_tokens,self.spent_cost,self.reserved_cost,self.unknown_cost_attempts,self.pending_attempts)


class InMemoryBudgetLedger:
    """Host-configured local ledger; reservations are atomic within this process."""
    def __init__(self):
        self._lock = threading.RLock(); self._limits = {}; self._task_limits = {}; self._specific_limits = {}; self._accounts = {}; self._tasks = {}; self._pending = {}

    def configure(self, account: str, limits: BudgetLimits, *, per_task: BudgetLimits | None = None) -> None:
        if not isinstance(account,str) or not account.strip() or not isinstance(limits,BudgetLimits) or (per_task is not None and not isinstance(per_task,BudgetLimits)): raise ValueError('invalid budget configuration')
        with self._lock:
            if account in self._limits: raise ValueError('account already configured')
            self._limits[account] = limits; self._task_limits[account] = per_task or BudgetLimits(); self._accounts[account] = _Counter()

    def configure_task(self, account: str, task_id: str, limits: BudgetLimits) -> None:
        """Set a task-specific policy before its first reservation."""
        if not isinstance(account,str) or not account or not isinstance(task_id,str) or not task_id.strip() or len(task_id) > 500 or not isinstance(limits,BudgetLimits): raise ValueError('invalid task budget')
        with self._lock:
            if account not in self._limits: raise LookupError('account not configured')
            key = (account,task_id)
            if key in self._specific_limits or (key in self._tasks and self._tasks[key].requests): raise ValueError('task budget already in use')
            self._specific_limits[key] = limits

    @staticmethod
    def _check(counter: _Counter, limits: BudgetLimits, tokens: int, cost: Decimal | None) -> None:
        if limits.max_requests is not None and counter.requests + 1 > limits.max_requests: raise BudgetExceeded('request budget exhausted')
        if limits.max_tokens is not None and counter.spent_tokens + counter.reserved_tokens + tokens > limits.max_tokens: raise BudgetExceeded('token budget exhausted')
        if limits.max_cost is not None:
            if cost is None: raise BudgetExceeded('cost unknown')
            if counter.spent_cost + counter.reserved_cost + cost > limits.max_cost: raise BudgetExceeded('cost budget exhausted')

    def reserve(self, account: str, task_id: str, tokens: int, estimated_cost: Decimal | None) -> Reservation:
        if not isinstance(account,str) or not account or not isinstance(task_id,str) or not task_id or len(task_id) > 500 or not isinstance(tokens,int) or isinstance(tokens,bool) or tokens < 1 or not _money(estimated_cost): raise ValueError('invalid reservation')
        with self._lock:
            if account not in self._limits: raise BudgetExceeded('account not configured')
            task = self._tasks.setdefault((account,task_id),_Counter()); overall = self._accounts[account]
            self._check(overall,self._limits[account],tokens,estimated_cost); self._check(task,self._specific_limits.get((account,task_id),self._task_limits[account]),tokens,estimated_cost)
            reservation = Reservation(str(uuid.uuid4()),account,task_id,tokens,estimated_cost)
            for counter in (overall,task):
                counter.requests += 1; counter.reserved_tokens += tokens; counter.pending_attempts += 1
                if estimated_cost is not None: counter.reserved_cost += estimated_cost
            self._pending[reservation.id] = reservation
            return reservation

    def settle(self, reservation: Reservation, usage: Usage | None, actual_cost: Decimal | None) -> bool:
        if usage is not None and not isinstance(usage,Usage): raise ValueError('invalid usage')
        if not _money(actual_cost): raise ValueError('invalid cost')
        with self._lock:
            if self._pending.get(reservation.id) != reservation: raise ValueError('unknown reservation')
            del self._pending[reservation.id]
            tokens = reservation.tokens if usage is None else usage.input_tokens + usage.output_tokens
            # If actual cost is unknown, keep the upper estimate if available; record uncertainty.
            cost = actual_cost if actual_cost is not None else reservation.estimated_cost
            for counter in (self._accounts[reservation.account],self._tasks[(reservation.account,reservation.task_id)]):
                counter.reserved_tokens -= reservation.tokens; counter.pending_attempts -= 1; counter.spent_tokens += tokens
                if reservation.estimated_cost is not None: counter.reserved_cost -= reservation.estimated_cost
                if cost is not None: counter.spent_cost += cost
                if actual_cost is None: counter.unknown_cost_attempts += 1
            return tokens > reservation.tokens or (actual_cost is not None and reservation.estimated_cost is not None and actual_cost > reservation.estimated_cost)

    def snapshot(self, account: str, task_id: str | None = None) -> BudgetSnapshot:
        with self._lock:
            if account not in self._accounts: raise LookupError('account not configured')
            if task_id is None: return self._accounts[account].snapshot()
            return self._tasks.get((account,task_id),_Counter()).snapshot()
