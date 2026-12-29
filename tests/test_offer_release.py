"""核对页面实际确认的版本和收件人，旧链接不能再披露薪资或推进入职。"""
from datetime import timedelta
from html import unescape
import re
import smtplib

import pytest
from sqlalchemy import select

from app.models import ApplicationStatus, AuditLog, FollowUpStatus, FollowUpTask, Notification, NotificationStatus, Offer, OfferStatus, OnboardingTask, utc_now
from app.ownership import account_scope
from app.services.offers import scan_offer_onboarding_reminders
from app.services.periodic import recover_inflight, run_followups
from tests.test_account_isolation import secure_env, upload
from tests.test_demo_contracts import delivery_fields, env, post, ready_offer


def test_manual_link_is_visible_even_when_another_offer_is_selected(env):
    client, headers, factory = env
    with factory() as db:
        manual, _ = ready_offer(db)
        pending, _ = ready_offer(db)
        emailed, _ = ready_offer(db)
    post(client, headers, f"/api/offers/{manual.id}/share", version=1)
    post(client, headers, f"/api/offers/{emailed.id}/send", **delivery_fields(emailed))
    labels = {manual.candidate_name: "链接已签发，待答复", pending.candidate_name: "已审批，待发放",
              emailed.candidate_name: "邮件已发送，待答复"}
    board = client.get("/").context["workbench"]
    cards = next(column["cards"] for column in board["columns"] if column["key"] == "offer")
    assert {card["candidate_name"]: card["status_label"] for card in cards} == labels
    for current in (manual, pending, emailed):
        html = client.get(f"/offers?offer_id={current.id}").text
        rows = re.findall(r"<tr[^>]*>(.*?)</tr>", html.split("</tbody>")[0], re.S)
        for name, label in labels.items():
            assert label in next(row for row in rows if name in row)
        assert f'<span class="status status-primary">{labels[current.candidate_name]}</span>' in html
    with factory() as db:
        assert db.get(Offer, manual.id).sent_at is None


def test_legacy_sent_offer_with_changed_recipient_no_longer_accepts_replies(env):
    client, headers, factory = env
    with factory() as db:
        offer, _ = ready_offer(db)
    link = post(client, headers, f"/api/offers/{offer.id}/send", **delivery_fields(offer))["offer_url"]
    with factory.begin() as db:
        db.get(Offer, offer.id).application.candidate.email = "changed@example.test"
    assert client.get(link).status_code == 404
    page = client.get(f"/offers?offer_id={offer.id}")
    assert page.context["offer_detail"]["reply_url"] is None and "候选人链接</a>" not in page.text
    assert "邮件已发送，链接失效" in page.text.split("</tbody>")[0]
    assert '<span class="status status-primary">邮件已发送，链接失效</span>' in page.text
    assert "邮件已发送，链接失效" in client.get("/").text


@pytest.mark.parametrize("outcome", ["accept", "decline", "expire", "return", "invalid_token"])
def test_inactive_manual_link_is_not_waiting_for_reply(env, outcome):
    client, headers, factory = env
    with factory() as db:
        offer, _ = ready_offer(db)
    base = f"/api/offers/{offer.id}"
    link = post(client, headers, base + "/share", version=1)["offer_url"]
    assert "链接已签发，待答复" in client.get("/offers").text
    if outcome in ("accept", "decline"):
        assert client.post(link + "/respond", data={"accepted": outcome == "accept"}).status_code == 200
    elif outcome == "return":
        post(client, headers, base + "/return", version=1, reason="核对条款")
    else:
        with factory.begin() as db:
            row = db.get(Offer, offer.id)
            if outcome == "expire":
                row.expires_at = utc_now() - timedelta(seconds=1)
            else:
                row.candidate_token = "other-token-without-issue-record"
    for url in ("/", "/offers"):
        assert "链接已签发，待答复" not in client.get(url).text


@pytest.fixture
def legacy_onboarding_reminders(env):
    client, headers, factory = env
    with factory() as db:
        offer, _ = ready_offer(db)
    url = post(client, headers, f"/api/offers/{offer.id}/share", version=1)["offer_url"]
    assert client.post(url + "/respond", data={"accepted": "true"}, follow_redirects=False).status_code == 303
    with factory.begin() as db:
        scan_offer_onboarding_reminders(db)
    return env


