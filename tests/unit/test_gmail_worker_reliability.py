from __future__ import annotations

import asyncio
import base64
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import HTTPException

from server.routes import push_router
from server.mail import inbound as mail
from server.workers import mail_notifications


@pytest.fixture(autouse=True)
def sweep_calls(monkeypatch):
    """Replace the stuck-action sweep so worker-loop tests never touch a database."""
    calls: list[int] = []

    async def sweep():
        calls.append(1)
        return 0

    monkeypatch.setattr(mail_notifications, "sweep_stuck_actions", sweep)
    return calls


def _worker_settings(**overrides):
    values = {
        "GMAIL_RETRY_BACKOFF_INITIAL_SECONDS": 0.001,
        "GMAIL_NOTIFICATION_POLL_SECONDS": 0.001,
        "RETENTION_CLEANUP_INTERVAL_SECONDS": 3600,
        "ACTION_SWEEP_INTERVAL_SECONDS": 3600,
    }
    return SimpleNamespace(**(values | overrides))


@pytest.mark.asyncio
async def test_worker_sweeps_stuck_actions_on_its_interval_not_every_iteration(monkeypatch, sweep_calls):
    stop_event = asyncio.Event()
    claims = 0

    async def claim(_owner_id):
        nonlocal claims
        claims += 1
        if claims == 3:
            stop_event.set()
        return None

    async def noop(_owner_id):
        return False

    async def cleanup():
        return None

    monkeypatch.setattr(mail_notifications, "record_worker_heartbeat", noop)
    monkeypatch.setattr(mail_notifications, "renew_automation_watch", noop)
    monkeypatch.setattr(mail_notifications, "claim_notification_job", claim)
    monkeypatch.setattr(mail_notifications, "prune_retained_records", cleanup)
    monkeypatch.setattr(mail_notifications, "settings", _worker_settings())

    await mail_notifications.run_notification_worker(stop_event, uuid4())

    assert claims == 3
    assert len(sweep_calls) == 1  # once at start, then not again until the interval passes


@pytest.mark.asyncio
async def test_startup_jobs_run_once_even_on_a_freshly_booted_host(monkeypatch, sweep_calls):
    # monotonic() counts from boot, so a host up for 5 s must still run both jobs at start.
    monkeypatch.setattr(mail_notifications, "monotonic", lambda: 5.0)
    stop_event = asyncio.Event()
    claims = 0
    cleanups = 0

    async def claim(_owner_id):
        nonlocal claims
        claims += 1
        if claims == 3:
            stop_event.set()
        return None

    async def noop(_owner_id):
        return False

    async def cleanup():
        nonlocal cleanups
        cleanups += 1

    monkeypatch.setattr(mail_notifications, "record_worker_heartbeat", noop)
    monkeypatch.setattr(mail_notifications, "renew_automation_watch", noop)
    monkeypatch.setattr(mail_notifications, "claim_notification_job", claim)
    monkeypatch.setattr(mail_notifications, "prune_retained_records", cleanup)
    monkeypatch.setattr(mail_notifications, "settings", _worker_settings())

    await mail_notifications.run_notification_worker(stop_event, uuid4())

    assert cleanups == 1
    assert len(sweep_calls) == 1


@pytest.mark.asyncio
async def test_worker_keeps_working_when_the_stuck_action_sweep_fails(monkeypatch):
    stop_event = asyncio.Event()
    calls = {"sweep": 0, "heartbeat": 0, "claim": 0}

    async def sweep():
        calls["sweep"] += 1
        if calls["sweep"] >= 2:
            stop_event.set()  # ends the loop if the sweep is (wrongly) retried every second
        raise RuntimeError("sweep is broken")

    async def heartbeat(_owner_id):
        calls["heartbeat"] += 1

    async def renew(_owner_id):
        return False

    async def claim(_owner_id):
        calls["claim"] += 1
        stop_event.set()
        return None

    async def cleanup():
        return None

    monkeypatch.setattr(mail_notifications, "sweep_stuck_actions", sweep)
    monkeypatch.setattr(mail_notifications, "record_worker_heartbeat", heartbeat)
    monkeypatch.setattr(mail_notifications, "renew_automation_watch", renew)
    monkeypatch.setattr(mail_notifications, "claim_notification_job", claim)
    monkeypatch.setattr(mail_notifications, "prune_retained_records", cleanup)
    monkeypatch.setattr(mail_notifications, "settings", _worker_settings())

    await mail_notifications.run_notification_worker(stop_event, uuid4())

    assert calls == {"sweep": 1, "heartbeat": 1, "claim": 1}


