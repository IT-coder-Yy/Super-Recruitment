"""核对页面实际确认的版本和收件人，旧链接不能再披露薪资或推进入职。"""
from datetime import timedelta
import re
import smtplib

import pytest
from sqlalchemy import select

from app.models import ApplicationStatus, Notification, Offer, OfferStatus, OnboardingTask, utc_now
from app.services.periodic import recover_inflight, run_followups
from tests.test_demo_contracts import delivery_fields, env, post, ready_offer


def test_returned_version_and_stale_send_forms_cannot_release(env, monkeypatch):
    client, headers, factory = env
    with factory() as session:
        offer, terms = ready_offer(session)
    path = f"/api/offers/{offer.id}"
    page = client.get(f"/offers?offer_id={offer.id}").text
    forms = re.findall(rf'<form [^>]*action="{path}/send"[^>]*>(.*?)</form>', page, re.S)
    assert len(forms) == 2
    stale = {"version": "1", "recipient": offer.candidate_email}
    for form in forms:
        assert dict(re.findall(r'name="(\w+)" value="([^"]+)"', form)) == stale
        confirm = re.search(r'data-confirm="([^"]+)"', form)[1]
        assert all(x in confirm for x in (offer.candidate_name, offer.candidate_email, terms["salary"]))
    post(client, headers, path + "/terms", version=1, **dict(terms, salary="500 元/天"))
    post(client, headers, path + "/return", version=2, reason="复核")
    assert not run_followups(factory, now=utc_now() + timedelta(days=2))
    for action in ("approve", "share"):
        blocked = client.post(f"{path}/{action}", headers=headers, data={"version": 2})
        assert blocked.status_code in {409, 422}
    post(client, headers, path + "/terms", version=2, **dict(terms, salary="500 元/天"))
    post(client, headers, path + "/approve", version=3)
    sent = []
    monkeypatch.setattr(smtplib.SMTP_SSL, "send_message", lambda _, mail: sent.append(mail))
    for payload in ({}, stale, {"version": 3, "recipient": "other@example.test"}):
        assert client.post(path + "/send", headers=headers, data=payload).status_code == 422
    assert not sent
    for _ in range(2):
        assert post(client, headers, path + "/send", version=3, recipient=offer.candidate_email)["ok"]
    assert len(sent) == 1 and "500 元/天" in sent[0].get_content()
