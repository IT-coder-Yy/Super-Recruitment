"""入职办理使用当前档案和最新安排，已签发的 Offer 保留原文。"""
from datetime import timedelta

import pytest
from sqlalchemy import select

from app.models import Application, AuditLog, FollowUpStatus, FollowUpTask, Offer, OnboardingTask, utc_now
from app.services import offers
from app.services.periodic import recover_inflight, run_account_followups
from tests.test_account_isolation import secure_env
from tests.test_demo_contracts import env, post, ready_offer
from tests.test_single_hire import prepare


def accept(client, headers, offer):
    url = post(client, headers, f"/api/offers/{offer.id}/share", version=offer.terms["revision"])["offer_url"]
    assert client.post(url + "/respond", data={"accepted": "true"}, follow_redirects=False).status_code == 303


def accepted_tomorrow(env, today, kind="autumn"):
    client, headers, factory = env
    with factory() as db:
        offer, terms = ready_offer(db)
        offer.application.job.recruitment_type = kind
        terms["report_time"] = (today + timedelta(days=1)).isoformat()
        offers.save_offer_terms(db, offer.id, terms, version=1)
        offers.approve_offer(db, offer.id, version=2)
        db.commit()
    accept(client, headers, offer)
    return offer


def card(client, kind):
    columns = client.get("/", params={"recruitment_type": kind}).context["workbench"]["columns"]
    item, = next(column["cards"] for column in columns if column["key"] == "onboarding")
    return item


@pytest.mark.parametrize("kind,finish", [("autumn", "join"), ("internship", "withdraw")])
def test_onboarding_schedule_controls_tasks_and_one_current_reminder(env, kind, finish):
    client, headers, factory = env
    now = utc_now()
    today = offers.beijing_time(now).date()
    offer = accepted_tomorrow(env, today, kind)
    path = f"/api/applications/{offer.application_id}/onboarding"

    def check(day):
        run_account_followups(factory, now=now)
        assert run_account_followups(factory, now=now) == 0
        reminders = [t for t in client.get("/api/follow-ups").json() if t["status"] == "open"]
        if day is None:
            assert not reminders
            return
        assert [r["due_at"][:10] for r in reminders] == [day]
        assert ("预计报到", day) in card(client, kind)["facts"]
        return reminders[0]["id"]

    first = check(offer.report_time)
    tasks = client.get("/api/onboarding").json()
    assert len(tasks) == 4 and {t["due_at"][:10] for t in tasks} == {offer.report_time}
    post(client, headers, f"/api/onboarding/{tasks[0]['id']}/complete")
    for version, days in enumerate([1, 2, 10, 3, 1]):
        day = (today + timedelta(days=days)).isoformat()
        post(client, headers, path, action="defer" if days in (2, 10) else "update", version=version,
             expected_date=day, location="一楼前台", note="与本人核实")
        # 两次扫描之间打开跟进中心也不能看到过期安排。
        pending = [r for r in client.get("/api/follow-ups").json() if r["status"] == "open"]
        if version == 1:
            assert [(r["id"], r["due_at"][:10]) for r in pending] == [(first, day)]
        if days > 3:
            assert not pending
        current = check(day if days <= 3 else None)
        if version in (0, 1):
            assert current == first  # 原样登记、范围内延期均不重发
        if days <= 3:
            for item in client.get("/api/onboarding").json():
                assert item["due_at"][:10] == (day if item["status"] == "open" else offer.report_time)
    if finish == "join":
        for task in tasks[1:]:
            post(client, headers, f"/api/onboarding/{task['id']}/complete")
        post(client, headers, path, action=finish, version=5, actual_date=today.isoformat(), note="已确认")
    else:
        post(client, headers, path, action=finish, version=5, withdraw_reason="本人确认放弃", withdraw_confirmed="on")
    check(None)
    with factory() as db:
        assert offers.offer_snapshot(db.get(Offer, offer.id)) == offers.offer_snapshot(offer)


