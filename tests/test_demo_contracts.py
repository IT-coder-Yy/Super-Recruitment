"""隔离磁盘数据库上的新闭环、故障及恢复契约；仅使用虚构资料。"""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from io import BytesIO
import json
import re
import sqlite3
from threading import Event, Barrier
import uuid
from zoneinfo import ZoneInfo

import pytest
from docx import Document
from fastapi.testclient import TestClient
from pypdf import PdfWriter
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

import app.main as main
from app import config
from tests.workflow_support import install_transports, provision_account
from app.ai.client import LLMClient
from app.ai.service import AIService
from app.db import create_db_engine, get_db, init_db
from app.models import *
from app.services import imports, offers
from app.services.candidates import ingest_candidate, revise_candidate
from app.services.evaluations import evaluate_application_record, matching_input
from app.services.exams import decide_exam, delete_or_disable, send_exam
from app.services.onboarding import update_onboarding
from app.services.periodic import recover_inflight, run_followups
from app.services.workflow import create_application, get_or_create_job_version, write_audit_log


@pytest.fixture()
def env(tmp_path, monkeypatch):
    engine = create_db_engine(f"sqlite:///{(tmp_path / 'demo.db').as_posix()}")
    init_db(engine)
    factory = sessionmaker(engine, expire_on_commit=False, autoflush=False)
    monkeypatch.setattr(main, "SessionLocal", factory)
    monkeypatch.setattr(main, "startup", lambda: init_db(engine))
    monkeypatch.setattr(imports, "UPLOAD_DIR", tmp_path / "uploads")
    install_transports(monkeypatch)
    monkeypatch.setenv("APP_PUBLIC_BASE_URL", "http://testserver")
    def database():
        with factory() as session:
            yield session
    main.app.dependency_overrides[get_db] = database
    with TestClient(main.app) as client:
        user_id = provision_account(factory, "demo-hr", "workflow-password", admin=True, approve_offers=True)
        html = client.get("/login").text
        token = re.search(r'name="csrf_token" value="([^"]+)"', html)[1]
        response = client.post("/login", data={"username": "demo-hr", "password": "workflow-password", "csrf_token": token})
        assert response.status_code == 200
        csrf = re.search(r'name="csrf-token" content="([^"]+)"', response.text)[1]
        from app.ownership import account_scope
        factory.configure(info={"account_id": user_id})
        with account_scope(user_id):
            yield client, {"X-CSRF-Token": csrf}, factory
    main.app.dependency_overrides.clear()
    engine.dispose()


def application(session, status=ApplicationStatus.EVALUATION_REVIEW):
    identity = uuid.uuid4().hex[:8]
    raw = f"姓名：虚构{identity}\n手机号：13800130000\n邮箱：{identity}@example.test\n项目：Python FastAPI 后端 API"
    structured = imports.build_rule_parse(raw)
    structured.update(revision=1, confirmed=True)
    candidate, source, _ = ingest_candidate(session, candidate_data={**structured["candidate"], "structured_data": structured},
        source_data={"platform": "test", "source_application_id": identity, "raw_resume": raw, "raw_chat": []})
    job, jd, _ = get_or_create_job_version(session, {"platform": "test", "source_job_id": identity, "title": "虚构后端岗位", "jd_raw": "要求 Python FastAPI 和 API 项目"})
    record, _ = create_application(session, {"candidate_id": candidate.id, "source_id": source.id, "job_id": job.id, "job_version_id": jd.id})
    record.status = status
    session.commit()
    return record


def resource(session, kind="assessment"):
    record = ExamResource(job_id=session.scalar(select(Job.id).order_by(Job.id.desc())), kind=kind, title="虚构试卷", url="https://exam.example.test/paper")
    session.add(record)
    session.commit()
    return record


def delivery_fields(offer):
    return {"version": offer.terms["revision"], "recipient": offer.candidate_email}


def ready_offer(session):
    record = application(session, ApplicationStatus.OFFER_PENDING)
    offer = offers.create_offer(session, record.id)
    now = utc_now()
    values = {"company_name": "虚构公司", "job_title": "后端开发", "salary": "虚构：300 元/天", "subsidy": "无",
              "office_location": "虚构办公区", "report_location": "虚构前台", "report_time": (now + timedelta(days=7)).date().isoformat(),
              "expires_at": (now + timedelta(days=3)).isoformat()}
    offers.save_offer_terms(session, offer.id, values, version=0)
    offers.approve_offer(session, offer.id, version=1)
    session.commit()
    return offer, values


def test_batch_import_correction_and_table_docx(env):
    client, headers, factory = env
    document = Document()
    for label, value in [("姓名", "虚构表格人"), ("手机号", "13800130001"), ("邮箱", "table@example.test"), ("项目", "Python 表格项目")]:
        cells = document.add_table(rows=1, cols=2).rows[0].cells
        cells[0].text, cells[1].text = label + "：", value
    docx = BytesIO(); document.save(docx)
    response = client.post("/api/import/files", headers=headers, data={"recruitment_type": "autumn"}, files=[
        ("files", ("missing.txt", "姓名：虚构缺字段\n手机号：13800130002\n项目：Python".encode(), "text/plain")),
        ("files", ("table.docx", docx.getvalue(), "application/octet-stream")),
        ("files", ("empty.txt", b"", "text/plain")),
    ])
    assert len(response.json()["tasks"]) == 2 and len(response.json()["errors"]) == 1
    first, second = [t["id"] for t in response.json()["tasks"]]
    for task_id in [first, second]:
        parsed = client.post(f"/api/import/tasks/{task_id}/parse", headers=headers)
        assert parsed.json()["ok"], parsed.text
    table = client.get(f"/api/import/tasks/{second}").json()
    assert table["preview"]["candidate"]["email"] == "table@example.test"
    preview = client.get(f"/api/import/tasks/{first}").json()["preview"]
    assert client.post(f"/api/import/tasks/{first}/confirm", headers=headers, data={"version": preview["revision"]}).status_code == 422
    corrected = client.post(f"/api/import/tasks/{first}/supplement", headers=headers,
                            data={"version": preview["revision"], "email": "corrected@example.test", "skills": "Rust"})
    assert corrected.status_code == 200
    assert client.post(f"/api/import/tasks/{first}/supplement", headers=headers, data={"version": preview["revision"], "email": "old@example.test"}).status_code == 409
    reparsed = client.post(f"/api/import/tasks/{first}/parse", headers=headers).json()["task"]["preview"]
    assert reparsed["candidate"]["skills"] == ["Rust"]
    for data in ({"version": preview["revision"]}, {}):
        assert client.post(f"/api/import/tasks/{first}/confirm", headers=headers, data=data).status_code == 422
    confirmed = client.post(f"/api/import/tasks/{first}/confirm", headers=headers, data={"version": reparsed["revision"]})
    assert confirmed.status_code == 200, confirmed.text
    assert client.post(f"/api/import/tasks/{first}/confirm", headers=headers).json()["application_id"] == confirmed.json()["application_id"]
    assert client.get("/exams").status_code == 200


@pytest.mark.parametrize("filename,content", [("blank.pdf", None), ("broken.pdf", b"not a pdf"), ("blank.txt", b"   \n")])
def test_empty_or_broken_file_never_becomes_resume(env, filename, content):
    client, headers, _ = env
    if content is None:
        pdf = PdfWriter(); pdf.add_blank_page(width=200, height=200)
        stream = BytesIO(); pdf.write(stream); content = stream.getvalue()
    result = client.post("/api/import/files", headers=headers, data={"recruitment_type": "autumn"}, files={"files": (filename, content)})
    task_id = result.json()["task"]["id"]
    result = client.post(f"/api/import/tasks/{task_id}/parse", headers=headers)
    assert result.json()["task"]["status"] == "failed"
    assert client.post(f"/api/import/tasks/{task_id}/confirm", headers=headers).status_code == 422


def test_same_person_same_job_concurrent_sources_do_not_reset_progress(env):
    _, _, factory = env
    with factory() as session:
        app = application(session, ApplicationStatus.OFFER_PENDING)
        values = {"candidate_id": app.candidate_id, "job_id": app.job_id, "job_version_id": app.job_version_id}
    def ingest(index):
        with factory() as session:
            # 每次先申请数据库写锁再创建来源，以模拟导入确认事务。
            from app.services.workflow import lock_record
            lock_record(session, Job, values["job_id"])
            source = CandidateSource(candidate_id=values["candidate_id"], platform="concurrent", source_application_id=str(index), raw_resume="新来源")
            session.add(source); session.flush()
            record, created = create_application(session, {**values, "source_id": source.id})
            session.commit()
            return record.id, created
    with ThreadPoolExecutor(2) as executor:
        results = list(executor.map(ingest, [1, 2]))
    assert results == [(app.id, False), (app.id, False)]
    with factory() as session:
        app = session.get(Application, app.id)
        assert app.status == ApplicationStatus.OFFER_PENDING and len(app.source_links) == 3
        job, jd, _ = get_or_create_job_version(session, {"platform": "test", "source_job_id": "different", "title": "同名岗位", "jd_raw": "Rust"})
        other, created = create_application(session, {**values, "job_id": job.id, "job_version_id": jd.id})
        assert created and other.id != app.id


