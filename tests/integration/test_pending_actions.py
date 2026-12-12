"""Priority 6 pending-action integration coverage against disposable PostgreSQL."""
from __future__ import annotations

import asyncio
import base64
import uuid
from datetime import datetime, timedelta, timezone
from email import message_from_bytes
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from server.integrations.google import GoogleOperationTimeout
from server.models import PendingAction
from server.services import action_handlers, pending_actions
from server.services.action_handlers import calendar_event_id, gmail_message_id, task_marker
from server.services.pending_actions import (
    ACTION_SEND_EMAIL,
    expire_stale_actions,
    PendingActionCommandConflict,
    claim_pending_action,
    create_pending_action,
    execute_claimed_action,
    finalize_pre_dispatch_failure,
    get_pending_action,
    list_pending_actions,
    promote_stuck_actions,
    reject_pending_action,
)


@pytest.fixture
def owner_id():
    return uuid.uuid4()


def email_payload(subject: str = "Hello") -> dict[str, str]:
    return {
        "sender_email": "owner@example.com",
        "recipient_email": "recipient@example.com",
        "subject": subject,
        "email_body": "A durable message",
    }


class _Request:
    def __init__(self, callback):
        self._callback = callback

    def execute(self):
        return self._callback()


class _Messages:
    def __init__(self):
        self.send_calls: list[dict[str, Any]] = []

    def send(self, **kwargs):
        self.send_calls.append(kwargs)
        return _Request(lambda: {"id": f"message-{len(self.send_calls)}"})


class _Users:
    def __init__(self, messages):
        self._messages = messages

    def messages(self):
        return self._messages




class _ReconcileMessages:
    def __init__(self, command_key: str, recipient: str, *, match_count: int):
        self.command_key = command_key
        self.recipient = recipient
        self.match_count = match_count

    def list(self, **_kwargs):
        return _Request(lambda: {"messages": [{"id": f"found-{index}"} for index in range(self.match_count)]})

    def get(self, **_kwargs):
        return _Request(
            lambda: {
                "id": "found-0",
                "payload": {
                    "headers": [
                        {"name": "X-OneBox-Command-Key", "value": self.command_key},
                        {"name": "Message-ID", "value": gmail_message_id(self.command_key)},
                        {"name": "To", "value": self.recipient},
                    ]
                },
            }
        )


class FakeReconcileGmail:
    def __init__(self, command_key: str, recipient: str, *, match_count: int):
        self.messages_api = _ReconcileMessages(command_key, recipient, match_count=match_count)

    def users(self):
        return _Users(self.messages_api)


class _SpamOnlyMessages(_ReconcileMessages):
    """Gmail leaves spam and trash out of a search unless the caller asks for them."""

    def list(self, **kwargs):
        if not kwargs.get("includeSpamTrash"):
            return _Request(lambda: {})
        return super().list(**kwargs)


class FakeSpamOnlyGmail(FakeReconcileGmail):
    def __init__(self, command_key: str, recipient: str):
        self.messages_api = _SpamOnlyMessages(command_key, recipient, match_count=1)


class _PaginatedReconcileMessages:
    def list(self, **kwargs):
        if kwargs.get("pageToken") is None:
            return _Request(lambda: {"messages": [{"id": "first"}], "nextPageToken": "next"})
        return _Request(lambda: {"messages": [{"id": "second"}]})

    def get(self, **_kwargs):
        raise AssertionError("a second marker match must stop before metadata lookup")


class FakePaginatedReconcileGmail:
    def users(self):
        return _Users(_PaginatedReconcileMessages())


class FakeGmail:
    def __init__(self):
        self.messages_api = _Messages()

    def users(self):
        return _Users(self.messages_api)


@pytest.fixture
def immediate_google(monkeypatch):
    async def execute(request, **_kwargs):
        return request.execute()

    monkeypatch.setattr(action_handlers, "execute_google_request", execute)


@pytest.mark.asyncio
async def test_command_key_idempotency_allows_later_identical_actions(pending_db, owner_id):
    key = "command-key-0001"
    first = await create_pending_action(str(owner_id), ACTION_SEND_EMAIL, email_payload(), command_key=key)
    duplicate = await create_pending_action(str(owner_id), ACTION_SEND_EMAIL, email_payload(), command_key=key)
    later = await create_pending_action(
        str(owner_id), ACTION_SEND_EMAIL, email_payload(), command_key="command-key-0002"
    )

    assert duplicate["id"] == first["id"]
    assert later["id"] != first["id"]
    with pytest.raises(PendingActionCommandConflict):
        await create_pending_action(
            str(owner_id), ACTION_SEND_EMAIL, email_payload("Changed"), command_key=key
        )


@pytest.mark.asyncio
async def test_owner_scope_and_concurrent_approvals_dispatch_once(pending_db, owner_id, immediate_google):
    action = await create_pending_action(
        str(owner_id), ACTION_SEND_EMAIL, email_payload(), command_key="command-key-concurrent"
    )
    other_owner = uuid.uuid4()
    with pytest.raises(pending_actions.PendingActionNotFound):
        await get_pending_action(action["id"], other_owner)
    with pytest.raises(pending_actions.PendingActionNotFound):
        await reject_pending_action(action["id"], other_owner)

    gmail = FakeGmail()

    async def approve_once():
        claimed_action, claimed = await claim_pending_action(action["id"], owner_id)
        if claimed:
            return await execute_claimed_action(claimed_action, gmail_service=gmail)
        return claimed_action

    results = await asyncio.gather(*[approve_once() for _ in range(20)])
    assert len(gmail.messages_api.send_calls) == 1
    assert sum(result["status"] == "succeeded" for result in results) >= 1
    saved = await get_pending_action(action["id"], owner_id)
    assert saved["status"] == "succeeded"
    assert saved["attempt_count"] == 1


