"""预约邮件与群通知必须按同一次发送事实防重。"""
from html import unescape
import re

import httpx
import pytest
from sqlalchemy import select

from app import main
from app.models import AuditLog, Notification, NotificationStatus
from app.services.periodic import recover_inflight
from tests.test_tencent_meeting_booking import env, invite


def invite_form(client, path):
    html = client.get("/interviews?recruitment_type=all").text
    form = re.search(rf'<form [^>]*action="{path}"[^>]*>(.*?)</form>', html, re.S)[1]
    fields = dict(re.findall(r'name="([^"]+)" value="([^"]*)"', form))
    assert fields["recipient"] in re.search(r'data-confirm="([^"]+)"', form)[1]
    return {name: unescape(value) for name, value in fields.items()}


@pytest.mark.parametrize("phase", ["send_email_notification", "notify_internal"])
def test_invite_cannot_recreate_private_data_after_purge(env, monkeypatch, phase):
    client, headers, factory = env
    record, booking = invite(env)
    send = getattr(main, phase)
    deleted = []
    def purge():
        response = client.post(f"/api/candidates/{record.candidate_id}/delete", headers=headers, data={"confirm": "DELETE"})
        deleted.append(response.status_code)
    def purge_after_delivery(*args, **kwargs):
        result = send(*args, **kwargs)
        purge()
        return result
    def announce(message):
        purge()  # 群通知仍在发送时不能清除，发送结束后可重试。
        return {"ok": True}
    monkeypatch.setattr(main, phase, purge_after_delivery)
    monkeypatch.setattr("app.services.offers.send_wecom_notification", announce)
    url = f"/api/interviews/{booking['interview_id']}/send-invite"
    response = client.post(url, headers=headers, data=invite_form(client, url))
    assert response.status_code == (409 if phase == "send_email_notification" else 200)
    assert deleted == ([200] if phase == "send_email_notification" else [409, 200])
    with factory() as db:
        assert db.scalar(select(Notification)) is None
        assert not any(log.after_data for log in db.scalars(select(AuditLog).where(AuditLog.action == "interview.invite_sent")))
    invite(env)
    assert client.post(url, headers=headers).status_code == 404


@pytest.mark.parametrize(("setting", "value"), [("MEETING_PROVIDER", "disabled"), ("TENCENT_MEETING_TOKEN", "")])
def test_invite_requires_configured_meeting(env, monkeypatch, setting, value):
    client, headers, factory = env
    _, booking = invite(env)
    path = f"/api/interviews/{booking['interview_id']}/send-invite"
    data = invite_form(client, path)
    with monkeypatch.context() as missing:
        missing.setenv(setting, value)
        response = client.post(path, headers=headers, data=data)
        assert response.status_code == 409 and "会议" in response.json()["detail"]
    with factory() as session:
        assert session.scalar(select(Notification.id)) is None
    sent = client.post(path, headers=headers, data=data).json()
    assert sent["status"] == "sent"
    assert client.post(path, headers=headers, data=data).json()["notification_id"] == sent["notification_id"]


@pytest.mark.parametrize("interrupted", [False, True])
def test_repeated_invite_emits_one_group_notification(env, monkeypatch, interrupted):
    calls = []
    monkeypatch.setenv('WECOM_WEBHOOK_URL', 'https://wecom.example.test/synthetic')
    def send(url, **kw):
        calls.append(kw['json'])
        return httpx.Response(200, json={'errcode': 0}, request=httpx.Request('POST', url))
    monkeypatch.setattr('app.adapters.notifications.httpx.post', send)
    _, booking = invite(env)
    url = f"/api/interviews/{booking['interview_id']}/send-invite"
    data = invite_form(env[0], url)
    if interrupted:
        send = main.send_email_notification
        def interrupt(*args, **kwargs):
            assert send(*args, **kwargs).status == NotificationStatus.SENT
            raise RuntimeError("邮件已送达，审计未提交")
        with monkeypatch.context() as patch:
            patch.setattr(main, "send_email_notification", interrupt)
            with pytest.raises(RuntimeError, match="审计未提交"):
                env[0].post(url, headers=env[1], data=data)
        with env[2].begin() as session:
            recover_inflight(session)
    first = env[0].post(url, headers=env[1], data=data)
    second = env[0].post(url, headers=env[1], data=data)
    assert first.status_code == second.status_code == 200
    assert first.json()['notification_id'] == second.json()['notification_id']
    assert len(calls) == 1
    with env[2]() as session:
        rows = list(session.scalars(select(Notification)))
        assert len(rows) == 2
        assert session.scalars(select(AuditLog.id).where(AuditLog.action == "interview.invite_sent")).one()
        mail = next(n for n in rows if n.channel == 'email')
        assert 'Mock 腾讯会议' not in mail.content


def test_failed_email_never_announces_sent_in_group(env, monkeypatch):
    import smtplib
    monkeypatch.setenv('SMTP_HOST', 'smtp.example.test')
    monkeypatch.setenv('SMTP_SSL', 'true')
    def refuse(*args, **kwargs): raise smtplib.SMTPConnectError(421, 'synthetic refusal')
    monkeypatch.setattr('app.services.offers.smtplib.SMTP_SSL', refuse)
    monkeypatch.setattr('app.services.offers.send_wecom_notification', lambda *a, **k: pytest.fail('邮件失败不能通知已发送'))
    _, booking = invite(env)
    path = f"/api/interviews/{booking['interview_id']}/send-invite"
    result = env[0].post(path, headers=env[1], data=invite_form(env[0], path))
    assert result.status_code == 200 and result.json()['status'] == 'failed'
    with env[2]() as session:
        assert not session.scalar(select(Notification.id).where(Notification.channel == 'wecom'))


def test_interrupted_group_send_keeps_claim_and_does_not_repeat(env, monkeypatch):
    from app.services.offers import notify_internal
    from tests.test_demo_contracts import application
    def interrupt(*args, **kwargs): raise KeyboardInterrupt()
    monkeypatch.setattr('app.services.offers.send_wecom_notification', interrupt)
    with env[2]() as session:
        rec = application(session)
        with pytest.raises(KeyboardInterrupt):
            notify_internal(session, title='虚构通知', content='测试', target_type='application', target_id=rec.id, dedupe_template='test-invite')
    with env[2]() as session:
        recover_inflight(session); session.commit()
        result = notify_internal(session, title='虚构通知', content='测试', target_type='application', target_id=rec.id, dedupe_template='test-invite')
        assert result.status == NotificationStatus.UNKNOWN
        assert len(list(session.scalars(select(Notification)))) == 1

def test_missing_wecom_is_recorded_without_blocking_source_action(env):
    from app.services.offers import notify_internal
    _, _, factory = env
    with factory() as session:
        notification = notify_internal(session, title="流程提醒", content="请核实", dedupe_template="unit_notice")
        assert notification.status.value == "failed"
        assert "Webhook 未配置" in notification.error_message