def test_reporting_day_is_inclusive_and_manual_completion_survives_note_edits(env):
    client, headers, factory = env
    now = utc_now()
    today = offers.beijing_time(now).date()
    offer = accepted_tomorrow(env, today)
    path = f"/api/applications/{offer.application_id}/onboarding"
    post(client, headers, path, version=0, action="update", expected_date=today.isoformat(), location="前台")
    assert run_account_followups(factory, now=now) == 1
    reminder, = client.get("/api/follow-ups").json()
    post(client, headers, f"/api/follow-ups/{reminder['id']}/resolve")
    post(client, headers, path, version=1, action="update", note="已核实报到日")
    assert run_account_followups(factory, now=now) == 0
    assert [row["status"] for row in client.get("/api/follow-ups").json()] == ["resolved"]


def test_daily_scans_replace_previous_reminder_instead_of_stacking_generic_followups(env):
    client, headers, factory = env
    now = utc_now()
    today = offers.beijing_time(now).date()
    offer = accepted_tomorrow(env, today)
    day = (today + timedelta(days=3)).isoformat()
    post(client, headers, f"/api/applications/{offer.application_id}/onboarding",
         version=0, action="defer", expected_date=day, location="前台", note="本人已确认延期")
    for offset in range(4):
        scan = now + timedelta(days=offset)
        assert run_account_followups(factory, now=scan) == 1
        assert run_account_followups(factory, now=scan) == 0
        reminder, = [r for r in client.get("/api/follow-ups").json() if r["status"] == "open"]
        assert reminder["due_at"][:10] == day


def test_overdue_reminder_survives_switching_dates_but_respects_manual_completion(env):
    client, headers, factory = env
    now = utc_now()
    today = offers.beijing_time(now).date()
    offer = accepted_tomorrow(env, today)
    with factory.begin() as db:
        db.get(Application, offer.application_id).status_changed_at = now - timedelta(days=2, hours=1)
    path = f"/api/applications/{offer.application_id}/onboarding"

    def change(version, days):
        post(client, headers, path, version=version, action="update", note="本人确认",
             expected_date=(today + timedelta(days=days)).isoformat(), location="前台")
        run_account_followups(factory, now=now)
        assert run_account_followups(factory, now=now) == 0
        return [r for r in client.get("/api/follow-ups").json() if r["status"] == "open"]

    generic, = change(0, 8)
    assert generic["reason"] == "入职办理待跟进"
    arrival, = change(1, 1)
    assert arrival["due_at"][:10] == offer.report_time
    with factory.begin() as db:
        db.get(Application, offer.application_id).owner = "接手人"
    assert change(2, 8) == [generic]
    with factory() as db:
        assert db.get(FollowUpTask, generic["id"]).owner == "接手人"
    post(client, headers, f"/api/follow-ups/{generic['id']}/resolve")
    assert len(change(3, 1)) == 1
    assert not change(4, 8)


@pytest.mark.parametrize("overdue,short_key", [(False, False), (False, True), (True, False)])
@pytest.mark.parametrize("manual", [False, True])
def test_upgrade_restores_only_automatically_closed_onboarding_reminders(env, overdue, short_key, manual):
    client, headers, factory = env
    now = utc_now()
    today = offers.beijing_time(now).date()
    offer = accepted_tomorrow(env, today)
    day = (today + timedelta(days=8 if overdue else 2)).isoformat()
    if overdue:
        with factory.begin() as db:
            app = db.get(Application, offer.application_id)
            app.status_changed_at = now - timedelta(days=2, hours=1)
            app.extra_data = {"onboarding": {"expected_date": day}}
    assert run_account_followups(factory, now=now) == 1
    first, = client.get("/api/follow-ups").json()
    if manual:
        post(client, headers, f"/api/follow-ups/{first['id']}/resolve")
    with factory.begin() as db:
        # 旧版移出提醒范围和人工办结均写完成时间。当天改回时，原记录挡住了新提醒。
        app = db.get(Application, offer.application_id)
        app.extra_data = {"onboarding": {"expected_date": day, "revision": 3}}
        app.owner = "接手人"
        task = db.get(FollowUpTask, first["id"])
        if short_key:
            task.window_key = task.window_key.partition("/")[0]
        if not manual:
            task.status, task.resolved_at = FollowUpStatus.RESOLVED, now
    for _ in range(2):
        with factory.begin() as db:
            recover_inflight(db)
        current, = client.get("/api/follow-ups").json()
        assert current["id"] == first["id"] and current["status"] == ("resolved" if manual else "open")
        assert current["due_at"][:10] == (first["due_at"][:10] if manual or overdue else day)
        if not manual:
            with factory() as db:
                assert db.get(FollowUpTask, first["id"]).owner == "接手人"
        assert run_account_followups(factory, now=now) == 0