@pytest.mark.asyncio
async def test_expiry_tampering_and_stale_finalizer_require_reconciliation(pending_db, owner_id):
    expired = await create_pending_action(
        str(owner_id), ACTION_SEND_EMAIL, email_payload(), command_key="command-key-expired"
    )
    async with pending_db() as session:
        row = await session.get(PendingAction, expired["id"])
        row.expires_at = pending_actions._now() - timedelta(seconds=1)
        await session.commit()
    expired_result, claimed = await claim_pending_action(expired["id"], owner_id)
    assert claimed is False
    assert expired_result["status"] == "expired"

    tampered = await create_pending_action(
        str(owner_id), ACTION_SEND_EMAIL, email_payload(), command_key="command-key-tampered"
    )
    async with pending_db() as session:
        row = await session.get(PendingAction, tampered["id"])
        row.payload = {**row.payload, "email_body": "database tampering"}
        await session.commit()
    corrupt_result, claimed = await claim_pending_action(tampered["id"], owner_id)
    assert claimed is False
    assert corrupt_result["status"] == "reconciliation_required"

    stale = await create_pending_action(
        str(owner_id), ACTION_SEND_EMAIL, email_payload(), command_key="command-key-stale"
    )
    claimed_action, claimed = await claim_pending_action(stale["id"], owner_id)
    assert claimed is True
    async with pending_db() as session:
        row = await session.get(PendingAction, stale["id"])
        row.status = "reconciliation_required"
        row.error_code = "operator_marked_unknown"
        await session.commit()
    final = await finalize_pre_dispatch_failure(claimed_action, "credentials_unavailable_before_dispatch")
    assert final["status"] == "reconciliation_required"
    assert final["error_code"] == "operator_marked_unknown"


@pytest.mark.asyncio
async def test_ambiguous_timeout_is_not_failed_or_retried(pending_db, owner_id, monkeypatch):
    action = await create_pending_action(
        str(owner_id), ACTION_SEND_EMAIL, email_payload(), command_key="command-key-timeout"
    )
    claimed_action, claimed = await claim_pending_action(action["id"], owner_id)
    assert claimed is True

    async def timeout(_request, **_kwargs):
        raise GoogleOperationTimeout()

    monkeypatch.setattr(action_handlers, "execute_google_request", timeout)
    result = await execute_claimed_action(claimed_action, gmail_service=FakeGmail())
    assert result["status"] == "reconciliation_required"
    assert result["error_code"] == "provider_outcome_unknown"


@pytest.mark.asyncio
async def test_claim_takes_attempt_and_lease_times_from_the_database_clock(pending_db, owner_id, monkeypatch):
    action = await create_pending_action(
        str(owner_id), ACTION_SEND_EMAIL, email_payload(), command_key="command-key-clock"
    )
    # An application clock that runs five minutes fast must not move the lease.
    monkeypatch.setattr(pending_actions, "_now", lambda: datetime.now(timezone.utc) + timedelta(minutes=5))

    _, claimed = await claim_pending_action(action["id"], owner_id)

    assert claimed is True
    async with pending_db() as session:
        row = await session.get(PendingAction, action["id"])
        real_now = datetime.now(timezone.utc)
        assert abs(row.attempt_started_at - real_now) < timedelta(seconds=30)
        assert timedelta(minutes=1) < row.lease_expires_at - real_now <= pending_actions.PROCESSING_LEASE


@pytest.mark.asyncio
async def test_gmail_markers_are_deterministic_and_auditable(pending_db, owner_id, immediate_google):
    command_key = "command-key-gmail-marker"
    action = await create_pending_action(str(owner_id), ACTION_SEND_EMAIL, email_payload(), command_key=command_key)
    claimed_action, claimed = await claim_pending_action(action["id"], owner_id)
    assert claimed is True
    gmail = FakeGmail()
    result = await execute_claimed_action(claimed_action, gmail_service=gmail)

    raw = gmail.messages_api.send_calls[0]["body"]["raw"]
    message = message_from_bytes(base64.urlsafe_b64decode(raw))
    assert result["status"] == "succeeded"
    assert "".join(message["Message-ID"].split()) == gmail_message_id(command_key)
    assert message["X-OneBox-Command-Key"] == command_key
    assert calendar_event_id(command_key).startswith("ob")
    assert task_marker(command_key) in f"notes {task_marker(command_key)}"