def test_legacy_onboarding_reminders_open_the_corresponding_task(legacy_onboarding_reminders):
    client, _, _ = legacy_onboarding_reminders
    table = unescape(client.get("/follow-ups").text.split("<tbody>")[1].split("</tbody>")[0])
    rows = re.findall(r'<tr>(.*?)</tr>', table, re.S)
    assert len(rows) == 4
    titles = set()
    for row in rows:
        href = re.search(r'href="(/onboarding[^"]+)"', row)[1]
        task, = client.get(href).context["tasks"]
        assert task.title in row
        titles.add(task.title)
    assert len(titles) == 4
    assert {item["reason"] for item in client.get("/api/follow-ups").json()} == titles


def test_same_second_onboarding_reminders_close_only_completed_tasks(legacy_onboarding_reminders):
    client, headers, factory = legacy_onboarding_reminders
    with factory.begin() as db:
        stamp = utc_now().strftime("%Y-%m-%d %H:%M:%S")
        db.connection().exec_driver_sql("UPDATE onboarding_tasks SET created_at=?", (stamp,))
        db.connection().exec_driver_sql("UPDATE follow_up_tasks SET created_at=? WHERE target_type='onboarding'", (stamp,))
    run_followups(factory)
    rows = client.get("/follow-ups").context["tasks"]
    assert len(rows) == 4
    assert all(row.FollowUpTask.status == FollowUpStatus.OPEN and row.application_id is None for row in rows)
    done = rows[0].FollowUpTask.target_id
    post(client, headers, f"/api/onboarding/{done}/complete")
    with factory() as db:
        query = select(FollowUpTask.target_id, FollowUpTask.status).filter_by(target_type="onboarding")
        states = dict(db.execute(query).all())
        assert states.pop(done) == FollowUpStatus.RESOLVED
        assert list(states.values()) == [FollowUpStatus.OPEN] * 3


@pytest.mark.parametrize("scenario", ["sent", "sent_seconds", "resubmitted"])
def test_legacy_offer_reminder_ends_when_stage_changes(env, scenario):
    client, headers, factory = env
    with factory() as db:
        offer, terms = ready_offer(db)
    path = f"/api/offers/{offer.id}"
    if scenario == "resubmitted":
        post(client, headers, path + "/send", **delivery_fields(offer))
    else:
        post(client, headers, path + "/terms", version=1, **terms)
    with factory.begin() as db:
        if scenario == "sent_seconds":
            stamp = utc_now().replace(microsecond=0)
            db.get(Offer, offer.id).created_at = stamp
            db.add(FollowUpTask(target_type="offer", target_id=offer.id, rule_code="offer_approval_pending",
                                window_key=f"offer_approval_pending:{offer.id}", created_at=stamp))
        else:
            scan_offer_onboarding_reminders(db)
    assert run_followups(factory) == 0
    with factory() as db:
        assert db.scalars(select(FollowUpTask.status)).one() == FollowUpStatus.OPEN
    if scenario == "resubmitted":
        post(client, headers, path + "/revoke", version=1)
        post(client, headers, path + "/terms", version=1, **terms)
        expected = "offer_approval_pending"
    else:
        post(client, headers, path + "/approve", version=2)
        post(client, headers, path + "/send", version=2, recipient=offer.candidate_email)
        expected = "offer_confirmation_pending"
    assert run_followups(factory, now=utc_now() + timedelta(hours=49)) == 1
    with factory() as db:
        active = select(FollowUpTask.rule_code).filter_by(status=FollowUpStatus.OPEN)
        assert db.scalars(active).all() == [expected]


def test_expired_offer_closes_pending_reminder(env):
    client, headers, factory = env
    with factory() as session:
        offer, terms = ready_offer(session)
    post(client, headers, f"/api/offers/{offer.id}/terms", version=1, **terms)
    with factory.begin() as session:
        scan_offer_onboarding_reminders(session)
        expiry = utc_now()
        current = session.get(Offer, offer.id)
        current.expires_at = expiry
        current.updated_at = current.application.status_changed_at = expiry - timedelta(hours=25)
    assert run_followups(factory, now=expiry - timedelta(seconds=1)) == 1
    assert run_followups(factory, now=expiry) == 0
    with factory.begin() as session:
        tasks = session.scalars(select(FollowUpTask)).all()
        assert {task.target_type for task in tasks} == {"application", "offer"}
        assert all(task.status == FollowUpStatus.RESOLVED for task in tasks)
        session.get(Offer, offer.id).status = OfferStatus.EXPIRED
    assert run_followups(factory, now=expiry + timedelta(days=1)) == 0


