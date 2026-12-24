"""正式环境与账号边界：真实 HTTP 路由、虚构资料，禁止外部服务。"""
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from io import BytesIO
import json
import os
from pathlib import Path
import re
import subprocess
import sys

import pytest
from fastapi.testclient import TestClient
from openpyxl import load_workbook
from sqlalchemy import func, select
from sqlalchemy.orm import sessionmaker

import app.main as main
from app import config
from app.accounts import assign_data, create_account
from app.db import Base, create_db_engine, get_db, init_db
from app.models import Application, ApplicationStatus, AuditLog, Candidate, ImportTask, Interview, Job, Notification, NotificationStatus, Offer, User, utc_now
from app.ownership import AccountAccessDenied, account_scope
from tests.test_demo_contracts import application as make_application
from app.services import imports, offers


def csrf(client, path="/login"):
    response = client.get(path)
    assert response.status_code == 200, response.text
    match = re.search(r'name="csrf_token" value="([^"]+)"', response.text) or re.search(r'name="csrf-token" content="([^"]+)"', response.text)
    assert match
    return match[1]


def login(client, username):
    response = client.post("/login", data={"username": username, "password": "synthetic-password-123", "csrf_token": csrf(client)}, follow_redirects=False)
    assert response.status_code == 303, response.text
    return {"X-CSRF-Token": csrf(client, "/")}


@pytest.fixture
def secure_env(tmp_path, monkeypatch):
    engine = create_db_engine(f"sqlite:///{(tmp_path / 'secure.db').as_posix()}")
    init_db(engine)
    factory = sessionmaker(engine, expire_on_commit=False, autoflush=False)
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setattr(main, "SessionLocal", factory)
    monkeypatch.setattr(main, "startup", lambda: init_db(engine))
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "ENV_FILE", tmp_path / "runtime.env")
    monkeypatch.setattr(imports, "UPLOAD_DIR", tmp_path / "uploads")
    with factory.begin() as session:
        a = create_account(session, "owner-a", "synthetic-password-123", admin=True)
        b = create_account(session, "owner-b", "synthetic-password-123")
        ids = (a.id, b.id)
    def database():
        with factory() as session:
            yield session
    main.app.dependency_overrides[get_db] = database
    with TestClient(main.app) as a, TestClient(main.app) as b:
        ha, hb = login(a, "owner-a"), login(b, "owner-b")
        yield a, b, ha, hb, factory, ids
    main.app.dependency_overrides.clear()
    engine.dispose()


def upload(client, headers, *, name="隔离测试人", phone="13900008881"):
    raw = f"姓名：{name}\n手机号：{phone}\n邮箱：synthetic@example.test\n项目：Python FastAPI 后端\n教育：虚构大学 计算机 本科"
    response = client.post("/api/import/files", headers=headers,
        data={"job_title": "隔离测试岗位", "jd_text": "Python FastAPI", "recruitment_type": "autumn", "owner_user_id": 999},
        files={"files": ("synthetic.txt", raw.encode(), "text/plain")})
    assert response.status_code == 200, response.text
    task_id = response.json()["task"]["id"]
    parsed = client.post(f"/api/import/tasks/{task_id}/parse", headers=headers)
    assert parsed.status_code == 200
    confirmed = client.post(f"/api/import/tasks/{task_id}/confirm", headers=headers,
                            data={"start_evaluation": "false", "version": parsed.json()["task"]["preview"]["revision"]})
    assert confirmed.status_code == 200, confirmed.text
    return {**confirmed.json(), "task_id": task_id}





