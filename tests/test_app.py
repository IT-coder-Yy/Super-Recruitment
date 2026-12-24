from __future__ import annotations

import os
import re
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient


os.environ.setdefault("LLM_PROVIDER", "disabled")
os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")

from app import config as app_config  # noqa: E402
from app import db as app_db  # noqa: E402
from app.main import app  # noqa: E402
from app.accounts import create_account
from tests.workflow_support import install_transports, provision_account
from tests.test_demo_contracts import early_feedback
from app.services import imports as import_service  # noqa: E402
from app.services.scheduling import DEFAULT_TIMEZONE  # noqa: E402


@pytest.fixture(scope="module", autouse=True)
def isolated_settings(tmp_path_factory):
    """设置与上传回归只操作临时目录，不覆盖开发者的配置。"""
    directory = tmp_path_factory.mktemp("talentflow-app")
    with pytest.MonkeyPatch.context() as patch:
        env_file = directory / ".env"
        env_file.write_text("LLM_PROVIDER=disabled\nLLM_API_KEY=\nSMTP_HOST=\nWECOM_WEBHOOK_URL=\n", encoding="utf-8")
        patch.setattr(app_config, "ENV_FILE", env_file)
        patch.setattr(app_config, "DATA_DIR", directory)
        patch.setattr(app_config, "EXPORT_DIR", directory / "exports")
        patch.setattr(app_config, "UPLOAD_DIR", directory / "uploads")
        patch.setattr(import_service, "UPLOAD_DIR", directory / "uploads")
        for key, value in {"LLM_PROVIDER": "disabled", "LLM_API_KEY": "", "LLM_BASE_URL": "", "LLM_MODEL": "", "SMTP_HOST": "", "WECOM_WEBHOOK_URL": ""}.items():
            patch.setenv(key, value)
        yield


def _csrf_token(client: TestClient, path: str = "/login") -> str:
    response = client.get(path)
    assert response.status_code == 200
    match = re.search(r'name="csrf_token" value="([^"]+)"', response.text)
    if not match:
        match = re.search(r'name="csrf-token" content="([^"]+)"', response.text)
    assert match, f"CSRF token not found on {path}"
    return match.group(1)


def _csrf_headers(client: TestClient, path: str = "/") -> dict[str, str]:
    return {"X-CSRF-Token": _csrf_token(client, path)}


@pytest.fixture(scope="module")
def client():
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture()
def authenticated_client(client: TestClient, monkeypatch):
    from sqlalchemy import select
    from app.models import User
    from app.ownership import account_scope
    client.cookies.clear()
    with app_db.SessionLocal.begin() as session:
        user = session.scalar(select(User).where(User.normalized_username == "existing-test-user"))
        if user is None:
            user = create_account(session, "existing-test-user", "workflow-password", admin=True, approve_offers=True)
        user_id = user.id
    response = client.post(
        "/login",
        data={
            "username": "EXISTING-TEST-USER",
            "password": "workflow-password",
            "csrf_token": _csrf_token(client, "/login"),
        },
        follow_redirects=False,
    )
    assert response.status_code == 303
    install_transports(monkeypatch)
    with account_scope(user_id):
        yield client
    client.cookies.clear()


def _application_row(client: TestClient, application_id: int) -> dict:
    response = client.get("/api/candidates")
    assert response.status_code == 200
    for row in response.json():
        row_application_id = row.get("application_id", row.get("id"))
        if row_application_id == application_id:
            return row
    pytest.fail(f"application {application_id} not found")


def test_health(client: TestClient) -> None:
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json()["status"] == "ok"


def test_local_ui_font_is_available_before_login(client: TestClient) -> None:
    page = client.get("/login")
    assert 'rel="icon" href="/static/favicon.svg"' in page.text
    icon = client.get("/static/favicon.svg")
    assert icon.status_code == 200 and icon.headers["content-type"] == "image/svg+xml"
    assert "/static/fonts/yozai.css" in page.text
    font = client.head("/static/fonts/yozai-regular.woff2")
    assert font.status_code == 200
    assert font.headers["content-type"] == "font/woff2"