def test_candidate_edit_routes_share_handler_and_keep_operation_ids():
    routes = {route.name: route for route in main.app.routes}
    supplement = routes["supplement_candidate_api"]
    profile = routes["update_candidate_profile_api"]
    assert profile.endpoint is supplement.endpoint
    paths = main.app.openapi()["paths"]
    assert paths[supplement.path]["post"]["operationId"] == (
        "supplement_candidate_api_api_candidates__candidate_id__supplement_post"
    )
    assert paths[profile.path]["post"]["operationId"] == (
        "update_candidate_profile_api_api_candidates__candidate_id__profile_post"
    )


def test_candidate_edits_require_current_version(env):
    client, headers, factory = env
    with factory() as session:
        candidate_id = application(session).candidate_id
    path = f"/api/candidates/{candidate_id}"
    endpoints = ("supplement", "profile")
    for endpoint in endpoints:
        missing = client.post(f"{path}/{endpoint}", headers=headers, data={"note": "未传版本"})
        assert missing.status_code == 422
        assert missing.json()["detail"][0]["loc"] == ["body", "version"]

    barrier = Barrier(2)
    def edit(browser, endpoint):
        barrier.wait(timeout=5)
        response = browser.post(f"{path}/{endpoint}", headers=headers, data={"version": 1, "note": endpoint})
        return response.status_code, endpoint

    with TestClient(main.app, cookies=client.cookies) as other, ThreadPoolExecutor(2) as pool:
        results = dict(pool.map(edit, (client, other), endpoints))
    assert set(results) == {200, 409}
    with factory() as session:
        saved = session.get(Candidate, candidate_id).structured_data
        assert saved["revision"] == 2 and saved["candidate"]["note"] == results[200]
        audit = session.scalars(select(AuditLog).where(AuditLog.action == "candidate.supplemented")).one()
        assert audit.before_data["revision"] == 1 and audit.after_data == saved


@pytest.mark.parametrize("status", [ApplicationStatus.INTERVIEW_PENDING, ApplicationStatus.NEXT_ROUND, ApplicationStatus.OFFER_PENDING])
def test_manual_facts_evaluation_failure_retry_and_job_chat_isolation(env, monkeypatch, status):
    client, headers, factory = env
    with factory() as session:
        app = application(session, status)
        first = evaluate_application_record(session, app)
        original = session.get(Evaluation, first["evaluation_id"])
        revise_candidate(session, app.candidate, {"skills": "Rust", "chat_summary": "仅本岗位沟通"}, version=1, application_id=app.id)
        session.commit()
        assert original.is_stale
        before = app.candidate.structured_data
        job, jd, _ = get_or_create_job_version(session, {"platform": "test", "source_job_id": "other-chat", "title": "岗位二", "jd_raw": "Rust"})
        other, _ = create_application(session, {"candidate_id": app.candidate_id, "job_id": job.id, "job_version_id": jd.id})
        session.commit()
        assert "仅本岗位沟通" not in json.dumps(matching_input(other), ensure_ascii=False)
        monkeypatch.setenv("LLM_PROVIDER", "openai"); monkeypatch.setenv("LLM_API_KEY", "")
        with pytest.raises(ValueError, match="岗位匹配失败"):
            evaluate_application_record(session, app)
        assert app.status == status
        assert session.scalar(select(func.count(Evaluation.id))) == 1
        assert session.scalars(select(EvaluationAttempt.status).order_by(EvaluationAttempt.id)).all() == ["succeeded", "failed"]
        monkeypatch.setenv("LLM_PROVIDER", "openai_compatible")
        monkeypatch.setenv("LLM_API_KEY", "workflow-test-key")
        result = evaluate_application_record(session, app)
        assert session.get(Evaluation, result["evaluation_id"]).input_snapshot["candidate"]["skills"] == ["Rust"]
        assert app.candidate.structured_data == before and app.status == status
    assert client.post(f"/api/applications/{app.id}/parse", headers=headers).status_code == 200
    with factory() as session:
        assert session.get(Candidate, app.candidate_id).structured_data == before


@pytest.mark.parametrize("failure", ["config", "timeout", "malformed"])
def test_online_failure_is_reported(monkeypatch, failure):
    client = LLMClient(provider="openai", base_url="https://example.test/v1", api_key="" if failure == "config" else "test", model="test")
    def fail(messages):
        raise TimeoutError() if failure == "timeout" else ValueError("bad JSON")
    monkeypatch.setattr(client, "_request_json", fail)
    with pytest.raises(ValueError):
        client.generate_json(messages=[])


@pytest.mark.parametrize("kind", ["assessment", "written"])
def test_exam_delivery_is_separate_from_decision_and_freezes_resource(env, kind):
    _, _, factory = env
    with factory() as session:
        app = application(session, ApplicationStatus.ASSESSMENT_PENDING if kind == "assessment" else ApplicationStatus.WRITTEN_PENDING)
        paper = resource(session, kind)
        first = send_exam(session, app.id, paper.id, candidate_revision=1)
        second = send_exam(session, app.id, paper.id, candidate_revision=1)
        assert first.id == second.id and first.status == NotificationStatus.SENT
        assert app.status in {ApplicationStatus.ASSESSMENT_PENDING, ApplicationStatus.WRITTEN_PENDING}
        assert delete_or_disable(session, paper.id) == "disabled"
        session.commit()
        with pytest.raises(ValueError, match="停用"):
            send_exam(session, app.id, paper.id, candidate_revision=1)
        session.rollback()
        decided = decide_exam(session, app.id, kind=kind, resource_id=paper.id, result="passed", note="人工核实通过", version=0)
        session.commit()
        again = decide_exam(session, app.id, kind=kind, resource_id=paper.id, result="passed", note="人工核实通过", version=0)
        assert again.status == decided.status
        with pytest.raises(ValueError, match="刷新"):
            decide_exam(session, app.id, kind=kind, result="passed", note="人工核实通过", version=0)
        with pytest.raises(ValueError):
            decide_exam(session, app.id, kind=kind, resource_id=paper.id, result="failed", note="旧页面冲突", version=0)


@pytest.mark.parametrize("kind, next_stage", [("assessment", ApplicationStatus.WRITTEN_PENDING),
                                             ("written", ApplicationStatus.INTERVIEW_PENDING)])
@pytest.mark.parametrize("result", ["passed", "failed"])
@pytest.mark.parametrize("paper_fields", [{}, {"resource_id": 17, "dispatch_id": 23}], ids=["main", "intermediate"])
def test_saved_legacy_exam_form_returns_existing_decision(env, kind, next_stage, result, paper_fields):
    client, headers, factory = env
    stage = ApplicationStatus.REJECTED if result == "failed" else next_stage
    form = {"result": result, "note": "HR 已核实原卷", "version": 1}
    saved = {**form, "version": 2, **paper_fields}
    history = {"workflow_revision": 2, "exams": {kind: saved}}
    action = f"exam.{kind}_decided"
    with factory() as session:
        record = application(session, stage)
        if paper_fields:
            paper = ExamResource(id=paper_fields["resource_id"], job_id=record.job_id, kind=kind,
                                 title="乙卷现名", url="https://exam.example.test/b")
            session.add(ExamDispatch(id=paper_fields["dispatch_id"], application_id=record.id, resource=paper,
                                     kind=kind, snapshot={"title": "发放时的乙卷 B"}))
        record.extra_data = history
        log_id = write_audit_log(session, actor="HR", action=action, entity_type="application",
                                 entity_id=record.id, after_data=saved).id
        session.commit()
        session.refresh(record)
        saved_at = record.updated_at

    url = f"/api/applications/{record.id}/exams/decision"
    fields = {**form, "kind": kind}
    reply = post(client, headers, url, **fields)
    assert reply["status"] == stage.value and "已读取" in reply["message"]
    assert ("发放时的乙卷 B" if paper_fields else "旧记录未注明试卷") in reply["message"]
    if paper_fields:
        assert f"试卷 #{paper_fields['resource_id']}" in reply["message"]
    landing = client.get(reply["redirect"])
    assert landing.status_code == 200 and reply["message"] in landing.text
    other = client.get(f"/candidates/{record.candidate_id}", params={"application_id": 0, "exam_receipt": kind})
    assert reply["message"] not in other.text
    other_result = "failed" if result == "passed" else "passed"
    for change in ({"note": "不同备注"}, {"result": other_result}, {"version": 0}, {"resource_id": 1}):
        assert client.post(url, headers=headers, data={**fields, **change}).status_code == 409
    with factory() as session:
        current = session.get(Application, record.id)
        assert (current.status, current.extra_data, current.updated_at) == (stage, history, saved_at)
        assert session.execute(select(AuditLog.id, AuditLog.after_data).where(
            AuditLog.entity_id == record.id, AuditLog.action == action)).all() == [(log_id, saved)]


