"""Audit trail: category slices and cursor paging over the append-only event log.

``GET /v1/audit`` is a view, not a second store: it reads the same events the
runtime already emits, restricted to the event types of one category and paged
with an exclusive ``cursor`` (the id of the last event already seen).
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from agent_core.agents.service import RegisterAgentRequest
from agent_core.api.router import Request
from agent_core.api.server import ApiServer, create_server
from agent_core.bootstrap import Container, build_container
from agent_core.events.contracts import AUDIT_CATEGORIES, Event
from agent_core.models import TaskStatus

AUTH = {"authorization": "Bearer test-token"}
OPERATOR = {"authorization": "Bearer test-token", "x-operator-key": "test-operator-key"}

_MIXED: tuple[tuple[str, str, str], ...] = (
    ("agent.registered", "agent", "agt_1"),
    ("tool.executed", "task", "tsk_1"),
    ("tool.denied", "task", "tsk_1"),
    ("memory.created", "memory", "mem_1"),
    ("tool.executed", "task", "tsk_2"),
    ("approval.requested", "approval", "apr_1"),
)


def _emit(container: Container, entries: tuple[tuple[str, str, str], ...] = _MIXED) -> list[int]:
    ids: list[int] = []
    for event_type, aggregate_type, aggregate_id in entries:
        record = container.events.emit(
            Event(
                event_type=event_type,
                aggregate_type=aggregate_type,
                aggregate_id=aggregate_id,
                payload={"n": len(ids)},
            )
        )
        assert record.id is not None
        ids.append(record.id)
    return ids


def _req(
    server: ApiServer,
    method: str,
    path: str,
    body: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, Any]:
    request = Request(
        method=method,
        path=path,
        headers={k.lower(): v for k, v in (headers or {}).items()},
        body=json.dumps(body).encode() if body is not None else b"",
    )
    response = server.handle(request)
    return response.status, response.body


@pytest.fixture()
def server(container: Container):
    s = create_server(container)
    try:
        yield s
    finally:
        s.close()


class TestEventRepositoryFiltering:
    def test_type_set_filter_returns_matching_events_in_order(self, container: Container) -> None:
        ids = _emit(container)
        events = container.events.list(event_types={"tool.executed", "tool.denied"})
        assert [event["type"] for event in events] == [
            "tool.executed",
            "tool.denied",
            "tool.executed",
        ]
        assert [event["id"] for event in events] == [ids[1], ids[2], ids[4]]
        assert [event["payload"]["n"] for event in events] == [1, 2, 4]

    def test_empty_type_set_matches_nothing(self, container: Container) -> None:
        _emit(container)
        assert container.events.list(event_types=set()) == []
        assert container.events.list(event_types=[]) == []

    def test_type_set_combines_with_the_other_filters(self, container: Container) -> None:
        _emit(container)
        assert [
            event["aggregate_id"]
            for event in container.events.list(event_types={"tool.executed"}, aggregate_id="tsk_2")
        ] == ["tsk_2"]
        assert [
            event["aggregate_id"]
            for event in container.events.list(event_types={"tool.executed"}, aggregate_type="task")
        ] == ["tsk_1", "tsk_2"]
        # ``event_type`` and ``event_types`` are both applied (intersection).
        assert container.events.list(event_type="tool.denied", event_types={"tool.executed"}) == []

    def test_aggregate_type_filter(self, container: Container) -> None:
        _emit(container)
        assert [event["type"] for event in container.events.list(aggregate_type="memory")] == [
            "memory.created"
        ]

    def test_cursor_is_exclusive(self, container: Container) -> None:
        ids = _emit(container)
        after_first = container.events.list(after_id=ids[0])
        assert [event["id"] for event in after_first] == ids[1:]
        assert container.events.list(after_id=ids[-1]) == []
        assert container.events.list(after_id=ids[-1] + 1000) == []
        # cursor 0 is the beginning of the log
        assert [event["id"] for event in container.events.list(after_id=0)] == ids

    def test_cursor_limit_and_type_set_combine(self, container: Container) -> None:
        ids = _emit(container)
        page = container.events.list(event_types={"tool.executed", "tool.denied"}, limit=2)
        assert [event["id"] for event in page] == [ids[1], ids[2]]
        rest = container.events.list(
            event_types={"tool.executed", "tool.denied"}, after_id=page[-1]["id"], limit=2
        )
        assert [event["id"] for event in rest] == [ids[4]]

    def test_existing_single_type_filter_is_unchanged(self, container: Container) -> None:
        ids = _emit(container)
        assert [event["id"] for event in container.events.list(event_type="tool.executed")] == [
            ids[1],
            ids[4],
        ]

    def test_repository_and_bus_agree(self, container: Container) -> None:
        ids = _emit(container)
        direct = container.uow.events.list(event_types={"memory.created"}, after_id=ids[0])
        assert [record.id for record in direct] == [ids[3]]
        assert direct[0].to_dict() == container.events.list(event_types={"memory.created"})[0]


class TestAuditCategories:
    def test_every_category_maps_to_known_event_types(self) -> None:
        from agent_core.events.contracts import EventType

        known = {
            value
            for name, value in vars(EventType).items()
            if not name.startswith("_") and isinstance(value, str)
        }
        assert set(AUDIT_CATEGORIES) == {
            "permissions",
            "approvals",
            "tools",
            "memory",
            "sessions",
            "agent_lifecycle",
            "tasks",
            "budget",
            "planning",
            "artifacts",
            "missions",  # Mission 6: mission lifecycle events
            "knowledge",  # Scoped document and evidence-backed research events
        }
        for category, event_types in AUDIT_CATEGORIES.items():
            assert event_types, category
            assert set(event_types) <= known, category
            assert len(set(event_types)) == len(event_types), category

    def test_categories_do_not_overlap(self) -> None:
        seen: set[str] = set()
        for event_types in AUDIT_CATEGORIES.values():
            assert seen.isdisjoint(event_types)
            seen.update(event_types)

    def test_audit_requires_the_operator_key(self, server: ApiServer) -> None:
        status, body = _req(server, "GET", "/v1/audit", headers=AUTH)
        assert status == 401
        assert body["error"]["details"]["reason"] == "operator_key_required"

    def test_audit_is_disabled_without_a_configured_operator_key(self, settings: Any) -> None:
        c = build_container(settings.with_overrides(operator_key=None), env={})
        s = create_server(c)
        try:
            status, body = _req(s, "GET", "/v1/audit", headers=AUTH)
            assert status == 401
            assert body["error"]["details"]["reason"] == "operator_key_not_configured"
        finally:
            s.close()

    def test_unknown_category_is_rejected(self, server: ApiServer) -> None:
        status, body = _req(server, "GET", "/v1/audit?category=everything", headers=OPERATOR)
        assert status == 400
        assert body["error"]["details"]["field"] == "category"
        assert body["error"]["details"]["allowed"] == sorted(AUDIT_CATEGORIES)

    def test_category_returns_only_its_event_types(
        self, server: ApiServer, container: Container
    ) -> None:
        _emit(container)
        status, body = _req(server, "GET", "/v1/audit?category=tools", headers=OPERATOR)
        assert status == 200
        assert body["category"] == "tools"
        assert [event["type"] for event in body["events"]] == [
            "tool.executed",
            "tool.denied",
            "tool.executed",
        ]
        assert body["count"] == 3
        assert body["has_more"] is False
        assert body["next_cursor"] is None

    def test_without_a_category_every_event_is_returned(
        self, server: ApiServer, container: Container
    ) -> None:
        ids = _emit(container)
        status, body = _req(server, "GET", "/v1/audit", headers=OPERATOR)
        assert status == 200
        assert body["category"] is None
        assert [event["id"] for event in body["events"]] == ids

    def test_aggregate_filters(self, server: ApiServer, container: Container) -> None:
        _emit(container)
        _, body = _req(server, "GET", "/v1/audit?aggregate_type=memory", headers=OPERATOR)
        assert [event["type"] for event in body["events"]] == ["memory.created"]
        _, body = _req(server, "GET", "/v1/audit?aggregate_id=tsk_1", headers=OPERATOR)
        assert [event["type"] for event in body["events"]] == ["tool.executed", "tool.denied"]

    def test_audit_reads_the_same_events_as_the_event_log(
        self, server: ApiServer, container: Container
    ) -> None:
        ids = _emit(container)
        _, audit = _req(server, "GET", "/v1/audit?category=memory", headers=OPERATOR)
        _, log = _req(server, "GET", "/v1/events?type=memory.created", headers=AUTH)
        assert audit["events"] == log["events"]
        assert [event["id"] for event in audit["events"]] == [ids[3]]


class TestAuditCursor:
    def test_pages_follow_each_other_without_gaps_or_duplicates(
        self, server: ApiServer, container: Container
    ) -> None:
        entries = tuple(("tool.executed", "task", f"tsk_{index}") for index in range(7))
        ids = _emit(container, entries)

        collected: list[int] = []
        cursor: int | None = None
        pages = 0
        while True:
            query = "/v1/audit?category=tools&limit=3"
            if cursor is not None:
                query += f"&cursor={cursor}"
            status, body = _req(server, "GET", query, headers=OPERATOR)
            assert status == 200
            pages += 1
            assert len(body["events"]) <= 3
            collected.extend(event["id"] for event in body["events"])
            if not body["has_more"]:
                assert body["next_cursor"] is None
                break
            assert body["next_cursor"] == body["events"][-1]["id"]
            cursor = body["next_cursor"]
            assert pages < 10  # the loop always terminates

        assert pages == 3
        assert collected == ids

    def test_cursor_beyond_the_end_returns_an_empty_last_page(
        self, server: ApiServer, container: Container
    ) -> None:
        ids = _emit(container)
        status, body = _req(server, "GET", f"/v1/audit?cursor={ids[-1]}", headers=OPERATOR)
        assert status == 200
        assert body["events"] == []
        assert body["count"] == 0
        assert body["has_more"] is False
        assert body["next_cursor"] is None

    def test_cursor_is_applied_after_the_category_filter(
        self, server: ApiServer, container: Container
    ) -> None:
        ids = _emit(container)
        # ids[2] is ``tool.denied``: the next tool event after it is ids[4].
        status, body = _req(
            server, "GET", f"/v1/audit?category=tools&cursor={ids[2]}", headers=OPERATOR
        )
        assert status == 200
        assert [event["id"] for event in body["events"]] == [ids[4]]

    def test_has_more_is_false_when_the_page_is_exactly_full(
        self, server: ApiServer, container: Container
    ) -> None:
        _emit(container, _MIXED[:2])
        status, body = _req(server, "GET", "/v1/audit?limit=2", headers=OPERATOR)
        assert status == 200
        assert body["count"] == 2
        assert body["has_more"] is False
        assert body["next_cursor"] is None

    @pytest.mark.parametrize("cursor", ["abc", "1.5", "-1"])
    def test_invalid_cursor_is_rejected(self, server: ApiServer, cursor: str) -> None:
        status, body = _req(server, "GET", f"/v1/audit?cursor={cursor}", headers=OPERATOR)
        assert status == 400
        assert body["error"]["details"]["field"] == "cursor"

    def test_invalid_limit_is_rejected(self, server: ApiServer) -> None:
        status, body = _req(server, "GET", "/v1/audit?limit=many", headers=OPERATOR)
        assert status == 400
        assert body["error"]["details"]["field"] == "limit"

    def test_limit_is_clamped_to_a_sane_range(
        self, server: ApiServer, container: Container
    ) -> None:
        _emit(container)
        _, body = _req(server, "GET", "/v1/audit?limit=0", headers=OPERATOR)
        assert body["count"] == 1
        assert body["has_more"] is True
        _, body = _req(server, "GET", "/v1/audit?limit=100000", headers=OPERATOR)
        assert body["count"] == len(_MIXED)
        assert body["has_more"] is False


class TestAuditOfRealActivity:
    def test_a_task_run_lands_in_the_expected_categories(
        self, server: ApiServer, container: Container
    ) -> None:
        container: Container
        agent = container.agents.register(
            RegisterAgentRequest(name="audit-agent", allowed_tools=frozenset({"echo"}))
        )
        session = container.sessions.activate(container.sessions.create(agent_id=agent.id).id)
        task = container.tasks.create(
            agent_id=agent.id,
            session_id=session.id,
            title="audited",
            input={"tool": "echo", "arguments": {"message": "hi"}},
        )
        container.tasks.enqueue(task.id)
        assert container.runtime.execute(task.id).task.status is TaskStatus.SUCCEEDED

        _, tools = _req(server, "GET", "/v1/audit?category=tools", headers=OPERATOR)
        assert [event["type"] for event in tools["events"]] == ["tool.executed"]
        assert tools["events"][0]["payload"]["tool"] == "echo"

        _, tasks = _req(server, "GET", "/v1/audit?category=tasks", headers=OPERATOR)
        assert "task.created" in {event["type"] for event in tasks["events"]}
        assert "task.status_changed" in {event["type"] for event in tasks["events"]}

        _, sessions = _req(server, "GET", "/v1/audit?category=sessions", headers=OPERATOR)
        assert {event["type"] for event in sessions["events"]} == {
            "session.created",
            "session.status_changed",
        }

        _, permissions = _req(server, "GET", "/v1/audit?category=permissions", headers=OPERATOR)
        assert [event["type"] for event in permissions["events"]] == ["agent.registered"]
