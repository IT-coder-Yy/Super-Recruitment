"""候选人筛选、归档和账号交接使用相同的实际经办范围。"""
import csv
import sqlite3
from contextlib import closing
from datetime import timedelta
from html import unescape
from io import BytesIO, StringIO
import re

import pytest
from openpyxl import load_workbook
from sqlalchemy import select

from app.accounts import assign_data
from app.db import init_db
from app.models import (Application, ApplicationStatus, AuditLog, Candidate, ExportRun, FollowUpStatus, FollowUpTask,
                        Job, JobVersion, Notification, OnboardingStatus, OnboardingTask, User, utc_now)
from app.ownership import account_scope
from app.services import periodic
from app.services.offers import beijing_time
from app.services.periodic import run_account_followups
from tests.test_account_isolation import secure_env
from tests.test_demo_contracts import post, ready_offer


def import_for_job(client, headers, job_id, *, name="虚构甲", phone="13900000001"):
    raw = f"姓名：{name}\n手机号：{phone}\n邮箱：{phone}@example.test"
    task = client.post("/api/import/files", headers=headers, data={"job_id": job_id},
                       files={"files": ("cv.txt", raw.encode())}).json()["task"]
    path = f"/api/import/tasks/{task['id']}"
    parsed = post(client, headers, path + "/parse")["task"]
    return {**post(client, headers, path + "/confirm", version=parsed["preview"]["revision"]),
            "task_id": task["id"], "contact": parsed["owner"]}


def test_exports_follow_all_filtered_pages_and_archive(secure_env):
    client, _, headers, _, factory, (owner, _) = secure_env
    with account_scope(owner), factory.begin() as db:
        def version(title):
            job = Job(title=title, platform="test", source_job_id=title)
            return JobVersion(job=job, version_number=1, version_hash=title, jd_raw="测试")
        first, other = version("研发"), version("财务")
        people = [Candidate(name=name) for name in ("甲+乙", "甲+丙", "甲+丁", "无关")]
        db.add_all(Application(job=first.job, job_version=first, candidate=person) for person in people)
        db.add(Application(job=first.job, job_version=first, candidate=Candidate(name="甲+戊"), status="rejected"))
        db.add(Application(job=other.job, job_version=other, candidate=people[0]))
    archive = f"/api/candidates/{people[2].id}/archive"
    post(client, headers, archive, archived=True)
    assert "甲+丁" not in client.get("/evaluations").text
    summary = client.get("/api/dashboard/summary").json()
    assert summary["pending_review"] == 4 and summary["funnel"]["applications"] == 6
    for archived, names in [(False, {"甲+乙", "甲+丙"}), (True, {"甲+丁"})]:
        page = client.get("/candidates", params=dict(job_id=first.job_id, status="captured", q="甲+",
                          limit=1, page=1 if archived else 2, archived=archived)).text
        links = re.findall(r'href="(/api/exports/recruitment\.[^"]+)"', page)
        assert len(links) == 2
        for link in links:
            response = client.get(unescape(link))
            assert response.status_code == 200 and "page=" not in link and "limit=" not in link
            if ".csv" in link:
                rows = list(csv.reader(StringIO(response.content.decode("utf-8-sig"))))
            else:
                rows = list(load_workbook(BytesIO(response.content)).active.values)
            assert sorted((row[0], row[1]) for row in rows[1:]) == sorted((name, "研发") for name in names)
    with factory() as db:
        assert list(db.scalars(select(ExportRun.row_count).order_by(ExportRun.id))) == [2, 2, 1, 1]
    dashboard = client.get("/dashboard?recruitment_type=autumn")
    link = re.search(r'href="(/api/exports/recruitment\.xlsx[^"]+)"', dashboard.text)[1]
    assert 'data-confirm="确认导出' in dashboard.text and "含已归档" in dashboard.text
    for suffix in ("xlsx", "csv"):
        response = client.get(unescape(link).replace(".xlsx", "." + suffix))
        rows = (list(load_workbook(BytesIO(response.content)).active.values) if suffix == "xlsx" else
                list(csv.reader(StringIO(response.content.decode("utf-8-sig")))))
        assert len(rows) - 1 == dashboard.context["summary"]["applications"] == 6
        assert "甲+丁" in {row[0] for row in rows[1:]}
    post(client, headers, archive, archived=False)
    assert "甲+丁" in client.get("/evaluations").text
    assert client.get("/api/dashboard/summary").json()["pending_review"] == 5


