"""验证不连接模型、会议和邮箱时，HR 可按真实状态完成人工招聘。"""
import smtplib
from datetime import timedelta
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select

from app.models import (Application, ApplicationStatus, AuditLog, Evaluation, FollowUpStatus, FollowUpTask, Notification,
                        NotificationStatus, Offer, OfferStatus, OnboardingTask, utc_now)
from app.services import offers, periodic
from app.services.workflow import get_or_create_job_version
from tests.test_demo_contracts import delivery_fields, application, early_feedback, env, post, ready_offer


def upload(client, headers, **params):
    raw = "姓名：林小雨\n手机：13900001111\n邮箱：lin@example.test\n技能：Python"
    response = client.post("/api/import/files", headers=headers, data=params,
                           files={"files": ("简历.txt", raw.encode(), "text/plain")})
    return f"/api/import/tasks/{response.json()['task']['id']}"


def test_selected_job_uses_current_version_and_preserves_edits(env):
    client, headers, factory = env
    fields = dict(platform="file", source_job_id="qa", title="测试工程师", owner="王老师", recruitment_type="autumn")
    with factory.begin() as session:
        job, _, _ = get_or_create_job_version(session, {**fields, "jd_raw": "要求 SQL"})
    path = upload(client, headers, job_id=job.id, job_title="错岗", owner="错人", jd_text="错版")
    first = post(client, headers, path + "/parse")["task"]
    assert (first["job_title"], first["owner"], first["preview"]["job"]["raw_jd"]) == ("测试工程师", "王老师", "要求 SQL")
    post(client, headers, path + "/supplement", version=1, skills="Python,SQL")
    with factory.begin() as session:
        get_or_create_job_version(session, {**fields, "jd_raw": "要求 Python"})
    assert client.post(path + "/confirm", headers=headers, data={"version": 2}).status_code == 422
    preview = post(client, headers, path + "/parse")["task"]["preview"]
    assert preview["job"]["raw_jd"] == "要求 Python" and preview["candidate"]["skills"] == ["Python", "SQL"]
    confirmed = post(client, headers, path + "/confirm", version=preview["revision"])
    aid = confirmed["application_id"]
    assert client.get(path).json()["candidate_id"] == confirmed["candidate_id"]
    assert f"application_id={aid}" in confirmed["candidate_url"]
    decision = f"/api/applications/{aid}/decision"
    for values in [dict(status="assessment_pending"), dict(manual=True, status="assessment_pending", reason=" "),
                   dict(manual=True, status="interview_pending", reason="禁止跨阶段")]:
        assert client.post(decision, headers=headers, data=values).status_code == 409
    assert post(client, headers, decision, manual=True, status="assessment_pending", reason="项目符合要求")["status"] == "assessment_pending"