def test_archive_restore_and_purge_include_files_and_history(secure_env, monkeypatch):
    from app.models import ImportTaskStatus, PendingUploadRemoval
    from app.services.privacy import finish_file_removals
    a, b, headers, other_headers, factory, (owner, _) = secure_env
    record, other = upload(a, headers), upload(b, other_headers)
    cid, tid = record["candidate_id"], record["task_id"]
    url = f"/api/candidates/{cid}"
    revision = a.get(url).json()["structured_data"]["revision"]
    assert a.post(url + "/supplement", headers=headers, data={"version": revision, "note": "私有备注"}).status_code == 200
    with factory() as db:
        file = Path(db.get(ImportTask, tid).files[0].file_path)
    assert a.post(url + "/archive", headers=headers, data={"archived": "true"}).status_code == 200
    assert not a.get("/api/candidates").json() and file.is_file()
    assert a.get("/api/candidates?archived=true").json()[0]["candidate_id"] == cid
    assert a.post(url + "/archive", headers=headers, data={"archived": "false"}).status_code == 200
    assert a.get("/api/candidates").json()[0]["candidate_id"] == cid
    with account_scope(owner), factory() as db:
        separate_task = ImportTask(status=ImportTaskStatus.CONFIRMED, confirmed_application_id=make_application(db).id)
        db.add(separate_task)
        db.flush()
        db.get(Candidate, cid).sources[0].raw_payload = {"import_task_id": separate_task.id}
        db.commit()
    original_unlink = Path.unlink
    def busy(path, *args, **kwargs):
        if path == file:
            raise PermissionError("测试文件暂时被占用")
        return original_unlink(path, *args, **kwargs)
    with monkeypatch.context() as patch:
        patch.setattr(Path, "unlink", busy)
        assert a.post(url + "/delete", headers=headers, data={"confirm": "DELETE"}).status_code == 202
    assert a.get(url).status_code == a.get(f"/api/import/tasks/{tid}").status_code == 404
    assert "synthetic@example.test" not in a.get("/audit").text
    with account_scope(owner), factory() as db:
        assert db.get(ImportTask, separate_task.id)
        assert db.get(PendingUploadRemoval, file.name)
        assert finish_file_removals(db) == 0
        assert not file.exists()
        log = db.scalar(select(AuditLog).where(AuditLog.action == "candidate.supplemented"))
        assert log.entity_id == cid and log.before_data is None and log.after_data is None and log.details is None
    assert b.get(f"/api/import/tasks/{other['task_id']}").status_code == 200


def test_purge_preserves_shared_file_with_legacy_relative_path(secure_env, monkeypatch):
    from app.models import ExamResource
    a, _, headers, _, factory, (owner, other_owner) = secure_env
    record = upload(a, headers)
    with account_scope(owner), factory() as db:
        file = Path(db.get(ImportTask, record["task_id"]).files[0].file_path)
    monkeypatch.setattr(config, "ROOT_DIR", file.parent.parent)
    with account_scope(other_owner), factory.begin() as db:
        db.add(ExamResource(kind="assessment", title="共享试卷", url="", file_path=file.relative_to(config.ROOT_DIR).as_posix()))
    assert a.post(f"/api/candidates/{record['candidate_id']}/delete", headers=headers, data={"confirm": "DELETE"}).status_code == 202
    assert file.is_file()


def test_purge_legacy_import_preserves_later_reuse_of_candidate_id(secure_env):
    a, _, headers, _, factory, (owner, _) = secure_env
    record = upload(a, headers)
    cid, tid = record["candidate_id"], record["task_id"]
    url = f"/api/import/tasks/{tid}/purge"
    assert a.post(url, headers=headers, data={"confirm": "DELETE"}).status_code == 409
    with account_scope(owner), factory.begin() as db:
        file = Path(db.get(ImportTask, tid).files[0].file_path)
        db.add(AuditLog(actor="HR", action="candidate.deleted", entity_type="candidate", entity_id=cid,
                        before_data={"email": "synthetic@example.test"}))
        db.delete(db.get(Candidate, cid))
    with account_scope(owner), factory.begin() as db:
        db.add(Candidate(id=cid, name="后来候选人"))
        later = AuditLog(actor="HR", action="candidate.created", entity_type="candidate", entity_id=cid,
                         after_data={"name": "后来候选人"})
        db.add(later)
    assert a.post(url, headers=headers, data={"confirm": "DELETE"}).status_code == 200
    with account_scope(owner), factory() as db:
        assert db.get(Candidate, cid).name == db.get(AuditLog, later.id).after_data["name"]
        assert not db.get(ImportTask, tid) and not file.exists()


