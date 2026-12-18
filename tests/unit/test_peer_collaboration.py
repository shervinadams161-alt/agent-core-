"""Peer collaboration over HTTP: conversations, handoffs, and artifact grants.

Each test drives the real route table through ``ApiServer.handle`` with scoped agent tokens
(issued by the token authority) or the operator bearer. The clock is manual so grant and
conversation expiry are tested by moving time, not by sleeping.
"""

from __future__ import annotations

import base64
import json
import uuid
from datetime import timedelta
from typing import Any

import pytest

from agent_core.agents.service import RegisterAgentRequest
from agent_core.api.router import Request
from agent_core.api.server import ApiServer, create_server
from agent_core.bootstrap import Container, build_container
from agent_core.clock import ManualClock, format_iso
from agent_core.config import Settings
from agent_core.errors import DelegationError
from agent_core.multi_agent.bus import AgentMessageBus
from agent_core.multi_agent.contracts import MAX_MESSAGE_PAYLOAD_BYTES, AgentMessage, MessageType
from agent_core.multi_agent.conversations import ConversationStore

OPERATOR = "operator-secret"
MISSION = "mission-collab"
PEER_SCOPES = ("conversation:read", "conversation:write", "artifact:read", "artifact:share")
READ_ONLY = ("conversation:read", "artifact:read")


def _settings(tmp_path, name: str = "collab.db") -> Settings:
    return Settings(
        db_path=str(tmp_path / name),
        api_host="127.0.0.1",
        api_port=0,
        api_token=OPERATOR,
        operator_key=OPERATOR,
        token_signing_secret="collaboration-signing-secret-xyz",
        log_level="ERROR",
        model_provider="mock",
        model="mock-fast",
    )


class World:
    """Agents A, B, C with scoped tokens, plus the container and server serving them."""

    def __init__(self, tmp_path, clock: ManualClock | None = None, name: str = "collab.db"):
        self.clock = clock or ManualClock()
        self.settings = _settings(tmp_path, name)
        self.container: Container = build_container(self.settings, env={}, clock=self.clock)
        self.server: ApiServer = create_server(self.container)
        self.agents: dict[str, str] = {}
        self.tokens: dict[str, str] = {}
        for label in ("A", "B", "C"):
            agent = self.container.agents.register(
                RegisterAgentRequest(
                    name=f"collab-{label.lower()}-{uuid.uuid4().hex[:8]}",
                    allowed_tools=("echo",),
                )
            )
            self.agents[label] = agent.id
            self.tokens[label] = self.issue(agent.id, PEER_SCOPES)

    def issue(self, agent_id: str, scopes: tuple[str, ...]) -> str:
        assert self.container.token_authority is not None
        return self.container.token_authority.issue(agent_id, scopes=scopes, ttl_seconds=86400)

    def restart(self) -> None:
        """Simulate a process restart: a fresh container on the same database file."""
        self.server.close()
        self.container.close()
        self.container = build_container(self.settings, env={}, clock=self.clock)
        self.server = create_server(self.container)

    def call(
        self,
        method: str,
        path: str,
        *,
        token: str | None = None,
        body: Any = None,
    ) -> tuple[int, dict[str, Any]]:
        headers = {"authorization": f"Bearer {token or OPERATOR}"}
        raw = b"" if body is None else json.dumps(body).encode("utf-8")
        response = self.server.handle(Request(method=method, path=path, headers=headers, body=raw))
        payload = response.body if isinstance(response.body, dict) else {}
        return response.status, payload

    def supervisor_conversation(self, participants, **extra) -> str:
        status, body = self.call(
            "POST",
            "/v1/conversations",
            body={"participants": participants, **extra},
        )
        assert status == 201, body
        return body["conversation"]["conversation_id"]

    def send(self, label: str, conversation_id: str, to: str, **fields) -> tuple[int, dict]:
        body = {
            "recipient_id": self.agents[to],
            "message_type": fields.pop("message_type", "request"),
            "payload": fields.pop("payload", {"text": "hello"}),
            "correlation_id": fields.pop("correlation_id", "corr-msg-1"),
            **fields,
        }
        return self.call(
            "POST",
            f"/v1/conversations/{conversation_id}/messages",
            token=self.tokens[label],
            body=body,
        )

    def close(self) -> None:
        self.server.close()
        self.container.close()