def test_manual_hiring_from_resume_to_joining(env, monkeypatch):
    client, headers, factory = env
    monkeypatch.setenv("LLM_PROVIDER", "disabled")
    monkeypatch.setenv("MEETING_PROVIDER", "disabled")
    monkeypatch.setenv("SMTP_HOST", "")
    path = upload(client, headers, recruitment_type="internship", job_title="开发实习生", jd_text="Python")
    post(client, headers, path + "/parse")
    confirmed = post(client, headers, path + "/confirm", version=1)
    aid = confirmed["application_id"]
    base = f"/api/applications/{aid}"
    assert "提交人工初筛" in client.get(confirmed["candidate_url"]).text
    assert client.post(base + "/evaluate", headers=headers).status_code == 502
    decision = dict(manual=True, status="interview_pending", reason="已核对项目经历")
    assert post(client, headers, base + "/decision", **decision)["status"] == "interview_pending"
    assert client.post(base + "/decision", headers=headers, data=decision).status_code == 409
    booking = post(client, headers, base + "/schedule", meeting_mode="onsite", location="一楼大厅", interviewer="王老师")
    assert client.post(booking["booking_url"] + "/confirm", data={"slot_id": booking["slots"][0]["id"]}).status_code == 200
    feedback = post(client, headers, f"/api/interviews/{booking['interview_id']}/feedback",
                    result="通过", comment="核对项目", next_action="offer", **early_feedback())
    oid = feedback["offer_id"]
    url = f"/api/offers/{oid}"
    assert client.post(url + "/share", headers=headers, data={"version": 0}).status_code == 409
    today = utc_now().astimezone(ZoneInfo("Asia/Shanghai")).date()
    expiry = (today + timedelta(days=3)).isoformat() + "T12:30"
    post(client, headers, url + "/terms", version=0, company_name="示例", job_title="开发实习生",
         salary="300 元/天", subsidy="无", office_location="办公区", report_location="一楼大厅",
         report_time=today.isoformat(), expires_local=expiry)
    post(client, headers, url + "/approve", version=1)
    public = post(client, headers, url + "/share", version=1)["offer_url"]
    assert post(client, headers, url + "/share", version=1)["offer_url"] == public
    assert "12:30（北京时间）" in client.get(public).text
    with factory() as session:
        assert session.scalar(select(Evaluation)) is None
        assert session.scalar(select(Notification).where(Notification.channel == "email")) is None
        assert session.get(Offer, oid).sent_at is None
        log = session.scalars(select(AuditLog).where(AuditLog.action == "offer.link_issued")).one()
        assert "demo-hr" in log.actor and public.split("/")[-1] not in str(log.after_data)
        assert session.get(Application, aid).status.value == "offer_pending"
    assert client.post(public + "/respond", data={"accepted": "true"}).status_code == 200
    post(client, headers, base + "/onboarding", action="update", version=0, expected_date=today, location="一楼大厅")
    confirm = dict(action="join", version=1, actual_date=today, note="现场核实")
    assert client.post(base + "/onboarding", headers=headers, data=confirm).status_code == 409
    with factory() as session:
        tasks = session.scalars(select(OnboardingTask.id).where(OnboardingTask.application_id == aid)).all()
    assert len(tasks) == 4
    for task in tasks:
        post(client, headers, f"/api/onboarding/{task}/complete")
    assert post(client, headers, base + "/onboarding", **confirm)["status"] == "joined"


def test_offer_link_does_not_survive_changes_or_bypass_approval(env):
    client, headers, factory = env
    with factory() as session:
        offer, values = ready_offer(session)
    url = f"/api/offers/{offer.id}"
    original = post(client, headers, url + "/share", version=1)["offer_url"]
    post(client, headers, url + "/terms", version=1, **{**values, "salary": "350 元/天"})
    assert client.get(original).status_code == 404
    assert client.post(url + "/share", headers=headers, data={"version": 2}).status_code == 409
    post(client, headers, url + "/approve", version=2)
    assert client.post(url + "/share", headers=headers, data={"version": 1}).status_code == 409
    assert post(client, headers, url + "/share", version=2)["offer_url"] != original


def test_returned_link_stays_invalid_after_reapproval_and_email(env):
    client, headers, factory = env
    with factory() as session:
        offer, values = ready_offer(session)
    url = f"/api/offers/{offer.id}"
    link = post(client, headers, url + "/share", version=1)["offer_url"]
    assert client.post(link + "/respond", data={"accepted": "typo"}).status_code == 422
    post(client, headers, url + "/return", version=1, reason="收回转交链接")
    assert client.post(url + "/approve", headers=headers, data={"version": 1}).status_code == 422
    post(client, headers, url + "/terms", version=1, **values)
    post(client, headers, url + "/approve", version=2)
    post(client, headers, url + "/send", version=2, recipient=offer.candidate_email)
    old = client.get(link, headers={"Accept": "text/html"})
    assert old.status_code == 404 and "请重新打开最新的链接" in old.text
    assert old.headers["cache-control"] == "no-store" and old.headers["referrer-policy"] == "no-referrer"
    assert client.post(link + "/respond", data={"accepted": "true"}).status_code == 422
    with factory() as session:
        record = session.get(Offer, offer.id)
        assert record.status == OfferStatus.SENT and not link.endswith(record.candidate_token)


def test_unknown_email_delivery_blocks_offer_link(env):
    client, headers, factory = env
    with factory() as session:
        record, _ = ready_offer(session)
        record = offers.send_offer(session, record.id, **delivery_fields(record))
        session.commit()
        notification = session.scalar(select(Notification).filter_by(target_type="offer", channel="email"))
        notification.status = NotificationStatus.UNKNOWN
        record.status = OfferStatus.APPROVED
        record.application.status = ApplicationStatus.OFFER_PENDING
        session.commit()
    assert client.get(f"/offer/{record.candidate_token}").status_code == 404
    response = client.post(f"/api/offers/{record.id}/share", headers=headers, data={"version": 1})
    assert response.status_code == 409 and "核实邮件" in response.json()["detail"]


