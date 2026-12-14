"""Consistent ``limit`` / ``offset`` pagination, in the helper and on every list endpoint.

The contract: an integer ``limit`` clamped to ``1..maximum``, a non-negative
integer ``offset``, a stable total order, and a response envelope carrying
``count`` (items on this page), ``limit``, ``offset`` and ``has_more``.  Pages
of unchanged data neither overlap nor skip.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from agent_core.agents.service import RegisterAgentRequest
from agent_core.api.pagination import Page, page_envelope, paginate, parse_page
from agent_core.api.router import Request
from agent_core.api.server import ApiServer, create_server
from agent_core.bootstrap import Container
from agent_core.errors import ValidationError
from agent_core.events.contracts import agent_lifecycle_phase
from agent_core.memory.permissions import MemoryActor

AUTH = {"authorization": "Bearer test-token"}
OPERATOR = {"authorization": "Bearer test-token", "x-operator-key": "test-operator-key"}


@pytest.fixture()
def server(container: Container):
    s = create_server(container)
    try:
        yield s
    finally:
        s.close()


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


def _request(query: str) -> Request:
    name, value = query.split("=", 1)
    return Request(method="GET", path="/v1/things", query={name: [value]})


class TestParsePage:
    def test_defaults(self) -> None:
        page = parse_page(Request(method="GET", path="/v1/things"))
        assert page == Page(limit=100, offset=0)
        assert page.fetch == 101

    def test_values_are_read_from_the_query(self) -> None:
        request = Request(method="GET", path="/v1/things", query={"limit": ["5"], "offset": ["7"]})
        assert parse_page(request) == Page(limit=5, offset=7)

    def test_limit_is_clamped_to_the_range(self) -> None:
        assert parse_page(_request("limit=0")).limit == 1
        assert parse_page(_request("limit=-5")).limit == 1
        assert parse_page(_request("limit=100000")).limit == 1000
        assert parse_page(_request("limit=100000"), maximum=50).limit == 50

    def test_per_endpoint_default_and_maximum(self) -> None:
        assert parse_page(Request(method="GET", path="/x"), default=10, maximum=100).limit == 10

    @pytest.mark.parametrize("raw", ["limit=many", "limit=1.5", "limit=", "offset=x", "offset=1.5"])
    def test_non_integers_are_rejected(self, raw: str) -> None:
        name = raw.split("=")[0]
        request = Request(method="GET", path="/x", query={name: [raw.split("=", 1)[1]]})
        with pytest.raises(ValidationError) as excinfo:
            parse_page(request)
        assert excinfo.value.details == {"field": name}

    def test_negative_offset_is_rejected(self) -> None:
        request = Request(method="GET", path="/x", query={"offset": ["-1"]})
        with pytest.raises(ValidationError) as excinfo:
            parse_page(request)
        assert excinfo.value.details == {"field": "offset"}

    def test_offset_zero_is_valid(self) -> None:
        assert parse_page(_request("offset=0")).offset == 0


class TestPaginate:
    def test_window_and_has_more(self) -> None:
        items = list(range(10))
        assert paginate(items, Page(limit=3, offset=0)) == ([0, 1, 2], True)
        assert paginate(items, Page(limit=3, offset=3)) == ([3, 4, 5], True)
        assert paginate(items, Page(limit=3, offset=9)) == ([9], False)

    def test_offset_past_the_end_is_empty(self) -> None:
        assert paginate([1, 2], Page(limit=5, offset=10)) == ([], False)

    def test_exact_fit_reports_no_more(self) -> None:
        assert paginate([1, 2, 3], Page(limit=3, offset=0)) == ([1, 2, 3], False)

    def test_envelope_shape(self) -> None:
        body = page_envelope([{"id": 1}], "things", Page(limit=5, offset=10), has_more=True)
        assert body == {
            "things": [{"id": 1}],
            "count": 1,
            "limit": 5,
            "offset": 10,
            "has_more": True,
        }

    def test_envelope_extra_fields(self) -> None:
        body = page_envelope([], "things", Page(limit=5, offset=0), has_more=False, extra={"x": 1})
        assert body["x"] == 1 and body["count"] == 0


class TestOrdering:
    def test_created_at_order_is_chronological_not_lexicographic(
        self, container: Container
    ) -> None:
        # ``format_iso`` omits the fraction when it is zero, and
        # "…:00.500000Z" sorts before "…:00Z" as text although it is later.
        later = container.agents.register(RegisterAgentRequest(name="later"))
        earlier = container.agents.register(RegisterAgentRequest(name="earlier"))
        container.db.execute(
            "UPDATE agents SET created_at = ? WHERE id = ?",
            ("2026-01-01T00:00:00.500000Z", later.id),
        )
        container.db.execute(
            "UPDATE agents SET created_at = ? WHERE id = ?",
            ("2026-01-01T00:00:00Z", earlier.id),
        )
        assert [a.id for a in container.agents.list()] == [earlier.id, later.id]
        assert [a.id for a in container.agents.list(limit=1, offset=0)] == [earlier.id]
        assert [a.id for a in container.agents.list(limit=1, offset=1)] == [later.id]

    def test_pages_follow_each_other_without_gaps_or_duplicates(self, container: Container) -> None:
        for index in range(7):
            container.agents.register(RegisterAgentRequest(name=f"agent-{index}"))
        expected = [a.id for a in container.agents.list()]
        seen: list[str] = []
        for offset in (0, 3, 6):
            page = container.agents.list(limit=3, offset=offset)
            seen.extend(a.id for a in page)
        assert seen == expected


def _walk(
    server: ApiServer,
    path: str,
    key: str,
    *,
    limit: int,
    headers: dict[str, str] = AUTH,
    id_field: str = "id",
) -> list[Any]:
    """Follow ``has_more`` from offset 0; returns the ids in page order."""
    separator = "&" if "?" in path else "?"
    seen: list[Any] = []
    offset = 0
    while True:
        status, body = _req(
            server, "GET", f"{path}{separator}limit={limit}&offset={offset}", headers=headers
        )
        assert status == 200, body
        assert body["limit"] == limit
        assert body["offset"] == offset
        page = body[key]
        assert body["count"] == len(page)
        assert len(page) <= limit
        seen.extend(item[id_field] for item in page)
        if not body["has_more"]:
            break
        assert len(page) == limit
        offset += limit
    return seen


def _seed(container: Container) -> dict[str, Any]:
    """Create five of everything the list endpoints page over."""
    agents = [container.agents.register(RegisterAgentRequest(name=f"paged-{i}")) for i in range(5)]
    sessions = [container.sessions.create(agent_id=agents[0].id) for _ in range(5)]
    session = container.sessions.activate(sessions[0].id)
    for index in range(5):
        container.conversation.append(
            session_id=session.id, role="user", content=f"message {index}"
        )
    for index in range(5):
        container.memories.remember(
            agent_id=agents[0].id, content=f"memory {index}", actor=MemoryActor.agent(agents[0].id)
        )
    tasks = []
    for index in range(5):
        task = container.tasks.create(
            agent_id=agents[0].id,
            session_id=session.id,
            title=f"task-{index}",
            input={"tool": "echo", "arguments": {"message": str(index)}},
        )
        container.tasks.enqueue(task.id)
        tasks.append(task)
        container.approvals.request(
            agent_id=agents[0].id,
            session_id=session.id,
            task_id=task.id,
            tool_name="echo",
            arguments={"message": str(index)},
            reason="paging fixture",
        )
    for index in range(5):
        with container.tracer.start_trace(f"trc_{index}").span("unit"):
            pass
    return {"agents": agents, "session": session, "tasks": tasks}


class TestListEndpoints:
    @pytest.fixture()
    def seeded(self, container: Container) -> dict[str, Any]:
        return _seed(container)

    def test_agents(self, server: ApiServer, container: Container, seeded: dict[str, Any]) -> None:
        assert _walk(server, "/v1/agents", "agents", limit=2) == [
            a.id for a in container.agents.list()
        ]

    def test_sessions(
        self, server: ApiServer, container: Container, seeded: dict[str, Any]
    ) -> None:
        expected = [s.id for s in container.sessions.list()]
        assert len(expected) == 5
        assert _walk(server, "/v1/sessions", "sessions", limit=2) == expected

    def test_tasks(self, server: ApiServer, container: Container, seeded: dict[str, Any]) -> None:
        assert _walk(server, "/v1/tasks", "tasks", limit=2) == [
            t.id for t in container.tasks.list()
        ]

    def test_tasks_filtered_by_agent(
        self, server: ApiServer, container: Container, seeded: dict[str, Any]
    ) -> None:
        agent_id = seeded["agents"][0].id
        path = f"/v1/tasks?agent_id={agent_id}"
        assert _walk(server, path, "tasks", limit=2) == [
            t.id for t in container.tasks.list(agent_id=agent_id)
        ]

    def test_approvals(
        self, server: ApiServer, container: Container, seeded: dict[str, Any]
    ) -> None:
        expected = [a.id for a in container.approvals.list()]
        assert len(expected) == 5
        assert _walk(server, "/v1/approvals", "approvals", limit=2) == expected

    def test_messages(
        self, server: ApiServer, container: Container, seeded: dict[str, Any]
    ) -> None:
        session_id = seeded["session"].id
        # Each page is the next-oldest block of two, oldest-first within the
        # page, so walking the pages yields newest block first.
        expected = [
            m.id
            for offset in (0, 2, 4)
            for m in container.conversation.history(session_id, limit=2, offset=offset)
        ]
        assert len(expected) == 5
        assert _walk(server, f"/v1/sessions/{session_id}/messages", "messages", limit=2) == expected

    def test_messages_offset_counts_back_from_the_newest(
        self, server: ApiServer, container: Container, seeded: dict[str, Any]
    ) -> None:
        session_id = seeded["session"].id
        newest = [m.id for m in container.conversation.history(session_id, limit=2)]
        status, body = _req(
            server, "GET", f"/v1/sessions/{session_id}/messages?limit=2", headers=AUTH
        )
        assert status == 200
        assert [m["id"] for m in body["messages"]] == newest
        assert body["has_more"] is True
        status, body = _req(
            server, "GET", f"/v1/sessions/{session_id}/messages?limit=2&offset=2", headers=AUTH
        )
        assert status == 200
        assert [m["id"] for m in body["messages"]] == [
            m.id for m in container.conversation.history(session_id, limit=2, offset=2)
        ]
        assert body["has_more"] is True
        status, body = _req(
            server, "GET", f"/v1/sessions/{session_id}/messages?limit=2&offset=4", headers=AUTH
        )
        assert body["has_more"] is False
        assert body["count"] == 1

    def test_memories(
        self, server: ApiServer, container: Container, seeded: dict[str, Any]
    ) -> None:
        agent_id = seeded["agents"][0].id
        expected = [
            item.record.id
            for item in container.memories.search(actor=MemoryActor.agent(agent_id), limit=100)
        ]
        assert len(expected) == 5
        assert _walk(server, f"/v1/memories?agent_id={agent_id}", "memories", limit=2) == expected

    def test_agent_memories(
        self, server: ApiServer, container: Container, seeded: dict[str, Any]
    ) -> None:
        agent_id = seeded["agents"][0].id
        expected = [
            item.record.id
            for item in container.memories.search(actor=MemoryActor.agent(agent_id), limit=100)
        ]
        assert _walk(server, f"/v1/agents/{agent_id}/memories", "memories", limit=2) == expected

    def test_events(self, server: ApiServer, container: Container, seeded: dict[str, Any]) -> None:
        expected = [event["id"] for event in container.events.list(limit=5000)]
        assert len(expected) > 5
        assert _walk(server, "/v1/events", "events", limit=7) == expected

    def test_audit_with_offset_and_cursor(
        self, server: ApiServer, container: Container, seeded: dict[str, Any]
    ) -> None:
        expected = [event["id"] for event in container.events.list(limit=5000)]
        walked = _walk(server, "/v1/audit", "events", limit=7, headers=OPERATOR)
        assert walked == expected
        # the cursor and the offset compose
        status, body = _req(
            server, "GET", f"/v1/audit?limit=3&cursor={expected[1]}", headers=OPERATOR
        )
        assert status == 200
        assert [event["id"] for event in body["events"]] == expected[2:5]
        assert body["next_cursor"] == expected[4]

    def test_traces(self, server: ApiServer, container: Container, seeded: dict[str, Any]) -> None:
        expected = [
            span["span_id"]
            for offset in (0, 2, 4)
            for span in container.tracer.export(limit=2, offset=offset)
        ]
        assert len(expected) == 5
        assert _walk(server, "/v1/traces", "spans", limit=2, id_field="span_id") == expected

    def test_tools_providers_and_models(
        self, server: ApiServer, container: Container, seeded: dict[str, Any]
    ) -> None:
        status, body = _req(server, "GET", "/v1/tools?limit=2", headers=AUTH)
        assert status == 200
        assert body["count"] == 2 and body["has_more"] is True
        status, body = _req(server, "GET", "/v1/providers?limit=1", headers=AUTH)
        assert status == 200
        assert body["count"] == 1 and body["has_more"] is False
        status, body = _req(server, "GET", "/v1/models?limit=1", headers=AUTH)
        assert status == 200
        assert body["count"] == 1 and body["has_more"] is True

    def test_queue_view_pages_all_three_lists(
        self, server: ApiServer, container: Container, seeded: dict[str, Any]
    ) -> None:
        status, body = _req(server, "GET", "/v1/queue?limit=2", headers=AUTH)
        assert status == 200
        assert body["limit"] == 2 and body["offset"] == 0
        assert len(body["runnable"]) == 2
        assert body["has_more"] is True
        assert body["has_more_by_list"] == {
            "runnable": True,
            "blocked": False,
            "due_retries": False,
        }
        status, body = _req(server, "GET", "/v1/queue?limit=2&offset=4", headers=AUTH)
        assert len(body["runnable"]) == 1
        assert body["has_more"] is False

    def test_queue_limit_is_capped_at_the_scan_limit(
        self, server: ApiServer, container: Container, seeded: dict[str, Any]
    ) -> None:
        from agent_core.tasks.queue import MAX_QUEUE_LIMIT

        status, body = _req(server, "GET", "/v1/queue?limit=5000", headers=AUTH)
        assert status == 200
        # the echoed limit is the one the queue applied, not the requested one
        assert body["limit"] == MAX_QUEUE_LIMIT
        assert body["scan_limit"] == MAX_QUEUE_LIMIT
        assert len(body["runnable"]) <= MAX_QUEUE_LIMIT

    def test_agent_lifecycle_stream_pages(
        self, server: ApiServer, container: Container, seeded: dict[str, Any]
    ) -> None:
        agent_id = seeded["agents"][0].id
        walked = _walk(server, f"/v1/agents/{agent_id}/lifecycle", "events", limit=1)
        assert walked == [
            event["id"]
            for event in container.events.list(aggregate_id=agent_id, limit=100)
            if agent_lifecycle_phase(event["type"]) is not None
        ]
        assert len(walked) == 2  # created (registered), then ready


class TestValidationAndEdges:
    @pytest.mark.parametrize(
        "path",
        [
            "/v1/agents",
            "/v1/sessions",
            "/v1/tasks",
            "/v1/approvals",
            "/v1/events",
            "/v1/traces",
            "/v1/tools",
            "/v1/providers",
            "/v1/models",
            "/v1/queue",
        ],
    )
    def test_invalid_limit_and_offset_are_rejected(self, server: ApiServer, path: str) -> None:
        status, body = _req(server, "GET", f"{path}?limit=many", headers=AUTH)
        assert status == 400
        assert body["error"]["details"]["field"] == "limit"
        status, body = _req(server, "GET", f"{path}?offset=-1", headers=AUTH)
        assert status == 400
        assert body["error"]["details"]["field"] == "offset"

    def test_limit_is_clamped_and_reported(self, server: ApiServer) -> None:
        status, body = _req(server, "GET", "/v1/agents?limit=0", headers=AUTH)
        assert status == 200 and body["limit"] == 1
        status, body = _req(server, "GET", "/v1/agents?limit=100000", headers=AUTH)
        assert status == 200 and body["limit"] == 1000

    def test_default_page_size_is_reported(self, server: ApiServer) -> None:
        status, body = _req(server, "GET", "/v1/tasks", headers=AUTH)
        assert status == 200
        assert body["limit"] == 100 and body["offset"] == 0

    def test_offset_past_the_end_is_an_empty_page(self, server: ApiServer) -> None:
        status, body = _req(server, "GET", "/v1/agents?offset=500", headers=AUTH)
        assert status == 200
        assert body["agents"] == [] and body["count"] == 0 and body["has_more"] is False

    def test_memory_default_is_ten_and_maximum_is_one_hundred(
        self, server: ApiServer, container: Container
    ) -> None:
        agent = container.agents.register(RegisterAgentRequest(name="mem-default"))
        status, body = _req(server, "GET", f"/v1/memories?agent_id={agent.id}", headers=AUTH)
        assert status == 200 and body["limit"] == 10
        status, body = _req(
            server, "GET", f"/v1/memories?agent_id={agent.id}&limit=100000", headers=AUTH
        )
        assert status == 200 and body["limit"] == 100