def test_upgrade_aligns_pending_deadlines_with_legacy_registration(env):
    client, headers, factory = env
    now = utc_now()
    today = offers.beijing_time(now).date()
    offer = accepted_tomorrow(env, today)
    first = client.get("/api/onboarding").json()[0]
    post(client, headers, f"/api/onboarding/{first['id']}/complete")
    done = client.get("/api/onboarding?status=done").json()
    assert run_account_followups(factory, now=now) == 1
    reminder, = client.get("/api/follow-ups").json()
    day = (today + timedelta(days=2)).isoformat()
    with factory.begin() as db:
        # 旧版延期只保存新登记，提醒仍指向原报到日，准备事项固定三天后截止。
        app = db.get(Application, offer.application_id)
        app.extra_data = {"onboarding": {"expected_date": day, "state": "deferred", "revision": 2}}
        app.status_changed_at = now - timedelta(days=2, hours=1)
        db.add(FollowUpTask(target_type="application", target_id=app.id, rule_code="onboarding_pending",
                            window_key="legacy", due_at=now - timedelta(hours=1)))
        for task in db.scalars(select(OnboardingTask).where(OnboardingTask.status == "open")):
            task.due_at = now + timedelta(days=3)
    for _ in range(2):
        with factory.begin() as db:
            recover_inflight(db)
            assert offers.offer_snapshot(db.get(Offer, offer.id)) == offers.offer_snapshot(offer)
        assert ("预计报到", day) in card(client, "autumn")["facts"]
        assert [t["due_at"][:10] for t in client.get("/api/onboarding?status=open").json()] == [day] * 3
        assert client.get("/api/onboarding?status=done").json() == done
        current, = [r for r in client.get("/api/follow-ups").json() if r["status"] == "open"]
        assert current["id"] == reminder["id"] and current["due_at"][:10] == day
        assert run_account_followups(factory, now=now) == 0


@pytest.mark.parametrize("kind", ["autumn", "internship"])
def test_current_candidate_name_finds_all_tasks_without_rewriting_offer(secure_env, kind):
    client, other, headers, _, factory, _ = secure_env
    offer = prepare(secure_env, 0, "开发岗", kind=kind)
    accept(client, headers, offer)
    tasks = client.get("/api/onboarding").json()
    post(client, headers, f"/api/onboarding/{tasks[0]['id']}/complete")
    before = client.get("/api/onboarding").json()
    with factory() as db:
        candidate = db.get(Application, offer.application_id).candidate
    post(client, headers, f"/api/candidates/{candidate.id}/profile", name="新姓名",
         version=candidate.structured_data["revision"])
    params = {"recruitment_type": kind, "q": "新姓名"}
    after = client.get("/api/onboarding", params=params).json()
    assert len(after) == 4 and after == [dict(task, candidate_name="新姓名") for task in before]
    html = client.get("/onboarding", params=params).text
    assert html.count(">新姓名</a>") == 5 and candidate.name not in html
    assert not client.get("/api/onboarding", params={"q": candidate.name}).json()
    assert not other.get("/api/onboarding", params=params).json()
    with factory() as db:
        assert offers.offer_snapshot(db.get(Offer, offer.id)) == offers.offer_snapshot(offer)