def test_resource_download_auth_type_and_unused_delete(env):
    client, headers, factory = env
    with factory() as session:
        job_id = application(session).job_id
    created = client.post("/api/exams/resources", headers=headers, data={"job_id": job_id, "kind": "assessment", "title": "虚构", "url": "https://exam.example.test/paper"},
                          files={"file": ("internal.pdf", b"%PDF-1.4\ninternal-only", "application/pdf")})
    resource_id = created.json()["resource_id"]
    with TestClient(main.app) as anonymous:
        assert anonymous.get(f"/api/exams/resources/{resource_id}/file").status_code == 401
    assert client.get(f"/api/exams/resources/{resource_id}/file").content.startswith(b"%PDF")
    assert client.post(f"/api/exams/resources/{resource_id}/delete", headers=headers).json()["ok"]
    assert client.get(f"/api/exams/resources/{resource_id}/file").status_code == 404
    for url in ["javascript:alert(1)", "http://", "https://u:p@example.test", "https://exa mple.test"]:
        assert client.post("/api/exams/resources", headers=headers, data={"job_id": job_id, "kind": "assessment", "title": "虚构", "url": url}).status_code == 422


def test_offer_version_reapproval_smtp_failure_retry_and_freeze(env, monkeypatch):
    client, _, factory = env
    with factory() as session:
        offer, values = ready_offer(session)
        offers.return_offer(session, offer.id, version=1, reason="修订薪资")
        values["salary"] = "虚构：350 元/天"
        offers.save_offer_terms(session, offer.id, values, version=1)
        session.commit()
        with pytest.raises(ValueError):
            offers.approve_offer(session, offer.id, version=1)
        offers.approve_offer(session, offer.id, version=2)
        session.commit()
        monkeypatch.setenv("SMTP_HOST", "smtp.example.test")
        monkeypatch.setenv("SMTP_SSL", "false")
        monkeypatch.setattr(offers.smtplib, "SMTP", lambda *a, **kw: (_ for _ in ()).throw(ConnectionRefusedError()))
        offers.send_offer(session, offer.id, **delivery_fields(offer)); session.commit()
        assert offer.status == OfferStatus.APPROVED and offer.application.status == ApplicationStatus.OFFER_PENDING
        assert session.scalar(select(Notification).where(Notification.channel == "email")).status == NotificationStatus.FAILED
        path = f"/offer/{offer.candidate_token}"
        assert f'action="{path}/respond"' not in client.get(path).text
        assert client.post(path + "/respond", data={"accepted": "true"}).status_code == 422
        monkeypatch.setenv("SMTP_SSL", "true")
        offers.send_offer(session, offer.id, **delivery_fields(offer)); session.commit()
        assert offer.status == OfferStatus.SENT and offer.application.status == ApplicationStatus.OFFER_SENT
        count = session.scalar(select(func.count(Notification.id)))
        offers.send_offer(session, offer.id, **delivery_fields(offer)); session.commit()
        assert session.scalar(select(func.count(Notification.id))) == count
        assert "http://testserver/offer/" in session.scalars(select(Notification).order_by(Notification.id.desc())).first().content
        with pytest.raises(ValueError):
            offers.save_offer_terms(session, offer.id, values, version=2)


@pytest.mark.parametrize("ssl", [True, False])
def test_smtp_transport_and_uncertain_delivery_recovery(env, monkeypatch, ssl):
    import ssl as ssl_module
    client, headers, factory = env
    calls = []
    contexts = []
    class SMTP:
        def __init__(self, *a, **kw):
            calls.append("ssl" if ssl else "starttls")
            if ssl:
                contexts.append(kw.get("context"))
        def __enter__(self): return self
        def __exit__(self, *a): pass
        def starttls(self, *, context=None):
            calls.append("tls")
            contexts.append(context)
        def login(self, *a): calls.append("login")
        def send_message(self, message):
            calls.append("send")
            raise TimeoutError("unknown after DATA")
    monkeypatch.setenv("SMTP_HOST", "smtp.example.test")
    monkeypatch.setenv("SMTP_SSL", str(ssl).lower())
    monkeypatch.setenv("SMTP_FROM", "hr@example.test")
    monkeypatch.setattr(offers.smtplib, "SMTP_SSL" if ssl else "SMTP", SMTP)
    with factory() as session:
        app = application(session, ApplicationStatus.ASSESSMENT_PENDING); paper = resource(session)
        sent = send_exam(session, app.id, paper.id, candidate_revision=1)
        assert sent.status == NotificationStatus.UNKNOWN
        assert send_exam(session, app.id, paper.id, candidate_revision=1).id == sent.id
        assert calls.count("send") == 1 and ("tls" in calls) != ssl
        assert len(contexts) == 1 and contexts[0] is not None
        assert contexts[0].check_hostname and contexts[0].verify_mode == ssl_module.CERT_REQUIRED
    result = client.post(f"/api/notifications/{sent.id}/verify", headers=headers, data={"delivered": "true", "note": "联系收件人核实已收到"})
    assert result.status_code == 200
    with factory() as session:
        decide_exam(session, app.id, kind="assessment", resource_id=paper.id, result="passed", note="HR 核实结果", version=0)
        session.commit()


def test_onboarding_preparation_does_not_join_and_withdraw_blocks_old_actions(env):
    client, headers, factory = env
    with factory() as session:
        offer, _ = ready_offer(session)
        offers.send_offer(session, offer.id, **delivery_fields(offer)); session.commit()
        offers.respond_offer(session, offer.candidate_token, accepted=True); session.commit()
        app = offer.application
        tasks = session.scalars(select(OnboardingTask).where(OnboardingTask.application_id == app.id)).all()
        for task in tasks:
            offers.confirm_onboarding_task(session, task.id)
        session.commit()
        assert app.status == ApplicationStatus.ONBOARDING
        with pytest.raises(ValueError, match="登记"):
            update_onboarding(session, app.id, action="join", version=0, values={"actual_date": utc_now().astimezone(ZoneInfo("Asia/Shanghai")).date().isoformat(), "note": "到岗"})
        session.rollback()
        terms = offers.offer_snapshot(offer)
        update_onboarding(session, app.id, action="defer", version=0, values={"expected_date": (utc_now()+timedelta(days=10)).date().isoformat(), "location": "虚构前台", "note": "候选人申请延期"})
        session.commit()
        assert offers.offer_snapshot(offer) == terms
        update_onboarding(session, app.id, action="needs_supplement", version=1, values={"note": "材料需补齐"}); session.commit()
        with pytest.raises(ValueError):
            update_onboarding(session, app.id, action="join", version=2, values={"actual_date": utc_now().astimezone(ZoneInfo("Asia/Shanghai")).date().isoformat(), "note": "到岗"})
        session.rollback()
        update_onboarding(session, app.id, action="withdraw", version=2, values={"withdraw_reason": "本人确认放弃", "withdraw_confirmed": "on"}); session.commit()
        with pytest.raises(ValueError):
            offers.confirm_onboarding_task(session, tasks[0].id)


def test_recovery_and_scheduler_without_visiting_pages(env, monkeypatch):
    _, _, factory = env
    with factory() as session:
        app = application(session, ApplicationStatus.ASSESSMENT_PENDING)
        app.status_changed_at = utc_now()-timedelta(days=3)
        session.add(Notification(channel="email", content="虚构", status=NotificationStatus.SENDING))
        session.add(EvaluationAttempt(application_id=app.id, status="running", input_snapshot={}))
        session.commit()
        recover_inflight(session); session.commit()
        assert session.scalar(select(Notification)).status == NotificationStatus.UNKNOWN
        assert session.scalar(select(EvaluationAttempt)).status == "failed"
    assert run_followups(factory) == 1
    assert run_followups(factory) == 0
    with factory() as session:
        app = session.get(Application, app.id); app.status = ApplicationStatus.REJECTED; session.commit()
    assert run_followups(factory) == 0
    with factory() as session:
        assert session.scalar(select(FollowUpTask)).status == FollowUpStatus.RESOLVED
    triggered = Event()
    monkeypatch.setenv("FOLLOWUP_ENABLED", "true")
    monkeypatch.setattr(main, "run_account_followups", lambda factory: triggered.set())
    with TestClient(main.app):
        assert triggered.wait(3), "应用生命周期没有实际触发调度入口"