def test_archived_review_stops_reminders_until_restored(secure_env, monkeypatch):
    client, _, headers, _, factory, _ = secure_env
    monkeypatch.setattr("app.services.offers.send_wecom_notification", lambda _: {"ok": False})
    job = post(client, headers, "/api/jobs", title="研发", jd_raw="测试", recruitment_type="autumn")
    item = import_for_job(client, headers, job["job_id"])
    path = f"/api/candidates/{item['candidate_id']}/archive"
    later = utc_now() + timedelta(hours=5)
    post(client, headers, path, archived=True)
    assert run_account_followups(factory, now=later) == 0 and client.get("/api/follow-ups").json() == []
    post(client, headers, path, archived=False)
    assert run_account_followups(factory, now=later) == 1
    with factory() as db:
        failed_id = db.scalar(select(Notification.id).where(Notification.target_type == "follow_up"))
    post(client, headers, path, archived=True)
    assert client.post(f"/api/notifications/{failed_id}/retry", headers=headers).status_code == 409
    assert run_account_followups(factory, now=later) == 0
    paused, = client.get("/api/follow-ups?archived=true").json()
    assert paused["status"] == "resolved" and paused["paused"] is True
    assert "已暂停" in client.get("/follow-ups").text.split("<tbody>")[1]
    scan = periodic.scan_followups

    def restore_after_read(rows, **kwargs):
        # 扫描读到归档状态后，HR 恢复了这条投递，旧扫描不能再关闭任务。
        monkeypatch.setattr(periodic, "scan_followups", scan)
        post(client, headers, path, archived=False)
        return scan(rows, **kwargs)

    monkeypatch.setattr(periodic, "scan_followups", restore_after_read)
    assert run_account_followups(factory, now=later) == 0
    task, = client.get("/api/follow-ups").json()
    assert task["status"] == "open" and task["paused"] is False
    post(client, headers, path, archived=True)
    later += timedelta(days=1)
    monkeypatch.setattr("app.services.periodic.utc_now", lambda: later)
    post(client, headers, path, archived=False)
    assert client.get("/api/follow-ups").json()[0]["status"] == "open"
    assert run_account_followups(factory, now=later) == 1
    new, = [row for row in client.get("/api/follow-ups").json() if row["status"] == "open"]
    assert new["id"] != task["id"]
    post(client, headers, f"/api/follow-ups/{new['id']}/resolve")
    for archived in (True, False):
        post(client, headers, path, archived=archived)
        assert not any(t["paused"] for t in client.get("/api/follow-ups").json())
    assert run_account_followups(factory, now=later) == 0
    assert all(row["status"] == "resolved" for row in client.get("/api/follow-ups").json())


@pytest.mark.parametrize("status,hours", [(ApplicationStatus.CAPTURED, 5), (ApplicationStatus.EVALUATION_REVIEW, 25)])
def test_first_scan_preserves_unfinished_archived_reviews(secure_env, monkeypatch, status, hours):
    client, _, headers, _, factory, (uid, _) = secure_env
    monkeypatch.setattr("app.services.offers.send_wecom_notification", lambda _: {"ok": False})
    job = post(client, headers, "/api/jobs", title="研发", jd_raw="测试", recruitment_type="autumn")
    item = import_for_job(client, headers, job["job_id"])
    with factory.begin() as db:
        db.get(Application, item["application_id"]).status = status
    now = utc_now() + timedelta(hours=hours)
    assert run_account_followups(factory, now=now) == 1
    task, = client.get("/api/follow-ups").json()
    with factory.begin() as db:
        # 旧库可能保留多天的未结提醒，归档只改变档案。
        db.get(Candidate, item["candidate_id"]).archived = True
        latest = db.get(FollowUpTask, task["id"])
        db.add(FollowUpTask(owner_user_id=uid, target_type="application", target_id=latest.target_id,
                            rule_code=latest.rule_code, window_key=(now - timedelta(days=1)).isoformat()))
        failed = db.scalar(select(Notification.id).where(Notification.target_type == "follow_up"))
    assert all(row["paused"] for row in client.get("/api/follow-ups").json())
    assert "标记完成" not in client.get("/follow-ups").text.split("<tbody>")[1]
    assert client.post(f"/api/notifications/{failed}/retry", headers=headers).status_code == 409
    assert run_account_followups(factory, now=now) == 0
    post(client, headers, f"/api/candidates/{item['candidate_id']}/archive", archived=False)
    for elapsed in (0, 22):
        rows = client.get("/api/follow-ups").json()
        assert [row["id"] for row in rows if row["status"] == "open"] == [task["id"]]
        assert run_account_followups(factory, now=now + timedelta(hours=elapsed)) == 0
    assert client.get("/api/follow-ups").json() == rows


