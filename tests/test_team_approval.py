"""指定主管只能核对并审批所属经办人已提交的条款。"""
from datetime import timedelta
import sys

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from app import accounts, main
from app.db import create_db_engine, init_db
from app.models import ApplicationStatus, AuditLog, Interview, InterviewStatus, Offer, OfferStatus, User, utc_now
from app.ownership import account_scope
from app.services import offers
from tests.test_account_isolation import login, secure_env
from tests.test_demo_contracts import application, early_feedback, post


def test_configure_approver_on_upgraded_accounts(monkeypatch):
    engine = create_db_engine("sqlite://")
    factory = sessionmaker(engine)
    with engine.begin() as db:
        db.exec_driver_sql("CREATE TABLE users (id INTEGER PRIMARY KEY, username TEXT, normalized_username TEXT, "
                           "password_hash TEXT, created_at DATETIME, updated_at DATETIME)")
        db.exec_driver_sql("INSERT INTO users (id, username, normalized_username) VALUES (1, 'hr-a', 'hr-a')")
    init_db(engine)
    with factory.begin() as db:
        owner = db.get(User, 1)
        assert owner.offer_approver_id is None
        owner.is_admin = True
        manager = accounts.create_account(db, "manager", "synthetic-password-123", approve_offers=True).id
        accounts.create_account(db, "hr-b", "synthetic-password-123")
        accounts.create_account(db, "inactive", "synthetic-password-123", admin=True).is_active = False

    monkeypatch.setattr(accounts, "engine", engine)
    monkeypatch.setattr(accounts, "SessionLocal", factory)
    monkeypatch.setattr(accounts, "init_db", lambda: init_db(engine))

    def update(*args):
        monkeypatch.setattr(sys, "argv", ["accounts", "update", "hr-a", *args])
        accounts.main()

    update("--offer-approver", " Manager ")
    for invalid in ("hr-a", "hr-b", "inactive", "missing"):
        with pytest.raises(ValueError, match="审批权"):
            update("--offer-approver", invalid)
    with factory() as db:
        assert db.get(User, 1).offer_approver_id == manager
    update("--clear-offer-approver")
    with factory() as db:
        assert db.get(User, 1).offer_approver_id is None
        logs = db.scalars(select(AuditLog).filter_by(action="account.permissions_updated").order_by(AuditLog.id))
        assert [(x.before_data["offer_approver_id"], x.after_data["offer_approver_id"]) for x in logs] == [
            (None, manager), (manager, None)]
    engine.dispose()


def test_upgrade_only_reopens_unsubmitted_drafts(secure_env):
    factory, (aid, _) = secure_env[-2:]
    with account_scope(aid), factory() as db:
        empty, submitted = [offers.create_offer(db, application(db, ApplicationStatus.OFFER_PENDING).id)
                            for _ in range(2)]
        empty.status = submitted.status = OfferStatus.PENDING_APPROVAL
        submitted.terms = {"revision": 1, "salary": "300 元/天", "subsidy": "无"}
        db.connection().exec_driver_sql("DELETE FROM app_schema_versions WHERE version = 12")
        db.commit()
        engine = db.get_bind()
    init_db(engine)
    with factory() as db:
        assert db.get(Offer, empty.id).status == OfferStatus.DRAFT
        assert db.get(Offer, submitted.id).status == OfferStatus.PENDING_APPROVAL


