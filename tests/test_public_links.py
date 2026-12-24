import smtplib

import pytest

from app.config import public_url
from app.models import ApplicationStatus
from tests.test_demo_contracts import application, delivery_fields, env, post, ready_offer
from tests.test_onsite_interview import ONSITE


@pytest.mark.parametrize("base", ["", "http://localhost", "https://127.0.0.2:8000", "https://[::1]", "http://0.0.0.0", "http://127.1"])
def test_local_links_are_for_local_mode_only(monkeypatch, base):
    monkeypatch.setenv("APP_PUBLIC_BASE_URL", base)
    assert public_url("/offer/test").endswith("/offer/test")
    monkeypatch.setenv("APP_ENV", "production")
    with pytest.raises(ValueError, match="APP_PUBLIC_BASE_URL"):
        public_url("/offer/test")


def test_offer_address_change_requires_revoke_and_review(env, monkeypatch):
    client, headers, factory = env
    with factory() as session:
        offer, terms = ready_offer(session)
    messages = []
    monkeypatch.setattr(smtplib.SMTP_SSL, "send_message", lambda _, mail: messages.append(mail.get_content()))
    path = f"/api/offers/{offer.id}"
    data = delivery_fields(offer)
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setenv("APP_PUBLIC_BASE_URL", "")
    for action in ("share", "send"):
        assert client.post(f"{path}/{action}", headers=headers, data=data).status_code in (409, 422)
    assert not messages
    monkeypatch.setenv("APP_PUBLIC_BASE_URL", "https://old.example.test")
    old = post(client, headers, path + "/send", **data)["offer_url"]
    assert old in messages[0]
    monkeypatch.setenv("APP_PUBLIC_BASE_URL", "")
    assert path + "/revoke" in client.get(f"/offers?offer_id={offer.id}").text
    monkeypatch.setenv("APP_PUBLIC_BASE_URL", "https://jobs.example.test")
    assert client.post(path + "/send", headers=headers, data=data).status_code == 422 and len(messages) == 1
    assert client.post(path + "/revoke", headers=headers, data={"version": 0}).status_code == 409
    post(client, headers, path + "/revoke", version=1)
    assert client.get(old).status_code == 404
    assert client.post(path + "/send", headers=headers, data=data).status_code == 422
    post(client, headers, path + "/terms", version=1, **terms)
    post(client, headers, path + "/approve", version=2)
    for _ in range(2):
        new = post(client, headers, path + "/send", version=2, recipient=offer.candidate_email)["offer_url"]
    assert new.startswith("https://jobs.example.test/") and new in messages[1] and len(messages) == 2
    assert client.get(old).status_code == 404


def test_missing_public_address_blocks_booking_and_invitation(env, monkeypatch):
    client, headers, factory = env
    with factory() as session:
        record = application(session, ApplicationStatus.INTERVIEW_PENDING)
        email = record.candidate.email
    path = f"/api/applications/{record.id}/schedule"
    booking = post(client, headers, path, **ONSITE)
    data = {"recipient": email, "booking_token": booking["booking_url"].rsplit("/", 1)[1]}
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setenv("APP_PUBLIC_BASE_URL", "")
    assert "APP_PUBLIC_BASE_URL" in client.get("/interviews").text
    assert client.post(path, headers=headers).status_code == 409
    invite = f"/api/interviews/{booking['interview_id']}/send-invite"
    assert client.post(invite, headers=headers, data=data).status_code == 409