def test_manual_review_can_pause_then_continue_internship(env):
    client, headers, _ = env
    path = upload(client, headers, recruitment_type="internship", job_title="测试实习生")
    post(client, headers, path + "/parse")
    aid = post(client, headers, path + "/confirm", version=1)["application_id"]
    decision = f"/api/applications/{aid}/decision"
    assert post(client, headers, decision, manual=True, status="on_hold", reason="待补充项目")["status"] == "on_hold"
    assert post(client, headers, decision, status="interview_pending", reason="已核对项目")["status"] == "interview_pending"


@pytest.mark.parametrize("reapprove", [False, True])
def test_offer_retry_uses_current_link_and_preserves_failed_attempt(env, monkeypatch, reapprove):
    client, headers, factory = env
    with factory() as session:
        offer, values = ready_offer(session)
    path = f"/api/offers/{offer.id}"
    links = []

    def send(_smtp, message):
        links.append(message.get_content().split("请打开确认链接：")[-1].strip())
        if len(links) == 1:
            raise smtplib.SMTPDataError(550, b"refused")
        return {}

    monkeypatch.setattr(smtplib.SMTP_SSL, "send_message", send)
    failed = post(client, headers, path + "/send", **delivery_fields(offer))
    assert not failed["ok"]
    if reapprove:
        post(client, headers, path + "/return", version=1, reason="重新核对")
        post(client, headers, path + "/terms", version=1, **values)
        post(client, headers, path + "/approve", version=2)
    else:
        post(client, headers, path + "/share", version=1)
    sent = post(client, headers, path + "/send", version=2 if reapprove else 1, recipient=offer.candidate_email)
    assert len(links) == 2 and client.get(links[0]).status_code == 404
    assert links[1] == sent["offer_url"] and "接受 Offer" in client.get(links[1]).text
    with factory() as session:
        latest = session.get(Notification, sent["notification_id"])
        previous = session.get(Notification, failed["notification_id"])
        if not reapprove:
            assert latest.provider_response["retry_of"] == previous.id
        assert previous.status == NotificationStatus.FAILED and links[0] in previous.content
        assert latest.status == NotificationStatus.SENT and links[1] in latest.content


def test_issued_link_does_not_imply_delivery_or_need_approval(env):
    client, headers, factory = env
    with factory() as session:
        offer, _ = ready_offer(session)
    post(client, headers, f"/api/offers/{offer.id}/share", version=1)
    periodic.run_followups(factory, now=utc_now() + timedelta(hours=49))
    with factory() as session:
        rules = session.scalars(select(FollowUpTask.rule_code).filter_by(
            target_type="application", target_id=offer.application_id, status=FollowUpStatus.OPEN)).all()
        assert rules == ["offer_release_pending"]
        assert session.get(Offer, offer.id).sent_at is None


@pytest.mark.parametrize("issue", [False, True])
def test_expired_approval_only_allows_correction(env, monkeypatch, issue):
    client, headers, factory = env
    with factory() as session:
        offer, terms = ready_offer(session)
    path = f"/api/offers/{offer.id}"
    if issue:
        link = post(client, headers, path + "/share", version=1)["offer_url"]
    later = utc_now() + timedelta(days=4)
    monkeypatch.setattr(offers, "utc_now", lambda: later)
    if issue:
        assert "已过期" in client.get(link).text
    page = client.get(f"/offers?offer_id={offer.id}").text
    assert '<span class="status status-primary">已过期</span>' in page
    assert all(f'action="{path}/{action}"' not in page for action in ("send", "share", "approve"))
    assert client.post(path + "/share", headers=headers, data={"version": 1}).status_code == 409
    terms["expires_at"] = (later + timedelta(days=1)).isoformat()
    ident, version = offer.id, 1
    if issue:
        create = f"/api/applications/{offer.application_id}/offer"
        assert f'action="{create}"' in page and f'action="{path}/terms"' not in page
        ident, version = post(client, headers, create)["offer_id"], 0
        assert ident != offer.id and "接受 Offer" not in client.get(link).text
        path = f"/api/offers/{ident}"
    else:
        assert "更新有效期" in page and f'action="{path}/terms"' in page
    post(client, headers, path + "/terms", version=version, **terms)
    post(client, headers, path + "/approve", version=version + 1)
    assert "生成转交链接" in client.get(f"/offers?offer_id={ident}").text