def test_upgrade_backup_is_reentrant_and_restorable(tmp_path, monkeypatch):
    from scripts.restore_backup import restore
    install_transports(monkeypatch)
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "UPLOAD_DIR", tmp_path / "uploads")
    monkeypatch.setattr(config, "ENV_FILE", tmp_path / "active-settings.env")
    database = tmp_path / "sqlite" / "old.db"
    # 用真实旧列定义构造包含资料、投递、评估、Offer 的旧库。
    engine = create_db_engine(f"sqlite:///{database.as_posix()}")
    init_db(engine)
    with Session(engine, expire_on_commit=False) as session:
        offer, _ = ready_offer(session)
        evaluate_application_record(session, offer.application)
        second = application(session, ApplicationStatus.NEXT_ROUND)
        session.add(Interview(application_id=second.id, round=2, status=InterviewStatus.COMPLETED))
        joined = application(session, ApplicationStatus.JOINED)
        joined.candidate.name = joined.candidate.phone = joined.candidate.email = None
        session.add(ExamResource(job_id=offer.application.job_id, kind="assessment", title="历史内部附件", url="https://exam.example.test/old",
                                 file_path=str(tmp_path/"uploads"/"resume.txt"), filename="resume.txt"))
        session.commit()
    engine.dispose()

    with sqlite3.connect(database) as connection:
        for table, column in [("jobs", "recruitment_type"), ("evaluations", "input_snapshot"), ("evaluations", "is_stale"), ("offers", "terms"), ("offer_approvals", "snapshot")]:
            connection.execute(f'ALTER TABLE {table} DROP COLUMN {column}')
        connection.execute("DROP TABLE app_schema_versions")
        connection.execute("DELETE FROM application_sources")
    (tmp_path/"uploads").mkdir(); (tmp_path/"uploads"/"resume.txt").write_text("虚构原文", encoding="utf-8")
    config.ENV_FILE.write_text("LLM_PROVIDER=mock", encoding="utf-8")
    personal_mail = tmp_path / "users" / "1" / "smtp.runtime.env"
    personal_mail.parent.mkdir(parents=True)
    personal_mail.write_text("SMTP_PASSWORD='synthetic-backup-secret'\n", encoding="utf-8")
    engine = create_db_engine(f"sqlite:///{database.as_posix()}")
    init_db(engine); init_db(engine)
    backups = list((database.parent/"backups").glob("*.db"))
    assert len(backups) == 1
    with Session(engine) as session:
        assert session.scalar(select(func.count(ApplicationSource.source_id))) == 3
        assert session.scalar(select(Offer)).status == OfferStatus.APPROVED
        assert set(session.scalars(select(Job.recruitment_type))) == {"autumn"}
        assert session.get(Application, second.id).status == ApplicationStatus.NEXT_ROUND
        old_joined = session.get(Application, joined.id)
        assert old_joined.status == ApplicationStatus.JOINED and old_joined.candidate.email is None
        assert not (old_joined.extra_data or {}).get("exams")
    restored = restore(backups[0], tmp_path/"restored")
    with sqlite3.connect(restored) as connection:
        assert connection.execute("SELECT COUNT(*) FROM evaluations").fetchone()[0] == 1
        assert connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert connection.execute("SELECT file_path FROM exam_resources").fetchone()[0] == str(restored.parent/"uploads"/"resume.txt")
    assert (restored.parent/"uploads"/"resume.txt").read_text(encoding="utf-8") == "虚构原文"
    assert (restored.parent/"runtime.env").read_bytes() == config.ENV_FILE.read_bytes()
    assert (restored.parent/"users"/"1"/"smtp.runtime.env").read_bytes() == personal_mail.read_bytes()
    engine.dispose()

    # 固定迁移前基线，不能随 HEAD 漂移成“新版自动重迁移后读取成功”。
    import os
    import subprocess
    import sys
    from zipfile import ZipFile
    legacy = tmp_path/"legacy-code"
    legacy.mkdir()
    legacy_revision = "9108823d7dd9ae542e76f21620127c94b66ef640"
    archive = subprocess.check_output(["git", "archive", "--format=zip", legacy_revision, "app"])
    with ZipFile(BytesIO(archive)) as bundle:
        assert all((legacy/member).resolve().is_relative_to(legacy.resolve()) for member in bundle.namelist())
        bundle.extractall(legacy)
    (legacy/".env").write_text("LLM_PROVIDER=mock\nSMTP_HOST=\nWECOM_WEBHOOK_URL=\n", encoding="utf-8")
    environment = {**os.environ, "DATABASE_URL": f"sqlite:///{restored.as_posix()}", "APP_SECRET_KEY": "synthetic-rollback-only", "LLM_PROVIDER": "mock", "SMTP_HOST": "", "WECOM_WEBHOOK_URL": ""}
    code = '''
import json, locale, re, socket, sys
# 固定旧版本在 Windows 上使用系统区域编码格式化中文日期。
if sys.platform == 'win32':
    locale.setlocale(locale.LC_CTYPE, '.UTF-8')
socket.create_connection=lambda *a,**k: (_ for _ in ()).throw(AssertionError("external call"))
from fastapi.testclient import TestClient
from app.main import app
with TestClient(app) as client:
    token=re.search(r'name="csrf_token" value="([^"]+)"',client.get('/register').text)[1]
    client.post('/register',data={'username':'rollback-hr','password':'password123','csrf_token':token})
    token=re.search(r'name="csrf_token" value="([^"]+)"',client.get('/login').text)[1]
    assert client.post('/login',data={'username':'rollback-hr','password':'password123','csrf_token':token}).status_code==200
    assert client.get('/candidates').status_code==200
    rows=client.get('/api/candidates').json()
    assert len(rows)==3
    assert sorted(r['status'] for r in rows)==['joined','next_round','offer_pending']
    print(json.dumps({'legacy_service':'passed','applications':len(rows)}))
'''
    result = subprocess.run([sys.executable, "-B", "-c", code], cwd=legacy, env=environment, capture_output=True, text=True, timeout=45)
    assert result.returncode == 0, result.stderr
    with sqlite3.connect(restored) as connection:
        assert "input_snapshot" not in {row[1] for row in connection.execute("PRAGMA table_info(evaluations)")}
    (tmp_path/"rollback-evidence.json").write_text(json.dumps({"legacy_revision": legacy_revision, "result": json.loads(result.stdout)}), encoding="utf-8")


def post(client, headers, path, **values):
    result = client.post(path, headers=headers, data=values)
    assert result.status_code == 200, result.text
    return result.json()


def parse_and_confirm(client, headers, task_id, *, start_evaluation=False):
    path = f"/api/import/tasks/{task_id}"
    preview = post(client, headers, path + "/parse")["task"]["preview"]
    return post(client, headers, path + "/confirm", version=preview["revision"], start_evaluation=start_evaluation)


def early_feedback():
    return dict(actual_confirmed=True, actual_end_at=utc_now().isoformat(), actual_reason="双方协商提前面试")


def schedule_online(client, headers, app_id):
    return post(client, headers, f"/api/applications/{app_id}/schedule", meeting_mode="tencent", interviewer="HR-01")


def enter_interview(client, headers, app_id):
    post(client, headers, f"/api/applications/{app_id}/decision", status="assessment_pending", reason="HR 核实")
    for version, kind in enumerate(["assessment", "written"]):
        post(client, headers, f"/api/applications/{app_id}/exams/decision", kind=kind, result="skipped", note="本岗位 HR 确认免试", version=version)


def test_s02_two_rounds_and_s03_interview_rejection(env):
    client, headers, factory = env
    with factory() as session:
        app = application(session)
    enter_interview(client, headers, app.id)
    rounds = []
    for action in ["next_round", "reject"]:
        schedule = schedule_online(client, headers, app.id)
        token = schedule["booking_url"].rsplit("/", 1)[-1]
        booked = client.post(f"/schedule/{token}/confirm", data={"slot_id": schedule["slots"][0]["id"]})
        assert booked.status_code == 200
        data = dict(next_action=action, result="不通过" if action == "reject" else "通过", comment="虚构面试证据", **early_feedback())
        feedback = post(client, headers, f"/api/interviews/{schedule['interview_id']}/feedback", **data)
        rounds.append(schedule["interview_id"])
        if action == "next_round":
            first_feedback = data
    assert feedback["status"] == "rejected" and rounds[0] != rounds[1]
    replay = post(client, headers, f"/api/interviews/{rounds[0]}/feedback", **first_feedback)
    assert replay["status"] == "rejected"
    assert client.post(f"/api/applications/{app.id}/schedule", headers=headers).status_code == 409
    assert client.post(f"/api/interviews/{rounds[0]}/send-invite", headers=headers).status_code == 409
    with factory() as session:
        assert [i.round for i in session.scalars(select(Interview).order_by(Interview.round))] == [1, 2]
        assert session.get(Interview, rounds[0]).feedback["next_action"] == "next_round"
        assert session.scalar(select(func.count(Offer.id))) == 0


def test_feedback_requires_consistent_result_and_actual_end(env):
    client, headers, factory = env
    with factory() as db:
        record = application(db, ApplicationStatus.INTERVIEW_PENDING)
    booking = schedule_online(client, headers, record.id)
    assert client.post(booking["booking_url"] + "/confirm", data={"slot_id": booking["slots"][0]["id"]}).status_code == 200
    path = f"/api/interviews/{booking['interview_id']}/feedback"
    page = client.get("/interviews").text
    assert 'name="next_action" required><option value="">' in page and 'name="actual_confirmed" required' in page
    passed = dict(result="通过", next_action="offer")
    valid = {**passed, **early_feedback()}
    for data in ({}, passed, {**valid, "actual_confirmed": False}, {**valid, "actual_reason": " "},
                 {**valid, "actual_end_at": (utc_now() + timedelta(hours=1)).isoformat()},
                 {**valid, "result": "不通过"}, {**valid, "result": "未面试"}, {**valid, "next_action": "reject"}):
        assert client.post(path, headers=headers, data=data).status_code == 422
    with factory() as db:
        assert db.get(Interview, booking["interview_id"]).feedback is None
        assert db.scalar(select(Offer)) is None
    post(client, headers, path, **valid)
    with factory() as db:
        audit = db.scalar(select(AuditLog).where(AuditLog.action == "interview.feedback_submitted"))
        assert "demo-hr" in audit.actor and audit.after_data["actual_reason"] == valid["actual_reason"]
        assert datetime.fromisoformat(audit.after_data["actual_end_at"]) == datetime.fromisoformat(valid["actual_end_at"])


