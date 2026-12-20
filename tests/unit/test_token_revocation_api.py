from __future__ import annotations

import pytest

from agent_core.agents.service import RegisterAgentRequest
from agent_core.api.router import Request
from agent_core.api.server import create_server
from agent_core.bootstrap import build_container
from agent_core.config import Settings
from agent_core.errors import PermissionDeniedError


def test_operator_can_revoke_tokens_and_list_redacted_audit(tmp_path) -> None:
    container = build_container(
        Settings(
            db_path=tmp_path / "token-api.db",
            api_token="api-secret",
            operator_key="operator-secret",
            token_signing_secret="signing-secret-at-least-eight",
            log_level="ERROR",
        ),
        env={},
    )
    server = create_server(container)
    try:
        agent = container.agents.register(RegisterAgentRequest(name="token-test"))
        issued = server.handle(
            Request(
                method="POST",
                path="/v1/tokens",
                headers={"authorization": "Bearer api-secret", "x-operator-key": "operator-secret"},
                body=f'{{"agent_id":"{agent.id}","scopes":["agent:run"]}}'.encode(),
            )
        )
        assert issued.status == 201
        token = issued.body["token"]
        identity = container.token_authority.verify(token)
        revoked = server.handle(
            Request(
                method="POST",
                path="/v1/tokens/revoke",
                headers={"authorization": "Bearer api-secret", "x-operator-key": "operator-secret"},
                body=f'{{"token_or_jti":"{identity.token_id}","reason":"test"}}'.encode(),
            )
        )
        assert revoked.status == 200
        assert revoked.body == {"revoked": True, "already_revoked": False, "persistent": True}
        with pytest.raises(PermissionDeniedError, match="revoked"):
            container.token_authority.verify(token)

        listing = server.handle(
            Request(
                method="GET",
                path="/v1/tokens/revocations",
                headers={"authorization": "Bearer api-secret", "x-operator-key": "operator-secret"},
            )
        )
        assert listing.status == 200
        assert listing.body["persistent"] is True
        assert listing.body["revocations"][0]["reason"] == "test"
        assert identity.token_id not in str(listing.body)
        assert token not in str(listing.body)

        denied = server.handle(
            Request(
                method="POST",
                path="/v1/tokens/revoke",
                headers={"authorization": "Bearer api-secret"},
                body=f'{{"token_or_jti":"{identity.token_id}"}}'.encode(),
            )
        )
        assert denied.status in (401, 403)
    finally:
        server.close()
        container.close()
