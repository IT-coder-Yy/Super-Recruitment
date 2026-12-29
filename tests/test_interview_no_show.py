"""未到场单独登记，保留原预约和轮次，不把缺席记成面评。"""
from datetime import datetime, timedelta

import httpx
import pytest
from sqlalchemy import select

import app.main as main
from app.models import (ApplicationStatus, AuditLog, FollowUpStatus, FollowUpTask,
                        Interview, InterviewSlotStatus, InterviewStatus)
from app.services import meetings
from app.services.periodic import run_followups
from app.workbench import appointment_time
from tests.test_demo_contracts import env, post
from tests.test_onsite_interview import ONSITE, schedule
from tests.test_tencent_meeting_booking import confirm, reply, wire
from tests.test_tencent_meeting_changes import change, prepared, query


def clock_at(monkeypatch, now):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz)

    monkeypatch.setattr(main, "datetime", Clock)
    monkeypatch.setattr(meetings, "datetime", Clock)


def absent(revision):
    return dict(action="no_show", reason="双方确认候选人临时请假", revision=revision, no_show_confirmed=True)


@pytest.mark.parametrize("hours", [0, 14])
def test_no_show_from_start_keeps_round_and_clears_pending_feedback(env, monkeypatch, hours):
    client, headers, factory = env
    booking = schedule(env, **ONSITE)
    assert confirm(env, booking).status_code == 200
    ident = booking["interview_id"]
    with factory() as db:
        original = db.get(Interview, ident)
    form = absent(original.meeting_request["revision"])
    assert "登记未到场" not in client.get("/interviews").text
    assert change(env, ident, form).status_code == 409
    now = appointment_time(original.confirmed_start_at) + timedelta(hours=hours)
    clock_at(monkeypatch, now)
    if hours:
        assert run_followups(factory, now=now) == 1
    page = client.get("/interviews?pending_feedback=true" if hours else "/interviews").text
    assert "登记未到场" in page and 'name="no_show_confirmed"' in page
    for invalid in ({"revision": "old"}, {"reason": " "}, {"no_show_confirmed": False}, {"action": "cancel"}):
        assert change(env, ident, {**form, **invalid}).status_code == 409
    client.get("/interviews?recruitment_type=internship")  # 另一标签页切换了招聘类型。
    response = change(env, ident, form)
    assert response.status_code == 200
    assert "重新安排本轮" in client.get(response.json()["redirect"]).text
    assert change(env, ident, form).status_code == 409
    assert client.post(f"/api/interviews/{ident}/feedback", headers=headers,
                       data={"result": "不通过", "next_action": "reject"}).status_code == 422
    assert not client.get("/interviews?pending_feedback=true").context["interviews"]
    with factory() as db:
        row = db.get(Interview, ident)
        assert row.status == InterviewStatus.NO_SHOW and not row.feedback
        assert row.application.status == ApplicationStatus.INTERVIEW_PENDING
        assert row.confirmed_start_at == original.confirmed_start_at and row.confirmed_end_at == original.confirmed_end_at
        assert not meetings.occupied_intervals(db) and all(s.status == InterviewSlotStatus.RELEASED for s in row.slots)
        assert not db.scalar(select(FollowUpTask.id).where(FollowUpTask.status == FollowUpStatus.OPEN))
        log = db.scalars(select(AuditLog).where(AuditLog.action == "interview.no_show")).one()
        assert "demo-hr" in log.actor and log.entity_id == ident and log.after_data["reason"] == form["reason"]
    assert run_followups(factory, now=now) == 0
    again = post(client, headers, f"/api/applications/{original.application_id}/schedule", **ONSITE)
    assert confirm(env, again).status_code == 200
    with factory() as db:
        current = db.get(Interview, again["interview_id"])
        assert current.round == original.round and current.booking_number == original.booking_number + 1
    history = client.get("/interviews?history=true").text
    assert "未到场" in history and form["reason"] in history and "demo-hr" in history
    assert original.confirmed_start_at.strftime("%Y-%m-%d %H:%M") in history
    assert f'interview-{ident}"' not in client.get("/interviews").text


def test_no_show_cannot_replace_feedback_from_another_tab(env):
    client, headers, factory = env
    booking = schedule(env, **ONSITE)
    assert confirm(env, booking).status_code == 200
    ident = booking["interview_id"]
    with factory.begin() as db:
        row = db.get(Interview, ident)
        row.confirmed_start_at -= timedelta(days=10)
        row.confirmed_end_at -= timedelta(days=10)
    post(client, headers, f"/api/interviews/{ident}/feedback", result="通过", next_action="next_round")
    assert change(env, ident, absent(row.meeting_request["revision"])).status_code == 409
    with factory() as db:
        saved = db.get(Interview, ident)
        assert saved.status == InterviewStatus.COMPLETED and saved.feedback["result"] == "通过"
        assert saved.application.status == ApplicationStatus.NEXT_ROUND


def test_online_no_show_waits_for_verified_closure_without_modifying_tencent(env, wire, monkeypatch):
    calls, responses = wire
    _, ident, snapshot, _ = prepared(env)
    clock_at(monkeypatch, datetime.fromisoformat(snapshot["start_time"]))
    assert change(env, ident, absent(snapshot["attempt_id"])).status_code == 200
    page = env[0].get("/interviews").text
    assert "未到场" in page and "核实腾讯会议已结束并结案" in page and "打开腾讯会议" not in page
    responses.append(httpx.Response(200, json=reply(snapshot, status="MEETING_STATE_STARTED")))
    assert query(env, ident).status_code == 503
    with env[2]() as db:
        assert len(meetings.occupied_intervals(db)) == 1
    responses.append(httpx.Response(200, json=reply(snapshot, status="MEETING_STATE_ENDED")))
    assert query(env, ident).status_code == 200
    with env[2]() as db:
        assert not meetings.occupied_intervals(db)
        row = db.get(Interview, ident)
        assert row.meeting_status == "real_closed" and row.status == InterviewStatus.NO_SHOW and not row.feedback
    assert [call["name"] for call in calls] == ["schedule_meeting", "get_meeting", "get_meeting"]