@pytest.mark.asyncio
async def test_worker_survives_claim_failure_and_retries_iteration(monkeypatch):
    stop_event = asyncio.Event()
    owner_id = uuid4()
    calls = 0
    claimed_by = []

    async def heartbeat(_owner_id):
        return None

    async def renew(_owner_id):
        return False

    async def claim(claim_owner_id):
        nonlocal calls
        claimed_by.append(claim_owner_id)
        calls += 1
        if calls == 1:
            raise RuntimeError("transient database failure")
        stop_event.set()
        return None

    async def cleanup():
        return None

    monkeypatch.setattr(mail_notifications, "record_worker_heartbeat", heartbeat)
    monkeypatch.setattr(mail_notifications, "renew_automation_watch", renew)
    monkeypatch.setattr(mail_notifications, "claim_notification_job", claim)
    monkeypatch.setattr(mail_notifications, "prune_retained_records", cleanup)
    monkeypatch.setattr(mail_notifications, "settings", _worker_settings())

    await mail_notifications.run_notification_worker(stop_event, owner_id)
    assert calls == 2
    assert claimed_by == [owner_id, owner_id]


@pytest.mark.asyncio
async def test_worker_keeps_working_when_retention_cleanup_fails(monkeypatch):
    stop_event = asyncio.Event()
    calls = {"cleanup": 0, "heartbeat": 0, "renew": 0, "claim": 0}

    async def cleanup():
        calls["cleanup"] += 1
        if calls["cleanup"] >= 2:
            stop_event.set()  # ends the loop if cleanup is (wrongly) retried every second
        raise RuntimeError("retention cleanup is broken")

    async def heartbeat(_owner_id):
        calls["heartbeat"] += 1

    async def renew(_owner_id):
        calls["renew"] += 1
        return False

    async def claim(_owner_id):
        calls["claim"] += 1
        stop_event.set()
        return None

    monkeypatch.setattr(mail_notifications, "prune_retained_records", cleanup)
    monkeypatch.setattr(mail_notifications, "record_worker_heartbeat", heartbeat)
    monkeypatch.setattr(mail_notifications, "renew_automation_watch", renew)
    monkeypatch.setattr(mail_notifications, "claim_notification_job", claim)
    monkeypatch.setattr(mail_notifications, "settings", _worker_settings())

    await mail_notifications.run_notification_worker(stop_event, uuid4())

    assert calls == {"cleanup": 1, "heartbeat": 1, "renew": 1, "claim": 1}


@pytest.mark.asyncio
async def test_resync_lists_only_mail_newer_than_the_retention_window(monkeypatch):
    queries = []

    class Service:
        def users(self):
            return self

        def messages(self):
            return self

        def list(self, **kwargs):
            queries.append(kwargs["q"])
            return "list-request"

        def getProfile(self, **_kwargs):
            return "profile-request"

    async def execute(request, **_kwargs):
        return {"messages": []} if request == "list-request" else {"historyId": "9"}

    async def complete(_resync, _cursor):
        return True

    monkeypatch.setattr(mail_notifications, "execute_google_request", execute)
    monkeypatch.setattr(mail_notifications, "complete_bounded_resync", complete)
    monkeypatch.setattr(
        mail_notifications,
        "settings",
        SimpleNamespace(GMAIL_RESYNC_MAX_MESSAGES=100, GMAIL_TRIAGE_RETENTION_DAYS=14),
    )

    outcome = await mail_notifications._bounded_resync(
        service=Service(),
        owner_id=uuid4(),
        mailbox_email="owner@example.test",
        source_history_id=100,
        resync=SimpleNamespace(message_count=0, page_token=None),
    )

    assert outcome == "completed"
    assert queries == ["in:inbox newer_than:14d"]


