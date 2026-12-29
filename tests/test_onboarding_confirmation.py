"""入职登记、历史到岗复核和放弃办理的服务端约束。"""
import csv
from datetime import datetime, time, timedelta, timezone
from io import StringIO
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select

from app.models import Application, ApplicationStatus, AuditLog, Offer, OnboardingTask, utc_now
from app.services import offers
from tests.test_demo_contracts import env, post
from tests.test_onboarding_followups import accepted_tomorrow


def complete_tasks(client, headers):
    for task in client.get("/api/onboarding?status=open").json():
        post(client, headers, f"/api/onboarding/{task['id']}/complete")


def test_blank_location_cannot_register_or_finish_a_legacy_arrangement(env):
    client, headers, factory = env
    today = offers.beijing_time(utc_now()).date()
    offer = accepted_tomorrow(env, today)
    path = f"/api/applications/{offer.application_id}/onboarding"
    for blank in ("   ", "\t　"):
        response = client.post(path, headers=headers, data=dict(
            action="update", version=0, expected_date=offer.report_time, location=blank, note="待核对"))
        assert response.status_code == 409 and "报到地点" in response.text
    yesterday = (today - timedelta(days=1)).isoformat()
    with factory.begin() as db:
        app = db.get(Application, offer.application_id)
        assert "onboarding" not in (app.extra_data or {})
        app.extra_data = {"onboarding": dict(state="preparing", revision=1, location="  ", expected_date=yesterday)}
    complete_tasks(client, headers)
    arrival = dict(action="join", actual_date=today.isoformat(), note="HR 现场核实")
    response = client.post(path, headers=headers, data=dict(arrival, version=1))
    assert response.status_code == 409 and "报到地点" in response.text
    post(client, headers, path, action="update", version=1, expected_date=yesterday, location="　园区三楼 ")
    assert post(client, headers, path, version=2, **arrival)["status"] == "joined"
    with factory() as db:
        registration = db.get(Application, offer.application_id).extra_data["onboarding"]
        assert registration["location"] == "园区三楼" and registration["expected_date"] == yesterday


@pytest.mark.parametrize("anchor", ["applied_at", "created_at", "responded_at"])
def test_historical_arrival_needs_confirmation_bound_to_the_date(env, anchor):
    client, headers, factory = env
    today = offers.beijing_time(utc_now()).date()
    offer = accepted_tomorrow(env, today)
    path = f"/api/applications/{offer.application_id}/onboarding"
    post(client, headers, path, action="update", version=0, expected_date=offer.report_time, location="前台")
    complete_tasks(client, headers)
    # 北京时间当天零点在 UTC 仍是前一天，只有待测字段在当天。
    midnight = datetime.combine(today, time.min, ZoneInfo("Asia/Shanghai")).astimezone(timezone.utc)
    old = midnight - timedelta(days=400)
    actual = (today - timedelta(days=365)).isoformat()
    with factory.begin() as db:
        accepted = db.get(Offer, offer.id)
        accepted.responded_at = midnight if anchor == "responded_at" else old
        accepted.application.created_at = midnight if anchor == "created_at" else old
        accepted.application.applied_at = midnight if anchor == "applied_at" else None

    def exported_date():
        rows = client.get("/api/exports/recruitment.csv").content.decode("utf-8-sig")
        return next(csv.DictReader(StringIO(rows)))["实际到岗日期"]

    page = f"/onboarding?application_id={offer.application_id}"
    arrival = dict(action="join", version=1, actual_date=actual, note="查阅历史签到表")
    for proof in ({}, {"confirm_actual_date": today.isoformat()}):
        response = client.post(path, headers=headers, data={**arrival, **proof})
        assert response.status_code == 409 and "核实" in response.text
    with factory() as db:
        app = db.get(Application, offer.application_id)
        assert app.status == ApplicationStatus.ONBOARDING and app.extra_data["onboarding"]["revision"] == 1
        assert not db.scalar(select(AuditLog.id).where(AuditLog.action == "onboarding.join"))
    before = client.get("/api/dashboard/summary").json()
    assert before["funnel"]["onboarded"] == 0 and before["arrivals"] == []
    assert exported_date() == ""
    assert f'data-arrival-reference="{today}"' in client.get(page).text
    assert post(client, headers, path, confirm_actual_date=actual, **arrival)["status"] == "joined"
    assert f"实际到岗：{actual}" in client.get(page).text
    after = client.get("/api/dashboard/summary").json()
    assert after["funnel"]["onboarded"] == 1 and after["arrivals"] == [{"date": actual, "count": 1}]
    assert f"<td>{actual}</td><td>1</td>" in client.get("/dashboard").text
    assert exported_date() == actual
    with factory() as db:
        log = db.scalar(select(AuditLog).where(AuditLog.action == "onboarding.join"))
        assert log.after_data["actual_date"] == actual and log.after_data["early_arrival_confirmed"] is True


def test_withdraw_requires_own_reason_and_confirmation_and_keeps_original_record(env):
    client, headers, factory = env
    today = offers.beijing_time(utc_now()).date()
    offer = accepted_tomorrow(env, today)
    path = f"/api/applications/{offer.application_id}/onboarding"
    previous = "明天参加培训，已确认来司"
    post(client, headers, path, action="update", version=0, expected_date=offer.report_time, location="前台", note=previous)
    first, *pending = client.get("/api/onboarding").json()
    post(client, headers, f"/api/onboarding/{first['id']}/complete")
    # 即使只查看一条已完成事项，放弃提示也应包含同一投递的所有未完成事项。
    page = client.get(f"/onboarding?task_id={first['id']}").text
    assert 'name="withdraw_reason"' in page and "data-unsaved-warning" in page
    assert all(task["title"] in page for task in pending)
    reason = "本人来电确认接受其他工作"
    withdraw = dict(action="withdraw", version=1, note=previous)
    for fields in ({}, {"withdraw_reason": "  ", "withdraw_confirmed": "on"},
                   {"withdraw_reason": reason}, {"withdraw_reason": reason, "withdraw_confirmed": "false"}):
        response = client.post(path, headers=headers, data={**withdraw, **fields})
        assert response.status_code == 409 and "放弃" in response.text
    assert len(client.get("/api/onboarding?status=open").json()) == len(pending)
    with factory() as db:
        app = db.get(Application, offer.application_id)
        assert app.status == ApplicationStatus.ONBOARDING and app.extra_data["onboarding"]["note"] == previous
        assert not db.scalar(select(AuditLog.id).where(AuditLog.action == "onboarding.withdraw"))
    result = post(client, headers, path, **withdraw, withdraw_reason=reason, withdraw_confirmed="on")
    assert result["status"] == "onboarding_withdrawn"
    assert [row["id"] for row in client.get("/api/onboarding?status=done").json()] == [first["id"]]
    assert {t["id"] for t in client.get("/api/onboarding?status=cancelled").json()} == {t["id"] for t in pending}
    with factory() as db:
        app = db.get(Application, offer.application_id)
        assert app.decision_reason == reason
        assert all(db.get(OnboardingTask, t["id"]).note == reason for t in pending)
        log = db.scalar(select(AuditLog).where(AuditLog.action == "onboarding.withdraw"))
        assert log.before_data["note"] == log.after_data["note"] == previous
        assert log.after_data["withdraw_reason"] == reason
    page = client.get(f"/onboarding?application_id={offer.application_id}").text
    assert previous in page and reason in page