@pytest.mark.asyncio
async def test_gmail_reconciliation_transitions_are_conservative(pending_db, owner_id, immediate_google):
    async def ambiguous_action(key: str):
        action = await create_pending_action(str(owner_id), ACTION_SEND_EMAIL, email_payload(), command_key=key)
        claimed, did_claim = await claim_pending_action(action["id"], owner_id)
        assert did_claim is True
        async with pending_db() as session:
            row = await session.get(PendingAction, action["id"])
            row.status = "reconciliation_required"
            row.error_code = "provider_outcome_unknown"
            await session.commit()
        return action, claimed

    succeeded, _ = await ambiguous_action("command-key-reconcile-success")
    success = await pending_actions.reconcile_pending_action(
        succeeded["id"],
        uuid.uuid4(),
        gmail_service=FakeReconcileGmail(succeeded["command_key"], "recipient@example.com", match_count=1),
    )
    assert success["status"] == "succeeded"

    missing, _ = await ambiguous_action("command-key-reconcile-missing")
    # Past the quiet period, so an empty search is conclusive.
    await _set_columns(
        pending_db, missing["id"], attempt_started_at=datetime.now(timezone.utc) - timedelta(minutes=11)
    )
    not_found = await pending_actions.reconcile_pending_action(
        missing["id"],
        uuid.uuid4(),
        gmail_service=FakeReconcileGmail(missing["command_key"], "recipient@example.com", match_count=0),
    )
    assert not_found["status"] == "failed"
    assert not_found["error_code"] == "provider_not_found"

    conflict, _ = await ambiguous_action("command-key-reconcile-conflict")
    ambiguous = await pending_actions.reconcile_pending_action(
        conflict["id"],
        uuid.uuid4(),
        gmail_service=FakeReconcileGmail(conflict["command_key"], "recipient@example.com", match_count=2),
    )
    assert ambiguous["status"] == "reconciliation_required"
    assert ambiguous["error_code"] == "gmail_marker_conflict"

    expired_lease = await create_pending_action(
        str(owner_id), ACTION_SEND_EMAIL, email_payload(), command_key="command-key-reconcile-expired-lease"
    )
    claimed, did_claim = await claim_pending_action(expired_lease["id"], owner_id)
    assert did_claim is True
    async with pending_db() as session:
        row = await session.get(PendingAction, expired_lease["id"])
        # Past the grace period; a lease that ended seconds ago is left to the finalizer.
        row.lease_expires_at = pending_actions._now() - timedelta(minutes=2)
        await session.commit()
    recovered = await pending_actions.reconcile_pending_action(
        expired_lease["id"],
        uuid.uuid4(),
        gmail_service=FakeReconcileGmail(
            expired_lease["command_key"], "recipient@example.com", match_count=1
        ),
    )
    assert recovered["status"] == "succeeded"
    assert recovered["result"]["external_id"] == "found-0"


async def _reconcile_email(action, *, matches: int):
    return await pending_actions.reconcile_pending_action(
        action["id"],
        uuid.uuid4(),
        gmail_service=FakeReconcileGmail(action["command_key"], "recipient@example.com", match_count=matches),
    )


async def _attempt_started_minutes_ago(sessions, action_id, minutes: int | None) -> None:
    started = None if minutes is None else datetime.now(timezone.utc) - timedelta(minutes=minutes)
    await _set_columns(sessions, action_id, attempt_started_at=started)


@pytest.mark.asyncio
async def test_reconcile_finding_nothing_inside_the_quiet_period_stays_needs_checking(pending_db, owner_id):
    claimed = await _stage_processing(pending_db, owner_id, "quiet-empty", lease_ended_seconds_ago=120)

    result = await _reconcile_email(claimed, matches=0)

    assert result["status"] == "reconciliation_required"
    assert result["error_code"] == "reconcile_quiet_period"
    assert result["reconciliation_reason"] == "processing_lease_expired"  # why it needs checking is unchanged
    assert (await _audit_events(pending_db, claimed["id"]))[-1] == (
        "operator_reconciled",
        "reconciliation_required",
        "reconciliation_required",
    )


@pytest.mark.asyncio
async def test_reconcile_finding_nothing_after_the_quiet_period_concludes_failed(pending_db, owner_id):
    claimed = await _stage_processing(pending_db, owner_id, "quiet-over", lease_ended_seconds_ago=120)
    await _attempt_started_minutes_ago(pending_db, claimed["id"], 11)

    result = await _reconcile_email(claimed, matches=0)

    assert result["status"] == "failed"
    assert result["error_code"] == "provider_not_found"


@pytest.mark.asyncio
async def test_reconcile_finding_the_message_inside_the_quiet_period_still_succeeds(pending_db, owner_id):
    claimed = await _stage_processing(pending_db, owner_id, "quiet-found", lease_ended_seconds_ago=120)

    result = await _reconcile_email(claimed, matches=1)

    assert result["status"] == "succeeded"


@pytest.mark.asyncio
async def test_a_failed_lookup_from_any_provider_is_held_back_inside_the_quiet_period(
    pending_db, owner_id, monkeypatch
):
    claimed = await _stage_processing(pending_db, owner_id, "quiet-any-provider", lease_ended_seconds_ago=120)

    async def provider_says_not_found(*_args, **_kwargs):
        return action_handlers.ReconciliationResult("failed", None, "provider_not_found", {"lookup": "not_found"})

    monkeypatch.setattr(pending_actions, "reconcile_action", provider_says_not_found)

    held = await pending_actions.reconcile_pending_action(claimed["id"], uuid.uuid4())
    await _attempt_started_minutes_ago(pending_db, claimed["id"], 11)
    concluded = await pending_actions.reconcile_pending_action(claimed["id"], uuid.uuid4())

    assert (held["status"], held["error_code"]) == ("reconciliation_required", "reconcile_quiet_period")
    assert (concluded["status"], concluded["error_code"]) == ("failed", "provider_not_found")


@pytest.mark.asyncio
async def test_an_action_that_never_reached_the_provider_has_no_quiet_period(pending_db, owner_id):
    claimed = await _stage_processing(pending_db, owner_id, "quiet-never-sent", lease_ended_seconds_ago=120)
    await _attempt_started_minutes_ago(pending_db, claimed["id"], None)

    result = await _reconcile_email(claimed, matches=0)

    assert result["status"] == "failed"