def test_settings_render_one_permitted_section_at_a_time(secure_env):
    admin, hr, headers, *_ = secure_env
    sections = ["model", "wecom", "mail", "meeting", "collectors", "security"]

    def check(page, expected):
        assert page.status_code == 200
        assert re.findall(r'<section [^>]*class="[^"]*settings-section[^"]*" id="(\w+)"', page.text) == [expected]
        assert f'href="/settings?section={expected}" aria-current="page"' in page.text

    check(admin.get("/settings"), "model")
    for section in sections:
        check(admin.get(f"/settings?section={section}"), section)
    for section in sections[2:]:
        check(hr.get(f"/settings?section={section}"), section)
    for path in ("/settings", "/settings?section=model", "/settings?section=wecom", "/settings?section=unknown"):
        page = hr.get(path)
        check(page, "mail")
        assert 'name="api_key"' not in page.text and 'name="webhook_url"' not in page.text
        assert 'href="/settings?section=model"' not in page.text
        assert 'href="/settings?section=wecom"' not in page.text
    saved = admin.post("/settings/wecom", data={"csrf_token": headers["X-CSRF-Token"], "webhook_url": ""})
    check(saved, "wecom")
    assert "企业微信配置已保存" in saved.text


def test_paged_candidates_and_workbench_use_bounded_queries(secure_env):
    from sqlalchemy import event
    from app.models import JobVersion
    client, other, _, _, factory, (owner, _) = secure_env
    same_time = utc_now()
    with account_scope(owner), factory.begin() as db:
        job = Job(title="研发岗位", platform="test", source_job_id="paging")
        version = JobVersion(job=job, version_number=1, version_hash="paging", jd_raw="测试")
        for number in range(35):
            db.add(Application(candidate=Candidate(name=f"分页样本{number:02}"), job=job,
                               job_version=version, updated_at=same_time))
        db.flush()
        job_id = job.id
    engine = factory.kw["bind"]
    def measured(url):
        queries = []
        def count(*args):
            queries.append(1)
        event.listen(engine, "before_cursor_execute", count)
        try:
            response = client.get(url)
        finally:
            event.remove(engine, "before_cursor_execute", count)
        assert response.status_code == 200
        return response, len(queries)
    first, sql = measured("/api/candidates?limit=20")
    second, _ = measured("/api/candidates?limit=20&page=2")
    ids = [row["id"] for row in first.json() + second.json()]
    assert (len(first.json()), len(second.json()), first.headers["X-Total-Count"]) == (20, 15, "35")
    assert ids == sorted(set(ids), reverse=True) and sql <= 8
    matches = client.get("/api/candidates", params={"q":"本03", "job_id":job_id, "status":"captured", "recruitment_type":"autumn"})
    assert [r["candidate_name"] for r in matches.json()] == ["分页样本03"]
    assert client.get("/api/candidates?limit=101").status_code == 422
    assert other.get("/api/candidates").headers["X-Total-Count"] == "0"
    assert f"{main.beijing_time(same_time):%Y-%m-%d %H:%M}</td>" in client.get("/candidates").text
    home, sql = measured("/")
    assert home.text.count("data-candidate-card ") == 20 and sql < 40
    assert measured("/settings")[1] <= 4


def test_each_account_has_independent_import_dedup_and_exports(secure_env):
    a, b, ha, hb, factory, (aid, bid) = secure_env
    first = upload(a, ha)
    assert b.get("/api/candidates").json() == []
    assert b.get("/api/import/tasks").json() == []
    second = upload(b, hb)
    assert first["candidate_id"] != second["candidate_id"]
    repeated = upload(a, ha)
    assert repeated["candidate_id"] == first["candidate_id"]
    for client, own, other in [(a, first, second), (b, second, first)]:
        rows = client.get("/api/candidates").json()
        assert {row["candidate_id"] for row in rows} == {own["candidate_id"]}
        assert client.get(f"/api/candidates/{other['candidate_id']}").status_code == 403
        assert client.get(f"/candidates/{other['candidate_id']}").status_code == 403
        workbook = load_workbook(BytesIO(client.get("/api/exports/recruitment.xlsx").content), read_only=True)
        assert workbook.active.max_row - 1 == len(rows)
        workbook.close()
        assert client.get("/api/dashboard/summary").json()["funnel"]["applications"] == len(rows)
        assert client.get("/").status_code == 200
    with factory() as session:
        assert session.get(Candidate, first["candidate_id"]).owner_user_id == aid
        assert session.get(Candidate, second["candidate_id"]).owner_user_id == bid
        assert session.get(ImportTask, first["task_id"]).owner_user_id == aid


