"""发送预约邮件时，确认框、实际收件人和通知记录必须一致。"""
import smtplib

import pytest
from sqlalchemy import select

from app.models import AuditLog, Candidate, Interview, Notification
from tests.test_demo_contracts import post
from tests.test_interview_invite_notifications import env, invite, invite_form


@pytest.mark.parametrize("outcome", ["failed", "sent", "unknown"])
def test_corrected_invite_uses_new_link_and_recipient_once(env, monkeypatch, outcome):
    client, headers, factory = env
    record, booking = invite(env)
    ident = booking["interview_id"]
    path = f"/api/interviews/{ident}/send-invite"
    old = invite_form(client, path)
    attempts = []

    def deliver(self, message):
        attempts.append(str(message["To"]))
        if len(attempts) == 1:
            if outcome == "failed":
                raise smtplib.SMTPRecipientsRefused({attempts[0]: (550, b"refused")})
            if outcome == "unknown":
                raise TimeoutError()
        return {}

    monkeypatch.setattr(smtplib.SMTP_SSL, "send_message", deliver)
    first = post(client, headers, path, **old)
    assert first["status"] == outcome
    with factory() as session:
        expires = session.get(Interview, ident).booking_token_expires_at
    email = "updated@example.test"
    post(client, headers, f"/api/candidates/{record.candidate_id}/profile", version=1, email=email)
    assert client.get(booking["booking_url"]).status_code == 404
    assert client.post(booking["booking_url"] + "/confirm", data={"slot_id": booking["slots"][0]["id"]}).status_code == 404
    current = invite_form(client, path)
    assert current["recipient"] == email and current["booking_token"] != old["booking_token"]
    for stale in ({}, old, {**current, "recipient": old["recipient"]}, {**old, "recipient": email}):
        assert client.post(path, headers=headers, data=stale).status_code == 409
    if outcome == "unknown":
        blocked = client.post(path, headers=headers, data=current)
        assert blocked.status_code == 409 and "核实" in blocked.text
        post(client, headers, f"/api/notifications/{first['notification_id']}/verify", delivered="false", note="未送达")
    assert attempts == [old["recipient"]]
    sent = post(client, headers, path, **current)
    assert sent["status"] == "sent" and sent["notification_id"] != first["notification_id"]
    assert post(client, headers, path, **current)["notification_id"] == sent["notification_id"]
    assert attempts == [old["recipient"], email]
    with factory() as session:
        assert session.get(Interview, ident).booking_token_expires_at == expires
        assert session.get(Notification, first["notification_id"]).recipient == old["recipient"]
        mail = session.get(Notification, sent["notification_id"])
        assert mail.recipient == email and sent["booking_url"] in mail.content and "retry_of" not in mail.provider_response
        log = session.scalar(select(AuditLog).where(AuditLog.action == "interview.invite_sent").order_by(AuditLog.id.desc()))
        assert log.after_data["email"] == "up***@example.test" and log.after_data["notification_id"] == mail.id


def test_legacy_recipient_mismatch_requires_confirmation(env):
    client, headers, factory = env
    record, booking = invite(env)
    path = f"/api/interviews/{booking['interview_id']}/send-invite"
    post(client, headers, path, **invite_form(client, path))
    with factory.begin() as session:
        session.get(Candidate, record.candidate_id).email = "legacy@example.test"
    blocked = client.post(path, headers=headers, data=invite_form(client, path))
    assert blocked.status_code == 409 and "作废" in blocked.text
    assert client.get(booking["booking_url"]).status_code == 404
    fresh = post(client, headers, path, **invite_form(client, path))
    with factory() as session:
        assert session.get(Notification, fresh["notification_id"]).recipient == "legacy@example.test"
