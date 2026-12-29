"""多人先后预约后，HR 刷新应拿到可用时段而不是旧冲突集合。"""
from datetime import datetime, timedelta, timezone

from sqlalchemy import event, select

from app.models import Interview, InterviewSlot, InterviewSlotStatus, Notification
from app.services.scheduling import DEFAULT_BUFFER_MINUTES, intervals_conflict
from tests.test_demo_contracts import env, application, enter_interview, post, schedule_online
from tests.test_interview_invite_notifications import invite_form
from tests.test_onsite_interview import ONSITE, schedule


def test_hr_counts_only_bookable_slots_and_blocks_stale_email_until_refresh(env):
    client, headers, factory = env
    first, second = [schedule(env, **ONSITE) for _ in range(2)]
    ident, url = second["interview_id"], second["booking_url"]
    page_url = f"/interviews?interview_id={ident}"
    send_url = f"/api/interviews/{ident}/send-invite"
    # 固定五个连续时段，首尾两档与中间档只在前后缓冲时间内冲突。
    start = (datetime.now() + timedelta(days=10)).replace(hour=9, minute=30, second=0, microsecond=0)
    with factory.begin() as db:
        for booking in (first, second):
            for index, slot in enumerate(booking["slots"]):
                row = db.get(InterviewSlot, slot["id"])
                row.start_at = start + timedelta(minutes=30 * index)
                row.end_at = row.start_at + timedelta(hours=1)
        application_id = db.get(Interview, ident).application_id
    old_form = invite_form(client, send_url)
    assert "当前可预约 5 个" in client.get(page_url).text
    assert client.post(first["booking_url"] + "/confirm", data={"slot_id": first["slots"][2]["id"]}).status_code == 200
    assert not client.get(url).context["slots"]
    page = client.get(page_url).text
    assert "已生成 5 个" in page and "当前可预约 0 个" in page and "重新生成" in page
    assert "发送预约邮件" not in page and "复制链接" not in page
    assert client.post(send_url, headers=headers, data=old_form).status_code == 409
    with factory() as db:
        assert not db.scalar(select(Notification.id).filter_by(target_type="interview", target_id=ident, channel="email"))
    fresh = post(client, headers, f"/api/applications/{application_id}/schedule", booking_token=old_form["booking_token"])
    assert (fresh["interview_id"], fresh["booking_url"]) == (ident, url)
    page = client.get(page_url).text
    assert "已生成 5 个" in page and "当前可预约 5 个" in page and "发送预约邮件" in page
    assert client.post(url + "/confirm", data={"slot_id": fresh["slots"][0]["id"]}).status_code == 200


def test_hr_excludes_past_slots_and_expired_links_in_a_single_batch(env):
    client, _, factory = env
    one, expired, other = [schedule(env, **ONSITE) for _ in range(3)]
    with factory.begin() as db:
        slot = db.get(InterviewSlot, one["slots"][0]["id"])
        slot.start_at = datetime.now() - timedelta(days=2)
        slot.end_at = slot.start_at + timedelta(hours=1)
        db.get(Interview, expired["interview_id"]).booking_token_expires_at = datetime.now(timezone.utc) - timedelta(days=1)
    assert len(client.get(one["booking_url"]).context["slots"]) == 4
    assert client.get(expired["booking_url"]).status_code == 410
    engine = factory.kw["bind"]
    queries = []

    def count(*args):
        queries.append(1)

    event.listen(engine, "before_cursor_execute", count)
    try:
        page = client.get("/interviews")
        assert len(queries) < 10
    finally:
        event.remove(engine, "before_cursor_execute", count)
    for booking, free in ((one, 4), (expired, 0), (other, 5)):
        record = page.text.split(f'id="interview-{booking["interview_id"]}"', 1)[1].split("</summary>", 1)[0]
        assert "已生成 5 个" in record and f"当前可预约 {free} 个" in record
    assert "预约链接已过期" in page.text


def test_hr_batch_only_blocks_invites_sharing_a_room_or_interviewer(env):
    client, _, _ = env
    booked = schedule(env, **ONSITE)
    same_room = schedule(env, **dict(ONSITE, interviewer="张老师"))
    same_person = schedule(env, **dict(ONSITE, location="B 室"))
    independent = schedule(env, **dict(ONSITE, location="B 室", interviewer="张老师"))
    chosen = booked["slots"][0]
    assert client.post(booked["booking_url"] + "/confirm", data={"slot_id": chosen["id"]}).status_code == 200
    counts = client.get("/interviews").context["available_counts"]
    for item in (same_room, same_person, independent):
        public = client.get(item["booking_url"]).context["slots"]
        assert counts[item["interview_id"]] == len(public)
        assert (len(public) == len(item["slots"])) == (item is independent)


def test_schedule_refresh_regressions_replaces_occupied_slots_and_keeps_round(env):
    client, headers, factory = env
    with factory() as session:
        records = [application(session) for _ in range(3)]
    schedules = []
    for record in records:
        enter_interview(client, headers, record.id)
        schedules.append(schedule_online(client, headers, record.id))
    for index, slot_index in [(0, 0), (1, -1)]:
        booking = schedules[index]
        assert client.post(booking["booking_url"] + "/confirm", data={"slot_id": booking["slots"][slot_index]["id"]}).status_code == 200

    original = schedules[2]
    refreshed = post(client, headers, f"/api/applications/{records[2].id}/schedule")
    old_ids = {slot["id"] for slot in original["slots"]}
    assert refreshed["interview_id"] == original["interview_id"]
    assert refreshed["booking_url"] == original["booking_url"]
    assert len(refreshed["slots"]) == 5
    assert old_ids.isdisjoint(slot["id"] for slot in refreshed["slots"])
    with factory() as session:
        assert all(session.get(InterviewSlot, key).status == InterviewSlotStatus.RELEASED for key in old_ids)
        assert [item.round for item in session.scalars(select(Interview).where(Interview.application_id == records[2].id))] == [1]
        occupied = session.scalars(select(Interview).where(Interview.confirmed_start_at.is_not(None))).all()
        for slot in refreshed["slots"]:
            assert all(not intervals_conflict(slot["start_at"], slot["end_at"], other.confirmed_start_at,
                                             other.confirmed_end_at, buffer_minutes=DEFAULT_BUFFER_MINUTES) for other in occupied)
    assert client.post(original["booking_url"] + "/confirm", data={"slot_id": original["slots"][0]["id"]}).status_code == 409
    repeated = post(client, headers, f"/api/applications/{records[2].id}/schedule")
    assert [item["id"] for item in repeated["slots"]] == [item["id"] for item in refreshed["slots"]]
    assert client.post(refreshed["booking_url"] + "/confirm", data={"slot_id": refreshed["slots"][0]["id"]}).status_code == 200


def test_schedule_refresh_regressions_releases_expired_slots(env):
    client, headers, factory = env
    with factory() as session:
        record = application(session)
    enter_interview(client, headers, record.id)
    original = schedule_online(client, headers, record.id)
    old_id = original["slots"][0]["id"]
    with factory() as session:
        expired = session.get(InterviewSlot, old_id)
        expired.start_at = datetime.now(timezone.utc) - timedelta(days=2)
        expired.end_at = expired.start_at + timedelta(hours=1)
        session.commit()
    refreshed = post(client, headers, f"/api/applications/{record.id}/schedule")
    assert old_id not in {item["id"] for item in refreshed["slots"]}
    with factory() as session:
        assert session.get(InterviewSlot, old_id).status == InterviewSlotStatus.RELEASED