def test_archived_in_progress_followups_can_be_filtered(secure_env, monkeypatch):
    client, _, headers, _, factory, (owner, _) = secure_env
    monkeypatch.setattr("app.services.offers.send_wecom_notification", lambda _: {"ok": True})
    with account_scope(owner), factory() as db:
        offer, _ = ready_offer(db)
        cid = db.get(Application, offer.application_id).candidate_id
    post(client, headers, f"/api/candidates/{cid}/archive", archived=True)
    assert run_account_followups(factory, now=utc_now() + timedelta(hours=49)) == 1
    task, = client.get("/api/follow-ups?archived=true").json()
    assert task["archived"] and task["status"] == "open"
    assert not client.get("/api/follow-ups?archived=false").json()
    page = client.get("/follow-ups").text
    assert 'aria-label="归档筛选"' in page and "已归档" in page.split("<tbody>")[1]
    post(client, headers, f"/api/candidates/{cid}/archive", archived=False)
    assert not client.get("/api/follow-ups?archived=true").json()
    assert client.get("/api/follow-ups?archived=false").json()[0]["id"] == task["id"]


def test_retry_uses_current_offer_owner_and_rejects_obsolete_notices(secure_env, monkeypatch):
    a, b, ha, hb, factory, (aid, bid) = secure_env
    messages = []
    monkeypatch.setattr("app.services.offers.send_wecom_notification",
                        lambda text: messages.append(text) or {"ok": False})
    with account_scope(aid), factory() as db:
        offer, terms = ready_offer(db)
    path = f"/api/offers/{offer.id}"
    post(a, ha, path + "/return", version=1, reason="请补充资料")
    with factory() as db:
        original = db.scalars(select(Notification).where(Notification.target_type == "offer")).one()
    failed = post(a, ha, f"/api/notifications/{original.id}/retry")["notification_id"]
    with factory.begin() as db:
        # 旧版二次重试丢失审批模板，标题也不应作为版本依据。
        db.get(Notification, failed).template = "internal_status"
        db.get(Notification, failed).subject = "请修改退回的条款"
        assign_data(db, db.get(User, bid), source=db.get(User, aid), skip_conflicts=True)
    retry = post(b, hb, f"/api/notifications/{failed}/retry")
    assert "owner-b" in messages[-1] and "owner-a" not in messages[-1]
    with factory() as db:
        assert "owner-a" in db.get(Notification, original.id).content
    post(b, hb, path + "/terms", version=1, **terms)
    count = len(messages)
    assert b.post(f"/api/notifications/{retry['notification_id']}/retry", headers=hb).status_code == 409
    assert len(messages) == count


@pytest.mark.parametrize("action", ["withdraw", "join", "defer"])
def test_retry_preparation_notice_stops_when_onboarding_ends(secure_env, monkeypatch, action):
    a, b, ha, hb, factory, (aid, bid) = secure_env
    messages = []
    monkeypatch.setattr("app.services.offers.send_wecom_notification", lambda text: messages.append(text) or {"ok": False})
    with account_scope(aid), factory() as db:
        offer, _ = ready_offer(db)
    url = post(a, ha, f"/api/offers/{offer.id}/share", version=1)["offer_url"]
    assert a.post(url + "/respond", data={"accepted": "true"}).status_code == 200
    with factory.begin() as db:
        original = db.scalars(select(Notification).where(Notification.target_type == "offer")).one()
        assign_data(db, db.get(User, bid), source=db.get(User, aid), skip_conflicts=True)
    path = f"/api/applications/{offer.application_id}/onboarding"
    today = beijing_time(utc_now()).date()
    post(b, hb, path, action="defer", expected_date=(today + timedelta(days=1)).isoformat(), location="前台", note="已协商", version=0)
    failed = post(b, hb, f"/api/notifications/{original.id}/retry")["notification_id"]
    assert len(messages) == 2 and "请准备入职" in messages[-1]
    assert run_account_followups(factory) == 1
    with factory() as db:
        reminder = db.scalar(select(Notification.id).where(Notification.target_type == "follow_up"))
    if action == "defer":
        post(b, hb, path, action="defer", expected_date=(today + timedelta(days=14)).isoformat(), note="已协商", version=1)
        assert b.post(f"/api/notifications/{reminder}/retry", headers=hb).status_code == 409
        assert len(messages) == 3
        post(b, hb, f"/api/notifications/{failed}/retry")
        assert "请准备入职" in messages[-1]
        return
    if action == "join":
        for task in b.get("/api/onboarding").json():
            post(b, hb, f"/api/onboarding/{task['id']}/complete")
        post(b, hb, path, action=action, actual_date=today.isoformat(), note="本人确认", version=1)
    else:
        post(b, hb, path, action=action, withdraw_reason="本人确认放弃", withdraw_confirmed="on", version=1)
    for ident in (failed, reminder):
        assert b.post(f"/api/notifications/{ident}/retry", headers=hb).status_code == 409
    assert len(messages) == 3
    with factory() as db:
        assert db.get(Notification, original.id).content == original.content


