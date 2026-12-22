"""本机交接只移动选中的投递和原件；冲突需要逐对核实。"""
from datetime import timedelta
from pathlib import Path
import sys

import pytest
from sqlalchemy import select

from app import accounts
from app.db import init_db
from app.models import (Application, ApplicationStatus, AuditLog, Candidate, ExamDispatch, ExamResource,
                        ImportTask, Notification, NotificationStatus, Offer, User, utc_now)
from app.ownership import account_scope
from app.services import offers
from app.services.privacy import finish_file_removals, purge_candidate
from tests.test_account_isolation import secure_env
from tests.test_candidate_scope import import_for_job
from tests.test_demo_contracts import post


def test_partial_transfer_preserves_shared_job_files_and_approvals(secure_env, monkeypatch, capsys):
    a, b, ha, hb, factory, (aid, bid) = secure_env
    engine = factory.kw["bind"]
    monkeypatch.setattr(accounts, "engine", engine)
    monkeypatch.setattr(accounts, "init_db", lambda: init_db(engine))
    monkeypatch.setattr(accounts, "SessionLocal", factory)

    def transfer(*options):
        monkeypatch.setattr(sys, "argv", ["accounts", "transfer", "owner-a", "owner-b", *map(str, options)])
        accounts.main()

    job_id = post(a, ha, "/api/jobs", title="研发", jd_raw="熟悉 Python", recruitment_type="autumn")["job_id"]
    duplicate = import_for_job(a, ha, job_id)
    separate = import_for_job(a, ha, job_id, phone="13900000002")
    other = post(b, hb, "/api/jobs", title="财务", jd_raw="熟悉财务", recruitment_type="autumn")["job_id"]
    matched = import_for_job(b, hb, other)
    old, new = duplicate["candidate_id"], matched["candidate_id"]
    with account_scope(aid), factory.begin() as db:
        # 旧库中确认外键缺失时，原件仍可由来源、投递及确认审计共同核实。
        db.get(ImportTask, separate["task_id"]).confirmed_application_id = None
        app = db.get(Application, duplicate["application_id"])
        app.status = ApplicationStatus.OFFER_PENDING
        offer = offers.create_offer(db, app.id)
        now = utc_now()
        offers.save_offer_terms(db, offer.id, dict(company_name="公司", job_title="研发", salary="300 元/天", subsidy="无",
            office_location="甲地", report_location="乙地", report_time=(now + timedelta(days=4)).date().isoformat(),
            expires_at=(now + timedelta(days=3)).isoformat()), version=0)
        offers.approve_offer(db, offer.id, version=1)
        snapshots = [approval.snapshot for approval in offer.approvals]
        resource = ExamResource(job_id=job_id, kind="written", title="试卷", url="https://exam.example.test")
        db.add(resource)
        db.flush()
        dispatch = ExamDispatch(application_id=separate["application_id"], resource=resource, kind="written",
                                snapshot={"resource_id": resource.id, "title": resource.title})
        db.add(dispatch)
        db.flush()
        mail = Notification(channel="email", target_type="exam_dispatch", target_id=dispatch.id,
                            status=NotificationStatus.FAILED, content="笔试邀请")
        db.add(mail)

    transfer("--preview")
    assert f"#{old} → #{new}" in capsys.readouterr().out
    with pytest.raises(SystemExit):
        transfer()
    with pytest.raises(ValueError, match="冲突清单"):
        transfer("--link", separate["candidate_id"], new)
    with pytest.raises(ValueError, match="投递确认记录"), factory.begin() as db:
        db.scalar(select(AuditLog).where(AuditLog.action == "import_task.confirmed",
                  AuditLog.entity_id == separate["task_id"])).after_data = {}
        db.flush()
        accounts.assign_data(db, db.get(User, bid), source=db.get(User, aid), skip_conflicts=True)
    assert len(a.get("/api/candidates").json()) == 2
    transfer("--skip-conflicts")
    assert [row["candidate_id"] for row in a.get("/api/candidates").json()] == [old]
    assert a.get(separate["candidate_url"]).status_code == b.get(duplicate["candidate_url"]).status_code == 403
    assert b.get(separate["candidate_url"]).status_code == a.get(duplicate["candidate_url"]).status_code == 200
    with account_scope(bid), factory() as db:
        moved = db.get(Application, separate["application_id"])
        assert moved.job.id != job_id and moved.job_version.job_id == moved.job.id
        task = db.get(ImportTask, separate["task_id"])
        assert task and task.confirmed_application_id == moved.id and task.summary_json["job_id"] == moved.job.id
        paper = db.get(ExamDispatch, dispatch.id)
        assert paper.resource.job_id == moved.job.id and paper.snapshot["resource_id"] == paper.resource.id
        assert db.get(Notification, mail.id).current_handover_audit_id
        assert db.get(Offer, offer.id) is None and db.get(ImportTask, duplicate["task_id"]) is None
    transfer("--link", old, new)
    assert not a.get("/api/candidates").json()
    with account_scope(bid), factory() as db:
        merged = db.get(Candidate, new)
        assert len(merged.applications) == len(merged.sources) == 2 and db.get(Candidate, old) is None
        for item in (duplicate, matched, separate):
            assert Path(db.get(ImportTask, item["task_id"]).files[0].file_path).is_file()
        assert [approval.snapshot for approval in db.get(Offer, offer.id).approvals] == snapshots
        assert db.get(Offer, offer.id).recipient_matches
        assert finish_file_removals(db, purge_candidate(db, merged)) == 0
        assert db.get(ImportTask, separate["task_id"]) is not None
        previous = db.scalars(select(AuditLog).where(
            ((AuditLog.entity_type == "candidate") & (AuditLog.entity_id == old))
            | ((AuditLog.entity_type == "application") & (AuditLog.entity_id == duplicate["application_id"]))
            | ((AuditLog.entity_type == "offer") & (AuditLog.entity_id == offer.id)))).all()
        assert previous and not [row.action for row in previous if not row.purged_at or row.after_data]


def test_link_requires_same_contact_and_unscoped_maintenance(secure_env):
    a, b, ha, hb, factory, (aid, bid) = secure_env
    def submit(client, headers):
        job_id = post(client, headers, "/api/jobs", title="研发", jd_raw="开发", recruitment_type="autumn")["job_id"]
        return import_for_job(client, headers, job_id)["candidate_id"]
    old, new = submit(a, ha), submit(b, hb)
    with factory.begin() as db:
        db.get(Candidate, new).email = "another@example.test"
    for owner, links, message in [(aid, None, "本机维护"), (aid, {old: new}, "本机维护"), (None, {old: new}, "邮箱")]:
        with pytest.raises(ValueError, match=message), account_scope(owner), factory.begin() as db:
            accounts.assign_data(db, db.get(User, bid), source=db.get(User, aid), links=links)
    assert a.get("/api/candidates").json()[0]["candidate_id"] == old
    assert b.get("/api/candidates").json()[0]["candidate_id"] == new