def test_review_warns_when_wecom_fails_without_undoing_decision(env, monkeypatch):
    client, headers, factory = env
    with factory() as session:
        offer, terms = ready_offer(session)
    monkeypatch.setattr("app.services.offers.send_wecom_notification", lambda _: {"ok": False})
    path = f"/api/offers/{offer.id}"
    submitted = post(client, headers, path + "/terms", version=1, **terms)
    returned = post(client, headers, path + "/return", version=2, reason="调整薪资")
    for result, action in [(submitted, "已提交审批"), (returned, "已退回修改")]:
        assert result["ok"] and result["warning"] and action in result["message"]
        assert "企业微信提醒发送失败" in result["message"]
    with factory() as session:
        assert session.get(Offer, offer.id).status == OfferStatus.DRAFT


@pytest.mark.parametrize("accepted", [True, False])
def test_offer_reply_and_retry_commit_before_wecom(secure_env, monkeypatch, accepted):
    a, b, ha, hb, factory, (owner, _) = secure_env
    other = upload(b, hb)
    with account_scope(owner), factory() as db:
        offer, _ = ready_offer(db)
    url = post(a, ha, f"/api/offers/{offer.id}/share", version=1)["offer_url"] + "/respond"
    attempts = []

    def send(_):
        with factory() as db:
            assert db.get(Offer, offer.id).status == (OfferStatus.ACCEPTED if accepted else OfferStatus.DECLINED)
            notice = db.scalars(select(Notification).filter_by(status=NotificationStatus.SENDING)).one()
            attempts.append(notice.id)
        # 在通知返回之前让另一位 HR 完成写入，不依赖机器速度判断锁是否被释放。
        path = f"/api/candidates/{other['candidate_id']}"
        version = b.get(path).json()["structured_data"]["revision"]
        post(b, hb, path + "/supplement", version=version, note=f"备注 {notice.id}")
        if len(attempts) == 1:
            return {"ok": False, "error": {"message": "调用超时"}}
        raise RuntimeError("模拟进程中断")

    monkeypatch.setattr("app.services.offers.send_wecom_notification", send)
    for _ in range(2):
        assert a.post(url, data={"accepted": str(accepted).lower()}, follow_redirects=False).status_code == 303
    retry = f"/api/notifications/{attempts[0]}/retry"
    with pytest.raises(RuntimeError, match="模拟进程中断"):
        a.post(retry, headers=ha)
    with factory.begin() as db:
        recover_inflight(db)
    result = post(a, ha, retry)
    assert result["status"] == "unknown" and attempts == [attempts[0], result["notification_id"]]
    with factory() as db:
        started, interrupted = db.scalars(select(AuditLog).filter_by(
            entity_type="notification", entity_id=attempts[1]).order_by(AuditLog.id))
        assert (started.actor, started.action, started.details) == (
            f"{owner}:owner-a", "notification.retry_started", {"previous_id": attempts[0]})
        assert (interrupted.actor, interrupted.action) == ("系统恢复", "notification.interrupted")
    post(a, ha, f"/api/notifications/{attempts[1]}/verify", delivered="true", note="群内核实")
    with factory() as db:
        assert db.get(Notification, attempts[1]).status == NotificationStatus.SENT
        assert db.get(Offer, offer.id).sent_at is None


def test_returned_version_and_stale_send_forms_cannot_release(env, monkeypatch):
    client, headers, factory = env
    with factory() as session:
        offer, terms = ready_offer(session)
    path = f"/api/offers/{offer.id}"
    page = client.get(f"/offers?offer_id={offer.id}").text
    forms = re.findall(rf'<form [^>]*action="{path}/send"[^>]*>(.*?)</form>', page, re.S)
    assert len(forms) == 2
    stale = {"version": "1", "recipient": offer.candidate_email}
    for form in forms:
        assert dict(re.findall(r'name="(\w+)" value="([^"]+)"', form)) == stale
        confirm = re.search(r'data-confirm="([^"]+)"', form)[1]
        assert all(x in confirm for x in (offer.candidate_name, offer.candidate_email, terms["salary"]))
    post(client, headers, path + "/terms", version=1, **dict(terms, salary="500 元/天"))
    post(client, headers, path + "/return", version=2, reason="复核")
    assert not run_followups(factory, now=utc_now() + timedelta(days=2))
    for action in ("approve", "share"):
        blocked = client.post(f"{path}/{action}", headers=headers, data={"version": 2})
        assert blocked.status_code in {409, 422}
    post(client, headers, path + "/terms", version=2, **dict(terms, salary="500 元/天"))
    post(client, headers, path + "/approve", version=3)
    sent = []
    monkeypatch.setattr(smtplib.SMTP_SSL, "send_message", lambda _, mail: sent.append(mail))
    for payload in ({}, stale, {"version": 3, "recipient": "other@example.test"}):
        assert client.post(path + "/send", headers=headers, data=payload).status_code == 422
    assert not sent
    for _ in range(2):
        assert post(client, headers, path + "/send", version=3, recipient=offer.candidate_email)["ok"]
    assert len(sent) == 1 and "500 元/天" in sent[0].get_content()