def test_manual_screening_requires_a_confirmed_import_even_for_reused_applications(env, monkeypatch):
    client, headers, factory = env
    monkeypatch.setenv("LLM_PROVIDER", "disabled")
    with factory() as session:
        old = application(session, ApplicationStatus.CAPTURED)
        person = old.candidate
        text = f"姓名：{person.name}\n手机：{person.phone}\n邮箱：{person.email}"
        old.extra_data = {"import_task_id": 999}
        session.commit()
    decision = f"/api/applications/{old.id}/decision"
    values = {"manual": True, "status": "on_hold", "reason": "核对项目"}
    detail = f"/candidates/{old.candidate_id}"
    assert "提交人工初筛" not in client.get(detail).text
    assert client.post(decision, headers=headers, data=values).status_code == 409
    result = client.post("/api/import/files", headers=headers, data={"job_id": old.job_id},
                         files={"files": ("resume.txt", text.encode(), "text/plain")})
    path = f"/api/import/tasks/{result.json()['task']['id']}"
    post(client, headers, path + "/parse")
    assert post(client, headers, path + "/confirm", version=1)["application_id"] == old.id
    for url in (detail, f"/evaluations?application_id={old.id}"):
        assert "提交人工初筛" in client.get(url).text
    assert post(client, headers, decision, **values)["status"] == "on_hold"
    assert "提交人工初筛" not in client.get(detail).text


def test_offline_signature_is_a_separate_reversible_hr_record(env):
    client, headers, factory = env
    with factory() as session:
        offer, _ = ready_offer(session)
    page = f"/offers?offer_id={offer.id}"
    endpoint = f"/api/applications/{offer.application_id}/onboarding"
    sign = {"action": "sign", "offer_id": offer.id, "version": 0}
    assert client.post(endpoint, headers=headers, data=sign).status_code == 409
    link = post(client, headers, f"/api/offers/{offer.id}/share", version=1)["offer_url"]
    assert "记录你的答复" in client.get(link).text and "视为已签署" not in client.get(link).text
    assert client.post(link + "/respond", data={"accepted": "true"}).status_code == 200
    assert "登记已线下签署" in client.get(page).text
    assert client.post(endpoint, headers=headers, data={**sign, "offer_id": offer.id + 1}).status_code == 409
    assert post(client, headers, endpoint, **sign)["status"] == "onboarding"
    assert client.post(endpoint, headers=headers, data=sign).status_code == 409
    assert "撤销签署登记" in client.get(page).text
    assert "线下签署 · 已签署" in client.get("/onboarding").text
    assert "线下签署" not in client.get(link).text
    post(client, headers, endpoint, action="unsign", version=1, offer_id=offer.id)
    assert "线下签署 · 未登记" in client.get("/onboarding").text
    with factory() as session:
        assert session.get(Offer, offer.id).status == OfferStatus.ACCEPTED
        audit = session.scalars(select(AuditLog).where(AuditLog.action == "onboarding.sign")).one()
        assert "demo-hr" in audit.actor and audit.after_data["signed_offer_id"] == offer.id


def test_batch_confirmation_rechecks_duplicate_and_warns_about_different_email(env):
    client, headers, factory = env
    files = [("files", (f"{n}.txt", f"姓名：林月\n手机：13900000123\n邮箱：user{n}@example.test".encode(), "text/plain"))
             for n in (1, 2)]
    result = client.post("/api/import/files", headers=headers, files=files,
                         data={"job_title": "实习生", "recruitment_type": "internship"})
    paths = [f"/api/import/tasks/{task['id']}" for task in result.json()["tasks"]]
    for path in paths:
        assert post(client, headers, path + "/parse")["task"]["duplicate"]["status"] == "none"
    first = post(client, headers, paths[0] + "/confirm", version=1)
    conflict = client.post(paths[1] + "/confirm", headers=headers, data={"version": 1})
    assert conflict.status_code == 422 and "查重结果已变化" in conflict.text
    task = post(client, headers, paths[1] + "/parse")["task"]
    assert task["duplicate"]["candidate_id"] == first["candidate_id"] and "邮箱" in task["duplicate"]["label"]
    assert post(client, headers, paths[1] + "/confirm", version=2)["application_id"] == first["application_id"]
    with factory() as session:
        assert session.get(Application, first["application_id"]).candidate.email == "user1@example.test"