@pytest.mark.asyncio
async def test_history_work_limit_transitions_job_to_bounded_resync(monkeypatch):
    owner_id = uuid4()
    claim = mail_notifications.ClaimedNotificationJob(
        id=uuid4(),
        mailbox_email="owner@example.test",
        history_id=101,
        lease_token="lease-token",
        resync_generation=0,
    )
    state = SimpleNamespace(
        history_cursor=100,
        resync_state="idle",
        resync_required=False,
        user_id=owner_id,
    )
    failures = []
    history_bounds = []

    async def mailbox_state(_claim):
        return state

    async def gmail_service(_owner_id):
        return object()

    async def history_ids(*_args, **kwargs):
        history_bounds.append(kwargs)
        raise mail_notifications.HistoryWorkLimitExceeded()

    async def fail_job(received_claim, *, error_code, require_resync=False, **_kwargs):
        failures.append((received_claim, error_code, require_resync))

    monkeypatch.setattr(mail_notifications, "job_mailbox_state", mailbox_state)
    monkeypatch.setattr(mail_notifications, "_gmail_service_for_owner", gmail_service)
    monkeypatch.setattr(mail_notifications, "_history_message_ids", history_ids)
    monkeypatch.setattr(mail_notifications, "fail_job", fail_job)

    await mail_notifications.process_notification_job(claim)

    assert failures == [(claim, "history_work_limit_reached", True)]
    assert history_bounds == [
        {
            "max_messages": mail_notifications.settings.GMAIL_HISTORY_MAX_MESSAGES,
            "max_pages": mail_notifications.settings.GMAIL_HISTORY_MAX_PAGES,
        }
    ]


class _PushRequest:
    def __init__(self, headers: dict[str, str], chunks: tuple[bytes, ...] = ()) -> None:
        self.headers = headers
        self._chunks = chunks

    async def stream(self):
        for chunk in self._chunks:
            yield chunk


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("headers", "chunks", "expected_status"),
    [
        ({"content-length": "not-a-number"}, (), 400),
        ({}, (b"12345",), 413),
    ],
)
async def test_notification_body_validation_preserves_client_error_status(monkeypatch, headers, chunks, expected_status):
    monkeypatch.setattr(
        push_router,
        "settings",
        SimpleNamespace(
            AUTOMATION_ENABLED=True,
            AUTOMATION_OWNER_ID=uuid4(),
            PUBSUB_MAX_ENVELOPE_BYTES=4,
            PUBSUB_SUBSCRIPTION="projects/test/subscriptions/onebox",
        ),
    )

    with pytest.raises(HTTPException) as raised:
        await push_router.receive_gmail_notification(_PushRequest(headers, chunks), _push_claims={})

    assert raised.value.status_code == expected_status


def test_parser_error_sentinel_is_not_analyzable_mail():
    assert mail.should_process_email({"error": "Missing payload"}) is False
    for malformed in (
        {"payload": {"headers": [], "body": {"data": "%%"}}},
        {"payload": {"headers": [], "parts": ["not-a-part"]}},
        {"payload": {"headers": [{"name": "Subject"}]}},
    ):
        assert "error" in mail.extract_email_content(malformed)


def test_inbound_triage_does_not_discard_business_email_that_mentions_a_deal():
    assert mail.should_process_email(
        {
            "from": "executive@example.test",
            "subject": "Closing the Acme deal today",
            "labels": ["INBOX"],
        }
    ) is True


@pytest.mark.parametrize(
    "subject",
    [
        "Congrats on your promotion",
        "Re: discount terms for the Acme contract",
        "Draft newsletter for your review",
        "Please unsubscribe me from the old list",
    ],
)
def test_inbound_triage_does_not_skip_mail_for_words_in_the_subject(subject):
    assert mail.should_process_email(
        {"from": "colleague@example.test", "subject": subject, "labels": ["INBOX"]}
    ) is True