def test_s04_expired_invitation_reissues_same_round_and_rejects_old_form(env):
    client, headers, factory = env
    with factory() as session:
        app = application(session)
    enter_interview(client, headers, app.id)
    first = schedule_online(client, headers, app.id)
    with factory() as session:
        session.get(Interview, first["interview_id"]).booking_token_expires_at = utc_now()-timedelta(seconds=1)
        session.commit()
    assert client.get(first["booking_url"]).status_code == 410
    second = post(client, headers, f"/api/applications/{app.id}/schedule")
    assert first["interview_id"] == second["interview_id"] and first["booking_url"] != second["booking_url"]
    assert client.post(first["booking_url"]+"/confirm", data={"slot_id": first["slots"][0]["id"]}).status_code == 404
    assert client.post(second["booking_url"]+"/confirm", data={"slot_id": second["slots"][0]["id"]}).status_code == 200
    assert client.post(second["booking_url"]+"/confirm", data={"slot_id": second["slots"][0]["id"]}).status_code in {404, 409}
    assert client.post(f"/api/applications/{app.id}/schedule", headers=headers).status_code == 409


@pytest.mark.parametrize("same_invitation", [True, False])
def test_s06_concurrent_booking_confirms_only_one(env, monkeypatch, same_invitation):
    client, headers, factory = env
    with factory() as session:
        a, b = application(session), application(session)
    bookings = []
    for app_id in [a.id, b.id]:
        enter_interview(client, headers, app_id)
        bookings.append(schedule_online(client, headers, app_id))
    with factory() as session:
        source = session.get(InterviewSlot, bookings[0]["slots"][0]["id"])
        other = session.get(InterviewSlot, bookings[1]["slots"][0]["id"])
        other.start_at, other.end_at = source.start_at, source.end_at
        session.commit()
    count = []
    from app.adapters.tencent_meeting import TencentMeetingAdapter
    original = TencentMeetingAdapter.create_meeting
    def meeting(adapter, snapshot):
        count.append(snapshot["attempt_id"])
        return original(adapter, snapshot)
    monkeypatch.setattr(TencentMeetingAdapter, "create_meeting", meeting)
    barrier = Barrier(2)
    def confirm(index):
        booking = bookings[0 if same_invitation else index]
        with TestClient(main.app) as anonymous:
            barrier.wait(timeout=5)
            return anonymous.post(booking["booking_url"]+"/confirm", data={"slot_id": booking["slots"][0]["id"]}).status_code
    with ThreadPoolExecutor(2) as executor:
        statuses = sorted(executor.map(confirm, [0, 1]))
    assert 200 in statuses and len([s for s in statuses if s in {202, 404, 409}]) == 1
    assert len(count) == 1
    with factory() as session:
        assert session.scalar(select(func.count(Interview.id)).where(Interview.status == InterviewStatus.CONFIRMED)) == 1


@pytest.mark.parametrize("kind,result", [(k, r) for k in ["assessment", "written"] for r in ["skipped", "failed"]])
def test_exam_branches_and_schedule_gate(env, kind, result):
    client, headers, factory = env
    values = {"kind": kind, "result": result, "note": "HR 核实业务结论", "version": 0}
    with factory() as session:
        app = application(session, ApplicationStatus.ASSESSMENT_PENDING if kind == "assessment" else ApplicationStatus.WRITTEN_PENDING)
        paper = resource(session, kind)
        if result == "failed":
            send_exam(session, app.id, paper.id, candidate_revision=1)
            values["resource_id"] = paper.id
    assert client.post(f"/api/applications/{app.id}/schedule", headers=headers).status_code == 409
    response = post(client, headers, f"/api/applications/{app.id}/exams/decision", **values)
    assert response["status"] == ("rejected" if result == "failed" else "written_pending" if kind == "assessment" else "interview_pending")


@pytest.mark.parametrize("has_assessment_paper", [False, True])
def test_workbench_can_skip_written_without_a_paper(env, has_assessment_paper):
    client, headers, factory = env
    with factory() as session:
        record = application(session, ApplicationStatus.WRITTEN_PENDING)
        if has_assessment_paper:
            resource(session, "assessment")
    menu = client.get("/exams?recruitment_type=all").text
    selector = re.search(r'<select[^>]*name="resource_id"([^>]*)>\s*<option value="([^"]*)"', menu)
    assert selector and "required" not in selector[1] and selector[2] == ""
    page = client.get("/exams", params={"application_id": record.id, "resource_id": selector[2]})
    assert page.status_code == 200 and "/exams/send" not in page.text
    form = re.search(r'<form method="post" action="([^"]+/exams/decision)"[^>]*>(.*?)</form>', page.text, re.S)
    assert form and '<option value="skipped">' in form[2]
    fields = dict(re.findall(r'<input[^>]*name="([^"]+)" value="([^"]+)"', form[2]))
    assert fields["kind"] == "written"
    result = post(client, headers, form[1], **fields, result="skipped", note="HR 核实本次笔试免试")
    assert result["status"] == "interview_pending"
    with factory() as session:
        assert session.scalar(select(func.count(ExamDispatch.id))) == 0


def test_exam_wrong_job_and_email_revision_retry_are_rejected(env, monkeypatch):
    _, _, factory = env
    with factory() as session:
        app = application(session, ApplicationStatus.ASSESSMENT_PENDING); paper = resource(session)
        other = application(session, ApplicationStatus.ASSESSMENT_PENDING)
        with pytest.raises(ValueError, match="岗位"):
            send_exam(session, other.id, paper.id, candidate_revision=1)
        session.rollback()
        monkeypatch.setenv("SMTP_HOST", "smtp.example.test")
        monkeypatch.setenv("SMTP_SSL", "false")
        monkeypatch.setattr(offers.smtplib, "SMTP", lambda *a, **kw: (_ for _ in ()).throw(ConnectionRefusedError()))
        send_exam(session, app.id, paper.id, candidate_revision=1)
        revise_candidate(session, app.candidate, {"email": "corrected@example.test"}, version=1)
        session.commit()
        with pytest.raises(ValueError, match="快照"):
            send_exam(session, app.id, paper.id, candidate_revision=2)
        session.rollback()
        assert session.scalar(select(func.count(Notification.id))) == 1


def test_offer_never_sends_after_application_rejected(env):
    client, headers, factory = env
    with factory() as session:
        offer, _ = ready_offer(session)
        app_id = offer.application_id
    assert client.post(f"/api/applications/{app_id}/decision", headers=headers, data={"status": "rejected"}).status_code == 409
    with factory() as session:
        offer = session.get(Offer, offer.id)
        offer.application.status = ApplicationStatus.REJECTED
        session.commit()
        with pytest.raises(ValueError, match="禁止发信"):
            offers.send_offer(session, offer.id, **delivery_fields(offer))
        assert session.scalar(select(func.count(Notification.id))) == 0


@pytest.mark.parametrize("outcome", ["accepted", "declined", "expired"])
def test_offer_public_reply_branches(env, outcome):
    client, _, factory = env
    with factory() as session:
        offer, _ = ready_offer(session)
        offers.send_offer(session, offer.id, **delivery_fields(offer)); session.commit()
        if outcome == "expired":
            offer.expires_at = utc_now()-timedelta(seconds=1); session.commit()
    accepted = "false" if outcome == "declined" else "true"
    response = client.post(f"/offer/{offer.candidate_token}/respond", data={"accepted": accepted}, follow_redirects=False)
    assert response.status_code == 303
    with factory() as session:
        stored = session.get(Offer, offer.id)
        assert stored.status.value == outcome
        count = session.scalar(select(func.count(OnboardingTask.id)))
        assert bool(count) == (outcome == "accepted")
    client.post(f"/offer/{offer.candidate_token}/respond", data={"accepted": accepted})
    with factory() as session:
        assert session.scalar(select(func.count(OnboardingTask.id))) == count
    if outcome == "declined":
        assert client.post(f"/offer/{offer.candidate_token}/respond", data={"accepted": "true"}).status_code == 422


def test_ended_interview_reminder_and_legacy_tasks_close(env):
    _, _, factory = env
    with factory() as session:
        app = application(session, ApplicationStatus.INTERVIEW_CONFIRMED)
        end = datetime.now().replace(tzinfo=None)-timedelta(days=2)
        session.add(Interview(application_id=app.id, round=1, status=InterviewStatus.CONFIRMED, confirmed_start_at=end-timedelta(hours=1), confirmed_end_at=end))
        offer, _ = ready_offer(session)
        offers.send_offer(session, offer.id, **delivery_fields(offer)); session.commit()
        offers.respond_offer(session, offer.candidate_token, accepted=True); session.commit()
        task = session.scalar(select(OnboardingTask).where(OnboardingTask.offer_id == offer.id))
        session.add(FollowUpTask(target_type="onboarding", target_id=task.id, rule_code="onboarding_pending", window_key="legacy"))
        session.commit()
        update_onboarding(session, offer.application_id, action="withdraw", version=0, values={"withdraw_reason": "虚构放弃", "withdraw_confirmed": "on"}); session.commit()
        assert session.scalar(select(FollowUpTask).where(FollowUpTask.window_key == "legacy")).status != FollowUpStatus.OPEN
    assert run_followups(factory) == 1
    with factory() as session:
        assert session.scalar(select(FollowUpTask).where(FollowUpTask.rule_code == "interview_feedback_pending"))


