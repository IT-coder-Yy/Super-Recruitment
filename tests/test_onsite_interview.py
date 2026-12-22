"""线下与线上预约共用投递、时段和反馈，线下不依赖会议服务。"""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from threading import Barrier

from fastapi.testclient import TestClient
from sqlalchemy import select

from app.main import app
from app.models import Application, ApplicationStatus, AuditLog, Interview, InterviewSlot, InterviewSlotStatus, Notification
from app.services import meetings
from tests.test_demo_contracts import application, env, post
from tests.test_interview_invite_notifications import invite_form


ONSITE = {"meeting_mode": "onsite", "location": "测试园区 2 楼 <大厅>", "interviewer": "林老师"}


def schedule(env, **options):
    client, headers, factory = env
    with factory() as session:
        record = application(session, ApplicationStatus.INTERVIEW_PENDING)
    return post(client, headers, f"/api/applications/{record.id}/schedule", **options)


def test_onsite_booking_without_meeting_service(env, monkeypatch):
    client, headers, factory = env
    monkeypatch.setenv("MEETING_PROVIDER", "disabled")
    monkeypatch.setenv("TENCENT_MEETING_TOKEN", "")
    booking = schedule(env, **ONSITE)
    url, ident = booking["booking_url"], booking["interview_id"]
    path = f"/api/interviews/{ident}/send-invite"
    invite = post(client, headers, path, **invite_form(client, path))
    assert invite["status"] == "sent"
    with factory() as session:
        mail = session.get(Notification, invite["notification_id"])
        assert ONSITE["location"] in mail.content and url in mail.content
    slot = booking["slots"][0]
    with TestClient(app) as candidate:
        page = candidate.get(url).text
        assert "线下面试" in page and "2 楼 &lt;大厅&gt;" in page
        confirmed = candidate.post(url + "/confirm", data={"slot_id": slot["id"]})
        assert confirmed.status_code == 200 and "打开腾讯会议" not in confirmed.text
        assert candidate.post(url + "/confirm", data={"slot_id": slot["id"]}).status_code == 404
    hr = client.get("/interviews").text
    for html in (confirmed.text, hr):
        assert "2 楼 &lt;大厅&gt;" in html and "北京时间" in html
        assert datetime.fromisoformat(slot["start_at"]).strftime("%Y-%m-%d %H:%M") in html
    assert "林老师" in hr and "真实会议已创建" not in hr
    with factory() as session:
        row = session.get(Interview, ident)
        assert row.meeting_status == "onsite_confirmed" and row.calendar_status == "local_created"
        assert row.meeting_id is row.meeting_url is row.booking_token is None
        assert row.application.status == ApplicationStatus.INTERVIEW_CONFIRMED
        log = session.scalar(select(AuditLog).where(AuditLog.action == "interview.confirmed"))
        assert log.after_data["meeting_mode"] == "onsite"
    feedback = post(client, headers, f"/api/interviews/{ident}/feedback", result="通过", next_action="next_round")
    assert feedback["status"] == "next_round"


def test_onsite_requires_explicit_fields_and_replaces_link_when_location_changes(env):
    client, headers, factory = env
    with factory() as session:
        record = application(session, ApplicationStatus.INTERVIEW_PENDING)
    path = f"/api/applications/{record.id}/schedule"
    assert client.post(path, headers=headers, data={"meeting_mode": "tencent"}).status_code == 409
    for invalid in ({"meeting_mode": "other"}, {"interviewer": " "}, {"location": ""}, {"location": "楼" * 301}):
        assert client.post(path, headers=headers, data={**ONSITE, **invalid}).status_code == 409
    with factory() as session:
        assert session.get(Application, record.id).status == ApplicationStatus.INTERVIEW_PENDING
        assert session.scalar(select(Interview)) is None
    first = post(client, headers, path, **ONSITE)
    token = first["booking_url"].rsplit("/", 1)[-1]
    assert post(client, headers, path, booking_token=token)["booking_url"] == first["booking_url"]
    second = post(client, headers, path, booking_token=token, **{**ONSITE, "location": "三楼前台"})
    assert first["interview_id"] == second["interview_id"]
    previous = client.get(first["booking_url"])
    assert previous.status_code == 404 and "暂时无法预约" in previous.text
    assert "三楼前台" not in previous.text and 'name="slot_id"' not in previous.text
    assert client.post(path, headers=headers, data={**ONSITE, "booking_token": token}).status_code == 409
    assert client.post(path, headers=headers, data=ONSITE).status_code == 409
    assert "三楼前台" in client.get(second["booking_url"]).text