@pytest.mark.parametrize("path", [
    "/api/candidates/{candidate_id}/delete", "/api/candidates/{candidate_id}/supplement",
    "/api/candidates/{candidate_id}/profile", "/api/applications/{application_id}/parse",
    "/api/applications/{application_id}/evaluate", "/api/applications/{application_id}/decision",
    "/api/applications/{application_id}/schedule", "/api/applications/{application_id}/offer",
    "/api/applications/{application_id}/onboarding", "/api/import/tasks/{task_id}/parse",
    "/api/import/tasks/{task_id}/supplement", "/api/import/tasks/{task_id}/confirm",
    "/api/import/tasks/{task_id}/reject",
])
def test_cross_account_mutations_are_rejected_before_side_effects(secure_env, path):
    a, b, ha, hb, factory, ids = secure_env
    record = upload(a, ha)
    assert b.post(path.format(**record), headers=hb, data={"confirm": "DELETE", "status": "on_hold"}).status_code == 403
    assert b.delete(f"/api/candidates/{record['candidate_id']}", headers=hb).status_code == 403
    with factory() as session:
        assert session.get(Candidate, record["candidate_id"]) is not None
        assert session.get(Application, record["application_id"]).status == ApplicationStatus.CAPTURED


@pytest.mark.parametrize("id_format", ["{id}", "+{id}", "%2B{id}", "{id}.0"])
def test_settings_and_offer_approval_need_explicit_permissions(secure_env, id_format):
    a, b, ha, hb, factory, (aid, bid) = secure_env
    assert b.get("/api/settings/llm").status_code == 403
    assert 'action="/settings"' not in b.get("/settings").text
    values = {"provider": "openai_compatible", "model": "synthetic-permission-check"}
    assert a.post("/api/settings/llm", headers=ha, data=values).status_code == 200
    for path in ("/settings", "/settings/wecom", "/settings/llm/clear", "/api/settings/llm", "/api/settings/llm/clear", "/api/settings/llm/clear-key"):
        assert b.post(path, headers=hb, data=values).status_code == 403
    assert a.get("/api/settings/llm").json()["model"] == values["model"]
    record = upload(b, hb)
    with account_scope(bid), factory.begin() as session:
        session.get(Application, record["application_id"]).status = ApplicationStatus.OFFER_PENDING
        offer = offers.create_offer(session, record["application_id"])
        now = utc_now()
        offers.save_offer_terms(session, offer.id, {"company_name": "虚构公司", "job_title": "虚构岗位", "salary": "虚构 300 元/天", "subsidy": "无", "office_location": "虚构办公区", "report_location": "虚构前台", "report_time": (now + timedelta(days=7)).date().isoformat(), "expires_at": (now + timedelta(days=3)).isoformat()}, version=0)
        oid = offer.id
    path = f"/api/offers/{id_format.format(id=oid)}/approve"
    button = f'action="/api/offers/{oid}/approve"'
    assert button not in b.get(f"/offers?offer_id={oid}").text
    assert b.post(path, headers=hb, data={"version": 1}).status_code == 403
    assert b.post(path.removesuffix("approve") + "return", headers=hb, data={"version": 1, "reason": "无权退回"}).status_code == 403
    with factory() as session:
        assert session.get(Offer, oid).status.value == "pending_approval"
        assert session.scalar(select(func.count(AuditLog.id)).where(AuditLog.entity_type == "offer", AuditLog.entity_id == oid,
            AuditLog.action.in_(["offer.approved", "offer.returned"]))) == 0
    assert a.post(f"/api/offers/{oid}/approve", headers=ha, data={"version": 1}).status_code == 403
    assert a.get(f"/offers?offer_id={oid}").status_code == 403
    with factory.begin() as session:
        session.get(User, bid).can_approve_offers = True
    assert b.get(f"/offers?offer_id={oid}").text.count(button) == 2
    assert b.post(path, headers=hb, data={"version": 1}).json()["status"] == "approved"
    with factory.begin() as session:
        session.get(User, bid).is_active = False
    assert b.get("/").url.path == "/login"
    assert b.get("/api/candidates").status_code == 401