@pytest.mark.parametrize("original,channel", [("share", "share"), ("send", "send"), ("send", "share")])
def test_corrected_recipient_requires_new_review_and_new_link(env, original, channel):
    client, headers, factory = env
    with factory() as session:
        offer, terms = ready_offer(session)
        candidate_id = offer.application.candidate_id
    path = f"/api/offers/{offer.id}"
    page = client.get(f"/offers?offer_id={offer.id}").text
    form = page.split(f'action="{path}/terms"', 1)[1].split("</form>", 1)[0]
    previous = dict(re.findall(r'name="(\w+)"[^>]*value="([^"]*)"', form))
    first = post(client, headers, f"{path}/{original}", **delivery_fields(offer))
    old = first["offer_url"]
    assert terms["salary"] in client.get(old).text
    profile = f"/api/candidates/{candidate_id}/profile"
    changed = post(client, headers, profile, version=1, email="fixed@example.test")
    assert "撤销" in changed["message"]
    assert client.get(old).status_code == 404
    assert client.post(old + "/respond", data={"accepted": "true"}).status_code == 422
    assert client.post(path + "/share", headers=headers, data={"version": 1}).status_code == 409
    stale = client.post(path + "/terms", headers=headers, data=previous)
    assert stale.status_code == 409 and "刷新" in stale.text
    for partial in ({}, {"candidate_name": offer.candidate_name}, {"candidate_email": "fixed@example.test"}):
        missing = client.post(path + "/terms", headers=headers, data={**terms, **partial, "version": 1})
        assert missing.status_code == 409 and "核对收件人" in missing.text
    with factory() as session:
        draft = session.get(Offer, offer.id)
        assert draft.status == OfferStatus.DRAFT and draft.application.status == ApplicationStatus.OFFER_PENDING
        assert not session.scalar(select(OnboardingTask.id))
    post(client, headers, profile, version=2, name="更正后的姓名")
    post(client, headers, path + "/terms", version=1, candidate_name="更正后的姓名", candidate_email="fixed@example.test", **terms)
    post(client, headers, path + "/approve", version=2)
    with factory.begin() as session:
        recover_inflight(session)
        current = session.get(Offer, offer.id)
        assert current.status == OfferStatus.APPROVED and not current.candidate_token
        assert current.approvals[-1].snapshot["candidate_name"] == "更正后的姓名"
        assert current.approvals[1].snapshot["candidate_email"] == offer.candidate_email
    second = post(client, headers, f"{path}/{channel}", version=2, recipient="fixed@example.test")
    if channel == "send":
        with factory() as session:
            assert session.get(Notification, first["notification_id"]).recipient == offer.candidate_email
            mail = session.get(Notification, second["notification_id"])
            assert mail.recipient == "fixed@example.test" and "更正后的姓名" in mail.content
    new = second["offer_url"]
    assert client.get(old).status_code == 404 and "更正后的姓名" in client.get(new).text
    assert client.post(new + "/respond", data={"accepted": "true"}, follow_redirects=False).status_code == 303
    if channel == "share":
        late = client.post(path + "/send", headers=headers, data={"version": 2, "recipient": "fixed@example.test"})
        assert late.status_code == 422 and "未发送" in late.text


def test_recipient_changed_during_delivery_cannot_restore_link(env, monkeypatch):
    client, headers, factory = env
    with factory() as session:
        offer, _ = ready_offer(session)
        candidate_id = offer.application.candidate_id
    path = f"/api/offers/{offer.id}"
    old = post(client, headers, path + "/share", version=1)["offer_url"]

    def deliver(self, message):
        post(client, headers, f"/api/candidates/{candidate_id}/profile", version=1, email="new@example.test")
        return {}

    monkeypatch.setattr(smtplib.SMTP_SSL, "send_message", deliver)
    sent = client.post(path + "/send", headers=headers, data=delivery_fields(offer))
    assert sent.status_code == 409 and "核实" in sent.text
    assert client.get(old).status_code == 404
