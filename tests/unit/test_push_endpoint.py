from __future__ import annotations

from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from server.main import app
from server.routes import push_router
from server.services.notification_jobs import NotificationValidationError

PUSH_EMAIL = "pubsub-push@example.test"


def _settings(**overrides):
    values = {
        "PUBSUB_PUSH_AUDIENCE": "https://api.example.test/mail/notifications",
        "PUBSUB_PUSH_SERVICE_ACCOUNT_EMAIL": PUSH_EMAIL,
        "PUBSUB_SUBSCRIPTION": "projects/p/subscriptions/s",
        "PUBSUB_MAX_ENVELOPE_BYTES": 65_536,
        "AUTOMATION_ENABLED": True,
        "AUTOMATION_OWNER_ID": uuid4(),
    }
    values.update(overrides)
    return SimpleNamespace(**values)


@pytest.fixture
def push(monkeypatch):
    """Drive POST /mail/notifications with the Google token check and the job queue replaced."""
    state = SimpleNamespace(claims={"email": PUSH_EMAIL, "email_verified": True}, enqueued=[], settings=_settings())

    async def verify(_function, _token, _request, _audience, **_kwargs):
        if isinstance(state.claims, Exception):
            raise state.claims
        return state.claims

    async def enqueue(envelope, owner_id):
        state.enqueued.append((envelope, owner_id))
        return True

    monkeypatch.setattr(push_router, "settings", state.settings)
    monkeypatch.setattr(push_router, "run_google_operation", verify)
    monkeypatch.setattr(push_router, "parse_notification_envelope", lambda body, subscription: ("envelope", body))
    monkeypatch.setattr(push_router, "enqueue_notification", enqueue)

    def post(**kwargs):
        headers = kwargs.pop("headers", {"Authorization": "Bearer token"})
        return TestClient(app, raise_server_exceptions=False).post(
            "/mail/notifications", content=b"{}", headers=headers, **kwargs
        )

    state.post = post
    return state


def test_a_valid_push_from_the_expected_principal_enqueues_exactly_one_job(push):
    response = push.post()

    assert response.status_code == 204
    assert push.enqueued == [(("envelope", b"{}"), push.settings.AUTOMATION_OWNER_ID)]


def test_a_push_without_a_bearer_token_is_401_and_enqueues_nothing(push):
    assert push.post(headers={}).status_code == 401
    assert push.post(headers={"Authorization": "Basic abc"}).status_code == 401
    assert push.post(headers={"Authorization": "Bearer"}).status_code == 401
    assert push.enqueued == []


def test_a_token_that_fails_verification_is_401(push):
    push.claims = ValueError("bad token")

    assert push.post().status_code == 401
    assert push.enqueued == []


@pytest.mark.parametrize(
    "claims",
    [
        {"email": "someone-else@example.test", "email_verified": True},
        {"email": PUSH_EMAIL, "email_verified": False},
        {"email": PUSH_EMAIL},
        {"email_verified": True},
        {"email": 7, "email_verified": True},
    ],
)
def test_a_verified_token_for_the_wrong_principal_is_403(push, claims):
    push.claims = claims

    assert push.post().status_code == 403
    assert push.enqueued == []


def test_the_principal_check_ignores_case_and_surrounding_spaces(push):
    push.claims = {"email": f"  {PUSH_EMAIL.upper()} ", "email_verified": True}

    assert push.post().status_code == 204


def test_claims_that_are_not_an_object_are_401(push):
    push.claims = ["not", "a", "dict"]

    assert push.post().status_code == 401


def test_push_is_503_until_authentication_is_configured(push, monkeypatch):
    monkeypatch.setattr(push_router, "settings", _settings(PUBSUB_PUSH_AUDIENCE=""))

    assert push.post().status_code == 503
    assert push.enqueued == []


def test_push_is_503_when_automation_is_disabled(push, monkeypatch):
    monkeypatch.setattr(push_router, "settings", _settings(AUTOMATION_ENABLED=False))

    assert push.post().status_code == 503
    assert push.enqueued == []


def test_an_oversized_body_is_413_before_anything_is_enqueued(push):
    response = push.post(headers={"Authorization": "Bearer token", "content-length": "999999"})

    assert response.status_code == 413
    assert push.enqueued == []


def test_an_invalid_notification_is_400(push, monkeypatch):
    def reject(_body, _subscription):
        raise NotificationValidationError("wrong subscription")

    monkeypatch.setattr(push_router, "parse_notification_envelope", reject)

    assert push.post().status_code == 400
    assert push.enqueued == []