@pytest.mark.asyncio
async def test_a_message_sitting_in_spam_or_trash_is_found(pending_db, owner_id):
    claimed = await _stage_processing(pending_db, owner_id, "quiet-spam", lease_ended_seconds_ago=120)
    await _attempt_started_minutes_ago(pending_db, claimed["id"], 11)

    result = await pending_actions.reconcile_pending_action(
        claimed["id"], uuid.uuid4(), gmail_service=FakeSpamOnlyGmail(claimed["command_key"], "recipient@example.com")
    )

    assert result["status"] == "succeeded"


@pytest.mark.asyncio
async def test_a_late_success_is_still_kept_after_a_quiet_period_reconcile(pending_db, owner_id, immediate_google):
    claimed = await _stage_processing(pending_db, owner_id, "quiet-then-late", lease_ended_seconds_ago=120)
    held = await _reconcile_email(claimed, matches=0)
    assert held["error_code"] == "reconcile_quiet_period"

    result = await execute_claimed_action(claimed, gmail_service=FakeGmail())

    assert result["status"] == "succeeded"
    assert (await _audit_events(pending_db, claimed["id"]))[-1][0] == "succeeded_late"


class _TaskListsWithoutAcknowledgement:
    def list(self):
        return _Request(lambda: {"items": []})

    def insert(self, **_kwargs):
        return _Request(lambda: {})


class _TasksNeverCalled:
    def insert(self, **_kwargs):
        raise AssertionError("task insertion must not run without a confirmed task-list ID")


class FakeTaskListAmbiguity:
    def tasklists(self):
        return _TaskListsWithoutAcknowledgement()

    def tasks(self):
        return _TasksNeverCalled()


def test_task_list_write_without_acknowledgement_is_ambiguous():
    with pytest.raises(action_handlers.AmbiguousActionOutcome) as error:
        action_handlers._create_task_sync(
            FakeTaskListAmbiguity(),
            {"title": "Review", "notes": "Check this"},
            "command-key-task-list-ack",
        )
    assert error.value.code == "task_list_unconfirmed"


@pytest.mark.asyncio
async def test_metadata_schema_enforces_pending_action_state_checks(pending_db, owner_id):
    action = await create_pending_action(
        str(owner_id), ACTION_SEND_EMAIL, email_payload(), command_key="command-key-state-checks"
    )
    async with pending_db() as session:
        with pytest.raises(IntegrityError):
            await session.execute(
                text("UPDATE pending_actions SET status = 'not_a_state' WHERE id = :id"),
                {"id": action["id"]},
            )
        await session.rollback()

    async with pending_db() as session:
        with pytest.raises(IntegrityError):
            await session.execute(
                text("UPDATE pending_actions SET status = 'processing' WHERE id = :id"),
                {"id": action["id"]},
            )
        await session.rollback()


class _PagedTaskLists:
    def __init__(self, *, for_scan: bool = False):
        self.for_scan = for_scan

    def list(self, **kwargs):
        token = kwargs.get("pageToken")
        if token is None:
            first_items = [{"id": "list-first", "title": "Other"}] if self.for_scan else []
            return _Request(lambda: {"items": first_items, "nextPageToken": "next"})
        second_items = [{"id": "list-second", "title": "Other"}] if self.for_scan else [
            {"id": "list-later", "title": "Executive Agent Tasks"}
        ]
        return _Request(lambda: {"items": second_items})

    def insert(self, **_kwargs):
        raise AssertionError("a matching task list on a later page must be reused")


class _PagedTasks:
    def __init__(self, marker: str | None = None):
        self.marker = marker
        self.inserted_into = None

    def insert(self, *, tasklist, body):
        self.inserted_into = tasklist
        return _Request(lambda: {"id": "task-created"})

    def list(self, **kwargs):
        token = kwargs.get("pageToken")
        if token is None:
            return _Request(lambda: {"items": [], "nextPageToken": "next"})
        notes = f"done\n\n{self.marker}" if self.marker and kwargs["tasklist"] == "list-second" else ""
        return _Request(lambda: {"items": [{"id": "task-later", "notes": notes}]})


class FakePagedTasksService:
    def __init__(self, *, marker: str | None = None):
        self._tasklists = _PagedTaskLists(for_scan=marker is not None)
        self._tasks = _PagedTasks(marker)

    def tasklists(self):
        return self._tasklists

    def tasks(self):
        return self._tasks


def test_tasks_destination_and_reconciliation_scan_all_pages():
    dispatch_service = FakePagedTasksService()
    created = action_handlers._create_task_sync(
        dispatch_service,
        {"title": "Review", "notes": "Check this"},
        "command-key-paginated-task-list",
    )
    assert created["task_list_id"] == "list-later"
    assert dispatch_service._tasks.inserted_into == "list-later"

    marker = task_marker("command-key-paginated-scan")
    scan_service = FakePagedTasksService(marker=marker)
    assert action_handlers._scan_task_marker_sync(scan_service, marker) == [
        ({"id": "task-later", "notes": f"done\n\n{marker}"}, "list-second")
    ]


@pytest.mark.asyncio
async def test_gmail_reconciliation_requires_unique_marker_across_all_pages(
    pending_db, owner_id, immediate_google
):
    action = await create_pending_action(
        str(owner_id), ACTION_SEND_EMAIL, email_payload(), command_key="command-key-gmail-pages"
    )
    outcome = await action_handlers.reconcile_action(action, gmail_service=FakePaginatedReconcileGmail())
    assert outcome.status == "reconciliation_required"
    assert outcome.error_code == "gmail_marker_conflict"
    assert outcome.evidence == {"match_count": 2}


