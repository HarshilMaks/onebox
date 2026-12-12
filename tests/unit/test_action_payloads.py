from __future__ import annotations

import pytest

from server.action_payloads import canonicalize_action_payload


def _email(**overrides):
    payload = {
        "sender_email": "me@example.test",
        "recipient_email": "you@example.test",
        "subject": "Hello",
        "email_body": "Body",
    }
    payload.update(overrides)
    return payload


def _reply(**overrides):
    payload = {
        "sender_email": "me@example.test",
        "recipient_email": "you@example.test",
        "original_message_id": "abc123",
        "thread_id": "thread1",
        "original_rfc_message_id": "<id@example.test>",
        "original_subject": "Hello",
        "reply_message": "Thanks",
    }
    payload.update(overrides)
    return payload


@pytest.mark.parametrize("subject", ["one\ntwo", "one\rtwo", "one\r\nBcc: attacker@example.test"])
def test_email_subject_rejects_line_breaks(subject):
    with pytest.raises(ValueError, match="single line"):
        canonicalize_action_payload("send_email", _email(subject=subject))


@pytest.mark.parametrize("subject", ["one\ntwo", "one\rtwo", "one\r\nBcc: attacker@example.test"])
def test_reply_subject_rejects_line_breaks(subject):
    with pytest.raises(ValueError, match="single line"):
        canonicalize_action_payload("send_reply", _reply(original_subject=subject))


def test_subject_may_end_in_whitespace_and_bodies_may_span_lines():
    email = canonicalize_action_payload("send_email", _email(subject="Hello\n", email_body="first\nsecond"))
    reply = canonicalize_action_payload("send_reply", _reply(original_subject="Hello\r\n", reply_message="a\nb"))

    assert email["subject"] == "Hello"
    assert email["email_body"] == "first\nsecond"
    assert reply["original_subject"] == "Hello"
    assert reply["reply_message"] == "a\nb"
