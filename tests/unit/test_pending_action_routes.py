from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from server.database import get_agent_db
from server.main import app
from server.routes import agent_router
from server.services.pending_actions import PendingActionInvalidState, PendingActionNotFound
from server.services.setup_google import get_current_user_info

NO_SERVICES = {"gmail_service": None, "calendar_service": None, "tasks_service": None}


def _action(status="pending", **extra):
    now = datetime.now(timezone.utc)
    return {
        "id": uuid4(),
        "action_type": "send_email",
        "payload": {"subject": "Hello"},
        "payload_hash": "a" * 64,
        "summary": "Send an email",
        "status": status,
        "created_at": now,
        "expires_at": now + timedelta(minutes=15),
        **extra,
    }


@pytest.fixture
def client():
    user_id = uuid4()
    app.dependency_overrides[get_current_user_info] = lambda: {"user_id": user_id, "email": "owner@example.test"}
    app.dependency_overrides[get_agent_db] = lambda: None
    try:
        yield TestClient(app, raise_server_exceptions=False), user_id
    finally:
        app.dependency_overrides.pop(get_current_user_info, None)
        app.dependency_overrides.pop(get_agent_db, None)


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


def test_approve_dispatches_once_for_the_caller_and_hides_internal_fields(client, monkeypatch):
    http, user_id = client
    claimed_for, executed = [], []

    async def claim(_action_id, owner_id):
        claimed_for.append(owner_id)
        return _action(), True

    async def services(_action, _user_id, _db):
        return NO_SERVICES

    async def execute(action, **_services):
        executed.append(action["id"])
        return _action(status="succeeded", attempt_token="secret", command_key="key", user_id=str(user_id))

    monkeypatch.setattr(agent_router, "claim_pending_action", claim)
    monkeypatch.setattr(agent_router, "_action_provider_services", services)
    monkeypatch.setattr(agent_router, "execute_claimed_action", execute)

    response = http.post(f"/actions/{uuid4()}/approve")

    assert response.status_code == 200
    assert response.json()["status"] == "succeeded"
    assert not {"attempt_token", "command_key", "user_id"} & response.json().keys()
    assert claimed_for == [user_id]
    assert len(executed) == 1


def test_approving_an_action_that_was_not_claimable_returns_its_state_without_dispatching(client, monkeypatch):
    http, _ = client

    async def claim(_action_id, _owner_id):
        return _action(status="succeeded"), False

    async def execute(*_args, **_kwargs):
        raise AssertionError("an already processed action must not be dispatched again")

    monkeypatch.setattr(agent_router, "claim_pending_action", claim)
    monkeypatch.setattr(agent_router, "execute_claimed_action", execute)

    response = http.post(f"/actions/{uuid4()}/approve")

    assert response.status_code == 200
    assert response.json()["status"] == "succeeded"


@pytest.mark.parametrize(
    ("error", "expected_status"), [(PendingActionNotFound, 404), (PendingActionInvalidState, 409)]
)
def test_approve_maps_service_errors_to_http_statuses(client, monkeypatch, error, expected_status):
    http, _ = client

    async def claim(_action_id, _owner_id):
        raise error()

    monkeypatch.setattr(agent_router, "claim_pending_action", claim)

    assert http.post(f"/actions/{uuid4()}/approve").status_code == expected_status


def test_reject_acts_for_the_caller_and_hides_internal_fields(client, monkeypatch):
    http, user_id = client
    rejected_for = []

    async def reject(_action_id, owner_id):
        rejected_for.append(owner_id)
        return _action(status="rejected", attempt_token="secret", command_key="key")

    monkeypatch.setattr(agent_router, "reject_pending_action", reject)

    response = http.post(f"/actions/{uuid4()}/reject")

    assert response.status_code == 200
    assert response.json()["status"] == "rejected"
    assert not {"attempt_token", "command_key"} & response.json().keys()
    assert rejected_for == [user_id]


@pytest.mark.parametrize(
    ("error", "expected_status"), [(PendingActionNotFound, 404), (PendingActionInvalidState, 409)]
)
def test_reject_maps_service_errors_to_http_statuses(client, monkeypatch, error, expected_status):
    http, _ = client

    async def reject(_action_id, _owner_id):
        raise error()

    monkeypatch.setattr(agent_router, "reject_pending_action", reject)

    assert http.post(f"/actions/{uuid4()}/reject").status_code == expected_status


def test_fetching_another_users_action_is_a_404(client, monkeypatch):
    http, user_id = client
    asked_as = []

    async def fetch(_action_id, owner_id):
        asked_as.append(owner_id)
        raise PendingActionNotFound()

    monkeypatch.setattr(agent_router, "get_pending_action", fetch)

    assert http.get(f"/actions/{uuid4()}").status_code == 404
    assert asked_as == [user_id]


def test_reconcile_is_refused_when_no_operator_is_configured(client, monkeypatch):
    http, _ = client
    monkeypatch.setattr(agent_router, "settings", SimpleNamespace(pending_action_operator_ids=frozenset()))

    assert http.post(f"/actions/{uuid4()}/reconcile").status_code == 503


def test_reconcile_is_refused_for_a_user_who_is_not_an_operator(client, monkeypatch):
    http, _ = client
    monkeypatch.setattr(
        agent_router, "settings", SimpleNamespace(pending_action_operator_ids=frozenset({uuid4()}))
    )

    assert http.post(f"/actions/{uuid4()}/reconcile").status_code == 403


def test_an_operator_can_reconcile_and_a_missing_action_is_a_404(client, monkeypatch):
    http, user_id = client
    monkeypatch.setattr(agent_router, "settings", SimpleNamespace(pending_action_operator_ids=frozenset({user_id})))
    reconciled_by = []

    async def fetch(_action_id):
        return {"action_type": "send_email", "user_id": uuid4()}

    async def services(_action, _user_id, _db):
        return NO_SERVICES

    async def reconcile(_action_id, operator_id, **_services):
        reconciled_by.append(operator_id)
        return _action(status="succeeded", attempt_token="secret")

    monkeypatch.setattr(agent_router, "get_pending_action_for_reconciliation", fetch)
    monkeypatch.setattr(agent_router, "_action_provider_services", services)
    monkeypatch.setattr(agent_router, "reconcile_pending_action", reconcile)

    response = http.post(f"/actions/{uuid4()}/reconcile")

    assert response.status_code == 200
    assert response.json()["status"] == "succeeded"
    assert "attempt_token" not in response.json()
    assert reconciled_by == [user_id]

    async def missing(_action_id):
        raise PendingActionNotFound()

    monkeypatch.setattr(agent_router, "get_pending_action_for_reconciliation", missing)
    assert http.post(f"/actions/{uuid4()}/reconcile").status_code == 404