@pytest.mark.asyncio
async def test_retention_cleanup_removes_only_old_terminal_records(pending_db, owner_id):
    from server.models import GmailNotificationJob, GmailTriageWork
    from server.services.retention import cleanup_retained_records

    now = pending_actions._now()
    old = now - timedelta(days=31)
    old_action = await create_pending_action(
        str(owner_id), ACTION_SEND_EMAIL, email_payload(), command_key="command-key-retention-old"
    )
    reconciliation_action = await create_pending_action(
        str(owner_id), ACTION_SEND_EMAIL, email_payload(), command_key="command-key-retention-reconciliation"
    )
    async with pending_db() as session:
        old_row = await session.get(PendingAction, old_action["id"])
        old_row.status = "succeeded"
        old_row.processed_at = old
        reconciliation_row = await session.get(PendingAction, reconciliation_action["id"])
        reconciliation_row.status = "reconciliation_required"
        reconciliation_row.processed_at = old
        session.add_all(
            [
                GmailNotificationJob(
                    pubsub_message_id="retention-old-job",
                    mailbox_email="owner@example.com",
                    history_id=1,
                    state="succeeded",
                    processed_at=old,
                ),
                GmailNotificationJob(
                    pubsub_message_id="retention-recent-job",
                    mailbox_email="owner@example.com",
                    history_id=2,
                    state="succeeded",
                    processed_at=now,
                ),
                GmailTriageWork(
                    mailbox_email="owner@example.com",
                    message_id="retention-old-triage",
                    source_history_id=1,
                    state="succeeded",
                    processed_at=old,
                ),
                GmailTriageWork(
                    mailbox_email="owner@example.com",
                    message_id="retention-recent-triage",
                    source_history_id=2,
                    state="noop",
                    processed_at=now,
                ),
            ]
        )
        await session.commit()

    async with pending_db() as session:
        result = await cleanup_retained_records(session, now=now)
        await session.commit()
        assert result.pending_actions == 1
        assert result.notification_jobs == 1
        assert result.triage_work == 1
        assert await session.get(PendingAction, old_action["id"]) is None
        assert await session.get(PendingAction, reconciliation_action["id"]) is not None
        assert await session.scalar(text("SELECT count(*) FROM gmail_notification_jobs")) == 1
        assert await session.scalar(text("SELECT count(*) FROM gmail_triage_work")) == 1


async def _stage_email(owner: uuid.UUID, label: str) -> dict[str, Any]:
    return await create_pending_action(
        str(owner),
        ACTION_SEND_EMAIL,
        email_payload(label),
        command_key=f"list-test-{label}".ljust(16, "-"),
    )


async def _set_columns(sessions, action_id, **columns) -> None:
    async with sessions() as db:
        row = await db.get(PendingAction, action_id)
        for name, value in columns.items():
            setattr(row, name, value)
        await db.commit()


@pytest.mark.asyncio
async def test_listing_is_owner_scoped_status_filtered_and_summary_only(pending_db, owner_id):
    other_owner = uuid.uuid4()
    first = await _stage_email(owner_id, "mine-1")
    second = await _stage_email(owner_id, "mine-2")
    theirs = await _stage_email(other_owner, "theirs")
    await reject_pending_action(first["id"], owner_id)

    pending = await list_pending_actions(owner_id, status="pending", limit=20)
    rejected = await list_pending_actions(owner_id, status="rejected", limit=20)
    others = await list_pending_actions(other_owner, status="pending", limit=20)
    nothing = await list_pending_actions(uuid.uuid4(), status="pending", limit=20)

    assert [item["id"] for item in pending["actions"]] == [second["id"]]
    assert [item["id"] for item in rejected["actions"]] == [first["id"]]
    assert [item["id"] for item in others["actions"]] == [theirs["id"]]
    assert nothing == {"actions": [], "next_page_token": None}
    # Summaries never carry the payload (email bodies) or internal attempt state.
    assert set(pending["actions"][0]) == {
        "id", "action_type", "summary", "status", "created_at", "expires_at", "is_expired",
    }


@pytest.mark.asyncio
async def test_keyset_pagination_orders_newest_first_without_gaps_or_duplicates(pending_db, owner_id):
    base = datetime(2026, 1, 1, tzinfo=timezone.utc)
    stamps = [0, 1, 2, 2, 3]  # two rows share a timestamp: the id tie-breaker must separate them
    rows = []
    for index, minutes in enumerate(stamps):
        action = await _stage_email(owner_id, f"page-{index}")
        await _set_columns(pending_db, action["id"], created_at=base + timedelta(minutes=minutes))
        rows.append((base + timedelta(minutes=minutes), action["id"]))
    expected = [action_id for _, action_id in sorted(rows, reverse=True)]

    seen, sizes, token = [], [], None
    while True:
        page = await list_pending_actions(owner_id, status="pending", limit=2, page_token=token)
        seen += [item["id"] for item in page["actions"]]
        sizes.append(len(page["actions"]))
        token = page["next_page_token"]
        if token is None:
            break

    assert seen == expected
    assert sizes == [2, 2, 1]


@pytest.mark.asyncio
async def test_pagination_is_stable_when_a_new_action_arrives_between_pages(pending_db, owner_id):
    base = datetime(2026, 1, 1, tzinfo=timezone.utc)
    ids = []
    for index in range(4):
        action = await _stage_email(owner_id, f"stable-{index}")
        await _set_columns(pending_db, action["id"], created_at=base + timedelta(minutes=index))
        ids.append(action["id"])

    first_page = await list_pending_actions(owner_id, status="pending", limit=2)
    newcomer = await _stage_email(owner_id, "stable-newcomer")  # newest row: sorts before page 1
    second_page = await list_pending_actions(
        owner_id, status="pending", limit=2, page_token=first_page["next_page_token"]
    )

    assert [item["id"] for item in first_page["actions"]] == [ids[3], ids[2]]
    assert [item["id"] for item in second_page["actions"]] == [ids[1], ids[0]]
    assert newcomer["id"] not in {item["id"] for item in second_page["actions"]}
    assert second_page["next_page_token"] is None