def test_inbound_triage_still_skips_gmail_promotions_by_label():
    assert mail.should_process_email(
        {
            "from": "shop@example.test",
            "subject": "Our weekly offers",
            "labels": ["INBOX", "CATEGORY_PROMOTIONS"],
        }
    ) is False


@pytest.mark.parametrize(
    ("labels", "expected"),
    [
        (None, True),
        ("SPAM", True),
        (1, True),
        ({"SPAM": True}, True),
        (["spam"], False),
        ({"spam"}, False),
    ],
)
def test_inbound_triage_handles_malformed_optional_fields(labels, expected):
    assert mail.should_process_email(
        {
            "from": None,
            "subject": None,
            "labels": labels,
        }
    ) is expected


def _encoded(value: str) -> str:
    return base64.urlsafe_b64encode(value.encode()).decode().rstrip("=")


@pytest.mark.parametrize("label_ids", ["INBOX", 1, ["INBOX", 1]])
def test_inbound_parser_rejects_non_list_or_non_string_label_ids(label_ids):
    content = mail.extract_email_content(
        {
            "labelIds": label_ids,
            "payload": {
                "headers": [{"name": "Subject", "value": "Status update"}],
                "mimeType": "text/plain",
                "body": {"data": _encoded("body")},
            },
        }
    )

    assert content == {"error": "Invalid message payload"}


def test_oversized_inbound_body_is_a_terminal_parser_error():
    content = mail.extract_email_content(
        {
            "payload": {
                "headers": [{"name": "Subject", "value": "Oversized"}],
                "mimeType": "text/plain",
                "body": {"data": _encoded("x" * (mail.MAX_BODY_BYTES + 1))},
            }
        }
    )

    assert content == {"error": "Invalid message payload"}


@pytest.mark.parametrize(
    "message",
    [
        {
            "payload": {
                "headers": [
                    {"name": "Subject", "value": "x" * (mail.MAX_HEADER_VALUE_CHARS + 1)}
                ]
            }
        },
        {
            "payload": {
                "headers": [
                    {"name": "X-Trace", "value": "bounded"}
                    for _ in range(mail.MAX_INBOUND_HEADERS + 1)
                ]
            }
        },
        {
            "labelIds": ["INBOX"] * (mail.MAX_INBOUND_LABELS + 1),
            "payload": {"headers": [{"name": "Subject", "value": "Status"}]},
        },
    ],
)
def test_inbound_parser_rejects_oversized_metadata_before_triage(message):
    assert mail.extract_email_content(message) == {"error": "Invalid message payload"}


@pytest.mark.parametrize(
    ("headers", "expected_sender", "expected_subject"),
    [
        (
            [
                {"name": "from", "value": "no-reply@example.test"},
                {"name": "subject", "value": "Status update"},
            ],
            "no-reply@example.test",
            "Status update",
        ),
        (
            [
                {"name": "FrOm", "value": "NoReply@example.test"},
                {"name": "sUbJeCt", "value": "Monthly newsletter"},
            ],
            "NoReply@example.test",
            "Monthly newsletter",
        ),
    ],
)
def test_inbound_header_names_are_case_insensitive_for_triage_filters(headers, expected_sender, expected_subject):
    content = mail.extract_email_content(
        {
            "payload": {
                "headers": headers,
                "mimeType": "text/plain",
                "body": {"data": _encoded("body")},
            }
        }
    )

    assert content["from"] == expected_sender
    assert content["subject"] == expected_subject
    assert mail.should_process_email(content) is False


