"""面试翻页和后台跟进不能按投递逐条读取关联记录。"""
from datetime import timedelta
from unittest.mock import patch

from sqlalchemy import event, select

from app.models import ApplicationStatus, FollowUpStatus, FollowUpTask, Interview, InterviewStatus, utc_now
from app.ownership import account_scope
from app.services import periodic
from app.services.offers import beijing_time
from app.services.periodic import run_followups
from app.workbench import appointment_time
from tests.test_account_isolation import secure_env
from tests.test_demo_contracts import env, post
from tests.test_workbench import make_application


def test_current_schedule_keeps_upcoming_interviews_ahead_of_pending_feedback(env):
    client, headers, factory = env
    now = beijing_time(utc_now())
    ongoing, upcoming = now - timedelta(minutes=15), now + timedelta(hours=1)
    ended = [now - timedelta(days=i) for i in range(1, 21)]
    with factory.begin() as db:
        for number, start in enumerate(ended + [upcoming, ongoing]):
            row = make_application(db, ApplicationStatus.INTERVIEW_CONFIRMED, number)
            db.add(Interview(application=row, status=InterviewStatus.CONFIRMED, confirmed_start_at=start,
                             confirmed_end_at=start + timedelta(minutes=45)))
    current = client.get("/interviews").context
    assert current["pager"]["total"] == 22
    assert [appointment_time(item.confirmed_start_at) for item in current["interviews"][:2]] == [ongoing, upcoming]
    url = "/interviews?pending_feedback=true&recruitment_type=autumn&limit=19&page=2"
    pending = client.get(url).context
    assert pending["pager"]["total"] == 20
    last, = pending["interviews"]
    post(client, headers, f"/api/interviews/{last.id}/feedback", result="不通过", next_action="reject", comment="不匹配")
    remaining = client.get(url).context
    assert len(remaining["interviews"]) == remaining["pager"]["total"] == 19
    assert all(item.id != last.id for item in remaining["interviews"])
    stale = client.get(f"/interviews?pending_feedback=true&interview_id={last.id}").context
    assert not stale["interview_id"] and len(stale["interviews"]) == 19


def test_interview_pages_and_followups_use_bounded_queries(secure_env, monkeypatch):
    client, other, _, _, factory, (owner, _) = secure_env
    now = utc_now()
    with account_scope(owner), factory.begin() as db:
        for number in range(21):
            row = make_application(db, ApplicationStatus.REJECTED, number)
            oldest = Interview(application=row, status=InterviewStatus.COMPLETED,
                               confirmed_start_at=beijing_time(now) - timedelta(days=number + 1))
            db.add(oldest)
        invited = make_application(db, ApplicationStatus.SCHEDULING, 21)
        db.add(Interview(application=invited, status=InterviewStatus.INVITED))
        # 同一提醒期内，未完成和已完成的任务都不需要逐条确认是否已存在。
        for number in range(22, 42):
            review = make_application(db, ApplicationStatus.CAPTURED, number)
            review.applied_at = now - timedelta(hours=4)
            db.add(FollowUpTask(target_type="application", target_id=review.id, rule_code="new_resume_pending",
                                window_key=now.isoformat(), status=FollowUpStatus.OPEN if number % 2 else FollowUpStatus.RESOLVED))
            db.add(FollowUpTask(target_type="offer", target_id=number, rule_code="offer_approval_pending",
                                window_key="legacy"))

    queries = []

    def count(*args):
        queries.append(1)

    engine = factory.kw["bind"]
    event.listen(engine, "before_cursor_execute", count)
    try:
        assert [i.application_id for i in client.get("/interviews").context["interviews"]] == [invited.id]
        queries.clear()
        page = client.get("/interviews?history=true&recruitment_type=autumn")
        assert len(queries) < 10
        assert page.context["pager"]["total"] == 21
        assert len(page.context["interviews"]) == 20
        assert 'name="history" value="true"' in page.text
        assert "history=true&amp;recruitment_type=autumn&amp;page=2" in page.text
        assert [i.id for i in client.get("/interviews?history=true&page=2").context["interviews"]] == [oldest.id]
        target = f"/interviews?interview_id={oldest.id}"
        assert [i.id for i in client.get(target).context["interviews"]] == [oldest.id]
        assert not other.get(target).context["interviews"]
        assert not client.get(target + "&recruitment_type=internship").context["interviews"]
        queries.clear()
        monkeypatch.setattr(periodic, "BATCH_SIZE", 10)
        with account_scope(owner), patch.object(periodic, "scan_followups", wraps=periodic.scan_followups) as scan:
            assert run_followups(factory, now=now) == 0
        # 一份待预约和二十份待初筛都要扫描，每批不超过十份。
        assert [len(call.args[0]) for call in scan.call_args_list] == [10, 10, 1]
        assert len(queries) < 10
        with account_scope(owner), factory() as db:
            legacy = db.scalars(select(FollowUpTask.status).where(FollowUpTask.target_type == "offer")).all()
            assert legacy == [FollowUpStatus.RESOLVED] * 20
            active = db.scalars(select(FollowUpTask.status).where(FollowUpTask.target_type == "application")).all()
            assert active.count(FollowUpStatus.OPEN) == active.count(FollowUpStatus.RESOLVED) == 10
    finally:
        event.remove(engine, "before_cursor_execute", count)
