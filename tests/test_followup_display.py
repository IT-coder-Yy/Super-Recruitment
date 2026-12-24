"""跟进扫描与首页共用面试结束条件，预约钟面时间和 UTC 事件分别转换。"""
from datetime import datetime, timedelta, timezone
from io import BytesIO

from openpyxl import load_workbook

from app.models import ApplicationStatus, AuditLog, Interview, InterviewStatus, utc_now
from app.services.offers import beijing_time
from app.services.periodic import run_followups
from tests.test_demo_contracts import env, post
from tests.test_workbench import make_application


def test_end_of_interview_and_feedback_share_one_queue(env):
    client, headers, factory = env
    now = utc_now()
    with factory.begin() as db:
        for number, hours in enumerate((-14, 2, -20)):
            row = make_application(db, ApplicationStatus.INTERVIEW_CONFIRMED, number)
            end = beijing_time(now) + timedelta(hours=hours)
            item = Interview(application_id=row.id, status=InterviewStatus.CONFIRMED,
                             confirmed_start_at=end - timedelta(hours=1), confirmed_end_at=end)
            db.add(item)
            if number == 0:
                due = item
            if number == 2:
                db.add(Interview(application_id=row.id, round=2, status=InterviewStatus.CANCELLED))
    assert run_followups(factory, now=now) == 1
    board = client.get("/").context["workbench"]
    reminder = next(r for r in board["reminders"] if r["label"] == "待反馈")
    card = next(card for col in board["columns"] for card in col["cards"] if card["id"] == due.application_id)
    assert (card["status_label"], card["action"]) == ("待反馈", "补充反馈")
    summary = client.get("/api/dashboard/summary").json()
    assert reminder["count"] == summary["pending_feedback"] == 1
    assert summary["by_recruitment_type"]["internship"]["pending_feedback"] == 0
    assert [r.id for r in client.get(reminder["href"]).context["interviews"]] == [due.id]
    post(client, headers, f"/api/interviews/{due.id}/feedback", result="不通过", next_action="reject", comment="岗位不符")
    assert client.get("/api/follow-ups").json()[0]["status"] == "resolved"
    assert client.get("/").context["summary"]["pending_feedback"] == 0
    assert not client.get(reminder["href"]).context["interviews"]


def test_beijing_times_cross_midnight_in_audit_and_exports(env):
    client, _, factory = env
    applied = datetime(2026, 12, 1, 1, 5, tzinfo=timezone.utc)
    with factory.begin() as db:
        row = make_application(db, ApplicationStatus.CAPTURED)
        row.applied_at, row.updated_at = applied, applied.replace(hour=16)
        db.add(AuditLog(actor="经办人", action="保存", entity_type="application", entity_id=row.id, created_at=row.updated_at))
        db.add(Interview(application_id=row.id, confirmed_start_at=datetime(2026, 12, 2, 9, 5)))
    assert run_followups(factory, now=applied + timedelta(hours=5)) == 1
    follow = client.get("/follow-ups").text
    assert "2026-12-01 13:05" in follow and "北京时间" in follow
    assert "2026-12-02 00:05:00（北京时间）" in client.get("/audit").text
    expected = ["2026-12-02T09:05:00+08:00", "2026-12-02T00:05:00+08:00"]
    assert client.get("/api/exports/recruitment.csv").text.strip().endswith(",".join(expected))
    sheet = load_workbook(BytesIO(client.get("/api/exports/recruitment.xlsx").content)).active
    assert list(sheet.values)[1][-2:] == tuple(expected)