def test_unauthenticated_page_redirects_to_login(client: TestClient) -> None:
    client.cookies.clear()
    response = client.get("/", follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"] == "/login"


def test_unauthenticated_api_is_rejected(client: TestClient) -> None:
    client.cookies.clear()
    response = client.get("/api/dashboard/summary")
    assert response.status_code == 401
    assert response.json()["detail"] == "请先登录"


def test_authenticated_api_requires_csrf(authenticated_client: TestClient) -> None:
    response = authenticated_client.post("/api/import/files")
    assert response.status_code == 403
    assert response.json()["detail"] == "CSRF 校验失败，请刷新页面后重试"


def test_candidate_booking_route_remains_public(client: TestClient) -> None:
    client.cookies.clear()
    response = client.get("/schedule/invalid-token")
    assert response.status_code == 400
    assert response.url.path == "/schedule/invalid-token"


def test_username_is_case_insensitive_and_password_must_match(
    client: TestClient,
) -> None:
    client.cookies.clear()
    with app_db.SessionLocal.begin() as session:
        create_account(session, "CaseUser", "correct-password")
    with pytest.raises(ValueError, match="账号已存在"), app_db.SessionLocal.begin() as session:
        create_account(session, "caseuser", "another-password")
    wrong_password = client.post(
        "/login",
        data={
            "username": "CASEUSER",
            "password": "wrong-password",
            "csrf_token": _csrf_token(client, "/login"),
        },
    )
    assert wrong_password.status_code == 401
    assert "用户名或密码错误" in wrong_password.text

    success = client.post(
        "/login",
        data={
            "username": "caseuser",
            "password": "correct-password",
            "csrf_token": _csrf_token(client, "/login"),
        },
        follow_redirects=False,
    )
    assert success.status_code == 303
    assert success.headers["location"] == "/"
    assert client.get("/").status_code == 200


def test_logout_invalidates_session(authenticated_client: TestClient) -> None:
    response = authenticated_client.post(
        "/logout",
        data={"csrf_token": _csrf_token(authenticated_client, "/")},
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert response.headers["location"] == "/login"
    protected = authenticated_client.get("/", follow_redirects=False)
    assert protected.status_code == 303
    assert protected.headers["location"] == "/login"


def test_local_resume_upload_parse_preview_and_confirm(
    authenticated_client: TestClient,
) -> None:
    resume = (
        "姓名：李明\n"
        "手机号：13800138099\n"
        "邮箱：liming@example.test\n"
        "项目：使用 Python、FastAPI 和 RAG 开发招聘助手平台\n"
        "教育：虚构大学 计算机 本科\n"
    ).encode("utf-8")
    upload = authenticated_client.post(
        "/api/import/files",
        headers=_csrf_headers(authenticated_client),
        data={
            "job_title": "AI 应用开发实习生",
            "recruitment_type": "autumn",
            "jd_text": "负责 AI 应用开发，要求 Python、FastAPI、RAG。",
            "owner": "测试 HR",
        },
        files={"files": ("resume.txt", resume, "text/plain")},
    )
    assert upload.status_code == 200
    task_id = upload.json()["task"]["id"]
    assert upload.json()["task"]["status"] == "uploaded"

    parsed = authenticated_client.post(
        f"/api/import/tasks/{task_id}/parse",
        headers=_csrf_headers(authenticated_client),
    )
    assert parsed.status_code == 200
    task = parsed.json()["task"]
    assert task["status"] == "needs_review"
    assert task["preview"]["candidate"]["name"] == "李明"
    assert task["preview"]["candidate"]["phone"] == "13800138099"
    assert task["summary"]["human_summary"]["headline"]

    confirmed = authenticated_client.post(
        f"/api/import/tasks/{task_id}/confirm",
        headers=_csrf_headers(authenticated_client),
        data={"start_evaluation": "false", "version": task["preview"]["revision"]},
    )
    assert confirmed.status_code == 200
    candidate_id = confirmed.json()["candidate_id"]

    detail = authenticated_client.get(f"/candidates/{candidate_id}")
    assert detail.status_code == 200
    assert "简历摘要" in detail.text
    assert "经历与技能" in detail.text
    assert "技术详情" in detail.text
    assert "结构化 JSON、解析器输出和调试数据" in detail.text


def test_candidate_supplement_and_delete(
    authenticated_client: TestClient,
) -> None:
    resume = "姓名：补充候选人\n手机号：13800138991\n邮箱：supplement@example.test\n项目：后端 API".encode("utf-8")
    upload = authenticated_client.post(
        "/api/import/files",
        headers=_csrf_headers(authenticated_client),
        data={"job_title": "后端开发实习生", "jd_text": "负责后端 API。", "recruitment_type": "autumn"},
        files={"files": ("supplement.txt", resume, "text/plain")},
    )
    assert upload.status_code == 200
    task_id = upload.json()["task"]["id"]
    parsed = authenticated_client.post(
        f"/api/import/tasks/{task_id}/parse",
        headers=_csrf_headers(authenticated_client),
    )
    assert parsed.status_code == 200
    confirmed = authenticated_client.post(
        f"/api/import/tasks/{task_id}/confirm",
        headers=_csrf_headers(authenticated_client),
        data={"start_evaluation": "false", "version": parsed.json()["task"]["preview"]["revision"]},
    )
    assert confirmed.status_code == 200
    candidate_id = confirmed.json()["candidate_id"]

    version = authenticated_client.get(f"/api/candidates/{candidate_id}").json()["structured_data"]["revision"]
    supplemented = authenticated_client.post(
        f"/api/candidates/{candidate_id}/supplement",
        headers=_csrf_headers(authenticated_client),
        data={
            "version": version,
            "name": "补充候选人",
            "phone": "13800138991",
            "email": "supplement@example.test",
            "skills": "Python\nFastAPI",
            "experience": "补充项目：招聘自动化 Demo",
            "chat_summary": "可尽快到岗",
            "note": "内部备注",
        },
    )
    assert supplemented.status_code == 200
    assert supplemented.json()["revision"] == version + 1
    detail = authenticated_client.get(f"/candidates/{candidate_id}")
    assert "supplement@example.test" in detail.text
    assert "FastAPI" in detail.text
    assert "可尽快到岗" in detail.text

    deleted = authenticated_client.post(
        f"/api/candidates/{candidate_id}/delete",
        headers=_csrf_headers(authenticated_client),
        data={"confirm": "DELETE"},
    )
    assert deleted.status_code == 200
    assert authenticated_client.get(f"/api/candidates/{candidate_id}").status_code == 404


def test_local_resume_confirm_can_start_evaluation(
    authenticated_client: TestClient,
) -> None:
    upload = authenticated_client.post(
        "/api/import/files",
        headers=_csrf_headers(authenticated_client),
        data={
            "job_title": "AI 应用开发实习生",
            "jd_text": "负责 AI 应用开发，要求 Python、FastAPI、RAG。",
            "recruitment_type": "autumn",
        },
        files={
            "files": (
                "resume.md",
                "姓名：评估候选人\n手机号：13800138188\n邮箱：evaluation@example.test\n项目：Python FastAPI RAG 招聘助手".encode(
                    "utf-8"
                ),
                "text/markdown",
            )
        },
    )
    assert upload.status_code == 200
    task_id = upload.json()["task"]["id"]
    parsed = authenticated_client.post(
        f"/api/import/tasks/{task_id}/parse",
        headers=_csrf_headers(authenticated_client),
    )
    assert parsed.status_code == 200

    confirmed = authenticated_client.post(
        f"/api/import/tasks/{task_id}/confirm",
        headers=_csrf_headers(authenticated_client),
        data={"start_evaluation": "true", "version": parsed.json()["task"]["preview"]["revision"]},
    )
    assert confirmed.status_code == 200
    payload = confirmed.json()
    assert payload["evaluation"]["evaluation_id"]
    assert payload["evaluation"]["total_score"] >= 0

    rows = authenticated_client.get("/api/candidates").json()
    assert any(
        row["application_id"] == payload["application_id"]
        if "application_id" in row
        else row["id"] == payload["application_id"] and row["status"] == "evaluation_review"
        for row in rows
    )


def test_dashboard_summary_has_core_metrics(
    authenticated_client: TestClient,
) -> None:
    response = authenticated_client.get("/api/dashboard/summary")
    assert response.status_code == 200
    payload = response.json()
    assert "total_candidates" in payload
    assert "funnel" in payload
    assert "status_counts" in payload


def test_all_management_pages_render(
    authenticated_client: TestClient,
) -> None:
    from tests.test_demo_contracts import application
    with app_db.SessionLocal() as session:
        candidate_id = application(session).candidate_id
    paths = [
        "/",
        "/dashboard",
        "/candidates",
        f"/candidates/{candidate_id}",
        "/import",
        "/evaluations",
        "/exams",
        "/interviews",
        "/offers",
        "/onboarding",
        "/notifications",
        "/follow-ups",
        "/audit",
        "/settings",
    ]
    for path in paths:
        response = authenticated_client.get(path)
        assert response.status_code == 200, path
        assert "TalentFlow" in response.text
        assert 'rel="icon" href="/static/favicon.svg"' in response.text, path
        assert "/static/fonts/yozai.css" in response.text, path
        if path in ("/", "/candidates"):
            picker = re.search(r'<form [^>]*aria-label="招聘类型筛选"[^>]*>(.*?)</form>', response.text, re.S)
            assert picker and "<button" not in picker[1]
            assert re.search(r'<select [^>]*id="recruitment-type"[^>]*\bdisabled\b', picker[1])


def test_offer_and_onboarding_full_loop(
    authenticated_client: TestClient,
) -> None:
    resume = (
        "姓名：Offer候选人\n"
        "手机号：13800138266\n"
        "邮箱：offer-candidate@example.test\n"
        "项目：使用 Python、FastAPI、SQLAlchemy 构建招聘自动化 Demo\n"
        "意向岗位：后端开发实习生\n"
    ).encode("utf-8")
    upload = authenticated_client.post(
        "/api/import/files",
        headers=_csrf_headers(authenticated_client),
        data={
            "job_title": "后端开发实习生",
            "jd_text": "负责后端 API、自动化工作流和数据看板开发。",
            "recruitment_type": "autumn",
            "owner": "测试 HR",
        },
        files={"files": ("offer-candidate.txt", resume, "text/plain")},
    )
    assert upload.status_code == 200
    task_id = upload.json()["task"]["id"]
    parsed = authenticated_client.post(
        f"/api/import/tasks/{task_id}/parse",
        headers=_csrf_headers(authenticated_client),
    )
    assert parsed.status_code == 200

    confirmed = authenticated_client.post(
        f"/api/import/tasks/{task_id}/confirm",
        headers=_csrf_headers(authenticated_client),
        data={"start_evaluation": "true", "version": parsed.json()["task"]["preview"]["revision"]},
    )
    assert confirmed.status_code == 200
    application_id = confirmed.json()["application_id"]

    decision = authenticated_client.post(
        f"/api/applications/{application_id}/decision",
        headers=_csrf_headers(authenticated_client),
        data={"status": "assessment_pending", "reason": "测试流程进入测评"},
    )
    assert decision.status_code == 200

    with app_db.SessionLocal() as session:
        from app.models import Application
        job_id = session.get(Application, application_id).job_id
    for version, kind in enumerate(["assessment", "written"]):
        created = authenticated_client.post("/api/exams/resources", headers=_csrf_headers(authenticated_client),
            data={"job_id": job_id, "kind": kind, "title": "虚构试卷", "url": "https://exam.example.test/paper"})
        assert created.status_code == 200, created.text
        resource_id = created.json()["resource_id"]
        revision = authenticated_client.get(f"/api/candidates/{confirmed.json()['candidate_id']}").json()["structured_data"]["revision"]
        sent_exam = authenticated_client.post(f"/api/applications/{application_id}/exams/send", headers=_csrf_headers(authenticated_client),
            data={"resource_id": resource_id, "candidate_revision": revision})
        assert sent_exam.json()["status"] == "sent", sent_exam.text
        assert _application_row(authenticated_client, application_id)["status"] == ("assessment_pending" if version == 0 else "written_pending")
        concluded = authenticated_client.post(f"/api/applications/{application_id}/exams/decision", headers=_csrf_headers(authenticated_client),
            data={"kind": kind, "resource_id": resource_id, "result": "passed", "note": "HR 核实虚构结果通过", "version": version})
        assert concluded.status_code == 200, concluded.text

    scheduled = authenticated_client.post(
        f"/api/applications/{application_id}/schedule",
        headers=_csrf_headers(authenticated_client), data={"meeting_mode": "tencent", "interviewer": "HR-01"},
    )
    assert scheduled.status_code == 200
    schedule_payload = scheduled.json()
    interview_id = schedule_payload["interview_id"]
    slot_id = schedule_payload["slots"][0]["id"]
    token = urlparse(schedule_payload["booking_url"]).path.rsplit("/", 1)[-1]

    invite = authenticated_client.post(
        f"/api/interviews/{interview_id}/send-invite",
        headers=_csrf_headers(authenticated_client),
        data={"recipient": "offer-candidate@example.test", "booking_token": token},
    )
    assert invite.status_code == 200
    assert invite.json()["status"] == "sent"

    booking = authenticated_client.post(
        f"/schedule/{token}/confirm",
        data={"slot_id": slot_id},
    )
    assert booking.status_code == 200
    assert "打开腾讯会议" in booking.text

    feedback = authenticated_client.post(
        f"/api/interviews/{interview_id}/feedback",
        headers=_csrf_headers(authenticated_client),
        data={
            "result": "通过",
            "comment": "技术面通过，进入 Offer",
            "next_action": "offer",
            **early_feedback(),
        },
    )
    assert feedback.status_code == 200
    assert feedback.json()["status"] == "offer_pending"

    offers = authenticated_client.get("/api/offers")
    assert offers.status_code == 200
    offer = next(item for item in offers.json() if item["application_id"] == application_id)
    assert offer["status"] == "draft"

    draft = authenticated_client.post(
        f"/api/offers/{offer['id']}/generate-draft",
        headers=_csrf_headers(authenticated_client),
    )
    assert draft.status_code == 200
    assert "待 HR 填写" in draft.json()["message"]

    now = datetime.now(timezone.utc)
    saved = authenticated_client.post(f"/api/offers/{offer['id']}/terms", headers=_csrf_headers(authenticated_client), data={
        "version": 0, "company_name": "Testin", "job_title": "后端开发实习生", "salary": "虚构：300 元/天", "subsidy": "无",
        "office_location": "虚构办公区", "report_location": "虚构前台", "report_time": (now + timedelta(days=7)).date().isoformat(),
        "expires_at": (now + timedelta(days=3)).isoformat()})
    assert saved.status_code == 200, saved.text

    approved = authenticated_client.post(
        f"/api/offers/{offer['id']}/approve",
        headers=_csrf_headers(authenticated_client),
        data={"version": 1},
    )
    assert approved.status_code == 200
    assert approved.json()["status"] == "approved"

    sent = authenticated_client.post(
        f"/api/offers/{offer['id']}/send",
        headers=_csrf_headers(authenticated_client),
        data={"version": saved.json()["revision"], "recipient": offer["candidate_email"]},
    )
    assert sent.status_code == 200
    sent_payload = sent.json()
    assert sent_payload["status"] == "sent"
    assert sent_payload["candidate_email"] == "offer-candidate@example.test"

    public_offer = authenticated_client.get(sent_payload["offer_url"])
    assert public_offer.status_code == 200
    assert "欢迎你加入 Testin" in public_offer.text
    assert "Offer候选人" in public_offer.text
    assert "后端开发实习生" in public_offer.text

    responded = authenticated_client.post(
        f"{sent_payload['offer_url']}/respond",
        data={"accepted": "true", "note": "确认接受"},
        follow_redirects=False,
    )
    assert responded.status_code == 303

    onboarding_tasks = authenticated_client.get("/api/onboarding")
    assert onboarding_tasks.status_code == 200
    tasks = [
        item
        for item in onboarding_tasks.json()
        if item["application_id"] == application_id and item["status"] == "open"
    ]
    assert tasks
    for task in tasks:
        done = authenticated_client.post(
            f"/api/onboarding/{task['id']}/complete",
            headers=_csrf_headers(authenticated_client),
        )
        assert done.status_code == 200
        assert done.json()["status"] == "done"

    row = _application_row(authenticated_client, application_id)
    assert row["status"] == "onboarding"
    today = datetime.now(ZoneInfo(DEFAULT_TIMEZONE)).date().isoformat()
    for action, version, values in [
        ("update", 0, {"expected_date": today, "location": "虚构前台"}),
        ("join", 1, {"actual_date": today, "note": "HR 核实本人实际到岗"}),
    ]:
        result = authenticated_client.post(f"/api/applications/{application_id}/onboarding", headers=_csrf_headers(authenticated_client),
            data={"action": action, "version": version, **values})
        assert result.status_code == 200, result.text
    row = _application_row(authenticated_client, application_id)
    assert row["status"] == "joined"

    notifications = authenticated_client.get("/notifications")
    assert notifications.status_code == 200
    assert "Offer" in notifications.text


def test_settings_never_echoes_plain_api_key(
    authenticated_client: TestClient,
) -> None:
    marker = "sk-local-test-secret"
    response = authenticated_client.post(
        "/api/settings/llm",
        headers=_csrf_headers(authenticated_client),
        data={
            "provider": "openai_compatible",
            "base_url": "https://api.deepseek.com",
            "model": "deepseek-chat",
            "api_key": marker,
        },
    )
    assert response.status_code == 200
    assert marker not in response.text

    response = authenticated_client.get("/api/settings/llm")
    assert response.status_code == 200
    assert marker not in response.text
    assert response.json()["api_key_configured"] is True
    assert response.json()["api_key_hint"] == "••••cret"
    cleared_url = "/settings?api_key_cleared=1#model"
    assert "API Key 已清空" not in authenticated_client.get(cleared_url).text

    cleared = authenticated_client.post(
        "/api/settings/llm/clear",
        headers=_csrf_headers(authenticated_client),
    )
    assert cleared.status_code == 200
    assert cleared.json()["api_key_configured"] is False
    assert cleared.json()["provider"] == "disabled"
    assert "API Key 已清空" in authenticated_client.get(cleared_url).text


@pytest.fixture()
def smtp_runtime(tmp_path, monkeypatch):
    for name in app_config.EDITABLE_KEYS:
        monkeypatch.setenv(name, "disabled" if name == "LLM_PROVIDER" else "")
    monkeypatch.setattr(app_config, "ENV_FILE", tmp_path / "runtime.env")
    monkeypatch.setattr(app_config, "DATA_DIR", tmp_path)
    app_config.ensure_runtime_dirs()
    return app_config.ENV_FILE


def _smtp_form(**changes) -> dict:
    return {
        "smtp_host": "smtp.example.test", "smtp_port": "465", "smtp_ssl": "true",
        "smtp_username": "hr@example.test", "smtp_from": "hr@example.test",
        "smtp_password": "synthetic-smtp-secret", **changes,
    }


def _smtp_user_id() -> int:
    from sqlalchemy import select
    from app.models import User
    with app_db.SessionLocal() as session:
        return session.scalar(select(User.id).where(User.normalized_username == "existing-test-user"))


def test_smtp_settings_save_keep_secret_and_persist(authenticated_client, smtp_runtime):
    import subprocess
    import sys
    from dotenv import dotenv_values
    from sqlalchemy import func, select
    from app.models import AuditLog, Notification

    app_config.save_app_setting("WECOM_WEBHOOK_URL", "https://example.test/synthetic-webhook")
    global_before = smtp_runtime.read_bytes()
    user_id = _smtp_user_id()
    personal_file = app_config.user_smtp_file(user_id)
    headers = _csrf_headers(authenticated_client, "/settings")
    with app_db.SessionLocal() as session:
        notification_count = session.scalar(select(func.count(Notification.id)))
    response = authenticated_client.post("/api/settings/smtp", headers=headers, data=_smtp_form())
    assert response.status_code == 200, response.text
    assert response.json()["redirect"].endswith("#mail")
    assert "synthetic-smtp-secret" not in response.text
    values = dotenv_values(personal_file)
    assert {key: values[key] for key in ("SMTP_HOST", "SMTP_PORT", "SMTP_SSL", "SMTP_USERNAME", "SMTP_FROM", "SMTP_PASSWORD")} == {
        "SMTP_HOST": "smtp.example.test", "SMTP_PORT": "465", "SMTP_SSL": "true",
        "SMTP_USERNAME": "hr@example.test", "SMTP_FROM": "hr@example.test", "SMTP_PASSWORD": "synthetic-smtp-secret",
    }
    response = authenticated_client.post("/api/settings/smtp", headers=headers, data=_smtp_form(
        smtp_password="", smtp_port="587", smtp_ssl="false", smtp_from="team@example.test",
    ))
    assert response.status_code == 200
    personal = app_config.smtp_settings(user_id)
    assert personal["SMTP_PASSWORD"] == "synthetic-smtp-secret"
    assert personal["SMTP_PORT"] == "587"
    assert personal["SMTP_SSL"] == "false"
    assert personal["SMTP_FROM"] == "team@example.test"
    assert app_config.get_setting("SMTP_PASSWORD") == ""
    assert smtp_runtime.read_bytes() == global_before
    assert app_config.get_setting("WECOM_WEBHOOK_URL") == "https://example.test/synthetic-webhook"
    page = authenticated_client.get(response.json()["redirect"])
    assert "synthetic-smtp-secret" not in page.text
    assert 'type="password" id="smtp_password"' in page.text
    assert "team@example.test" in page.text
    assert "尚未验证连接或收件" in page.text
    with app_db.SessionLocal() as session:
        audit = session.scalar(select(AuditLog).where(AuditLog.action == "settings.smtp_updated").order_by(AuditLog.id.desc()))
        assert audit.after_data == {"smtp_configured": True, "smtp_password_configured": True}
        assert audit.entity_id == user_id and audit.entity_type == "user"
        assert "synthetic-smtp-secret" not in str(audit.__dict__)
        assert session.scalar(select(func.count(Notification.id))) == notification_count
    # 新进程从账号目录读取配置，不依赖其他请求留下的环境变量。
    environment = {**os.environ, "APP_DATA_DIR": str(smtp_runtime.parent), "APP_RUNTIME_ENV": str(smtp_runtime), "SMTP_PASSWORD": "stale"}
    code = f"from app.config import smtp_settings; values=smtp_settings({user_id}); assert values['SMTP_PASSWORD'] == 'synthetic-smtp-secret'; assert values['SMTP_PORT'] == '587'; assert values['SMTP_SSL'] == 'false'"
    subprocess.run([sys.executable, "-B", "-c", code], env=environment, check=True)
    response = authenticated_client.post("/api/settings/smtp", headers=headers, data=_smtp_form(smtp_host="", smtp_password=""))
    assert response.status_code == 200
    assert app_config.public_integration_settings(user_id)["smtp_configured"] is False
    assert app_config.smtp_settings(user_id)["SMTP_PASSWORD"] == "synthetic-smtp-secret"


@pytest.mark.parametrize("changes", [
    {"smtp_host": "https://smtp.example.test/path"},
    {"smtp_port": "0"}, {"smtp_port": "65536"}, {"smtp_port": "invalid"},
    {"smtp_ssl": "invalid"}, {"smtp_from": "invalid-email"},
    {"smtp_password": "synthetic\r\nsecret"},
    {"smtp_host": "other.example.test", "smtp_password": ""},
    {"smtp_username": "other@example.test", "smtp_password": ""},
])
def test_smtp_settings_reject_invalid_without_partial_save(authenticated_client, smtp_runtime, changes):
    headers = _csrf_headers(authenticated_client, "/settings")
    assert authenticated_client.post("/api/settings/smtp", headers=headers, data=_smtp_form()).status_code == 200
    before = smtp_runtime.read_bytes()
    personal_file = app_config.user_smtp_file(_smtp_user_id())
    personal_before = personal_file.read_bytes()
    response = authenticated_client.post("/api/settings/smtp", headers=headers, data=_smtp_form(**changes))
    assert response.status_code == 422
    assert smtp_runtime.read_bytes() == before
    assert personal_file.read_bytes() == personal_before
    assert "synthetic-smtp-secret" not in response.text
    assert "synthetic\\r\\nsecret" not in response.text


def test_smtp_settings_require_initial_secret_and_csrf(authenticated_client, smtp_runtime):
    before = smtp_runtime.read_bytes()
    response = authenticated_client.post("/api/settings/smtp", data=_smtp_form())
    assert response.status_code == 403
    headers = _csrf_headers(authenticated_client, "/settings")
    response = authenticated_client.post("/api/settings/smtp", headers=headers, data=_smtp_form(smtp_password=""))
    assert response.status_code == 422
    assert "首次配置" in response.json()["detail"]
    assert smtp_runtime.read_bytes() == before


def test_smtp_settings_require_login(client, smtp_runtime):
    client.cookies.clear()
    headers = _csrf_headers(client, "/login")
    response = client.post("/api/settings/smtp", headers=headers, data=_smtp_form())
    assert response.status_code == 401
    assert app_config.get_setting("SMTP_HOST") == ""


def test_smtp_deployment_env_overrides_legacy_runtime(smtp_runtime, monkeypatch):
    root = smtp_runtime.parent / "deployment"
    root.mkdir()
    (root / ".env").write_text("SMTP_HOST=smtp.default.test\nSMTP_USERNAME=default@example.test\nSMTP_PASSWORD=synthetic-default\nSMTP_USE_SSL=true\n", encoding="utf-8")
    smtp_runtime.write_text("SMTP_HOST=smtp.stale.test\nSMTP_PASSWORD=synthetic-stale\nSMTP_SSL=false\nSMTP_PORT=587\nLLM_MODEL=saved-model\n", encoding="utf-8")
    monkeypatch.setattr(app_config, "ROOT_DIR", root)
    monkeypatch.delenv("APP_DATA_DIR")
    for name in app_config.SMTP_KEYS:
        monkeypatch.delenv(name, raising=False)
    app_config.reload_env()
    default = app_config.smtp_settings()
    assert default["SMTP_HOST"] == "smtp.default.test"
    assert default["SMTP_PASSWORD"] == "synthetic-default"
    assert default["SMTP_PORT"] == "465"
    assert default["SMTP_SSL"] == "true"
    assert app_config.get_setting("LLM_MODEL") == "saved-model"


def test_two_hr_smtp_isolation_sending_and_retry(authenticated_client, smtp_runtime, monkeypatch):
    import smtplib
    from sqlalchemy import select
    from app.models import Application, Candidate, Interview, User
    from app.services import offers
    from app.services.auth import current_user_id

    for name, value in {"SMTP_HOST": "smtp.default.test", "SMTP_USERNAME": "default@example.test", "SMTP_PASSWORD": "synthetic-default", "SMTP_FROM": "default@example.test", "SMTP_SSL": "true"}.items():
        monkeypatch.setenv(name, value)
    headers_a = _csrf_headers(authenticated_client, "/settings")
    account_a = _smtp_form(smtp_username="hr-a@example.test", smtp_from="hr-a@example.test", smtp_password="synthetic-a")
    assert authenticated_client.post("/api/settings/smtp", headers=headers_a, data=account_a).status_code == 200
    user_a = _smtp_user_id()
    saved_a = app_config.user_smtp_file(user_a).read_bytes()
    calls, sent, fail_users = [], [], set()
    class SMTP:
        def __init__(self, host, port, **kwargs): self.host = host
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def login(self, username, password):
            calls.append((username, password))
            if username in fail_users:
                raise smtplib.SMTPAuthenticationError(535, b"synthetic authentication failure")
        def send_message(self, message):
            sent.append((self.host, message["From"]))
            return {}
    monkeypatch.setattr(offers.smtplib, "SMTP_SSL", SMTP)
    with TestClient(app) as client_b:
        provision_account(app_db.SessionLocal, "smtp-other-hr", "synthetic-password")
        login = client_b.post("/login", data={"username": "smtp-other-hr", "password": "synthetic-password", "csrf_token": _csrf_token(client_b, "/login")}, follow_redirects=False)
        assert login.status_code == 303
        headers_b = _csrf_headers(client_b, "/settings")
        page_b = client_b.get("/settings").text
        assert "hr-a@example.test" not in page_b and "synthetic-a" not in page_b
        assert "default@example.test" in page_b and "synthetic-default" not in page_b
        assert client_b.post("/api/settings/smtp", headers=headers_b, data=_smtp_form(smtp_password="")).status_code == 422
        account_b = _smtp_form(smtp_username="hr-b@example.test", smtp_from="hr-b@example.test", smtp_password="synthetic-b", user_id=str(user_a))
        assert client_b.post("/api/settings/smtp", headers=headers_b, data=account_b).status_code == 200
        assert app_config.user_smtp_file(user_a).read_bytes() == saved_a
        assert "hr-b@example.test" not in authenticated_client.get("/settings").text
        assert app_config.get_setting("SMTP_PASSWORD") == "synthetic-default"
        with app_db.SessionLocal() as session:
            user_b = session.scalar(select(User.id).where(User.normalized_username == "smtp-other-hr"))
            assert app_config.smtp_settings(user_b)["SMTP_USERNAME"] == "hr-b@example.test"
        from app.ownership import account_scope
        from tests.test_demo_contracts import application as make_application
        ids = []
        invites = {}
        for index, owner_id in enumerate([user_a, user_b, user_b, user_a]):
            with account_scope(owner_id), app_db.SessionLocal() as session:
                application = make_application(session)
                interview = Interview(application_id=application.id, round=100 + index,
                    booking_token=f"synthetic-smtp-test-token-{index}", booking_token_expires_at=datetime.now(timezone.utc) + timedelta(days=1))
                session.add(interview)
                session.flush()
                ids.append(interview.id)
                invites[interview.id] = {"recipient": application.candidate.email, "booking_token": interview.booking_token}
                session.commit()
        for active_client, headers, interview_id in [(authenticated_client, headers_a, ids[0]), (client_b, headers_b, ids[1])]:
            response = active_client.post(f"/api/interviews/{interview_id}/send-invite", headers=headers, data=invites[interview_id])
            assert response.status_code == 200 and response.json()["status"] == "sent", response.text
        assert sent == [("smtp.example.test", "hr-a@example.test"), ("smtp.example.test", "hr-b@example.test")]
        assert calls == [("hr-a@example.test", "synthetic-a"), ("hr-b@example.test", "synthetic-b")]
        assert current_user_id.get() is None
        # B 清除配置只影响 B，下一次新邮件显式使用部署默认邮箱。
        assert client_b.post("/api/settings/smtp/reset", headers=headers_b, data={"user_id": user_a}).status_code == 200
        assert not app_config.user_smtp_file(user_b).exists()
        assert app_config.user_smtp_file(user_a).read_bytes() == saved_a
        assert client_b.post(f"/api/interviews/{ids[2]}/send-invite", headers=headers_b, data=invites[ids[2]]).json()["status"] == "sent"
        assert sent[-1] == ("smtp.default.test", "default@example.test")
        # 个人认证失败不回退；其他 HR 不能借失败重试使用 A 的授权码。
        fail_users.add("hr-a@example.test")
        assert authenticated_client.post(f"/api/interviews/{ids[3]}/send-invite", headers=headers_a, data=invites[ids[3]]).json()["status"] == "failed"
        before_retry = len(calls)
        blocked = client_b.post(f"/api/interviews/{ids[3]}/send-invite", headers=headers_b)
        assert blocked.status_code == 403 and "其他账号" in blocked.json()["detail"]
        assert len(calls) == before_retry and len(sent) == 3
        fail_users.clear()
        assert authenticated_client.post(f"/api/interviews/{ids[3]}/send-invite", headers=headers_a, data=invites[ids[3]]).json()["status"] == "sent"
        assert sent[-1] == ("smtp.example.test", "hr-a@example.test")


def test_smtp_ui_resume_rejects_personal_mail(tmp_path):
    import subprocess
    import sys
    (tmp_path / "workflow-test.key").write_text("synthetic-only-key")
    (tmp_path / "runtime.env").write_text("LLM_PROVIDER=mock\nSMTP_HOST=\nWECOM_WEBHOOK_URL=\n", encoding="utf-8")
    personal = tmp_path / "users" / "1" / "smtp.runtime.env"
    personal.parent.mkdir(parents=True)
    personal.write_text("SMTP_HOST=smtp.example.test\n", encoding="utf-8")
    result = subprocess.run([sys.executable, "-X", "utf8", "-B", "tests/serve_workflow.py", str(tmp_path), "--resume"], capture_output=True, encoding="utf-8", timeout=10)
    assert result.returncode == 2 and "个人 SMTP 邮箱" in result.stderr


def teardown_module() -> None:
    app_db.engine.dispose()
