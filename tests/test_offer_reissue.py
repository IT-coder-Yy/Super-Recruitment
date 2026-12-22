from datetime import timedelta

import pytest
from sqlalchemy import select

from app.models import ApplicationStatus, Offer, OfferApproval, OfferStatus, OnboardingTask, utc_now
from app.services import offers
from tests.test_demo_contracts import application, delivery_fields, env, post, ready_offer


@pytest.mark.parametrize("channel", ["send", "share"])
@pytest.mark.parametrize("late_reply", [False, True])
def test_expired_delivery_needs_a_separate_review(env, monkeypatch, channel, late_reply):
    client, headers, factory = env
    with factory() as session:
        original, terms = ready_offer(session)
        original.application.job.recruitment_type = "internship"
        session.commit()
    path = f"/api/offers/{original.id}"
    create = f"/api/applications/{original.application_id}/offer"
    old = post(client, headers, f"{path}/{channel}", **delivery_fields(original))["offer_url"]
    now = utc_now() + timedelta(days=4)
    monkeypatch.setattr(offers, "utc_now", lambda: now)
    page = client.get(old).text
    assert "已过期" in page and all(x not in page for x in (terms["salary"], original.candidate_name, "接受 Offer"))
    assert client.get("/api/offers").json()[0]["status"] == "expired"
    if late_reply:
        assert client.post(old + "/respond", data={"accepted": "true"}, follow_redirects=False).status_code == 303
    assert create in client.get(f"/offers?offer_id={original.id}").text
    terms["expires_at"] = (now + timedelta(days=3)).isoformat()
    assert client.post(path + "/terms", headers=headers, data=dict(terms, version=1)).status_code == 409
    new = post(client, headers, create)
    assert new["status"] == "draft" and new["offer_id"] != original.id
    assert post(client, headers, create)["offer_id"] == new["offer_id"]
    path = f"/api/offers/{new['offer_id']}"
    assert client.post(path + "/share", headers=headers, data={"version": 0}).status_code == 409
    post(client, headers, path + "/terms", version=0, **terms)
    post(client, headers, path + "/approve", version=1)
    url = post(client, headers, f"{path}/{channel}", **delivery_fields(original))["offer_url"]
    assert old != url and terms["salary"] in client.get(url).text
    assert client.post(old + "/respond", data={"accepted": "true"}).status_code == 422
    with factory() as session:
        saved = session.get(Offer, original.id)
        assert saved.status == OfferStatus.EXPIRED and saved.content == original.content and len(saved.approvals) == 2
        assert not saved.responded_at and not session.scalar(select(OnboardingTask.id))
    stats = client.get("/api/dashboard/summary").json()["by_recruitment_type"]
    same = stats["internship"]
    assert (same["applications"], same["total_offers"], same["offer_resends"]) == (1, 2, 1)
    assert same["offer_conversion_rate"] == 100 and stats["autumn"]["offer_conversion_rate"] == 0


def test_conversion_starts_at_first_submission(env):
    client, headers, factory = env
    with factory() as session:
        _, terms = ready_offer(session)
        draft = offers.create_offer(session, application(session, ApplicationStatus.OFFER_PENDING).id)
        session.add(OfferApproval(offer_id=draft.id))  # 旧版空草稿自带一条无快照的待审记录
        session.commit()
    summary = "/api/dashboard/summary"
    assert client.get(summary).json()["offer_conversion_rate"] == 50
    post(client, headers, f"/api/offers/{draft.id}/terms", version=0, **terms)
    assert client.get(summary).json()["offer_conversion_rate"] == 100
    post(client, headers, f"/api/offers/{draft.id}/return", version=1, reason="修改条款")
    assert client.get(summary).json()["offer_conversion_rate"] == 100


@pytest.mark.parametrize("accepted, label", [("true", "已接受"), ("false", "已拒绝")])
def test_deadline_hides_answered_terms_but_preserves_result(env, monkeypatch, accepted, label):
    client, headers, factory = env
    with factory() as session:
        offer, terms = ready_offer(session)
    url = post(client, headers, f"/api/offers/{offer.id}/share", version=1)["offer_url"]
    client.post(url + "/respond", data={"accepted": accepted})
    monkeypatch.setattr(offers, "utc_now", lambda: utc_now() + timedelta(days=4))
    page = client.get(url).text
    assert label in page and "已过期" not in page and terms["salary"] not in page
    assert terms["salary"] in client.get(f"/offers?offer_id={offer.id}").text