@pytest.mark.parametrize("created_admin, explicit", [(True, False), (False, False), (True, True)])
def test_demotion_keeps_only_explicit_offer_permission(secure_env, monkeypatch, created_admin, explicit):
    from app import accounts
    _, _, _, _, factory, _ = secure_env
    engine = factory.kw["bind"]
    with factory.begin() as session:
        user = create_account(session, "review-role", "synthetic-password-123", admin=created_admin, approve_offers=explicit)
        uid = user.id
    monkeypatch.setattr(accounts, "engine", engine)
    monkeypatch.setattr(accounts, "init_db", lambda: init_db(engine))
    monkeypatch.setattr(accounts, "SessionLocal", factory)
    with TestClient(main.app) as client:
        login(client, "review-role")
        for value in ("yes", "no"):
            monkeypatch.setattr(sys, "argv", ["accounts", "update", "review-role", "--admin", value])
            accounts.main()
            assert client.get("/offers").context["current_user"]["can_approve_offers"] is (value == "yes" or explicit)
    with factory() as session:
        user = session.get(User, uid)
        assert not user.is_admin and user.can_approve_offers is explicit
        created = session.scalar(select(AuditLog).where(AuditLog.action == "account.created", AuditLog.entity_id == uid))
        assert created.after_data["can_approve_offers"] is explicit


def test_admin_cannot_access_foreign_workflow_records_or_files(secure_env):
    from app.models import ExamResource
    a, b, ha, hb, factory, (aid, bid) = secure_env
    with factory.begin() as session:
        session.get(User, bid).is_admin = True
    with account_scope(aid), factory() as session:
        application = make_application(session, ApplicationStatus.OFFER_PENDING)
        interview = Interview(application_id=application.id, round=1)
        session.add(interview)
        session.flush()
        iid = interview.id
        oid = offers.create_offer(session, application.id).id
        job_id = session.scalar(select(Job.id))
        resource = ExamResource(job_id=job_id, kind="assessment", title="甲的私有试题", url="https://exam.example.test/private")
        notification = Notification(channel="email", status=NotificationStatus.FAILED, content="虚构通知", target_type="offer", target_id=oid)
        session.add_all([resource, notification])
        session.flush()
        rid, nid = resource.id, notification.id
        assert all(isinstance(value, int) for value in (iid, oid, nid, rid))
        session.commit()
    for path in ("/api/candidates", "/api/offers", "/api/onboarding"):
        assert b.get(path).json() == []
    for path in (f"/api/exams/resources/{rid}/file", f"/exams?resource_id={rid}", f"/exams?job_id={job_id}"):
        assert b.get(path).status_code == 403
    for path in (
        f"/api/interviews/{iid}/feedback", f"/api/interviews/{iid}/send-invite",
        f"/api/interviews/{iid}/meeting/retry", f"/api/interviews/{iid}/meeting/change",
        f"/api/interviews/{iid}/meeting/reconcile", f"/api/notifications/{nid}/retry",
        f"/api/notifications/{nid}/verify", f"/api/exams/resources/{rid}/delete",
        f"/api/offers/{oid}/terms", f"/api/offers/{oid}/generate-draft",
        f"/api/offers/{oid}/approve", f"/api/offers/{oid}/return", f"/api/offers/{oid}/send",
    ):
        assert b.post(path, headers=hb).status_code == 403, path
    with account_scope(aid), factory() as session:
        assert session.get(ExamResource, rid) is not None
        assert session.get(Offer, oid).owner_user_id == aid


def test_orphaned_data_are_not_visible(secure_env):
    a, b, ha, hb, factory, (aid, bid) = secure_env
    with factory.begin() as session:
        orphan = Candidate(name="尚未分配的历史资料", normalized_name="legacy", phone="13900008882", normalized_phone="13900008882")
        session.add(orphan)
    assert a.get("/api/candidates").json() == []
    assert b.get(f"/api/candidates/{orphan.id}").status_code == 403
    with factory.begin() as session:
        assign_data(session, session.get(User, aid))
    assert a.get(f"/api/candidates/{orphan.id}").status_code == 200
    assert b.get(f"/api/candidates/{orphan.id}").status_code == 403


def test_parallel_requests_do_not_mix_account_context(secure_env):
    a, b, ha, hb, factory, (aid, bid) = secure_env
    one, two = upload(a, ha, name="仅甲可见"), upload(b, hb, name="仅乙可见")
    def read(client):
        return {row["candidate_id"] for row in client.get("/api/candidates").json()}
    with ThreadPoolExecutor(4) as pool:
        results = list(pool.map(read, [a, b] * 5))
    assert results == [{one["candidate_id"]}, {two["candidate_id"]}] * 5