def test_supplement_keeps_existing_progress_until_explicit_confirmation(env):
    client, headers, factory = env
    today = offers.beijing_time(utc_now()).date()
    offer = accepted_tomorrow(env, today)
    path = f"/api/applications/{offer.application_id}/onboarding"
    post(client, headers, path, version=0, action="update", expected_date=offer.report_time, location="一楼")
    for item in client.get("/api/onboarding").json():
        post(client, headers, f"/api/onboarding/{item['id']}/complete")
    done = client.get("/api/onboarding?status=done").json()
    day = (today + timedelta(days=2)).isoformat()
    info = dict(expected_date=day, location="三楼", note="补在读证明")
    invalid = dict(info, action="needs_supplement", version=1, location="  ")
    assert client.post(path, headers=headers, data=invalid).status_code == 409
    post(client, headers, path, version=1, action="needs_supplement", **info)
    page = client.get("/onboarding?status=open").text
    assert f'value="{day}"' in page and 'value="三楼"' in page and "核实补件" in page
    assert 'value="update">保存登记，仍待补件' in page and 'value="confirm_supplement"' in page
    extra, = client.get("/api/onboarding?status=open").json()
    assert extra["application_id"] == offer.application_id and extra["title"] == "补充入职材料"
    assert client.post(f"/api/onboarding/{extra['id']}/complete", headers=headers).status_code == 422
    post(client, headers, path, version=2, action="update", **info)
    post(client, headers, path, version=3, action="update", note="已提醒")
    post(client, headers, path, version=4, action="defer", note="已协商延期", expected_date=(today + timedelta(days=3)).isoformat())
    assert client.get("/api/onboarding?status=done").json() == done
    assert [t["id"] for t in client.get("/api/onboarding?status=open").json()] == [extra["id"]]
    assert client.get("/api/dashboard/summary").json()["onboarding_open"] == 1
    assert "需补充材料" in card(client, "autumn")["note"]
    arrival = dict(action="join", actual_date=today.isoformat(), note="现场核实")
    assert client.post(path, headers=headers, data=dict(arrival, version=5)).status_code == 409
    assert client.post(path, headers=headers, data={"action": "confirm_supplement", "version": 2}).status_code == 409
    assert post(client, headers, path, version=5, action="confirm_supplement", note="学籍已核实")["status"] == "onboarding"
    assert client.get("/api/dashboard/summary").json()["onboarding_open"] == 0
    assert not client.get("/api/onboarding?status=open").json()
    assert post(client, headers, path, version=6, **arrival)["status"] == "joined"
    with factory() as db:
        assert offers.offer_snapshot(db.get(Offer, offer.id)) == offers.offer_snapshot(offer)
        log = db.scalar(select(AuditLog).where(AuditLog.action == "onboarding.confirm_supplement"))
        assert log.before_data["state"] == "needs_supplement" and log.after_data["state"] == "preparing"


def test_restart_restores_a_single_legacy_supplement_task(env):
    client, _, factory = env
    offer = accepted_tomorrow(env, offers.beijing_time(utc_now()).date())
    with factory.begin() as db:
        app = db.get(Application, offer.application_id)
        app.extra_data = {"onboarding": {"state": "needs_supplement", "revision": 1, "note": "缺材料"}}
    for _ in range(2):
        with factory.begin() as db:
            recover_inflight(db)
    supplement, = client.get("/api/onboarding?q=补充入职材料").json()
    assert supplement["status"] == "open"


@pytest.mark.parametrize("registered", [False, True])
def test_first_supplement_may_keep_but_not_backdate_reporting_day(env, monkeypatch, registered):
    client, headers, factory = env
    now = utc_now()
    today = offers.beijing_time(now).date()
    offer = accepted_tomorrow(env, today)
    path = f"/api/applications/{offer.application_id}/onboarding"
    day = (today + timedelta(days=2)).isoformat() if registered else offer.report_time
    if registered:
        post(client, headers, path, action="update", version=0, expected_date=day, location="一楼")
    monkeypatch.setattr("app.services.onboarding.utc_now", lambda: now + timedelta(days=3))
    data = dict(action="needs_supplement", version=int(registered), location="三楼", note="补证明")
    for invalid in (dict(data, expected_date=today.isoformat()), dict(data, action="defer", expected_date=day)):
        assert client.post(path, headers=headers, data=invalid).status_code == 409
    post(client, headers, path, **data, expected_date=day)
    extra, = client.get("/api/onboarding?q=补充入职材料").json()
    assert extra["status"] == "open" and extra["due_at"][:10] == day
    with factory() as db:
        info = db.get(Application, offer.application_id).extra_data["onboarding"]
        assert info["expected_date"] == day and info["location"] == "三楼"
        assert offers.offer_snapshot(db.get(Offer, offer.id)) == offers.offer_snapshot(offer)