def test_only_designated_manager_can_review_submitted_terms(secure_env, monkeypatch):
    a, b, ha, hb, factory, (aid, bid) = secure_env
    messages = []
    monkeypatch.setattr(offers, "send_wecom_notification", lambda text: messages.append(text) or {"ok": True})
    with factory.begin() as db:
        uid = accounts.create_account(db, "manager", "synthetic-password-123", approve_offers=True).id
        accounts.create_account(db, "outside", "synthetic-password-123", admin=True)
        for owner in (aid, bid):
            db.get(User, owner).offer_approver_id = uid

    def draft(client, headers, owner):
        with account_scope(owner), factory() as db:
            record = application(db, ApplicationStatus.INTERVIEW_CONFIRMED)
            interview = Interview(application_id=record.id, status=InterviewStatus.CONFIRMED)
            db.add(interview)
            db.commit()
        oid = post(client, headers, f"/api/interviews/{interview.id}/feedback",
                   result="通过", comment="仅经办人可见的反馈", next_action="offer", **early_feedback())["offer_id"]
        with factory() as db:
            offer = db.get(Offer, oid)
            assert offer.status == OfferStatus.DRAFT and not offer.approvals
        return offer

    first, second = draft(a, ha, aid), draft(b, hb, bid)
    one, two = f"/api/offers/{first.id}", f"/api/offers/{second.id}"
    now = utc_now()
    terms = dict(company_name="示例公司", job_title="开发", salary="300 元/天", subsidy="无",
                 office_location="办公区", report_location="前台", report_time=(now + timedelta(days=7)).date(),
                 expires_at=(now + timedelta(days=3)).isoformat())
    with TestClient(main.app) as manager, TestClient(main.app) as outside:
        hm, hx = login(manager, "manager"), login(outside, "outside")
        assert not messages and not manager.get("/offers").context["team_offers"]
        post(a, ha, one + "/terms", version=0, **terms)
        post(b, hb, two + "/terms", version=0, **terms)
        page = manager.get("/offers?recruitment_type=all")
        assert len(page.context["team_offers"]) == len(messages) == 2
        assert "300 元/天" in page.text and "仅经办人可见的反馈" not in page.text
        assert manager.get("/api/offers").json() == []
        assert manager.get(f"/offers?offer_id={first.id}").status_code == 403
        assert manager.post(one + "/terms", headers=hm, data=dict(terms, version=1)).status_code == 403
        assert not outside.get("/offers").context["team_offers"]
        for client, headers in ((a, ha), (b, hb), (outside, hx)):
            assert client.post(one + "/approve", headers=headers, data={"version": 1}).status_code == 403
            assert client.post(two + "/return", headers=headers, data={"version": 1, "reason": "修改"}).status_code == 403
        with factory.begin() as db:
            db.get(User, uid).can_approve_offers = False
        # 已通过登录校验的请求，在真正写入前也可能被撤权。
        with account_scope(uid), factory() as db, pytest.raises(HTTPException) as denied:
            main.require_offer_approval(first.id, page.context["request"], db)
        assert denied.value.status_code == 403
        assert not manager.get("/offers").context["team_offers"]
        assert manager.post(one + "/approve", headers=hm, data={"version": 1}).status_code == 403
        with factory.begin() as db:
            db.get(User, uid).can_approve_offers = True
        post(manager, hm, one + "/approve", version=1)
        post(manager, hm, two + "/return", version=1, reason="调整薪资")
        stale = manager.post(two + "/approve", headers=hm, data={"version": 1})
        assert stale.status_code == 403 and "刷新" in stale.text
        assert len(messages) == 3 and not manager.get("/offers").context["team_offers"]
        release = dict(version=1, recipient=first.candidate_email)
        for action in ("share", "send"):
            assert manager.post(f"{one}/{action}", headers=hm, data=release).status_code == 403
        assert post(a, ha, one + "/share", **release)["offer_url"]
        post(b, hb, two + "/terms", version=1, **dict(terms, salary="350 元/天"))
        assert len(messages) == 4 and "350 元/天" in manager.get("/offers").text
        post(manager, hm, two + "/approve", version=2)
        assert post(b, hb, two + "/share", version=2, recipient=second.candidate_email)["offer_url"]
    with factory() as db:
        offer = db.get(Offer, second.id)
        assert offer.owner_user_id == bid
        assert [x.status.value for x in offer.approvals] == ["pending", "rejected", "pending", "approved"]
        assert offer.approvals[1].decision_reason == "调整薪资"
        assert "manager" in offer.approvals[-1].approver and offer.approvals[-1].decided_at
        assert offer.approvals[-1].snapshot["terms"]["revision"] == 2
        for secret in (offer.candidate_name, offer.candidate_email, "元/天", "调整薪资"):
            assert all(secret not in text for text in messages)