@pytest.fixture()
def world(tmp_path):
    w = World(tmp_path)
    try:
        yield w
    finally:
        w.close()


def _error_code(body: dict[str, Any]) -> str | None:
    error = body.get("error")
    return error.get("code") if isinstance(error, dict) else None


# -- authorised peer messaging ---------------------------------------------------


class TestPeerMessaging:
    def test_participants_exchange_messages_and_read_the_transcript(self, world):
        conv = world.supervisor_conversation([world.agents["A"], world.agents["B"]])

        status, body = world.send("A", conv, "B", payload={"text": "can you check X?"})
        assert status == 201, body
        # Stored for B, who reads it from the transcript (no in-process handler is involved).
        assert body["status"] == "stored"
        assert body["replayed"] is False
        assert body["message"]["sender_id"] == world.agents["A"]

        status, body = world.send(
            "B", conv, "A", message_type="reply", payload={"text": "yes, X holds"}
        )
        assert status == 201, body

        for label in ("A", "B"):
            status, body = world.call(
                "GET", f"/v1/conversations/{conv}/messages", token=world.tokens[label]
            )
            assert status == 200, body
            texts = [m["payload"]["text"] for m in body["messages"]]
            assert texts == ["can you check X?", "yes, X holds"]

    def test_supervisor_reads_any_transcript_through_the_operator_key(self, world):
        conv = world.supervisor_conversation([world.agents["A"], world.agents["B"]])
        world.send("A", conv, "B")
        status, body = world.call("GET", f"/v1/conversations/{conv}/messages")
        assert status == 200
        assert len(body["messages"]) == 1

    def test_only_the_supervisor_opens_conversations(self, world):
        status, body = world.call(
            "POST",
            "/v1/conversations",
            token=world.tokens["A"],
            body={"participants": [world.agents["A"], world.agents["B"]]},
        )
        assert status == 403, body

    def test_a_conversation_needs_two_participants(self, world):
        status, body = world.call(
            "POST", "/v1/conversations", body={"participants": [world.agents["A"]]}
        )
        assert status == 400, body

    def test_message_type_must_be_a_peer_type(self, world):
        conv = world.supervisor_conversation([world.agents["A"], world.agents["B"]])
        status, body = world.send("A", conv, "B", message_type="handoff")
        assert status == 400, body
        assert _error_code(body) == "validation_error"

    def test_recipient_must_be_a_participant(self, world):
        conv = world.supervisor_conversation([world.agents["A"], world.agents["B"]])
        status, body = world.send("A", conv, "C")
        assert status == 403, body


# -- unauthorised retrieval -----------------------------------------------------


class TestUnauthorisedAccess:
    def test_outsider_cannot_send_into_a_conversation(self, world):
        conv = world.supervisor_conversation([world.agents["A"], world.agents["B"]])
        status, body = world.send("C", conv, "B", payload={"text": "let me in"})
        assert status == 403, body

    def test_outsider_cannot_read_metadata_or_transcript(self, world):
        conv = world.supervisor_conversation([world.agents["A"], world.agents["B"]])
        world.send("A", conv, "B", payload={"text": "secret plan"})

        status, body = world.call("GET", f"/v1/conversations/{conv}", token=world.tokens["C"])
        assert status == 403, body
        status, body = world.call(
            "GET", f"/v1/conversations/{conv}/messages", token=world.tokens["C"]
        )
        assert status == 403, body
        assert "secret plan" not in json.dumps(body)

    def test_missing_and_forbidden_conversations_look_identical_to_an_outsider(self, world):
        conv = world.supervisor_conversation([world.agents["A"], world.agents["B"]])
        forbidden = world.call("GET", f"/v1/conversations/{conv}", token=world.tokens["C"])
        missing = world.call(
            "GET", "/v1/conversations/conv_does_not_exist", token=world.tokens["C"]
        )
        assert forbidden[0] == missing[0] == 403
        assert _error_code(forbidden[1]) == _error_code(missing[1])

    def test_denied_attempt_is_not_visible_to_participants(self, world):
        # Regression: a refused message from an outsider was stored with the conversation id
        # it named, so the participants' transcript (and recipient history) showed it.
        conv = world.supervisor_conversation([world.agents["A"], world.agents["B"]])
        status, _ = world.send("C", conv, "B", payload={"text": "INJECTED"})
        assert status == 403

        for label in ("A", "B"):
            status, body = world.call(
                "GET", f"/v1/conversations/{conv}/messages", token=world.tokens[label]
            )
            assert status == 200
            assert body["messages"] == []

    def test_a_token_without_the_read_scope_is_refused(self, world):
        token = world.issue(world.agents["A"], ("agent:run",))
        status, body = world.call("GET", "/v1/conversations/conv_x", token=token)
        assert status == 403, body


