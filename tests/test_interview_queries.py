"""面试翻页和后台跟进不能按投递逐条读取关联记录。"""
from datetime import timedelta

from sqlalchemy import event, select

from app.models import ApplicationStatus, FollowUpStatus, FollowUpTask, Interview, InterviewStatus, utc_now
from app.ownership import account_scope
from app.services.offers import beijing_time
from app.services.periodic import run_followups
from tests.test_account_isolation import secure_env
from tests.test_workbench import make_application


def test_interview_pages_and_followups_use_bounded_queries(secure_env):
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
        with account_scope(owner):
            assert run_followups(factory, now=now) == 0
        assert len(queries) < 10
        with account_scope(owner), factory() as db:
            legacy = db.scalars(select(FollowUpTask.status).where(FollowUpTask.target_type == "offer")).all()
            assert legacy == [FollowUpStatus.RESOLVED] * 20
    finally:
        event.remove(engine, "before_cursor_execute", count)