@pytest.mark.asyncio
async def test_exactly_one_full_page_has_no_next_token(pending_db, owner_id):
    await _stage_email(owner_id, "full-1")
    await _stage_email(owner_id, "full-2")

    page = await list_pending_actions(owner_id, status="pending", limit=2)

    assert len(page["actions"]) == 2
    assert page["next_page_token"] is None


@pytest.mark.asyncio
async def test_listing_flags_expired_pending_rows_without_rewriting_them(pending_db, owner_id):
    stale = await _stage_email(owner_id, "stale")
    fresh = await _stage_email(owner_id, "fresh")
    await _set_columns(pending_db, stale["id"], expires_at=datetime.now(timezone.utc) - timedelta(minutes=1))

    page = await list_pending_actions(owner_id, status="pending", limit=20)

    flags = {item["id"]: item["is_expired"] for item in page["actions"]}
    assert flags == {stale["id"]: True, fresh["id"]: False}
    # Reading must not change data: the stale row is still stored as pending.
    assert (await get_pending_action(stale["id"], owner_id))["status"] == "pending"


@pytest.mark.asyncio
async def test_another_owners_page_token_cannot_widen_the_owner_filter(pending_db, owner_id):
    other_owner = uuid.uuid4()
    mine = await _stage_email(owner_id, "scope-mine")
    for index in range(3):
        await _stage_email(other_owner, f"scope-other-{index}")
    foreign_token = (await list_pending_actions(other_owner, status="pending", limit=1))["next_page_token"]

    page = await list_pending_actions(owner_id, status="pending", limit=20, page_token=foreign_token)

    assert {item["id"] for item in page["actions"]} <= {mine["id"]}


async def _past_expiry(sessions, action_id) -> None:
    await _set_columns(sessions, action_id, expires_at=datetime.now(timezone.utc) - timedelta(minutes=1))


@pytest.mark.asyncio
async def test_sweep_expires_only_stale_pending_actions_and_audits_them(pending_db, owner_id):
    stale = await _stage_email(owner_id, "sweep-stale")
    fresh = await _stage_email(owner_id, "sweep-fresh")
    await _past_expiry(pending_db, stale["id"])

    async with pending_db() as session:
        assert await expire_stale_actions(session) == 1
        await session.commit()
    async with pending_db() as session:
        assert await expire_stale_actions(session) == 0  # nothing left to sweep

    swept = await get_pending_action(stale["id"], owner_id)
    assert swept["status"] == "expired" and swept["processed_at"] is not None
    assert (await get_pending_action(fresh["id"], owner_id))["status"] == "pending"
    async with pending_db() as session:
        events = (
            await session.execute(
                text("SELECT event_type, old_status, new_status, reason FROM pending_action_audit_events WHERE action_id = :id"),
                {"id": stale["id"]},
            )
        ).all()
    assert [tuple(event) for event in events] == [("expired", "pending", "expired", "swept_after_expiry")]


@pytest.mark.asyncio
async def test_sweep_never_touches_an_action_that_is_already_processing(pending_db, owner_id):
    action = await _stage_email(owner_id, "sweep-processing")
    claimed, did_claim = await claim_pending_action(action["id"], owner_id)
    assert did_claim and claimed["status"] == "processing"
    await _past_expiry(pending_db, action["id"])  # old deadline, but the approval already started

    async with pending_db() as session:
        assert await expire_stale_actions(session) == 0
        await session.commit()

    assert (await get_pending_action(action["id"], owner_id))["status"] == "processing"


@pytest.mark.asyncio
async def test_sweep_skips_a_row_that_an_approval_currently_holds_locked(pending_db, owner_id):
    action = await _stage_email(owner_id, "sweep-locked")
    await _past_expiry(pending_db, action["id"])

    async with pending_db() as approver:
        await approver.execute(
            text("SELECT id FROM pending_actions WHERE id = :id FOR UPDATE"), {"id": action["id"]}
        )
        async with pending_db() as sweeper:
            assert await expire_stale_actions(sweeper) == 0  # skipped, not blocked or overwritten
            await sweeper.commit()
        await approver.rollback()

    async with pending_db() as session:
        assert await expire_stale_actions(session) == 1  # picked up on the next pass
        await session.commit()


async def _lease_ended(sessions, action_id, *, seconds_ago: int) -> None:
    await _set_columns(
        sessions, action_id, lease_expires_at=datetime.now(timezone.utc) - timedelta(seconds=seconds_ago)
    )


async def _stage_processing(sessions, owner, label: str, *, lease_ended_seconds_ago: int) -> dict[str, Any]:
    """Claim an action (so it carries its attempt token) and end its lease some time ago."""
    action = await _stage_email(owner, label)
    claimed, did_claim = await claim_pending_action(action["id"], owner)
    assert did_claim
    await _lease_ended(sessions, action["id"], seconds_ago=lease_ended_seconds_ago)
    return claimed


async def _audit_events(sessions, action_id) -> list[tuple[str, str | None, str]]:
    async with sessions() as session:
        rows = await session.execute(
            text(
                "SELECT event_type, old_status, new_status FROM pending_action_audit_events "
                "WHERE action_id = :id ORDER BY created_at, id"
            ),
            {"id": action_id},
        )
        return [tuple(row) for row in rows.all()]


