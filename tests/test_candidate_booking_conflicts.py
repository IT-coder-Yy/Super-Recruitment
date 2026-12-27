"""同一候选人的不同岗位共用本人的面试时间。"""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from threading import Barrier

from app.models import Application, ApplicationStatus, Interview
from app.services.workflow import get_or_create_job_version
from app.workbench import appointment_time
from tests.test_demo_contracts import application, env, post
from tests.test_onsite_interview import ONSITE, common_start


def two_invitations(env):
    client, headers, factory = env
    with factory() as db:
        first = application(db, ApplicationStatus.INTERVIEW_PENDING)
        job, version, _ = get_or_create_job_version(db, {
            "platform": "test", "source_job_id": "intern", "title": "实习岗",
            "recruitment_type": "internship", "jd_raw": "Java",
        })
        second = Application(candidate_id=first.candidate_id, job=job, job_version=version,
                             status=ApplicationStatus.INTERVIEW_PENDING)
        db.add(second)
        db.commit()
    return (
        post(client, headers, f"/api/applications/{first.id}/schedule", **ONSITE),
        post(client, headers, f"/api/applications/{second.id}/schedule",
             meeting_mode="onsite", interviewer="张老师", location="B202"),
    )


def test_other_job_rechecks_same_candidate_before_booking_and_rescheduling(env):
    client, headers, factory = env
    first, second = two_invitations(env)
    start = common_start(first, second)
    slot, stale = [next(s for s in booking["slots"] if s["start_at"] == start) for booking in (first, second)]
    url = second["booking_url"]
    field = f'name="slot_id" value="{stale["id"]}"'
    assert field in client.get(url).text
    assert client.post(first["booking_url"] + "/confirm", data={"slot_id": slot["id"]}).status_code == 200
    assert field not in client.get(url).text
    conflict = client.post(url + "/confirm", data={"slot_id": stale["id"]}, headers={"Accept": "text/html"})
    assert conflict.status_code == 409 and "重新选择" in conflict.text
    with factory() as db:
        second_id = db.get(Interview, second["interview_id"]).application_id
    refreshed = post(client, headers, f"/api/applications/{second_id}/schedule")
    assert start not in {s["start_at"] for s in refreshed["slots"]}
    alternative = refreshed["slots"][0]
    assert client.post(url + "/confirm", data={"slot_id": alternative["id"]}).status_code == 200
    with factory() as db:
        one, two = [db.get(Interview, b["interview_id"]) for b in (first, second)]
    change = f"/api/interviews/{two.id}/meeting/change"
    data = dict(action="update", revision=two.meeting_request["revision"], reason="已协商",
                start_at=start, end_at=slot["end_at"])
    assert client.post(change, headers=headers, data=data).status_code == 409
    with factory() as db:
        current = db.get(Interview, two.id).confirmed_start_at
        assert appointment_time(current) == appointment_time(datetime.fromisoformat(alternative["start_at"]))
    post(client, headers, f"/api/interviews/{one.id}/meeting/change",
         action="cancel", reason="已协商", revision=one.meeting_request["revision"])
    post(client, headers, change, **data)


def test_candidate_can_only_confirm_one_concurrent_booking(env):
    bookings = two_invitations(env)
    start = common_start(*bookings)
    barrier = Barrier(2)

    def confirm(booking):
        slot = next(s for s in booking["slots"] if s["start_at"] == start)
        barrier.wait(timeout=10)
        return env[0].post(booking["booking_url"] + "/confirm", data={"slot_id": slot["id"]}).status_code

    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(confirm, bookings)) == [200, 409]
