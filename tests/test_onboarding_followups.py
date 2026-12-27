"""入职办理使用当前档案和最新安排，已签发的 Offer 保留原文。"""
from datetime import timedelta

import pytest
from sqlalchemy import select

from app.models import Application, AuditLog, Offer, utc_now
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
