from __future__ import annotations

from uuid import uuid4

import pytest

from server.routes import agent_router


@pytest.mark.asyncio
async def test_approve_finalizes_the_action_when_credential_loading_fails_unexpectedly(monkeypatch):
    action = {"id": uuid4(), "action_type": "send_email"}
    finalized = []

    async def claim(_action_id, _user_id):
        return action, True

    async def services(_action, _user_id, _db):
        raise RuntimeError("database blip while loading credentials")

    async def finalize(claimed_action, code):
        finalized.append((claimed_action, code))
        return {"id": claimed_action["id"], "status": "failed"}

    async def execute(*_args, **_kwargs):
        raise AssertionError("nothing may be dispatched when credentials could not be loaded")

    monkeypatch.setattr(agent_router, "claim_pending_action", claim)
    monkeypatch.setattr(agent_router, "_action_provider_services", services)
    monkeypatch.setattr(agent_router, "finalize_pre_dispatch_failure", finalize)
    monkeypatch.setattr(agent_router, "execute_claimed_action", execute)

    result = await agent_router.approve_pending_action_endpoint(
        action["id"], user_info={"user_id": uuid4()}, db=None
    )

    assert result["status"] == "failed"
    assert finalized == [(action, "credentials_unavailable_before_dispatch")]