def test_historical_funnel_and_created_today_not_updated_today(env):
    _, _, factory = env
    with factory() as session:
        app = application(session, ApplicationStatus.REJECTED)
        app.created_at = utc_now()-timedelta(days=2)
        app.updated_at = utc_now()
        session.add(AuditLog(actor="历史HR", action="application.status_changed", entity_type="application", entity_id=app.id,
                            before_data={"status": "feedback_pending"}, after_data={"status": "offer_pending"}))
        session.commit()
        summary = main._dashboard_data(session)
        assert summary["new_today"] == 0
        assert summary["funnel"]["offers"] == 1 and summary["funnel"]["interviews"] == 1


def test_csrf_and_two_users_real_audit_actors(env):
    client, headers, factory = env
    with factory() as session:
        app = application(session)
    assert client.post(f"/api/applications/{app.id}/decision", data={"status": "on_hold"}).status_code == 403
    assert client.post(f"/api/applications/{app.id}/decision", headers={"X-CSRF-Token":"fake"}, data={"status":"on_hold"}).status_code == 403
    post(client, headers, f"/api/applications/{app.id}/decision", status="on_hold", reason="第一位HR")
    with TestClient(main.app) as second:
        provision_account(factory, "second-hr", "workflow-password")
        token = re.search(r'name="csrf_token" value="([^"]+)"', second.get("/login").text)[1]
        second.post("/login", data={"username":"second-hr", "password":"workflow-password", "csrf_token":token})
        csrf = re.search(r'name="csrf-token" content="([^"]+)"', second.get("/").text)[1]
        assert second.post(f"/api/applications/{app.id}/decision", headers={"X-CSRF-Token": csrf}, data={"status": "assessment_pending"}).status_code == 403
        from app.ownership import account_scope
        with factory() as session:
            second_id = session.scalar(select(User.id).where(User.normalized_username == "second-hr"))
        with account_scope(second_id), factory() as session:
            other = application(session)
        post(second, {"X-CSRF-Token":csrf}, f"/api/applications/{other.id}/decision", status="assessment_pending", reason="第二位HR")
    with account_scope(None), factory(info={"account_id": None}) as session:
        actors = session.scalars(select(AuditLog.actor).where(AuditLog.action=="application.status_changed").order_by(AuditLog.id)).all()
        assert actors[0].endswith(":demo-hr") and actors[1].endswith(":second-hr")


def test_concurrent_offer_edit_and_send_preserves_approved_snapshot(env):
    _, _, factory = env
    with factory() as session:
        offer, values = ready_offer(session)
    barrier = Barrier(2)
    def operate(action):
        with factory() as session:
            barrier.wait()
            try:
                if action == "edit":
                    offers.save_offer_terms(session, offer.id, {**values, "salary":"虚构：400 元/天"}, version=1)
                else:
                    offers.send_offer(session, offer.id, **delivery_fields(offer))
                session.commit()
                return "ok"
            except ValueError:
                session.rollback()
                return "conflict"
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(operate, ["edit", "send"]))
    assert sorted(results) == ["conflict", "ok"]
    with factory() as session:
        saved = session.get(Offer, offer.id)
        notifications = session.scalars(select(Notification).where(Notification.target_type == "offer")).all()
        if saved.status == OfferStatus.SENT:
            assert saved.terms["salary"] == values["salary"] and len(notifications) == 1
        else:
            assert saved.status == OfferStatus.PENDING_APPROVAL and not notifications


def test_concurrent_resource_delete_and_send_preserves_references(env):
    _, _, factory = env
    with factory() as session:
        app = application(session, ApplicationStatus.ASSESSMENT_PENDING)
        paper = resource(session)
    barrier = Barrier(2)
    def operate(action):
        with factory() as session:
            barrier.wait()
            try:
                result = delete_or_disable(session, paper.id) if action == "delete" else send_exam(session, app.id, paper.id, candidate_revision=1)
                session.commit()
                return "ok"
            except ValueError:
                session.rollback()
                return "conflict"
    with ThreadPoolExecutor(2) as pool:
        list(pool.map(operate, ["delete", "send"]))
    with factory() as session:
        saved = session.get(ExamResource, paper.id)
        dispatch = session.scalar(select(ExamDispatch))
        if dispatch:
            assert saved is not None and saved.active is False
            assert session.scalar(select(Notification)).status == NotificationStatus.SENT
        else:
            assert saved is None


def test_resource_submission_idempotency_conflict_and_file_limits(env, monkeypatch):
    client, headers, factory = env
    with factory() as session:
        app = application(session)
    values = {"job_id":app.job_id,"kind":"written","title":"虚构卷","url":"https://exam.example.test/idempotent","request_key":"fixed-request"}
    first = post(client, headers, "/api/exams/resources", **values)
    assert post(client, headers, "/api/exams/resources", **values)["resource_id"] == first["resource_id"]
    assert client.post("/api/exams/resources",headers=headers,data={**values,"title":"冲突标题"}).status_code == 422
    monkeypatch.setenv("MAX_UPLOAD_BYTES", "20")
    for filename, content in [("empty.pdf",b""),("fake.pdf",b"not PDF"),("big.pdf",b"%PDF-"+b"X"*20),("fake.docx",b"not zip"),("bad.exe",b"executable")]:
        response = client.post("/api/exams/resources",headers=headers,data={**values,"request_key":filename},files={"file":(filename,content)})
        assert response.status_code == 422, response.text
    with factory() as session:
        assert session.scalar(select(func.count(ExamResource.id))) == 1


def test_configuration_persists_across_a_fresh_process(tmp_path, monkeypatch):
    import os
    import subprocess
    import sys
    for name in config.EDITABLE_KEYS:
        monkeypatch.setenv(name, os.environ.get(name, ""))
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "ENV_FILE", tmp_path/"runtime.env")
    monkeypatch.setattr(config, "EXPORT_DIR", tmp_path/"exports")
    monkeypatch.setattr(config, "UPLOAD_DIR", tmp_path/"uploads")
    config.save_llm_settings(provider="openai_compatible", base_url="https://model.example.test/v1", model="synthetic-model", api_key="synthetic-only-key")
    environment={**os.environ,"APP_DATA_DIR":str(tmp_path),"APP_RUNTIME_ENV":str(tmp_path/"runtime.env"),"LLM_MODEL":"stale-environment"}
    code="from app.config import reload_env,get_setting; reload_env(); print(get_setting('LLM_MODEL'))"
    result=subprocess.check_output([sys.executable,"-B","-c",code],env=environment,text=True)
    assert result.strip() == "synthetic-model"
    # 恢复父进程配置，避免合成密钥影响其他测试。
    for name in config.EDITABLE_KEYS:
        monkeypatch.setenv(name, "disabled" if name == "LLM_PROVIDER" else "")


def test_exam_metrics_separate_delivery_decision_and_legacy(env):
    _, _, factory = env
    with factory() as session:
        app = application(session, ApplicationStatus.ASSESSMENT_PENDING)
        paper = resource(session)
        send_exam(session, app.id, paper.id, candidate_revision=1)
        summary = main._dashboard_data(session)["exam_counts"]["assessment"]
        assert summary["sent"] == 1 and summary["passed"] == 0
        decide_exam(session, app.id, kind="assessment", resource_id=paper.id, result="passed", note="已核实", version=0)
        decide_exam(session, app.id, kind="written", result="skipped", note="HR 免试", version=1)
        application(session, ApplicationStatus.JOINED)
        summary = main._dashboard_data(session)["exam_counts"]
        assert summary["assessment"]["passed"] == 1 and summary["written"]["skipped"] == 1
        assert summary["assessment"]["historical_unrecorded"] == summary["written"]["historical_unrecorded"] == 1