@pytest.mark.asyncio
async def test_sweep_promotes_a_stuck_action_after_the_grace_period_and_audits_it(pending_db, owner_id):
    action = await _stage_processing(pending_db, owner_id, "stuck-promote", lease_ended_seconds_ago=120)

    async with pending_db() as session:
        assert await promote_stuck_actions(session) == 1
        await session.commit()

    stuck = await get_pending_action(action["id"], owner_id)
    assert stuck["status"] == "reconciliation_required"
    assert stuck["reconciliation_reason"] == "processing_lease_expired"
    async with pending_db() as session:
        events = (
            await session.execute(
                text(
                    "SELECT old_status, new_status, reason, actor_user_id FROM pending_action_audit_events "
                    "WHERE action_id = :id AND event_type = 'swept_expired_lease'"
                ),
                {"id": action["id"]},
            )
        ).all()
    assert [tuple(event) for event in events] == [
        ("processing", "reconciliation_required", "processing_lease_expired", None)
    ]


@pytest.mark.asyncio
async def test_overdue_count_is_exactly_what_the_next_sweep_would_promote(pending_db, owner_id):
    await _stage_processing(pending_db, owner_id, "overdue-a", lease_ended_seconds_ago=120)
    await _stage_processing(pending_db, owner_id, "overdue-b", lease_ended_seconds_ago=300)
    await _stage_processing(pending_db, owner_id, "overdue-in-grace", lease_ended_seconds_ago=30)
    await _stage_email(owner_id, "overdue-pending")

    async with pending_db() as session:
        assert await pending_actions.count_overdue_actions(session) == 2
        assert await promote_stuck_actions(session) == 2
        await session.commit()
    async with pending_db() as session:
        assert await pending_actions.count_overdue_actions(session) == 0


@pytest.mark.asyncio
async def test_sweep_entry_point_commits_in_its_own_session(pending_db, owner_id):
    action = await _stage_processing(pending_db, owner_id, "stuck-entry", lease_ended_seconds_ago=120)

    assert await pending_actions.sweep_stuck_actions() == 1

    assert (await get_pending_action(action["id"], owner_id))["status"] == "reconciliation_required"


@pytest.mark.asyncio
async def test_sweep_leaves_a_row_alone_while_the_grace_period_runs(pending_db, owner_id):
    action = await _stage_processing(pending_db, owner_id, "stuck-grace", lease_ended_seconds_ago=30)

    async with pending_db() as session:
        assert await promote_stuck_actions(session) == 0
        await session.commit()

    assert (await get_pending_action(action["id"], owner_id))["status"] == "processing"


@pytest.mark.asyncio
async def test_sweep_ignores_other_states_and_a_second_pass_changes_nothing(pending_db, owner_id):
    pending = await _stage_email(owner_id, "stuck-pending")
    done = await _stage_processing(pending_db, owner_id, "stuck-done", lease_ended_seconds_ago=120)
    await _set_columns(pending_db, done["id"], status="succeeded")
    stuck = await _stage_processing(pending_db, owner_id, "stuck-real", lease_ended_seconds_ago=120)

    async with pending_db() as session:
        assert await promote_stuck_actions(session) == 1
        await session.commit()
    async with pending_db() as session:
        assert await promote_stuck_actions(session) == 0
        await session.commit()
        sweeps = await session.scalar(
            text("SELECT count(*) FROM pending_action_audit_events WHERE event_type = 'swept_expired_lease'")
        )

    assert sweeps == 1
    assert (await get_pending_action(pending["id"], owner_id))["status"] == "pending"
    assert (await get_pending_action(done["id"], owner_id))["status"] == "succeeded"
    assert (await get_pending_action(stuck["id"], owner_id))["status"] == "reconciliation_required"


@pytest.mark.asyncio
async def test_sweep_skips_a_row_that_a_finalizer_currently_holds_locked(pending_db, owner_id):
    action = await _stage_processing(pending_db, owner_id, "stuck-locked", lease_ended_seconds_ago=120)

    async with pending_db() as finalizer:
        await finalizer.execute(
            text("SELECT id FROM pending_actions WHERE id = :id FOR UPDATE"), {"id": action["id"]}
        )
        async with pending_db() as sweeper:
            assert await promote_stuck_actions(sweeper) == 0  # skipped, not blocked or overwritten
            await sweeper.commit()
        await finalizer.rollback()

    async with pending_db() as session:
        assert await promote_stuck_actions(session) == 1  # picked up on the next pass
        await session.commit()


@pytest.mark.asyncio
async def test_a_second_approve_click_during_the_grace_period_dispatches_nothing(pending_db, owner_id):
    action = await _stage_processing(pending_db, owner_id, "stuck-second-click", lease_ended_seconds_ago=30)

    current, did_claim = await claim_pending_action(action["id"], owner_id)

    assert did_claim is False
    assert current["status"] == "processing"


@pytest.mark.asyncio
async def test_a_second_approve_click_after_the_grace_period_promotes_without_dispatching(pending_db, owner_id):
    action = await _stage_processing(pending_db, owner_id, "stuck-late-click", lease_ended_seconds_ago=120)

    current, did_claim = await claim_pending_action(action["id"], owner_id)

    assert did_claim is False
    assert current["status"] == "reconciliation_required"


@pytest.mark.asyncio
async def test_an_operator_cannot_reconcile_a_row_that_is_still_inside_the_grace_period(pending_db, owner_id):
    action = await _stage_processing(pending_db, owner_id, "stuck-operator", lease_ended_seconds_ago=30)

    with pytest.raises(pending_actions.PendingActionInvalidState):
        await pending_actions.reconcile_pending_action(action["id"], uuid.uuid4())