# -- multi-turn conversations ---------------------------------------------------


class TestMultiTurnConversations:
    def test_turn_budget_refuses_the_message_past_the_limit(self, world):
        conv = world.supervisor_conversation([world.agents["A"], world.agents["B"]], max_turns=2)
        assert world.send("A", conv, "B")[0] == 201
        assert world.send("B", conv, "A", message_type="reply")[0] == 201
        status, body = world.send("A", conv, "B")
        assert status == 403, body

        status, meta = world.call("GET", f"/v1/conversations/{conv}", token=world.tokens["A"])
        assert meta["conversation"]["turns_used"] == 2
        assert meta["conversation"]["turns_left"] == 0

    def test_closed_conversation_refuses_messages(self, world):
        conv = world.supervisor_conversation([world.agents["A"], world.agents["B"]])
        assert world.send("A", conv, "B")[0] == 201
        status, body = world.call(
            "POST", f"/v1/conversations/{conv}/close", body={"reason": "done"}
        )
        assert status == 200, body
        assert body["closed"] is True
        status, body = world.send("B", conv, "A", message_type="reply")
        assert status == 403, body

    def test_deadline_refuses_messages_after_it_passes(self, world):
        deadline = format_iso(world.clock.now() + timedelta(seconds=10))
        conv = world.supervisor_conversation(
            [world.agents["A"], world.agents["B"]], deadline_at=deadline
        )
        world.clock.advance(20)
        status, body = world.send("A", conv, "B")
        assert status == 403, body

    def test_each_message_is_delivered_once_per_message_id(self, world):
        conv = world.supervisor_conversation([world.agents["A"], world.agents["B"]])
        first = world.send("A", conv, "B", message_id="m-dup-1")
        second = world.send("A", conv, "B", message_id="m-dup-1")
        assert first[0] == 201
        assert second[0] == 201
        assert second[1]["replayed"] is True
        assert second[1]["status"] == "stored"
        status, body = world.call(
            "GET", f"/v1/conversations/{conv}/messages", token=world.tokens["B"]
        )
        assert len(body["messages"]) == 1

    def test_payload_over_the_size_limit_is_refused(self, world):
        conv = world.supervisor_conversation([world.agents["A"], world.agents["B"]])
        big = {"text": "x" * (MAX_MESSAGE_PAYLOAD_BYTES + 1)}
        status, body = world.send("A", conv, "B", payload=big)
        assert status == 400, body


# -- artifacts, handoff, and revocation -----------------------------------------


def _artifact(world: World, producer: str, text: str = "findings") -> str:
    record = world.container.artifacts.put(
        mission_id=MISSION,
        content=text.encode("utf-8"),
        media_type="text/plain",
        produced_by=world.agents[producer],
        name="notes.txt",
    )
    return record.artifact_id