@pytest.mark.parametrize("invalid", [None, "missing", "unknown", "invented"])
def test_online_evidence_references_are_validated_and_persisted(env, monkeypatch, invalid):
    from tests.workflow_support import evaluation_response
    _, _, factory = env
    monkeypatch.setenv("LLM_PROVIDER", "openai_compatible")
    monkeypatch.setenv("LLM_BASE_URL", "https://synthetic.example.test/v1")
    monkeypatch.setenv("LLM_MODEL", "synthetic-model")
    monkeypatch.setenv("LLM_API_KEY", "synthetic-only")
    with factory() as session:
        app = application(session, ApplicationStatus.OFFER_PENDING)
        snapshot = matching_input(app)
        evidence_id, quote = next((key,value) for key,value in snapshot["evidence_catalog"].items() if "项目：" in value)
        payload = evaluation_response(snapshot)
        for dimension in payload["dimensions"]:
            dimension["score"], dimension["references"] = 0, []
            for criterion in dimension["criteria"]:
                criterion.update(score=0, status="unknown", references=[])
        scored_dimension = next(dimension for dimension in payload["dimensions"] if dimension["criteria"])
        criterion = scored_dimension["criteria"][0]
        criterion.update(score=30, status="self_report", references=[{"id":evidence_id,"quote":quote}])
        if invalid == "missing": criterion["references"] = []
        if invalid == "unknown": criterion["references"][0]["id"] = "source:missing"
        if invalid == "invented": criterion["references"][0]["quote"] = "不存在的事实"
        def synthetic_request(self, messages):
            text = json.dumps(messages,ensure_ascii=False)
            assert app.candidate.phone not in text and app.candidate.email not in text
            return payload
        monkeypatch.setattr(LLMClient,"_request_json",synthetic_request)
        if invalid:
            with pytest.raises(ValueError, match="失败"):
                evaluate_application_record(session, app)
            assert session.scalar(select(EvaluationAttempt)).status == "failed"
            assert session.scalar(select(func.count(Evaluation.id))) == 0
        else:
            result = evaluate_application_record(session, app)
            evaluation = session.get(Evaluation, result["evaluation_id"])
            assert next(dimension for dimension in evaluation.scores if dimension["name"] == scored_dimension["name"])["references"] == [{"id":evidence_id,"quote":quote}]
        assert app.status == ApplicationStatus.OFFER_PENDING


def test_scoring_rules_v2_render_zero_weight_and_criteria_without_hiring_decision(env):
    from app.ai.prompts import EVALUATION_VERSION
    client, _, factory = env
    with factory() as session:
        app = application(session, ApplicationStatus.OFFER_PENDING)
        before = app.status
        result = evaluate_application_record(session, app)
        evaluation = session.get(Evaluation, result['evaluation_id'])
        assert evaluation.evaluation_version == EVALUATION_VERSION
        assert evaluation.scores[-1]['weight'] == 0
        assert app.status == before
        application_id, candidate_id = app.id, app.candidate_id
    for url in [f'/evaluations?application_id={application_id}', f'/candidates/{candidate_id}?application_id={application_id}']:
        response = client.get(url)
        assert response.status_code == 200
        assert '不计分' in response.text and '逐项得分与待核实内容' in response.text
        assert EVALUATION_VERSION in response.text
    with factory() as session:
        old = session.get(Evaluation, result['evaluation_id'])
        old.evaluation_version = '2.0-r1-r5'
        previous_score = old.total_score
        session.commit()
    response = client.get(f'/evaluations?application_id={application_id}')
    assert '评分规则已更新，请重评' in response.text
    with factory() as session:
        old = session.get(Evaluation, result['evaluation_id'])
        assert old.evaluation_version == '2.0-r1-r5' and old.total_score == previous_score


def test_unknown_offer_delivery_verified_after_expiry_never_resends(env, monkeypatch):
    client, headers, factory = env
    with factory() as session:
        offer, _ = ready_offer(session)
        offers.send_offer(session, offer.id, **delivery_fields(offer)); session.commit()
        notification=session.scalar(select(Notification).where(Notification.target_type=="offer",Notification.channel=="email"))
        # 模拟 DATA 后进程中断：发送事实未明，业务仍在批准状态。
        notification.status=NotificationStatus.UNKNOWN
        offer.status=OfferStatus.APPROVED; offer.application.status=ApplicationStatus.OFFER_PENDING
        session.commit()
    monkeypatch.setattr(offers,"utc_now",lambda:utc_now()+timedelta(days=10))
    post(client,headers,f"/api/notifications/{notification.id}/verify",delivered="true",note="HR 在邮件服务日志核实原尝试已送达")
    with factory() as session:
        assert session.get(Offer,offer.id).status==OfferStatus.EXPIRED
        assert session.get(Application,offer.application_id).status==ApplicationStatus.OFFER_SENT
        assert session.scalar(select(func.count(Notification.id)).where(Notification.channel=="email"))==1


@pytest.mark.parametrize("receipt,accepted", [
    ("smtp", True), ("verified", False), ("failed", False), ("restart_after_reply", True), ("restart_before_reply", True),
])
def test_legacy_offer_reply_before_resend_receipt(env, monkeypatch, receipt, accepted):
    client, headers, factory = env
    with factory() as session:
        offer, _, _, _ = legacy_sent_offer(session)
        session.connection().exec_driver_sql("DELETE FROM app_schema_versions WHERE version = 8")
        session.commit()
        init_db(session.get_bind())

    def reply(*, delivery_recorded=False):
        response = client.post(f"/offer/{offer.candidate_token}/respond",
                               data={"accepted": str(accepted).lower()}, follow_redirects=False)
        assert response.status_code == 303
        with factory() as session:
            assert (session.get(Offer, offer.id).sent_at is not None) == delivery_recorded

    def smtp_receipt(mailbox, message):
        if receipt != "smtp":
            raise TimeoutError("邮件服务器尚未返回送达结果")
        reply()  # 候选人在 SMTP 返回成功前通过原链接答复。
        return {}

    monkeypatch.setattr(offers.smtplib.SMTP_SSL, "send_message", smtp_receipt)
    sent = post(client, headers, f"/api/offers/{offer.id}/send", **delivery_fields(offer))
    mail_id = sent["notification_id"]
    if receipt not in {"smtp", "restart_before_reply"}:
        reply()
    if receipt in {"restart_before_reply", "restart_after_reply"}:
        with factory.begin() as session:
            # 旧版本已提交真实的邮件回执，但漏写了 Offer 的发送时间。
            session.get(Notification, mail_id).status = NotificationStatus.SENT
        with factory.begin() as session:
            recover_inflight(session)
    elif receipt in {"verified", "failed"}:
        post(client, headers, f"/api/notifications/{mail_id}/verify",
             delivered="false" if receipt == "failed" else "true", note="HR 已核对邮件服务记录")
    if receipt == "restart_before_reply":
        reply(delivery_recorded=True)
    with factory() as session:
        stored, mail = session.get(Offer, offer.id), session.get(Notification, mail_id)
        assert mail.status == (NotificationStatus.FAILED if receipt == "failed" else NotificationStatus.SENT)
        assert stored.sent_at == (None if receipt == "failed" else mail.created_at)
        assert stored.status == (OfferStatus.ACCEPTED if accepted else OfferStatus.DECLINED)
        assert stored.application.status == (ApplicationStatus.ONBOARDING if accepted else ApplicationStatus.OFFER_DECLINED)
        recover_inflight(session)
        session.commit()
        records = session.scalars(select(AuditLog.after_data).where(AuditLog.action == "offer.sent", AuditLog.entity_id == offer.id))
        assert sum(record["notification_id"] == mail_id for record in records) == (receipt != "failed")


def test_fresh_process_restart_preserves_business_records_and_can_continue(env, tmp_path):
    import os
    import subprocess
    import sys
    _, _, factory = env
    with factory() as session:
        assess=application(session,ApplicationStatus.ASSESSMENT_PENDING)
        paper=resource(session)
        send_exam(session,assess.id,paper.id,candidate_revision=1)
        pending=imports.store_upload_bytes(original_filename="pending.txt",content="姓名：虚构重启\n手机：13900008888\n邮箱：restart@example.test\n项目：Python API".encode(),content_type="text/plain")
        task=imports.create_file_import_task(session,uploads=[pending],operator_id=None,job_id=assess.job_id)
        session.commit(); imports.parse_import_task(session,task.id); session.commit()
        interview_app=application(session,ApplicationStatus.INTERVIEW_CONFIRMED)
        session.add(Interview(application_id=interview_app.id,round=1,status=InterviewStatus.CONFIRMED,
                              confirmed_start_at=utc_now()+timedelta(days=1),confirmed_end_at=utc_now()+timedelta(days=1,hours=1),meeting_url="https://meeting.example.test/mock"))
        offer,_=ready_offer(session); offers.send_offer(session, offer.id, **delivery_fields(offer)); session.commit()
        accepted,_=ready_offer(session); offers.send_offer(session, accepted.id, **delivery_fields(accepted)); session.commit()
        offers.respond_offer(session,accepted.candidate_token,accepted=True); session.commit()
        update_onboarding(session,accepted.application_id,action="update",version=0,values={"expected_date":(utc_now()+timedelta(days=2)).date().isoformat(),"location":"虚构前台"}); session.commit()
    run_followups(factory)
    database=factory.kw["bind"].url.database
    def snapshot():
        with sqlite3.connect(database) as connection:
            return {table:connection.execute(f'SELECT * FROM "{table}" ORDER BY id').fetchall() for table in
                ["candidates","applications","candidate_sources","import_tasks","import_files","resume_parse_runs","exam_resources","exam_dispatches","interviews","offers","offer_approvals","onboarding_tasks","notifications","audit_logs","follow_up_tasks"]}
    before=snapshot()
    file_before=pending.file_path.read_bytes()
    factory.kw["bind"].dispose()
    environment={**os.environ,"APP_ENV":"production","APP_DATA_DIR":str(tmp_path),"APP_RUNTIME_ENV":str(tmp_path/"runtime.env"),"DATABASE_URL":f"sqlite:///{database}","LLM_PROVIDER":"mock","SMTP_HOST":"","WECOM_WEBHOOK_URL":"","FOLLOWUP_ENABLED":"false"}
    subprocess.run([sys.executable,"-B","-c","from app.main import startup; startup()"],env=environment,check=True,capture_output=True)
    assert snapshot()==before and pending.file_path.read_bytes()==file_before
    with factory() as session:
        decide_exam(session,assess.id,kind="assessment",resource_id=paper.id,result="passed",note="重启后 HR 核实",version=0)
        confirmed=imports.confirm_import_task(session,task.id,version=task.preview_json["revision"]); session.commit()
        assert session.get(Application,assess.id).status==ApplicationStatus.WRITTEN_PENDING
        assert confirmed.candidate.email=="restart@example.test"