def test_job_contact_is_not_an_assignment_and_handover_keeps_history(secure_env, monkeypatch):
    a, b, ha, _, factory, (aid, bid) = secure_env
    monkeypatch.setattr("app.services.offers.send_wecom_notification", lambda _: {"ok": True})
    jid = post(a, ha, "/api/jobs", title="开发", jd_raw="熟悉 Python", recruitment_type="autumn", owner="owner-b")["job_id"]
    assert "不会分派" in a.get(f"/jobs?job_id={jid}").text and "不会分派" in a.get("/import").text
    assert import_for_job(a, ha, jid)["contact"] == "owner-b"
    assert a.get("/api/candidates").json()[0]["owner"] == "owner-a"
    assert b.get("/api/candidates").json() == [] and b.get(f"/jobs?job_id={jid}").status_code == 403
    now = utc_now()
    run_account_followups(factory, now=now + timedelta(hours=5))
    with account_scope(aid), factory() as db:
        offer, _ = ready_offer(db)
        for status in (OnboardingStatus.OPEN, OnboardingStatus.DONE):
            db.add(OnboardingTask(application_id=offer.application_id, offer_id=offer.id,
                                  title="准备工位", status=status, owner="owner-a"))
        db.commit()
    with factory.begin() as db:
        assign_data(db, db.get(User, bid), source=db.get(User, aid))
    run_account_followups(factory, now=now + timedelta(hours=54))
    assert not a.get("/api/candidates").json()
    assert [row["owner"] for row in b.get("/api/candidates").json()] == ["owner-b"] * 2
    exported = b.get("/api/exports/recruitment.csv").content.decode("utf-8-sig")
    assert [row["负责人"] for row in csv.DictReader(StringIO(exported))] == ["owner-b"] * 2
    with factory() as db:
        assert dict(db.execute(select(OnboardingTask.status, OnboardingTask.owner)).all()) == {
            OnboardingStatus.OPEN: "owner-b", OnboardingStatus.DONE: "owner-a"}
        tasks = db.scalars(select(FollowUpTask).where(FollowUpTask.status == FollowUpStatus.OPEN)).all()
        assert len(tasks) >= 2 and {(t.owner_user_id, t.owner) for t in tasks} == {(bid, "owner-b")}
        assert db.scalar(select(AuditLog.actor).where(AuditLog.action == "job.created",
                         AuditLog.entity_id == jid)) == f"{aid}:owner-a"


def test_upgrade_repairs_only_current_handlers_once(secure_env, tmp_path):
    client, _, _, _, factory, (aid, _) = secure_env
    with account_scope(aid), factory() as db:
        offer, _ = ready_offer(db)
        record = db.get(Application, offer.application_id)
        record.owner, record.job.owner = "旧经办", "岗位联系人"
        for status in (OnboardingStatus.OPEN, OnboardingStatus.DONE):
            db.add(OnboardingTask(application_id=record.id, offer_id=offer.id,
                                  title="准备工位", status=status, owner="旧经办"))
        for status in (FollowUpStatus.OPEN, FollowUpStatus.RESOLVED):
            db.add(FollowUpTask(target_type="application", target_id=record.id, rule_code="test",
                                window_key=status.value, status=status, owner="旧经办"))
        db.commit()
        engine, updated = db.get_bind(), record.updated_at
    with factory.begin() as db:
        db.add(FollowUpTask(target_type="application", target_id=record.id, rule_code="legacy",
                            window_key="legacy", owner="未认领"))
        db.connection().exec_driver_sql("DELETE FROM app_schema_versions WHERE version>=13")
        actors = db.execute(select(AuditLog.id, AuditLog.actor).order_by(AuditLog.id)).all()
    init_db(engine)
    init_db(engine)
    with factory() as db:
        assert db.connection().exec_driver_sql("SELECT max(version) FROM app_schema_versions").scalar() == 15
        assert db.get(Application, record.id).updated_at == updated.replace(tzinfo=None)
        assert db.get(Job, record.job_id).owner == "岗位联系人"
        assert db.scalars(select(FollowUpTask.owner).order_by(FollowUpTask.id)).all() == ["owner-a", "旧经办", "未认领"]
        assert db.scalars(select(OnboardingTask.owner).order_by(OnboardingTask.id)).all() == ["owner-a", "旧经办"]
        assert db.execute(select(AuditLog.id, AuditLog.actor).order_by(AuditLog.id)).all() == actors
    assert client.get("/api/candidates?q=owner-a").json()[0]["owner"] == "owner-a"
    assert "owner-a" in client.get("/api/exports/recruitment.csv").content.decode("utf-8-sig")
    backup, = (tmp_path / "backups").glob("*.db")
    with closing(sqlite3.connect(backup)) as original:
        assert original.execute("SELECT max(version) FROM app_schema_versions").fetchone() == (12,)
        assert original.execute("SELECT owner FROM applications").fetchone() == ("旧经办",)