def test_foreign_relationships_and_bulk_queries_remain_scoped(secure_env):
    from sqlalchemy import update
    a, b, ha, hb, factory, (aid, bid) = secure_env
    record = upload(a, ha)
    with account_scope(bid), factory() as session:
        assert session.get(Candidate, record["candidate_id"]) is None
        changed = session.execute(update(Candidate).where(Candidate.id == record["candidate_id"]).values(name="不能修改"))
        assert changed.rowcount == 0
        session.add(Interview(application_id=record["application_id"], round=1))
        with pytest.raises(AccountAccessDenied):
            session.flush()
        session.rollback()


def test_logout_revokes_only_this_login_in_storage(secure_env):
    from app.models import LoginSession
    first, _, headers, _, factory, (owner_id, _) = secure_env
    sessions = select(LoginSession.id).where(LoginSession.user_id == owner_id)
    with factory() as db:
        first_id = db.scalars(sessions).one()
    with TestClient(main.app) as second:
        login(second, "owner-a")
        assert first.post("/logout", data={"csrf_token": headers["X-CSRF-Token"]}, follow_redirects=False).status_code == 303
        with factory() as db:
            active_id = db.scalars(sessions).one()
            assert active_id != first_id
        code = """import json, sys
from app.main import _user_for_login
from app.db import SessionLocal
owner, revoked, active = json.load(sys.stdin)
with SessionLocal() as db:
    assert _user_for_login(db, owner, revoked) is None
    assert _user_for_login(db, owner, active).id == owner
"""
        subprocess.run([sys.executable, "-B", "-c", code], input=json.dumps([owner_id, first_id, active_id]),
                       text=True, check=True, env={**os.environ, "DATABASE_URL": str(factory.kw["bind"].url)})
        assert first.get("/api/candidates").status_code == 401
        assert second.get("/api/candidates").status_code == 200


def test_public_offer_capability_preserves_owner_without_logging_in(secure_env):
    import secrets
    from app.models import OfferStatus, OnboardingTask
    a, b, ha, hb, factory, (aid, bid) = secure_env
    record = upload(a, ha, name="仅公开链接对应的候选人")
    with account_scope(aid), factory.begin() as session:
        application = session.get(Application, record["application_id"])
        application.status = ApplicationStatus.OFFER_PENDING
        offer = offers.create_offer(session, application.id)
        offer.status, offer.candidate_token = OfferStatus.SENT, secrets.token_urlsafe(32)
        application.status = ApplicationStatus.OFFER_SENT
        token = offer.candidate_token
    with TestClient(main.app) as public:
        page = public.get(f"/offer/{token}")
        assert page.status_code == 200 and "仅公开链接对应的候选人" in page.text
        response = public.post(f"/offer/{token}/respond", data={"accepted": "true"}, follow_redirects=False)
        assert response.status_code == 303, response.text
        assert public.get("/api/candidates").status_code == 401
        with factory() as session:
            tasks = session.scalars(select(OnboardingTask)).all()
            assert tasks and {task.owner_user_id for task in tasks} == {aid}
        assert b.get("/api/onboarding").json() == []
        with factory.begin() as session:
            session.get(User, aid).is_active = False
        assert public.get(f"/offer/{token}").status_code != 200


def test_background_followups_are_owned_and_hidden_from_other_accounts(secure_env):
    from app.models import FollowUpTask
    from app.services.periodic import run_account_followups
    a, b, ha, hb, factory, (aid, bid) = secure_env
    records = [upload(a, ha, name="后台甲"), upload(b, hb, name="后台乙")]
    for owner, record in zip((aid, bid), records):
        with account_scope(owner), factory.begin() as session:
            application = session.get(Application, record["application_id"])
            application.status = ApplicationStatus.ASSESSMENT_PENDING
            application.status_changed_at = utc_now() - timedelta(days=3)
    assert run_account_followups(factory) == 2
    assert run_account_followups(factory) == 0
    with factory() as session:
        assert set(session.scalars(select(FollowUpTask.owner_user_id))) == {aid, bid}
        assert set(session.scalars(select(Notification.owner_user_id))) == {aid, bid}
    one = a.get("/api/follow-ups").json()
    two = b.get("/api/follow-ups").json()
    assert len(one) == len(two) == 1 and one[0]["id"] != two[0]["id"]
    assert b.post(f"/api/follow-ups/{one[0]['id']}/resolve", headers=hb).status_code == 403
