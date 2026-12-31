"""通知角标只统计待办，发送历史仍能逐次核对。"""
from html import unescape
import re
import smtplib

import pytest
from sqlalchemy import select

from app.models import ApplicationStatus, Notification, NotificationStatus
from app.services.offers import beijing_time
from tests.test_account_isolation import secure_env
from tests.test_demo_contracts import application, delivery_fields, env, post, ready_offer, resource
from tests.test_interview_invite_notifications import invite, invite_form


def check_badges(client, expected):
    html = client.get("/").text
    badge = re.search(r'通知与同步</span>\s*<span class="nav-badge">(\d+)</span>', html)
    bell = re.search(r'<span class="notification-count">(\d+)</span>', html)
    assert [int(m[1]) if m else 0 for m in (badge, bell)] == [expected, expected]


def test_unknown_exam_delivery_can_be_verified_without_sending_twice(env, monkeypatch):
    client, headers, factory = env
    deliveries = []

    def disconnect(self, message):
        deliveries.append(message)
        raise TimeoutError("连接在接收正文后中断")

    monkeypatch.setattr(smtplib.SMTP_SSL, "send_message", disconnect)
    with factory() as db:
        record = application(db, ApplicationStatus.ASSESSMENT_PENDING)
        paper = resource(db)
    path = f"/api/applications/{record.id}/exams/send"
    params = {"resource_id": paper.id, "candidate_revision": 1}
    first = post(client, headers, path, **params)
    assert first["status"] == "unknown" and not first["ok"]
    check_badges(client, 1)
    pending = client.get("/notifications?status=unknown")
    verify = f'/api/notifications/{first["notification_id"]}/verify'
    assert 'value="unknown" selected>送达待核实' in pending.text and verify in pending.text
    assert verify not in client.get("/notifications?status=failed").text
    history = client.get("/exams").text.split("发放历史", 1)[1]
    assert "送达待核实" in history and "· unknown" not in history
    assert post(client, headers, path, **params)["status"] == "unknown"
    post(client, headers, verify, delivered="true", note="收件人已确认收到")
    check_badges(client, 0)
    assert verify not in client.get("/notifications?status=unknown").text
    replay = post(client, headers, path, **params)
    assert replay["ok"] and replay["notification_id"] == first["notification_id"]
    with factory() as db:
        sent = db.scalars(select(Notification)).one()
        stamp = f"{beijing_time(sent.created_at):%Y-%m-%d %H:%M:%S}"
    assert len(deliveries) == 1
    assert stamp in replay["message"] and "上次发送时间" in replay["message"]
    preview = client.get(f"/exams?application_id={record.id}&resource_id={paper.id}").text
    assert "此前已发" in preview and stamp in preview.split("发放历史", 1)[1]


@pytest.mark.parametrize("kind", ["written", "interview", "offer"])
def test_repeated_failures_count_once_then_only_remain_in_history(env, monkeypatch, kind):
    client, headers, factory = env
    attempts = []

    def deliver(self, message):
        attempts.append(message)
        if len(attempts) <= 2:
            raise smtplib.SMTPDataError(550, b"refused")
        return {}

    monkeypatch.setattr(smtplib.SMTP_SSL, "send_message", deliver)
    monkeypatch.setattr("app.services.offers.send_wecom_notification", lambda message: {"ok": True})
    if kind == "interview":
        _, booking = invite(env)
        path = f"/api/interviews/{booking['interview_id']}/send-invite"
        params = invite_form(client, path)
    elif kind == "offer":
        with factory() as db:
            offer, _ = ready_offer(db)
        path, params = f"/api/offers/{offer.id}/send", delivery_fields(offer)
    else:
        with factory() as db:
            record = application(db, ApplicationStatus.WRITTEN_PENDING)
            paper = resource(db, kind)
        path = f"/api/applications/{record.id}/exams/send"
        params = {"resource_id": paper.id, "candidate_revision": 1}
    for _ in range(2):
        assert not post(client, headers, path, **params)["ok"]
        check_badges(client, 1)
    sent = post(client, headers, path, **params)
    assert sent["ok"]
    check_badges(client, 0)
    replay = post(client, headers, path, **params)
    assert replay["notification_id"] == sent["notification_id"] and len(attempts) == 3
    assert "上次发送时间" in replay["message"]
    assert client.get("/notifications?status=failed").text.count("SMTP SMTPDataError") == 2
    assert "SMTP SMTPDataError" not in client.get("/notifications?status=sent").text


def test_mail_versions_and_unrelated_group_messages_are_independent(secure_env):
    a, b, _, _, factory, (aid, bid) = secure_env
    with factory.begin() as db:
        def add(status, channel="email", version="v1", owner=aid):
            db.add(Notification(channel=channel, status=status, owner_user_id=owner, content="虚构消息",
                                target_type="offer", target_id=1, template=version))

        add(NotificationStatus.FAILED)
        add(NotificationStatus.SENT, owner=bid)
        add(NotificationStatus.MOCKED)
        add(NotificationStatus.FAILED, version="v2")
        add(NotificationStatus.SENT, version="v2")  # 旧邮件可能没有重试关联字段。
        add(NotificationStatus.FAILED, channel="wecom")
        add(NotificationStatus.SENT, channel="wecom")
    check_badges(a, 2)
    check_badges(b, 0)


def test_internal_retry_supersedes_only_its_parent(env, monkeypatch):
    client, headers, factory = env
    with factory.begin() as db:
        first, second = [Notification(channel="wecom", status=NotificationStatus.FAILED, content="同一对象的不同提醒",
                                      template="internal_status", target_type="application", target_id=1) for _ in range(2)]
        db.add_all([first, second])
    monkeypatch.setattr("app.services.offers.send_wecom_notification", lambda message: {"ok": True})
    retry = f"/api/notifications/{first.id}/retry"
    sent = post(client, headers, retry)
    replay = post(client, headers, retry)
    assert replay["notification_id"] == sent["notification_id"] and "本次没有重复发送" in replay["message"]
    check_badges(client, 1)
    post(client, headers, f"/api/notifications/{second.id}/retry")
    check_badges(client, 0)


def test_status_filter_includes_older_pages_and_keeps_owner_scope(secure_env):
    a, b, _, _, factory, (aid, bid) = secure_env
    with factory.begin() as db:
        db.add_all(Notification(channel="email", status=NotificationStatus.UNKNOWN, owner_user_id=aid,
                                content=f"核对事项-{i:03}") for i in range(201))
        db.add_all(Notification(channel="email", status=NotificationStatus.SENT, owner_user_id=aid,
                                content="后续已发送") for _ in range(200))
        db.add(Notification(channel="email", status=NotificationStatus.UNKNOWN, owner_user_id=bid,
                            content="其他账号的待核实邮件"))
    check_badges(a, 201)
    check_badges(b, 1)
    page = a.get("/notifications?status=unknown").text
    assert "核对事项-200" in page and "后续已发送" not in page and "其他账号" not in page
    older = unescape(re.search(r'href="([^"]+)">更早的通知</a>', page)[1])
    assert "status=unknown" in older and "核对事项-000" in a.get(older).text
    assert b.get(older).status_code == 404