def test_online_failure_requires_hr_to_change_the_mode(env, monkeypatch):
    client, headers, factory = env
    monkeypatch.setenv("MEETING_PROVIDER", "disabled")
    online = schedule(env, meeting_mode="tencent", interviewer="林老师")
    attempt = client.post(online["booking_url"] + "/confirm", data={**ONSITE, "slot_id": online["slots"][0]["id"]})
    assert attempt.status_code == 503
    with factory() as session:
        row = session.get(Interview, online["interview_id"])
        assert row.meeting_request is None and row.confirmed_start_at is None
    changed = post(client, headers, f"/api/applications/{row.application_id}/schedule",
                   booking_token=row.booking_token, **ONSITE)
    assert "线下面试" in client.get(changed["booking_url"]).text
    assert client.get(online["booking_url"]).status_code == 404


def test_onsite_reschedule_to_released_slot_and_cancel(env, monkeypatch):
    client, headers, factory = env
    monkeypatch.setenv("MEETING_PROVIDER", "disabled")
    booking = schedule(env, **ONSITE)
    ident = booking["interview_id"]
    first, other = booking["slots"][:2]
    assert client.post(booking["booking_url"] + "/confirm", data={"slot_id": first["id"]}).status_code == 200
    path = f"/api/interviews/{ident}/meeting/change"
    with factory() as session:
        revision = session.get(Interview, ident).meeting_request["revision"]
    post(client, headers, path, action="update", reason="双方已协商", revision=revision,
         start_at=other["start_at"], end_at=other["end_at"])
    assert client.post(path, headers=headers, data={"action": "cancel", "reason": "旧表单", "revision": revision}).status_code == 409
    with factory() as session:
        row = session.get(Interview, ident)
        assert [slot.id for slot in row.slots if slot.status == InterviewSlotStatus.CONFIRMED] == [other["id"]]
        assert row.confirmed_start_at == datetime.fromisoformat(other["start_at"])
        assert len(meetings.occupied_intervals(session)) == 1
    post(client, headers, path, action="cancel", reason="重新安排", revision=row.meeting_request["revision"])
    with factory() as session:
        row = session.get(Interview, ident)
        assert row.meeting_status == "onsite_cancelled" and not meetings.occupied_intervals(session)
        assert row.application.status == ApplicationStatus.INTERVIEW_PENDING


def test_onsite_and_online_reservations_compete_for_same_slot(env):
    bookings = [schedule(env, **ONSITE), schedule(env, meeting_mode="tencent", interviewer="王老师")]
    common = {s["start_at"] for s in bookings[0]["slots"]} & {s["start_at"] for s in bookings[1]["slots"]}
    start = min(common)
    barrier = Barrier(2)

    def confirm(booking):
        slot = next(s for s in booking["slots"] if s["start_at"] == start)
        with TestClient(app) as candidate:
            barrier.wait(timeout=10)
            return candidate.post(booking["booking_url"] + "/confirm", data={"slot_id": slot["id"]}).status_code

    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(confirm, bookings)) == [200, 409]


def test_booking_page_excludes_elapsed_and_occupied_slots(env):
    client, _, factory = env
    booked, pending = schedule(env, **ONSITE), schedule(env, **ONSITE)
    fixed = booked["slots"][0]
    assert client.post(booked["booking_url"] + "/confirm", data={"slot_id": fixed["id"]}).status_code == 200
    with factory() as session:
        slot = session.get(InterviewSlot, fixed["id"])
        pending_row = session.get(Interview, pending["interview_id"])
        # 相邻时段处于面试缓冲期，其他备选时段均已过期。
        for index, other in enumerate(pending_row.slots):
            other.start_at = slot.end_at + timedelta(minutes=1) if not index else slot.end_at - timedelta(days=index + 10)
            other.end_at = other.start_at + timedelta(hours=1)
        session.commit()
    page = client.get(pending["booking_url"]).text
    assert "暂无可用时段" in page and 'name="slot_id"' not in page