class TestArtifactGrants:
    def test_granted_agent_reads_and_outsider_does_not(self, world):
        art = _artifact(world, "A")
        status, body = world.call(
            "POST",
            f"/v1/artifacts/{art}/grants",
            token=world.tokens["A"],
            body={"agent_id": world.agents["B"]},
        )
        assert status == 201, body

        status, body = world.call("GET", f"/v1/artifacts/{art}/content", token=world.tokens["B"])
        assert status == 200, body
        assert base64.b64decode(body["content_base64"]) == b"findings"

        status, body = world.call("GET", f"/v1/artifacts/{art}/content", token=world.tokens["C"])
        assert status in (403, 404), body
        assert "findings" not in json.dumps(body)

    def test_only_the_producer_may_grant(self, world):
        art = _artifact(world, "A")
        status, body = world.call(
            "POST",
            f"/v1/artifacts/{art}/grants",
            token=world.tokens["B"],
            body={"agent_id": world.agents["C"]},
        )
        assert status in (403, 404), body

    def test_grant_expires_and_the_recipient_loses_access(self, world):
        art = _artifact(world, "A")
        expires = format_iso(world.clock.now() + timedelta(seconds=60))
        status, body = world.call(
            "POST",
            f"/v1/artifacts/{art}/grants",
            token=world.tokens["A"],
            body={"agent_id": world.agents["B"], "expires_at": expires},
        )
        assert status == 201, body

        status, _ = world.call("GET", f"/v1/artifacts/{art}/content", token=world.tokens["B"])
        assert status == 200

        world.clock.advance(61)
        status, body = world.call("GET", f"/v1/artifacts/{art}/content", token=world.tokens["B"])
        assert status in (403, 404), body

    def test_grant_in_the_past_is_refused(self, world):
        art = _artifact(world, "A")
        past = format_iso(world.clock.now().replace(microsecond=0))
        status, body = world.call(
            "POST",
            f"/v1/artifacts/{art}/grants",
            token=world.tokens["A"],
            body={"agent_id": world.agents["B"], "expires_at": past},
        )
        assert status == 400, body

    def test_revocation_removes_access(self, world):
        art = _artifact(world, "A")
        world.call(
            "POST",
            f"/v1/artifacts/{art}/grants",
            token=world.tokens["A"],
            body={"agent_id": world.agents["B"]},
        )
        status, body = world.call(
            "DELETE",
            f"/v1/artifacts/{art}/grants/{world.agents['B']}",
            token=world.tokens["A"],
        )
        assert status == 200, body
        assert body["revoked"] is True
        status, body = world.call("GET", f"/v1/artifacts/{art}/content", token=world.tokens["B"])
        assert status in (403, 404), body


class TestHandoff:
    def _conversation_with_handoff_target(self, world: World) -> str:
        return world.supervisor_conversation(
            [world.agents["A"], world.agents["B"], world.agents["C"]]
        )

    def test_handoff_carries_context_and_grants_the_recipient_read_access(self, world):
        conv = self._conversation_with_handoff_target(world)
        art = _artifact(world, "A", "the research notes")

        status, body = world.call(
            "POST",
            f"/v1/conversations/{conv}/handoffs",
            token=world.tokens["A"],
            body={
                "recipient_id": world.agents["B"],
                "summary": "please write the report from these notes",
                "correlation_id": "corr-handoff-1",
                "artifact_ids": [art],
            },
        )
        assert status == 201, body
        assert body["status"] == "stored"
        assert body["message"]["message_type"] == "handoff"
        assert body["message"]["payload"]["artifacts"][0]["artifact_id"] == art
        assert body["artifact_grants"][0]["agent_id"] == world.agents["B"]

        status, body = world.call(
            "GET", f"/v1/conversations/{conv}/messages", token=world.tokens["B"]
        )
        handoffs = [m for m in body["messages"] if m["message_type"] == "handoff"]
        assert handoffs and handoffs[0]["payload"]["summary"].startswith("please write")

        status, body = world.call("GET", f"/v1/artifacts/{art}/content", token=world.tokens["B"])
        assert status == 200
        assert base64.b64decode(body["content_base64"]) == b"the research notes"

    def test_handoff_refuses_an_artifact_the_sender_cannot_read(self, world):
        conv = self._conversation_with_handoff_target(world)
        c_only = _artifact(world, "C", "C private")
        status, body = world.call(
            "POST",
            f"/v1/conversations/{conv}/handoffs",
            token=world.tokens["A"],
            body={
                "recipient_id": world.agents["B"],
                "summary": "take this",
                "correlation_id": "corr-handoff-1",
                "artifact_ids": [c_only],
            },
        )
        assert status in (403, 404), body
        # Nothing was granted and nothing was sent.
        status, body = world.call("GET", f"/v1/artifacts/{c_only}/content", token=world.tokens["B"])
        assert status in (403, 404)
        status, body = world.call(
            "GET", f"/v1/conversations/{conv}/messages", token=world.tokens["B"]
        )
        assert body["messages"] == []

    def test_failed_handoff_rolls_back_grants(self, world):
        # The recipient is a participant, but the message is refused (deadline already passed
        # in the message), so the artifact grant made for it must be undone.
        conv = self._conversation_with_handoff_target(world)
        art = _artifact(world, "A")
        past = format_iso(world.clock.now().replace(microsecond=0))
        status, body = world.call(
            "POST",
            f"/v1/conversations/{conv}/handoffs",
            token=world.tokens["A"],
            body={
                "recipient_id": world.agents["B"],
                "summary": "late",
                "correlation_id": "corr-handoff-1",
                "artifact_ids": [art],
                "deadline_at": past,
            },
        )
        assert status == 403, body
        status, body = world.call("GET", f"/v1/artifacts/{art}/content", token=world.tokens["B"])
        assert status in (403, 404), body

    def test_handoff_recipient_must_be_a_participant(self, world):
        conv = world.supervisor_conversation([world.agents["A"], world.agents["B"]])
        status, body = world.call(
            "POST",
            f"/v1/conversations/{conv}/handoffs",
            token=world.tokens["A"],
            body={
                "recipient_id": world.agents["C"],
                "summary": "x",
                "correlation_id": "corr-handoff-2",
            },
        )
        assert status == 403, body

    def test_closing_the_conversation_revokes_handoff_grants(self, world):
        conv = self._conversation_with_handoff_target(world)
        art = _artifact(world, "A")
        world.call(
            "POST",
            f"/v1/conversations/{conv}/handoffs",
            token=world.tokens["A"],
            body={
                "recipient_id": world.agents["B"],
                "summary": "go",
                "correlation_id": "corr-handoff-3",
                "artifact_ids": [art],
            },
        )
        status, body = world.call(
            "POST", f"/v1/conversations/{conv}/close", body={"reason": "handoff complete"}
        )
        assert status == 200, body
        assert body["artifact_grants_revoked"] == 1
        status, body = world.call("GET", f"/v1/artifacts/{art}/content", token=world.tokens["B"])
        assert status in (403, 404), body