@pytest.mark.parametrize("missing_setting", ["SMTP_HOST", "SMTP_FROM"])
def test_unconfigured_mail_keeps_offer_approved_and_retry_sends_once(env, monkeypatch, missing_setting):
    client, headers, factory = env
    with factory() as session:
        offer, _ = ready_offer(session)
    path = f"/api/offers/{offer.id}/send"
    with monkeypatch.context() as missing:
        missing.setenv(missing_setting, "")
        assert not config.public_integration_settings()["smtp_configured"]
        result = client.post(path, headers=headers, data=delivery_fields(offer))
        assert result.status_code == 422 and "SMTP" in result.json()["detail"]
    with factory() as session:
        assert session.get(Offer, offer.id).status == OfferStatus.APPROVED
        assert session.scalar(select(func.count(Notification.id)).where(Notification.channel == "email")) == 0
    sent = post(client, headers, path, **delivery_fields(offer))
    assert sent["ok"] and sent["status"] == "sent"
    assert post(client, headers, path, **delivery_fields(offer))["notification_id"] == sent["notification_id"]


def test_historical_simulated_exam_requires_explicit_real_delivery(env):
    from app.services.exams import delivered_dispatch_for_decision
    from app.services.periodic import recover_inflight
    client, headers, factory = env
    with factory() as session:
        app = application(session, ApplicationStatus.ASSESSMENT_PENDING)
        paper = resource(session)
        legacy = send_exam(session, app.id, paper.id, candidate_revision=1)
        legacy.status = NotificationStatus.MOCKED
        legacy.provider_response = {"mode": "mock"}
        session.commit()
        recover_inflight(session)
        assert delivered_dispatch_for_decision(session, app.id, "assessment", paper.id) is None
        assert session.scalar(select(func.count(Notification.id))) == 1
    assert "历史模拟发送" in client.get("/notifications").text
    path = f"/api/applications/{app.id}/exams/send"
    sent = post(client, headers, path, resource_id=paper.id, candidate_revision=1)
    assert sent["status"] == "sent" and sent["notification_id"] != legacy.id
    assert post(client, headers, path, resource_id=paper.id, candidate_revision=1)["notification_id"] == sent["notification_id"]
    with factory() as session:
        assert session.get(Notification, legacy.id).status == NotificationStatus.MOCKED
        assert delivered_dispatch_for_decision(session, app.id, "assessment", paper.id)


def legacy_sent_offer(session):
    offer, terms = ready_offer(session)
    offer.candidate_token = uuid.uuid4().hex
    mail = dict(channel="email", target_type="offer", target_id=offer.id, template="offer_email_v1",
                recipient=offer.candidate_email, subject="录用通知",
                content=f"{offer.content}\n{config.public_url('/offer/' + offer.candidate_token)}")
    legacy = Notification(**mail, status=NotificationStatus.MOCKED)
    session.add(legacy)
    session.flush()
    offer.status, offer.sent_at = OfferStatus.SENT, legacy.created_at  # 旧版把模拟邮件记为已发送。
    offer.application.status = ApplicationStatus.OFFER_SENT
    return offer, mail, legacy, terms


@pytest.mark.parametrize("history", ["mocked", "failed", "sent", "sending", "unknown", "accepted", "expired", "rejected"])
def test_upgrade_only_reopens_undelivered_active_offers(env, history):
    client, headers, factory = env
    with factory() as session:
        offer, mail, legacy, _ = legacy_sent_offer(session)
        if history in {"failed", "sent", "sending", "unknown"}:
            session.add(Notification(**mail, status=NotificationStatus(history)))
        elif history == "accepted":
            offer.status, offer.responded_at = OfferStatus.ACCEPTED, utc_now()
            offer.application.status = ApplicationStatus.ONBOARDING
        elif history == "expired":
            offer.expires_at = utc_now() - timedelta(days=1)
        elif history == "rejected":
            offer.application.status = ApplicationStatus.REJECTED
        before = offer.status, offer.application.status
        session.connection().exec_driver_sql("DELETE FROM app_schema_versions WHERE version = 8")
        session.commit()
        init_db(session.get_bind())
    path = f"/api/offers/{offer.id}/send"
    retryable = history in {"mocked", "failed"}
    with factory() as session:
        stored = session.get(Offer, offer.id)
        expected = (OfferStatus.APPROVED, ApplicationStatus.OFFER_PENDING) if retryable else before
        assert (stored.status, stored.application.status) == expected
        assert (stored.sent_at is None) == retryable
        assert session.get(Notification, legacy.id).status == NotificationStatus.MOCKED
    assert (f'action="{path}"' in client.get(f"/offers?offer_id={offer.id}").text) == retryable
    if retryable:
        received = post(client, headers, path, **delivery_fields(offer))
        assert received["ok"] and received["status"] == "sent" and received["notification_id"] != legacy.id
        assert post(client, headers, path, **delivery_fields(offer))["notification_id"] == received["notification_id"]
        with factory() as session:
            init_db(session.get_bind())
            assert session.get(Offer, offer.id).application.status == ApplicationStatus.OFFER_SENT
            assert received["offer_url"] in session.get(Notification, received["notification_id"]).content


@pytest.mark.parametrize("choice", ["accept", "decline", "return_and_reapprove", "expired"])
@pytest.mark.parametrize("existing_v8", [False, True])
def test_previously_issued_offer_link_after_upgrade(env, monkeypatch, choice, existing_v8):
    client, headers, factory = env
    with factory() as session:
        offer, _, _, terms = legacy_sent_offer(session)
        path = f"/offer/{offer.candidate_token}"
        session.connection().exec_driver_sql("DELETE FROM app_schema_versions WHERE version = 8")
        session.commit()
        assert f'action="{path}/respond"' in client.get(path).text
        init_db(session.get_bind())
        if existing_v8:
            change = session.scalar(select(AuditLog).where(AuditLog.action == "offer.delivery_corrected"))
            change.after_data = {"status": "approved", "application_status": "offer_pending"}
            session.commit()
    if choice == "expired":
        deadline = offer.expires_at.replace(tzinfo=timezone.utc)
        monkeypatch.setattr(offers, "utc_now", lambda: deadline)
        page = client.get(path)
        reply = client.post(path + "/respond", data={"accepted": "true"}, follow_redirects=False)
        with factory() as session:
            stored = session.get(Offer, offer.id)
            label = re.search(r"当前状态：([^<]+)", page.text)
            assert (label and label[1], reply.status_code, stored.status) == ("已过期", 303, OfferStatus.EXPIRED)
            assert f'action="{path}/respond"' not in page.text
            assert stored.responded_at is None and stored.application.status == ApplicationStatus.OFFER_PENDING
            assert session.scalar(select(func.count(AuditLog.id)).where(AuditLog.action == "offer.expired")) == 1
        return
    if choice == "return_and_reapprove":
        post(client, headers, f"/api/offers/{offer.id}/return", version=1, reason="收回已发的链接")
        assert client.post(f"/api/offers/{offer.id}/approve", headers=headers, data={"version": 1}).status_code == 422
        post(client, headers, f"/api/offers/{offer.id}/terms", version=1, **terms)
        post(client, headers, f"/api/offers/{offer.id}/approve", version=2)
        assert f'action="{path}/respond"' not in client.get(path).text
        assert client.post(path + "/respond", data={"accepted": "true"}).status_code == 422
        return
    page = client.get(path)
    assert page.status_code == 200 and f'action="{path}/respond"' in page.text
    data = {"accepted": "true" if choice == "accept" else "false"}
    for _ in range(2):
        assert client.post(path + "/respond", data=data, follow_redirects=False).status_code == 303
    with factory() as session:
        stored = session.get(Offer, offer.id)
        if choice == "accept":
            assert (stored.status, stored.application.status) == (OfferStatus.ACCEPTED, ApplicationStatus.ONBOARDING)
        else:
            assert (stored.status, stored.application.status) == (OfferStatus.DECLINED, ApplicationStatus.OFFER_DECLINED)
        emails = session.scalars(select(Notification.status).where(Notification.channel == "email")).all()
        assert emails == [NotificationStatus.MOCKED]