@pytest.mark.asyncio
async def test_a_confirmed_send_is_kept_even_if_it_lands_after_the_lease_ended(
    pending_db, owner_id, immediate_google
):
    claimed = await _stage_processing(pending_db, owner_id, "late-processing", lease_ended_seconds_ago=30)

    result = await execute_claimed_action(claimed, gmail_service=FakeGmail())

    assert result["status"] == "succeeded"
    assert result["result"]["external_id"] == "message-1"
    assert [event[0] for event in await _audit_events(pending_db, claimed["id"])] == ["claimed", "succeeded"]


@pytest.mark.asyncio
async def test_a_confirmed_send_is_kept_even_after_the_sweep_gave_up_on_it(pending_db, owner_id, immediate_google):
    claimed = await _stage_processing(pending_db, owner_id, "late-swept", lease_ended_seconds_ago=120)
    async with pending_db() as session:
        assert await promote_stuck_actions(session) == 1
        await session.commit()

    result = await execute_claimed_action(claimed, gmail_service=FakeGmail())

    assert result["status"] == "succeeded"
    assert result["result"]["external_id"] == "message-1"
    assert result["error_code"] is None
    events = await _audit_events(pending_db, claimed["id"])
    assert events[-1] == ("succeeded_late", "reconciliation_required", "succeeded")


@pytest.mark.asyncio
async def test_a_late_failure_or_unknown_outcome_after_the_sweep_changes_nothing(
    pending_db, owner_id, monkeypatch
):
    claimed = await _stage_processing(pending_db, owner_id, "late-not-success", lease_ended_seconds_ago=120)
    async with pending_db() as session:
        await promote_stuck_actions(session)
        await session.commit()
    before = await _audit_events(pending_db, claimed["id"])

    failed = await finalize_pre_dispatch_failure(claimed, "credentials_unavailable_before_dispatch")

    async def timeout(_request, **_kwargs):
        raise GoogleOperationTimeout()

    monkeypatch.setattr(action_handlers, "execute_google_request", timeout)
    unknown = await execute_claimed_action(claimed, gmail_service=FakeGmail())

    for outcome in (failed, unknown):
        assert outcome["status"] == "reconciliation_required"
        assert outcome["reconciliation_reason"] == "processing_lease_expired"
    assert await _audit_events(pending_db, claimed["id"]) == before


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fence",
    [
        pytest.param({"attempt_token": "a-different-attempt-token"}, id="wrong-attempt-token"),
        pytest.param({"_reason": "provider_outcome_unknown"}, id="ambiguous-for-another-reason"),
        pytest.param({"_reason": "payload_integrity_mismatch"}, id="payload-integrity-mismatch"),
    ],
)
async def test_a_late_success_is_fenced_by_attempt_token_and_reason(pending_db, owner_id, immediate_google, fence):
    claimed = await _stage_processing(pending_db, owner_id, "late-fenced", lease_ended_seconds_ago=120)
    async with pending_db() as session:
        await promote_stuck_actions(session)
        await session.commit()
    if "_reason" in fence:
        await _set_columns(
            pending_db, claimed["id"], reconciliation_reason=fence["_reason"], error_code=fence["_reason"]
        )
    attempt = claimed | {k: v for k, v in fence.items() if not k.startswith("_")}

    result = await execute_claimed_action(attempt, gmail_service=FakeGmail())

    assert result["status"] == "reconciliation_required"
    assert "succeeded_late" not in [event[0] for event in await _audit_events(pending_db, claimed["id"])]


@pytest.mark.asyncio
async def test_approving_after_the_sweep_reports_expired_and_dispatches_nothing(pending_db, owner_id):
    action = await _stage_email(owner_id, "sweep-then-approve")
    await _past_expiry(pending_db, action["id"])
    async with pending_db() as session:
        await expire_stale_actions(session)
        await session.commit()

    current, did_claim = await claim_pending_action(action["id"], owner_id)

    assert did_claim is False and current["status"] == "expired"


@pytest.mark.asyncio
async def test_sweep_handles_more_stale_rows_than_one_batch(pending_db, owner_id, monkeypatch):
    monkeypatch.setattr(pending_actions, "_EXPIRY_SWEEP_BATCH", 2)
    ids = []
    for index in range(5):
        action = await _stage_email(owner_id, f"sweep-batch-{index}")
        await _past_expiry(pending_db, action["id"])
        ids.append(action["id"])

    async with pending_db() as session:
        assert await expire_stale_actions(session) == 5
        await session.commit()

    for action_id in ids:
        assert (await get_pending_action(action_id, owner_id))["status"] == "expired"


@pytest.mark.asyncio
async def test_retention_cleanup_reports_and_removes_swept_proposals_after_the_window(pending_db, owner_id):
    from server.services.retention import cleanup_retained_records

    stale = await _stage_email(owner_id, "sweep-retention")
    await _past_expiry(pending_db, stale["id"])
    now = datetime.now(timezone.utc)

    async with pending_db() as session:
        first = await cleanup_retained_records(session, now=now)
        await session.commit()
    assert first.expired_actions == 1 and first.pending_actions == 0  # expired now, kept for the window

    async with pending_db() as session:
        later = await cleanup_retained_records(session, now=now + timedelta(days=31))
        await session.commit()
    assert later.pending_actions == 1  # the normal retention rule now deletes it
    async with pending_db() as session:
        assert await session.get(PendingAction, stale["id"]) is None