# -- bus-level: rate limit and non-enumeration ----------------------------------


class TestBusRules:
    @pytest.fixture()
    def bus_env(self, tmp_path):
        from agent_core.persistence.database import SqliteDatabase
        from agent_core.persistence.migrations import apply_migrations

        db = SqliteDatabase(tmp_path / "bus.db")
        apply_migrations(db)
        clock = ManualClock()
        store = ConversationStore(db, now=lambda: format_iso(clock.now()))
        bus = AgentMessageBus(
            default_deny=True,
            store=store,
            rate_limit=2,
            rate_window_seconds=60,
            clock=lambda: format_iso(clock.now()),
        )
        yield bus, store, clock
        db.close()

    def test_rate_limit_refuses_the_message_over_the_window_budget(self, bus_env):
        bus, store, _ = bus_env
        conv = bus.create_conversation(created_by="supervisor", participants=("A", "B"))
        for i in range(2):
            bus.send(
                AgentMessage(
                    sender_id="A",
                    recipient_id="B",
                    message_type=MessageType.REQUEST,
                    payload={"n": i},
                    conversation_id=conv.conversation_id,
                )
            )
        over = AgentMessage(
            sender_id="A",
            recipient_id="B",
            message_type=MessageType.REQUEST,
            payload={"n": 2},
            conversation_id=conv.conversation_id,
        )
        with pytest.raises(DelegationError, match="rate limit"):
            bus.send(over)
        assert len(bus.conversation_history("B", conv.conversation_id)) == 2

    def test_history_is_refused_for_a_non_participant_with_or_without_the_conversation(
        self, bus_env
    ):
        from agent_core.errors import PermissionDeniedError

        bus, _, _ = bus_env
        conv = bus.create_conversation(created_by="supervisor", participants=("A", "B"))
        with pytest.raises(PermissionDeniedError) as existing:
            bus.conversation_history("C", conv.conversation_id)
        with pytest.raises(PermissionDeniedError) as missing:
            bus.conversation_history("C", "conv_missing")
        assert existing.value.code == missing.value.code
        assert str(existing.value) == str(missing.value)

    def test_the_supervisor_gets_not_found_for_a_missing_conversation(self, bus_env):
        from agent_core.errors import NotFoundError

        bus, _, _ = bus_env
        with pytest.raises(NotFoundError):
            bus.conversation_history("supervisor", "conv_missing")

    def test_a_refused_message_is_stored_only_for_its_sender(self, bus_env):
        bus, store, _ = bus_env
        conv = bus.create_conversation(created_by="supervisor", participants=("A", "B"))
        with pytest.raises(DelegationError):
            bus.send(
                AgentMessage(
                    sender_id="C",
                    recipient_id="B",
                    message_type=MessageType.REQUEST,
                    payload={"text": "x"},
                    conversation_id=conv.conversation_id,
                )
            )
        assert bus.conversation_history("A", conv.conversation_id) == ()
        assert bus.conversation_history("B", conv.conversation_id) == ()
        assert [
            row["sender_id"]
            for row in store._db.query_all(
                "SELECT sender_id FROM agent_messages WHERE conversation_id = ?",
                (conv.conversation_id,),
            )
        ] == ["C"]


