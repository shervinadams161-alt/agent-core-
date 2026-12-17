"""SIMULATED (in-process) unit tests for Mission 4 recovery contracts.

These do NOT terminate processes and do NOT prove crash behaviour. Process-level
behaviour is covered by ``tests/integration/test_mission_recovery_process.py``.
Here we check validation, planning and reconciliation rules directly.
"""

from __future__ import annotations

import pytest

from agent_core.errors import ConflictError, ValidationError
from agent_core.multi_agent.durable import (
    CheckpointIntegrityError,
    MissionStore,
    canonical_json,
    checksum,
    validate_checkpoint_state,
)
from agent_core.multi_agent.recovery import (
    RecoveryAction,
    Resolution,
    apply_reconciliation,
    idempotency_key,
    plan_recovery,
)
from agent_core.persistence.database import SqliteDatabase
from agent_core.persistence.migrations import apply_migrations


def _state(**overrides):
    state = {
        "schema_version": 2,
        "step_ids": ["a", "b", "c"],
        "graph": {
            "a": {
                "depends_on": [],
                "idempotent": False,
                "requires_approval": False,
                "required_capability": "work",
            },
            "b": {
                "depends_on": ["a"],
                "idempotent": True,
                "requires_approval": False,
                "required_capability": "work",
            },
            "c": {
                "depends_on": ["b"],
                "idempotent": False,
                "requires_approval": False,
                "required_capability": "work",
            },
        },
        "results": {
            "a": {
                "step_id": "a",
                "succeeded": True,
                "state": "succeeded",
                "artifact_ids": ["art_1"],
                "output": "x",
            },
        },
        "started": ["a", "b"],
        "usage": {"delegations": 1, "attempts": 1},
        "answers": {},
        "assignments": {},
        "approvals": {},
        "handoffs": {},
        "artifact_refs": {},
        "recovery": {},
    }
    state.update(overrides)
    return state


# ---- validation ----------------------------------------------------------
def test_valid_v2_state_passes() -> None:
    validate_checkpoint_state(_state())


@pytest.mark.parametrize(
    "mutate",
    [
        lambda s: s.update(schema_version=99),
        lambda s: s.update(schema_version=True),
        lambda s: s.update(step_ids=["a", "a"]),
        lambda s: s.update(started=["zzz"]),
        lambda s: s["results"].update({"ghost": {"step_id": "ghost", "succeeded": True}}),
        lambda s: s["results"]["a"].update(succeeded="yes"),
        lambda s: s["graph"]["b"].update(depends_on=["missing"]),
        lambda s: s["graph"].pop("c"),
        lambda s: s.update(usage={"delegations": -1}),
        lambda s: s.update(answers={"a": 3}),
        lambda s: s.update(approvals={"zzz": "x"}),
    ],
)
def test_malformed_v2_state_is_rejected(mutate) -> None:
    state = _state()
    mutate(state)
    with pytest.raises(CheckpointIntegrityError):
        validate_checkpoint_state(state)


def test_v1_state_without_graph_still_validates() -> None:
    legacy = {"step_ids": ["a"], "results": {}, "started": [], "usage": {}, "answers": {}}
    validate_checkpoint_state(legacy)


# ---- planning ------------------------------------------------------------
def test_plan_keeps_finished_and_never_reruns_them() -> None:
    plans = plan_recovery(_state(), ["a", "b", "c"], {"a": False, "b": True, "c": False})
    assert plans["a"].action is RecoveryAction.KEEP
    assert plans["b"].action is RecoveryAction.RERUN  # started, idempotent
    assert plans["c"].action is RecoveryAction.RUN  # not started


def test_plan_reconciles_started_non_idempotent_step() -> None:
    state = _state(started=["a", "c"], results={})
    plans = plan_recovery(state, ["a", "b", "c"], {"a": False, "b": True, "c": False})
    assert plans["a"].action is RecoveryAction.RECONCILE
    assert plans["c"].action is RecoveryAction.RECONCILE
    assert plans["b"].action is RecoveryAction.RUN


def test_idempotency_key_is_stable_and_per_step() -> None:
    assert idempotency_key("m1", "a") == idempotency_key("m1", "a")
    assert idempotency_key("m1", "a") != idempotency_key("m1", "b")
    assert idempotency_key("m1", "a") != idempotency_key("m2", "a")
    assert idempotency_key("m1", "a").startswith("idem_")


# ---- reconciliation ------------------------------------------------------
def _uncertain_state():
    return _state(
        results={
            "a": {
                "step_id": "a",
                "succeeded": True,
                "state": "succeeded",
                "artifact_ids": [],
                "output": "x",
            },
            "c": {
                "step_id": "c",
                "succeeded": False,
                "state": "failed",
                "error_code": "unknown_outcome",
                "artifact_ids": [],
            },
        },
        started=["a", "c"],
    )


