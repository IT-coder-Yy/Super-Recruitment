"""本机交接只移动选中的投递和原件；冲突需要逐对核实。"""
from datetime import timedelta
from pathlib import Path
import sys

import pytest
from sqlalchemy import func, select, update

from app import accounts
from app.db import init_db
from app.models import (Application, ApplicationStatus, AuditLog, Candidate, ExamDispatch, ExamResource,
                        ImportTask, Job, Notification, NotificationStatus, Offer, User, utc_now)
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
        db.add(ExamDispatch(application_id=duplicate["application_id"], resource=resource, kind="written",
                            snapshot={"resource_id": resource.id, "title": resource.title}))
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
        linked = db.get(Application, duplicate["application_id"])
        assert linked.job_id == moved.job_id and linked.job_version_id == moved.job_version_id
        assert db.scalar(select(ExamDispatch.resource_id).filter_by(application_id=linked.id)) == paper.resource_id
        assert db.get(ImportTask, duplicate["task_id"]).summary_json["job_id"] == moved.job_id
    transfer()  # 分批交接完成后再整户收尾，不可带来同一岗位的空副本和重复试卷。
    with account_scope(bid), factory() as db:
        assert db.scalars(select(Job.id).where(Job.title == "研发")).all() == [linked.job_id]
        assert db.scalars(select(ExamResource.id)).all() == [paper.resource_id]
    again = import_for_job(b, hb, linked.job_id, phone="13900000002")
    assert again["application_id"] == separate["application_id"]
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


@pytest.mark.parametrize("finish", ["link", "whole"])
def test_handover_reuses_origin_not_title_and_preserves_receiver_jd(secure_env, monkeypatch, finish):
    from tests.workflow_support import install_transports
    install_transports(monkeypatch)
    a, b, ha, hb, factory, (aid, bid) = secure_env
    job = dict(title="研发", jd_raw="版本一", recruitment_type="autumn")
    source = post(a, ha, "/api/jobs", **job)["job_id"]
    unrelated = post(b, hb, "/api/jobs", **job)["job_id"]
    shared = import_for_job(a, ha, source)
    separate = import_for_job(a, ha, source, phone="13900000002")
    matched = import_for_job(b, hb, unrelated)
    with factory.begin() as db:
        accounts.assign_data(db, db.get(User, bid), source=db.get(User, aid), skip_conflicts=True)
    with account_scope(bid), factory() as db:
        dest = db.get(Application, separate["application_id"]).job_id
        assert dest != unrelated
    revision = a.get(f"/jobs?job_id={source}").context["revision"]
    post(a, ha, f"/api/jobs/{source}", **{**job, "jd_raw": "版本二"}, revision=revision)
    links = {shared["candidate_id"]: matched["candidate_id"]}
    if finish == "whole":
        links = None
        url = f"/api/candidates/{shared['candidate_id']}"
        version = a.get(url).json()["structured_data"]["revision"]
        post(a, ha, url + "/profile", version=version, phone="13900000003")
    pending = a.post("/api/import/files", headers=ha, data={"job_id": source},
                     files={"files": ("cv.txt", "姓名：测试乙\n手机号：13900000004".encode())}).json()["task"]
    evaluation = post(a, ha, f"/api/applications/{shared['application_id']}/evaluate")
    assert not evaluation["is_stale"]
    with factory.begin() as db:
        accounts.assign_data(db, db.get(User, bid), source=db.get(User, aid), links=links)
    with account_scope(bid), factory() as db:
        moved = db.get(Application, shared["application_id"])
        assert moved.job_id == dest and moved.evaluations[-1].is_stale
        assert moved.evaluations[-1].job_version.jd_raw == "版本二"
        task = db.get(ImportTask, pending["id"])
        if finish == "whole":
            assert task.summary_json["job_id"] == dest
        else:
            assert task is None
        assert [v.jd_raw for v in db.get(Job, dest).versions if v.is_current] == ["版本一"]
        assert len(db.scalars(select(Job)).all()) == 2