# -- restart recovery -----------------------------------------------------------


class TestRestartRecovery:
    def test_conversations_messages_and_grants_survive_a_restart(self, tmp_path):
        w = World(tmp_path, name="restart.db")
        try:
            conv = w.supervisor_conversation(
                [w.agents["A"], w.agents["B"], w.agents["C"]], max_turns=5
            )
            assert w.send("A", conv, "B", payload={"text": "before restart"})[0] == 201
            art = _artifact(w, "A", "durable notes")
            status, body = w.call(
                "POST",
                f"/v1/conversations/{conv}/handoffs",
                token=w.tokens["A"],
                body={
                    "recipient_id": w.agents["B"],
                    "summary": "continue",
                    "correlation_id": "corr-handoff-4",
                    "artifact_ids": [art],
                },
            )
            assert status == 201, body
            # A duplicate after the restart must still be recognised.
            assert w.send("A", conv, "B", message_id="m-before")[0] == 201

            w.restart()

            status, body = w.call("GET", f"/v1/conversations/{conv}/messages", token=w.tokens["B"])
            assert status == 200
            texts = [
                m["payload"].get("text") or m["payload"].get("summary") for m in body["messages"]
            ]
            assert "before restart" in texts
            assert "continue" in texts

            status, body = w.call("GET", f"/v1/conversations/{conv}", token=w.tokens["C"])
            assert status == 200
            assert body["conversation"]["turns_used"] == 3

            status, body = w.call("GET", f"/v1/artifacts/{art}/content", token=w.tokens["B"])
            assert status == 200
            assert base64.b64decode(body["content_base64"]) == b"durable notes"

            status, body = w.call("GET", f"/v1/conversations/{conv}/messages", token=w.tokens["C"])
            assert status == 200
            assert all(m["sender_id"] != w.agents["C"] for m in body["messages"])
        finally:
            w.close()


class TestSharedMemoryReferencesInHandoff:
    """A handoff may point at shared memory, but only at what the sender may already read."""

    def test_member_reference_is_carried_and_non_member_reference_is_refused(self, world):
        hub = world.container.shared_memory
        hub.create_namespace("team-notes", owner_agent_id=world.agents["A"], members=[])
        entry = hub.publish(
            "team-notes", writer_agent_id=world.agents["A"], content="rate is 4%", key="rate"
        )
        ref = hub.reference("team-notes", entry.memory_id, agent_id=world.agents["A"])
        conv = world.supervisor_conversation(
            [world.agents["A"], world.agents["B"], world.agents["C"]]
        )

        # A is a member, so the reference is valid and travels in the handoff payload.
        status, body = world.call(
            "POST",
            f"/v1/conversations/{conv}/handoffs",
            token=world.tokens["A"],
            body={
                "recipient_id": world.agents["B"],
                "summary": "use the rate",
                "correlation_id": "h-mem-1",
                "memory_refs": [ref],
            },
        )
        assert status == 201, body
        assert body["message"]["payload"]["memory_refs"] == [ref]

        # B is not a member, so B cannot hand off a reference to the namespace.
        status, body = world.call(
            "POST",
            f"/v1/conversations/{conv}/handoffs",
            token=world.tokens["B"],
            body={
                "recipient_id": world.agents["C"],
                "summary": "smuggled",
                "correlation_id": "h-mem-2",
                "memory_refs": [ref],
            },
        )
        assert status in (403, 404), body
        status, body = world.call(
            "GET", f"/v1/conversations/{conv}/messages", token=world.tokens["C"]
        )
        assert [m["payload"].get("summary") for m in body["messages"]] == ["use the rate"]