def test_reconcile_non_idempotent_as_rerun_is_refused() -> None:
    with pytest.raises(ValidationError):
        apply_reconciliation(
            _uncertain_state(),
            "c",
            resolution=Resolution.RERUN,
            idempotent=False,
            coordination_id="m1",
        )


def test_reconcile_idempotent_as_rerun_drops_the_outcome() -> None:
    state = _uncertain_state()
    state["results"]["c"]["error_code"] = "unknown_outcome"
    new = apply_reconciliation(
        state, "c", resolution=Resolution.RERUN, idempotent=True, coordination_id="m1"
    )
    assert "c" not in new["results"]
    assert "c" not in new["started"]
    assert new["recovery"]["reconciliations"]["c"] == "rerun"
    assert "c" in state["results"]  # input is not mutated


def test_reconcile_as_succeeded_requires_verified_output() -> None:
    with pytest.raises(ValidationError):
        apply_reconciliation(
            _uncertain_state(),
            "c",
            resolution=Resolution.SUCCEEDED,
            idempotent=False,
            coordination_id="m1",
            output="   ",
        )


def test_reconcile_as_succeeded_keeps_side_effect_flag() -> None:
    new = apply_reconciliation(
        _uncertain_state(),
        "c",
        resolution=Resolution.SUCCEEDED,
        idempotent=False,
        coordination_id="m1",
        output="verified by operator",
    )
    assert new["results"]["c"]["succeeded"] is True
    assert new["results"]["c"]["side_effects_possible"] is True


def test_reconcile_requires_an_uncertain_step() -> None:
    with pytest.raises(ConflictError):
        apply_reconciliation(
            _uncertain_state(),
            "a",
            resolution=Resolution.FAILED,
            idempotent=False,
            coordination_id="m1",
        )


# ---- store-level checks (simulated: in-process database, no process exit) -----
def _store(db: SqliteDatabase) -> MissionStore:
    return MissionStore(db, clock=lambda: "2026-12-17T00:00:00Z")


def test_resume_window_refuses_stale_checkpoint(tmp_path) -> None:
    db = SqliteDatabase(tmp_path / "s.db")
    apply_migrations(db)
    store = _store(db)
    mission = store.create(trace_id="t", state=_state(), mission_id="m-s")
    store.checkpoint(mission)
    old = MissionStore(db, clock=lambda: "2026-12-18T00:00:00Z", resume_max_age_seconds=60)
    with pytest.raises(ConflictError):
        old.require_fresh(old.latest_checkpoint("m-s"))
    db.close()


def test_stored_v2_state_with_bad_graph_is_detected_on_read(tmp_path) -> None:
    db = SqliteDatabase(tmp_path / "s.db")
    apply_migrations(db)
    store = _store(db)
    mission = store.create(trace_id="t", state=_state(), mission_id="m-b")
    cp = store.checkpoint(mission)
    bad = _state(started=["nope"])
    encoded = canonical_json({"state": bad, "status": "active"})
    with db.transaction() as conn:
        conn.execute(
            "UPDATE coordination_checkpoints SET payload_json = ?, payload_sha256 = ? "
            "WHERE checkpoint_id = ?",
            (encoded, checksum(encoded), cp.checkpoint_id),
        )
    with pytest.raises(CheckpointIntegrityError):
        store.latest_checkpoint("m-b")
    db.close()


def test_recovery_history_is_append_only_and_ordered(tmp_path) -> None:
    db = SqliteDatabase(tmp_path / "s.db")
    apply_migrations(db)
    store = _store(db)
    store.create(trace_id="t", state=_state(), mission_id="m-h")
    store.record_recovery_event("m-h", action="resumed", detail={"n": 1})
    store.record_recovery_event("m-h", action="reconciled", detail={"n": 2})
    history = store.recovery_history("m-h")
    assert [e["seq"] for e in history] == [1, 2]
    assert [e["action"] for e in history] == ["resumed", "reconciled"]
    db.close()


def test_reconciliation_is_checkpointed_not_only_stored_on_the_mission(tmp_path) -> None:
    """Regression: a reconcile that updated only the mission row was invisible to resume.

    Resume reads the latest checkpoint, so reconcile_step must append one.
    """
    db = SqliteDatabase(tmp_path / "s.db")
    apply_migrations(db)
    store = _store(db)
    store.create(
        trace_id="t",
        state=_uncertain_state(),
        mission_id="m-r",
    )
    mission = store.get("m-r")
    store.checkpoint(mission)
    # Put the mission into the reconciliation state the supervisor would produce.
    mission = store.update(
        "m-r",
        expected_version=mission.version,
        state=_uncertain_state(),
        status="needs_reconciliation",
    )
    store.checkpoint(mission)
    before = store.latest_checkpoint("m-r").seq
    store.reconcile_step("m-r", "c", resolution="failed", actor="operator-1")
    latest = store.latest_checkpoint("m-r")
    assert latest.seq > before
    assert latest.payload["state"]["results"]["c"]["error_code"] == "reconciled_failed"
    assert latest.payload["status"] == "active"
    db.close()