@pytest.mark.parametrize("partial,legacy", [(True, None), (False, None), (True, Job), (False, ExamResource)])
def test_return_to_original_job_reuses_application(secure_env, partial, legacy):
    a, b, ha, hb, factory, (aid, bid) = secure_env
    job = dict(title="研发", jd_raw="原岗位", recruitment_type="autumn")
    source = post(a, ha, "/api/jobs", **job)["job_id"]
    unrelated = post(a, ha, "/api/jobs", **job)["job_id"]
    shared = import_for_job(a, ha, source)
    moved = import_for_job(a, ha, source, phone="13900000002")
    import_for_job(b, hb, post(b, hb, "/api/jobs", **job)["job_id"])
    with factory.begin() as db:
        paper = ExamResource(owner_user_id=aid, job_id=source, kind="written", title="试卷", url="https://exam.example.test")
        db.add(paper)
        db.flush()
        sent = ExamDispatch(owner_user_id=aid, application_id=moved["application_id"], resource=paper,
                            kind="written", snapshot={"resource_id": paper.id})
        db.add(sent)
        if legacy:
            # 旧库的整秒时间没有小数，交接副本经 ORM 保存后带 .000000。
            db.execute(update(legacy).values(created_at=func.datetime(legacy.created_at)))
        db.flush()
        accounts.assign_data(db, db.get(User, bid), source=db.get(User, aid), skip_conflicts=True)
    if not partial:
        path = f"/api/candidates/{shared['candidate_id']}"
        post(a, ha, path + "/profile", version=a.get(path).json()["structured_data"]["revision"], phone="13900000003")
    with factory.begin() as db:
        accounts.assign_data(db, db.get(User, aid), source=db.get(User, bid), skip_conflicts=partial)
    with account_scope(aid), factory() as db:
        row = db.get(Application, moved["application_id"])
        assert row.job_id == row.job_version.job_id == source != unrelated
        assert db.get(ExamDispatch, sent.id).resource_id == paper.id
        assert db.scalars(select(ExamResource.id)).all() == [paper.id]
        assert db.get(ImportTask, moved["task_id"]).summary_json["job_id"] == source
    assert import_for_job(a, ha, source, phone="13900000002")["application_id"] == moved["application_id"]


@pytest.mark.parametrize("legacy,finish", [(False, None), (True, None), (True, "first"), (True, "last")])
def test_job_copy_keeps_its_origin_through_a_third_owner(secure_env, legacy, finish):
    a, b, ha, hb, factory, (aid, bid) = secure_env
    job = dict(title="研发", jd_raw="测试", recruitment_type="autumn")
    source = post(a, ha, "/api/jobs", **job)["job_id"]
    import_for_job(a, ha, source)
    import_for_job(b, hb, post(b, hb, "/api/jobs", **job)["job_id"])
    duplicate = import_for_job(a, ha, source, phone="13900000002")
    moved = import_for_job(a, ha, source, phone="13900000003")
    with factory.begin() as db:
        third = accounts.create_account(db, "owner-c", "synthetic-password-123")
        person = db.get(Candidate, duplicate["candidate_id"])
        db.add(Candidate(owner_user_id=third.id, normalized_name=person.normalized_name, normalized_phone=person.normalized_phone))
    for old, new in ((aid, bid), (bid, third.id), (third.id, aid)):
        if finish and old == third.id:
            if finish == "last":
                path = f"/api/candidates/{duplicate['candidate_id']}"
                post(b, hb, path + "/profile", version=b.get(path).json()["structured_data"]["revision"], phone="13900000004")
            with factory.begin() as db:
                target = aid if finish == "first" else third.id
                accounts.assign_data(db, db.get(User, target), source=db.get(User, bid))
        with factory.begin() as db:
            previous = db.get(Application, moved["application_id"]).job_id
            accounts.assign_data(db, db.get(User, new), source=db.get(User, old), skip_conflicts=True)
            if legacy and new == third.id:
                # 旧版只记上一手的岗位编号，而非最初的岗位编号。
                db.expire_all()
                copy = db.get(Application, moved["application_id"]).job
                copy.source_job_id = f"{previous}-legacy"
    with factory() as db:
        assert db.get(Application, moved["application_id"]).job_id == source
    assert import_for_job(a, ha, source, phone="13900000003")["application_id"] == moved["application_id"]


def test_legacy_copies_return_after_both_intermediate_jobs_are_merged(secure_env):
    _, _, _, _, factory, (aid, bid) = secure_env
    with factory.begin() as db:
        cid = accounts.create_account(db, "owner-c", "synthetic-password-123").id
        did = accounts.create_account(db, "owner-d", "synthetic-password-123").id
        original = job = Job(owner_user_id=aid, platform="file", source_job_id="original", title="研发")
        db.add(job)
        for owner in (bid, cid, did):
            db.flush()
            job = Job(owner_user_id=owner, platform="handover", source_job_id=f"{job.id}-legacy",
                      title=job.title, created_at=job.created_at)
            db.add(job)
    for old, new in ((cid, bid), (bid, aid), (did, aid)):
        with factory.begin() as db:
            accounts.assign_data(db, db.get(User, new), source=db.get(User, old))
    with factory() as db:
        assert db.scalars(select(Job.id)).all() == [original.id]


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
