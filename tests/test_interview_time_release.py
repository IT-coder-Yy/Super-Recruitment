"""当前预约用于忙闲、工作台和导出，原定时间保留在历史记录中。"""
import csv
from datetime import datetime, timedelta
from io import BytesIO, StringIO

import httpx
import pytest
from openpyxl import load_workbook

from app.interview_calendar import build_interview_calendar
from app.models import ApplicationStatus, Interview, InterviewSlotStatus, InterviewStatus
from app.services import meetings
from app.workbench import appointment_time, build_workbench_context
from tests.test_demo_contracts import application, early_feedback, env, post
from tests.test_onsite_interview import ONSITE, schedule
from tests.test_tencent_meeting_booking import confirm, reply, wire
from tests.test_tencent_meeting_changes import prepared, query


@pytest.mark.parametrize("result,action", [("通过", "next_round"), ("不通过", "reject")])
def test_early_feedback_releases_slot_for_generation_confirmation_and_change(env, result, action):
    client, headers, factory = env
    first = schedule(env, **ONSITE)
    slot = first["slots"][1]
    assert client.post(first["booking_url"] + "/confirm", data={"slot_id": slot["id"]}).status_code == 200
    second = schedule(env, **ONSITE)
    assert slot["start_at"] not in {s["start_at"] for s in second["slots"]}
    assert confirm(env, second).status_code == 200
    ident = first["interview_id"]
    post(client, headers, f"/api/interviews/{ident}/feedback",
         result=result, next_action=action, **early_feedback())
    start = datetime.fromisoformat(slot["start_at"])
    with factory() as db:
        row = db.get(Interview, ident)
        assert appointment_time(row.confirmed_start_at) == appointment_time(start) and row.feedback["actual_confirmed"]
        assert all(s.status == InterviewSlotStatus.RELEASED for s in row.slots)
        assert len(meetings.occupied_intervals(db)) == 1
        day = build_interview_calendar(db, now=appointment_time(start))
        assert ident not in {item["id"] for item in day["events"]}
        board = build_workbench_context(db, [], {}, now=appointment_time(start))["workbench"]
        assert ident not in {item["id"] for item in board["interviews"]}
        other = db.get(Interview, second["interview_id"])
    history = client.get("/interviews?history=true").text
    assert start.strftime("%Y-%m-%d %H:%M") in history and "实际结束时间" in history
    third = schedule(env, **ONSITE)
    available = next(s for s in third["slots"] if s["start_at"] == slot["start_at"])
    assert client.post(third["booking_url"] + "/confirm", data={"slot_id": available["id"]}).status_code == 200
    change = f"/api/interviews/{other.id}/meeting/change"
    data = dict(action="update", revision=other.meeting_request["revision"], reason="已协商",
                start_at=slot["start_at"], end_at=slot["end_at"])
    assert client.post(change, headers=headers, data=data).status_code == 409
    with factory() as db:
        current = db.get(Interview, third["interview_id"])
    post(client, headers, f"/api/interviews/{current.id}/meeting/change", action="cancel", reason="已协商",
         revision=current.meeting_request["revision"])
    post(client, headers, change, **data)


def test_early_feedback_alone_does_not_release_an_unverified_online_meeting(env, wire):
    client, headers, factory = env
    _, ident, snapshot, _ = prepared(env)
    post(client, headers, f"/api/interviews/{ident}/feedback",
         result="通过", next_action="next_round", **early_feedback())
    with factory() as db:
        assert len(meetings.occupied_intervals(db)) == 1
    wire[1].append(httpx.Response(200, json=reply(snapshot, status="MEETING_STATE_ENDED")))
    assert query(env, ident).status_code == 200
    with factory() as db:
        assert not meetings.occupied_intervals(db)


def test_early_end_does_not_spill_into_tomorrow_in_legacy_calendar(env):
    start = datetime(2026, 10, 31, 23, 0)
    with env[2]() as db:
        app = application(db, ApplicationStatus.NEXT_ROUND)
        db.add(Interview(application=app, status=InterviewStatus.COMPLETED, meeting_status="onsite_confirmed",
                         confirmed_start_at=start, confirmed_end_at=start + timedelta(hours=2),
                         feedback={"actual_end_at": "2026-10-31T23:45:00+08:00", "actual_confirmed": True}))
        db.commit()
        day = build_interview_calendar(db, month="2026-10", selected_date="2026-10-31")
        assert day["events"][0]["time"] == "23:00—23:45"
        assert build_interview_calendar(db, month="2026-11")["month_count"] == 0


def current_times(client):
    row, = client.get("/api/candidates").json()
    card, = [c for col in client.get("/").context["workbench"]["columns"] for c in col["cards"]]
    csv_data = client.get("/api/exports/recruitment.csv").content.decode("utf-8-sig")
    report, = csv.DictReader(StringIO(csv_data))
    workbook = load_workbook(BytesIO(client.get("/api/exports/recruitment.xlsx").content), read_only=True)
    names, values = workbook.active.values
    workbook.close()
    return (row["interview_time"], dict(card["facts"]).get("面试时间"),
            report["面试时间"], values[names.index("面试时间")])


def test_cancel_removes_current_time_and_rebooking_restores_only_new_slot(env):
    client, headers, factory = env
    booking = schedule(env, **ONSITE)
    assert confirm(env, booking).status_code == 200
    with factory() as db:
        row = db.get(Interview, booking["interview_id"])
    post(client, headers, f"/api/interviews/{row.id}/meeting/change", action="cancel",
         revision=row.meeting_request["revision"], reason="双方协商改日")
    assert current_times(client) == (None, None, "", None)
    again = post(client, headers, f"/api/applications/{row.application_id}/schedule", **ONSITE)
    slot = again["slots"][-1]
    assert client.post(again["booking_url"] + "/confirm", data={"slot_id": slot["id"]}).status_code == 200
    start = appointment_time(datetime.fromisoformat(slot["start_at"]))
    api, card, csv_time, xlsx_time = current_times(client)
    assert appointment_time(datetime.fromisoformat(api)) == start
    assert card == f"{start.month:02d}月{start.day:02d}日 {start.hour:02d}:{start.minute:02d}"
    assert csv_time == xlsx_time == start.isoformat()
    assert row.confirmed_start_at.strftime("%Y-%m-%d %H:%M") in client.get("/interviews?history=true").text
