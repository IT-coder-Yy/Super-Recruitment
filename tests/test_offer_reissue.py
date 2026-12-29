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


@pytest.mark.parametrize("channel", ["send", "share"])
def test_acceptance_counts_issued_applications_even_after_expiry(env, monkeypatch, channel):
    client, headers, factory = env
    with factory() as session:
        first, _ = ready_offer(session)
        second, terms = ready_offer(session)
    link = post(client, headers, f"/api/offers/{first.id}/share", version=1)["offer_url"]
    assert client.post(link + "/respond", data={"accepted": "true"}).status_code == 200
    post(client, headers, f"/api/offers/{second.id}/{channel}", **delivery_fields(second))

    def rates():
        data = client.get("/api/dashboard/summary?recruitment_type=autumn").json()
        return data["accepted_offers"], data["offer_acceptance_rate"], data["offer_resends"]

    assert rates() == (1, 50, 0)
    now = utc_now() + timedelta(days=4)
    monkeypatch.setattr(offers, "utc_now", lambda: now)
    new = post(client, headers, f"/api/applications/{second.application_id}/offer")
    assert rates() == (1, 50, 0)
    path = f"/api/offers/{new['offer_id']}"
    terms["expires_at"] = (now + timedelta(days=3)).isoformat()
    post(client, headers, path + "/terms", version=0, **terms)
    post(client, headers, path + "/approve", version=1)
    assert rates() == (1, 50, 0)
    replacement = post(client, headers, path + "/share", version=1)["offer_url"]
    assert rates() == (1, 50, 1)
    assert client.post(replacement + "/respond", data={"accepted": "true"}).status_code == 200
    assert rates() == (2, 100, 1)


def test_verified_old_email_counts_without_reopening_the_link(env, monkeypatch):
    client, headers, factory = env
    with factory() as db:
        first, _ = ready_offer(db)
        second, terms = ready_offer(db)
        person = second.application.candidate
    link = post(client, headers, f"/api/offers/{first.id}/share", version=1)["offer_url"]
    assert client.post(link + "/respond", data={"accepted": "true"}).status_code == 200
    path = f"/api/offers/{second.id}"

    def timeout(*args):
        raise TimeoutError("等待回执超时")

    with monkeypatch.context() as patch:
        patch.setattr(offers.smtplib.SMTP_SSL, "send_message", timeout)
        pending = post(client, headers, path + "/send", **delivery_fields(second))
    assert "邮件送达待核实" in client.get("/").text
    page = client.get(f"/offers?offer_id={second.id}")
    assert page.context["release_labels"][second.id] == "邮件送达待核实"
    assert second.id not in page.context["reply_ids"]
    assert client.get("/api/dashboard/summary").json()["offer_acceptance_rate"] == 100
    email = "new@example.test"
    post(client, headers, f"/api/candidates/{person.id}/profile", email=email, version=1)
    post(client, headers, f"/api/notifications/{pending['notification_id']}/verify", delivered="true", note="已核实")
    assert client.get("/api/dashboard/summary").json()["offer_acceptance_rate"] == 50
    with factory() as db:
        old = db.get(Offer, second.id)
        assert old.status == OfferStatus.DRAFT and not old.candidate_token
    post(client, headers, path + "/terms", version=1, candidate_name=person.name, candidate_email=email, **terms)
    post(client, headers, path + "/approve", version=2)
    post(client, headers, path + "/send", version=2, recipient=email)
    assert client.get("/api/dashboard/summary").json()["offer_resends"] == 1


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