def test_inbound_parser_traverses_nested_multipart_containers_to_first_nonempty_text_leaf():
    content = mail.extract_email_content(
        {
            "id": "nested-message",
            "payload": {
                "headers": [
                    {"name": "Subject", "value": "Nested"},
                    {"name": "From", "value": "sender@example.test"},
                ],
                "mimeType": "multipart/mixed",
                "parts": [
                    {
                        "mimeType": "multipart/related",
                        "parts": [
                            {"mimeType": "application/pdf", "body": {"data": _encoded("ignored")}},
                            {
                                "mimeType": "multipart/alternative",
                                "parts": [
                                    {"mimeType": "text/html", "body": {"data": _encoded("")}},
                                    {"mimeType": "text/plain", "body": {"data": _encoded("nested body")}},
                                ],
                            },
                        ],
                    }
                ],
            },
        }
    )

    assert content["body"] == "nested body"


def test_inbound_mime_traversal_stops_at_depth_and_part_limits():
    deep_payload: dict[str, object] = {"mimeType": "multipart/mixed", "parts": []}
    current = deep_payload
    for _ in range(mail.MAX_INBOUND_MIME_PART_DEPTH + 1):
        child: dict[str, object] = {"mimeType": "multipart/mixed", "parts": []}
        current["parts"] = [child]
        current = child
    current.update({"mimeType": "text/plain", "body": {"data": _encoded("too deep")}})

    broad_payload = {
        "mimeType": "multipart/mixed",
        "parts": [{"mimeType": "application/octet-stream"} for _ in range(mail.MAX_INBOUND_MIME_PARTS)]
        + [{"mimeType": "text/plain", "body": {"data": _encoded("too broad")}}],
    }

    assert mail.get_email_body(deep_payload) == ""
    assert mail.get_email_body(broad_payload) == ""


@pytest.mark.asyncio
async def test_automation_health_requires_watch_and_fresh_worker(monkeypatch):
    owner_id = uuid4()
    now = datetime.now(timezone.utc)
    monkeypatch.setattr(
        push_router,
        "settings",
        SimpleNamespace(AUTOMATION_OWNER_ID=owner_id, GMAIL_WORKER_LIVENESS_SECONDS=60),
    )

    async def status_with(*, watch_valid, heartbeat, resync_state="idle", failure_count=0, watch_error=None):
        return {
            "watch_valid": watch_valid,
            "watch_last_error_code": watch_error,
            "worker_heartbeat_at": heartbeat,
            "resync_state": resync_state,
            "failure_count": failure_count,
        }

    async def no_watch(_owner_id):
        return await status_with(watch_valid=False, heartbeat=now)

    monkeypatch.setattr(push_router, "automation_status", no_watch)
    degraded = await push_router.health_check(_operator={})
    assert degraded["status"] == "degraded"
    assert "watch" in degraded["detail"].lower()

    async def stale_worker(_owner_id):
        return await status_with(watch_valid=True, heartbeat=now - timedelta(seconds=61))

    monkeypatch.setattr(push_router, "automation_status", stale_worker)
    degraded = await push_router.health_check(_operator={})
    assert degraded["status"] == "degraded"
    assert "heartbeat" in degraded["detail"].lower()

    async def watch_failure(_owner_id):
        return await status_with(watch_valid=True, heartbeat=now, watch_error="watch_provider_unavailable")

    monkeypatch.setattr(push_router, "automation_status", watch_failure)
    degraded = await push_router.health_check(_operator={})
    assert degraded["status"] == "degraded"
    assert "renewal" in degraded["detail"].lower()

    async def healthy(_owner_id):
        return await status_with(watch_valid=True, heartbeat=now)

    monkeypatch.setattr(push_router, "automation_status", healthy)
    ready = await push_router.health_check(_operator={})
    assert ready["status"] == "healthy"
    assert ready["gmail_service_status"] == "ready"


def test_compose_defines_dedicated_durable_worker():
    compose = open("docker-compose.yaml", encoding="utf-8").read()
    assert "  worker:\n" in compose
    assert 'command: ["python", "-m", "server.workers"]' in compose
    assert "SERVICE_ROLE: automation_worker" in compose
    assert "restart: unless-stopped" in compose
    assert "service_completed_successfully" in compose
