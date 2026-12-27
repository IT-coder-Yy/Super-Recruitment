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
