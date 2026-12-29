from __future__ import annotations

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
import hmac
import mimetypes
import secrets
import re
import time
from typing import Annotated, Any, Literal

from fastapi import Depends, FastAPI, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.exception_handlers import http_exception_handler
from fastapi.responses import JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy import delete, desc, func, or_, select, tuple_, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, aliased, contains_eager, defer, joinedload, load_only, selectinload
from starlette.middleware.sessions import SessionMiddleware

from app.config import (
    ROOT_DIR,
    clear_llm_api_key,
    ensure_runtime_dirs,
    get_setting,
    session_secret,
    public_integration_settings,
    public_llm_settings,
    llm_provider,
    reload_env,
    save_app_setting,
    save_llm_settings,
    save_smtp_settings,
    smtp_settings,
    user_smtp_file,
    local_link,
    public_url,
)

ensure_runtime_dirs()
reload_env(override=False)
SESSION_SECRET = session_secret()

from app.adapters.tencent_meeting import MeetingError, TencentMeetingAdapter
from app.api.jobs import jobs_router
from app.services import meetings
from app.services.privacy import (expire_purged_audits, finish_file_removals, purge_candidate, purge_orphan_import,
                                  queue_upload_removals, rejected_copies)
from app.ai.service import AIService
from app.ai.prompts import ScoringInputError
from app.db import SessionLocal, get_db, init_db, session_scope
from app.migrations import expire_backups
from app.models import (
    Application,
    ApplicationStatus,
    AuditLog,
    Candidate,
    Evaluation,
    EvaluationAttempt,
    ExportRun,
    ExportRunStatus,
    ExamResource,
    FollowUpStatus,
    FollowUpTask,
    Interview,
    InterviewSlot,
    InterviewSlotStatus,
    InterviewStatus,
    ImportTask,
    ImportTaskStatus,
    Job,
    LoginSession,
    Notification,
    NotificationStatus,
    Offer,
    OfferApproval,
    OfferApprovalStatus,
    OfferStatus,
    OnboardingStatus,
    OnboardingTask,
    User,
    sqlite_timestamp,
)
from app.schemas import (AuditListParams, CandidateListParams, EvaluationCreate, EvaluationDimension, ExportParams,
                         InterviewCreate, InterviewSlotCreate, ListParams, OfferListParams, OnboardingListParams)
from app.workbench import (STAGES, appointment_time, build_workbench_context, latest_application_record_id,
                           latest_interview_id, offer_release_states, pending_feedback)
from app.interview_calendar import build_interview_calendar
from app.services.auth import current_actor, current_user_id, normalize_username, verify_password
from app.ownership import AccountAccessDenied, account_scope
from app.services.candidates import (CANDIDATE_EMAIL_PATTERN, application_chat, application_resume, application_sources,
                                     candidate_for_edit, current_candidate_profile, experience_text, normalize_name,
                                     normalize_phone, other_owner_notice, revise_candidate, separate_experiences,
                                     set_candidate_archived)
from app.services.exporter import export_recruitment_csv, export_recruitment_xlsx
from app.services.evaluations import (EvaluationInProgress, evaluate_application_record, evaluation_summary,
                                      import_evaluation_attempt)
from app.services.imports import (
    confirm_import_task,
    create_file_import_task,
    current_import_previews,
    import_task_rows,
    parse_import_task,
    reject_import_task,
    serialize_import_task,
    store_upload_bytes,
    supplement_import_task,
    build_rule_parse,
)
from app.services.offers import (
    FEEDBACK_ACTIONS,
    OFFER_REAPPROVAL_STATUSES,
    authorize_handover_resend,
    approve_offer,
    beijing_time,
    expired_delivery,
    issue_offer_link,
    offer_deadline_passed,
    offer_email_template,
    offer_expired,
    offer_reply_status,
    save_offer_terms,
    return_offer,
    revoke_offer_link,
    missing_offer_terms,
    create_offer,
    notify_internal,
    notify_offer_review,
    retry_offer_message,
    record_export_run,
    respond_offer,
    record_offer_delivery,
    send_offer,
    send_email_notification,
    submit_interview_feedback,
    confirm_onboarding_task,
)
from app.services.onboarding import arrival_reference_day, has_hire_conflict, update_onboarding
from app.services.scheduling import (
    BookingTokenError,
    create_booking_token,
    generate_candidate_slots,
    verify_booking_token,
)
from app.services.workflow import (
    HumanActionRequired,
    InvalidStatusTransition,
    add_interview_slot,
    create_evaluation,
    create_interview,
    resolve_follow_up,
    transition_application,
    write_audit_log,
    lock_record,
)


from contextlib import asynccontextmanager
from apscheduler.schedulers.background import BackgroundScheduler
from app.services.periodic import (REVIEW_RULES, REVIEW_STATUSES, can_retry_followup,
                                   followup_application_id, recover_inflight, run_account_followups)


@asynccontextmanager
async def lifespan(application):
    startup()
    scheduler = BackgroundScheduler(timezone="UTC")
    scheduler.add_job(cleanup_storage, "interval", hours=1)
    if get_setting("FOLLOWUP_ENABLED", "true").lower() not in {"false", "0", "no"}:
        scheduler.add_job(run_account_followups, "interval", seconds=max(1, int(get_setting("FOLLOWUP_INTERVAL_SECONDS", "900"))),
                          args=[SessionLocal], max_instances=1, coalesce=True, next_run_time=datetime.now(timezone.utc))
    scheduler.start()
    application.state.followup_scheduler = scheduler
    try:
        yield
    finally:
        scheduler.shutdown(wait=True)


app = FastAPI(
    lifespan=lifespan,
    title="AI 招聘自动化",
    description="低成本、本地运行、人工审批优先的 AI 招聘工作流。",
    version="1.0.0",
)
mimetypes.add_type("font/woff2", ".woff2")
app.mount("/static", StaticFiles(directory=ROOT_DIR / "app" / "static"), name="static")
templates = Jinja2Templates(directory=ROOT_DIR / "app" / "templates")
templates.env.globals["candidate_email_pattern"] = CANDIDATE_EMAIL_PATTERN
templates.env.filters["appointment_time"] = appointment_time
templates.env.filters["beijing_time"] = beijing_time
templates.env.filters["beijing_label"] = lambda value: f"{beijing_time(value):%Y-%m-%d %H:%M:%S}（北京时间）"
templates.env.tests["local_link"] = local_link

PUBLIC_EXACT_PATHS = {"/health", "/login", "/register", "/favicon.ico"}
PUBLIC_PATH_PREFIXES = ("/static/", "/schedule/", "/offer/")
CSRF_EXEMPT_PREFIXES = ("/schedule/", "/offer/")
# 升级前编号可能已经复用。保留登录，但旧表单必须刷新后才能提交。
CSRF_SESSION_KEY = "csrf_token_v2"
LOGIN_ATTEMPTS: dict[str, list[float]] = {}
SESSION_LIFETIME = timedelta(days=14)
LOGIN_WINDOW_SECONDS = 10 * 60
LOGIN_MAX_FAILURES = 5

STATUS_LABELS = {
    "assessment_pending": "待测评", "written_pending": "待笔试", "onboarding_withdrawn": "放弃入职",
    "captured": "待初筛",
    "parsing": "解析中",
    "needs_review": "待人工确认",
    "parsed": "已解析",
    "deduplicated": "已查重",
    "evaluating": "AI 评估中",
    "evaluation_review": "待评估审核",
    "interview_pending": "待安排面试",
    "on_hold": "暂缓",
    "rejected": "已淘汰",
    "scheduling": "排期中",
    "interview_confirmed": "面试已确认",
    "interviewed": "已面试",
    "feedback_pending": "待反馈",
    "next_round": "下一轮",
    "offer_pending": "待 Offer",
    "offer_sent": "Offer 已发",
    "offer_accepted": "Offer 已接受",
    "offer_declined": "Offer 已拒绝",
    "onboarding": "待入职",
    "joined": "已入职",
}

RECRUITMENT_TYPES = {"all": "全部", "autumn": "秋招", "internship": "实习"}
NOTIFICATION_LABELS = {
    "unknown": "送达待核实", "failed": "发送失败", "sent": "已发送", "sending": "发送中", "mocked": "历史模拟发送",
}


def _recruitment_type(request: Request) -> str:
    value = request.query_params.get("recruitment_type", request.session.get("recruitment_type", "all"))
    if value not in RECRUITMENT_TYPES:
        raise HTTPException(422, "招聘类型必须为全部、秋招或实习")
    if "recruitment_type" in request.query_params and not request.url.path.startswith("/api/"):
        request.session["recruitment_type"] = value
    return value


def _linked_application(request: Request, session: Session, application_id: int | None) -> Application | None:
    application = session.get(Application, application_id) if application_id else None
    # 旧版详情链接只带投递编号，不能沿用其他标签页刚选的招聘类型。
    if application and "recruitment_type" not in request.query_params:
        request.session["recruitment_type"] = application.job.recruitment_type
    return application


def _application_ids(recruitment_type: str):
    statement = select(Application.id)
    if recruitment_type != "all":
        statement = statement.join(Job).where(Job.recruitment_type == recruitment_type)
    return statement


def startup() -> None:
    init_db()
    cleanup_storage()
    with account_scope(None), session_scope(SessionLocal) as session:
        demo_user = session.scalar(select(User).where(User.normalized_username == "demo-admin"))
        if demo_user and demo_user.is_active and verify_password("demo123456", demo_user.password_hash):
            demo_user.is_active = False
            session.add(AuditLog(owner_user_id=demo_user.id, actor="系统启动", action="account.default_password_disabled",
                                 entity_type="user", entity_id=demo_user.id))
        user_ids = session.scalars(select(User.id)).all()
    for user_id in user_ids:
        with account_scope(user_id), session_scope(SessionLocal) as session:
            recover_inflight(session)


def cleanup_storage() -> None:
    with SessionLocal() as session:
        finish_file_removals(session)
        expire_purged_audits(session)
        expire_backups(session.get_bind())


@app.exception_handler(AccountAccessDenied)
async def account_access_denied(request, exc):
    return JSONResponse({"detail": str(exc)}, status_code=403)


@app.exception_handler(HTTPException)
async def candidate_link_error(request: Request, exc: HTTPException):
    if request.url.path.startswith(("/schedule/", "/offer/")) and "text/html" in request.headers.get("accept", ""):
        message = "在线会议未能确认，请联系招聘负责人核实预约结果。" if exc.status_code == 503 else exc.detail
        retry = request.url.path.startswith("/schedule/") and exc.status_code == 409
        return templates.TemplateResponse(request=request, name="public_base.html",
            context={"error": message, "retry_booking": retry}, status_code=exc.status_code)
    return await http_exception_handler(request, exc)


def _public_account(path: str) -> int:
    parts = path.split("/")
    model, field = (Interview, Interview.booking_token) if parts[1] == "schedule" else (Offer, Offer.candidate_token)
    with account_scope(None), SessionLocal(info={"account_id": None}) as session:
        return session.scalar(select(model.owner_user_id).join(User, User.id == model.owner_user_id).where(
            field == parts[2], User.is_active.is_(True),
        )) or 0


def _foreign_resource(request: Request, user_id: int) -> bool:
    """直接访问其他账号的 ID 返回 403；列表和关联查询由账号范围统一过滤。"""
    models = {"jobs": Job, "candidates": Candidate, "applications": Application, "interviews": Interview,
              "offers": Offer, "onboarding": OnboardingTask, "follow-ups": FollowUpTask,
              "notifications": Notification, "import/tasks": ImportTask, "exams/resources": ExamResource}
    match = re.match(r"^/(?:api/)?(" + "|".join(models) + r")/(\d+)(?:/|$)", request.url.path)
    targets = [(models[match[1]], int(match[2]))] if match else []
    # 仅这两个操作允许指定主管代审，由 require_offer_approval 在写事务中校验归属。
    if request.method == "POST" and re.fullmatch(r"/api/offers/\d+/(approve|return)", request.url.path):
        targets = []
    for name, model in (("offer_id", Offer), ("application_id", Application), ("job_id", Job), ("resource_id", ExamResource)):
        value = request.query_params.get(name)
        if value and value.isdecimal():
            targets.append((model, int(value)))
    with account_scope(None), SessionLocal(info={"account_id": None}) as session:
        for model, record_id in targets:
            row = session.execute(select(model.owner_user_id).where(model.id == record_id)).first()
            if row is not None and row[0] != user_id:
                return True
    return False


def _session_auth_tag(user: User) -> str:
    # 密码变化使旧会话失效，Cookie 中不暴露密码散列。
    return hmac.digest(SESSION_SECRET.encode(), user.password_hash.encode(), "sha256").hex()


def _user_for_login(session: Session, user_id: int, sid: str):
    return session.scalar(select(User).join(LoginSession).where(
        LoginSession.id == sid, User.id == user_id, LoginSession.expires_at > datetime.now(timezone.utc)))


@app.middleware("http")
async def require_authentication(request: Request, call_next):
    path = request.url.path
    if (
        request.method.upper() in {"POST", "PUT", "PATCH", "DELETE"}
        and path.startswith("/api/")
        and not path.startswith(CSRF_EXEMPT_PREFIXES)
    ):
        if not await _csrf_request_valid(request):
            if path.startswith("/api/"):
                return JSONResponse({"detail": "CSRF 校验失败，请刷新页面后重试"}, status_code=403)
            return Response("CSRF 校验失败，请刷新页面后重试", status_code=403)

    if path in PUBLIC_EXACT_PATHS or path.startswith(PUBLIC_PATH_PREFIXES):
        candidate_link = path.startswith(("/schedule/", "/offer/"))
        owner = _public_account(path) if candidate_link else 0
        with account_scope(owner):
            response = await call_next(request)
            if candidate_link:
                response.headers["Cache-Control"] = "no-store"
                response.headers["Referrer-Policy"] = "no-referrer"
            return response

    user_id = request.session.get("user_id")
    user = None
    sid = request.session.get("sid")
    if isinstance(user_id, int) and isinstance(sid, str):
        with SessionLocal() as session:
            user = _user_for_login(session, user_id, sid)

    auth_tag = request.session.get("auth_tag")
    if user is None or not user.is_active or not isinstance(auth_tag, str) or not secrets.compare_digest(auth_tag, _session_auth_tag(user)):
        request.session.clear()
        if path.startswith("/api/") or path in {"/docs", "/redoc", "/openapi.json"}:
            return JSONResponse({"detail": "请先登录"}, status_code=401)
        return RedirectResponse("/login", status_code=303)

    request.state.current_user = {
        "id": user.id,
        "username": user.username,
        "is_admin": user.is_admin,
        "can_approve_offers": user.is_admin or user.can_approve_offers,
        "offer_approver_id": user.offer_approver_id,
    }
    admin_action = (path.startswith("/api/settings/llm") or path.startswith("/settings/llm")
                    or path == "/settings/wecom" or path == "/settings" and request.method == "POST")
    if admin_action and not user.is_admin:
        return JSONResponse({"detail": "当前账号没有此操作权限"}, status_code=403)
    if _foreign_resource(request, user.id):
        return JSONResponse({"detail": "无权访问其他账号的数据"}, status_code=403)
    actor_token = current_actor.set(f"{user.id}:{user.username}")
    user_token = current_user_id.set(user.id)
    try:
        with account_scope(user.id):
            return await call_next(request)
    finally:
        current_actor.reset(actor_token)
        current_user_id.reset(user_token)


app.add_middleware(
    SessionMiddleware,
    secret_key=SESSION_SECRET,
    session_cookie="talentflow_session",
    same_site="lax",
    https_only=get_setting("APP_ENV", "production").strip().lower() == "production",
    path="/",
    max_age=int(SESSION_LIFETIME.total_seconds()),
)


def _csrf_token(request: Request) -> str:
    token = request.session.get(CSRF_SESSION_KEY)
    if not isinstance(token, str) or len(token) < 24:
        token = secrets.token_urlsafe(32)
        request.session[CSRF_SESSION_KEY] = token
    return token


async def _csrf_request_valid(request: Request) -> bool:
    expected = request.session.get(CSRF_SESSION_KEY)
    provided = request.headers.get("x-csrf-token") or request.query_params.get("csrf_token")
    if not isinstance(expected, str) or not expected:
        return False
    return bool(provided) and secrets.compare_digest(expected, provided)


def _csrf_form_valid(request: Request, csrf_token: str) -> bool:
    expected = request.session.get(CSRF_SESSION_KEY)
    if not isinstance(expected, str) or not expected:
        return False
    return bool(csrf_token) and secrets.compare_digest(expected, csrf_token)


def _ensure_csrf_form(request: Request, csrf_token: str) -> None:
    if not _csrf_form_valid(request, csrf_token):
        raise HTTPException(403, "CSRF 校验失败，请刷新页面后重试")


def _latest(items: list[Any]) -> Any | None:
    return max(items, key=lambda item: (item.created_at, item.id), default=None)


def _manual_screening_ids():
    return (select(Application.id).join(ImportTask, ImportTask.confirmed_application_id == Application.id)
            .where(Application.status == ApplicationStatus.CAPTURED, ImportTask.status == ImportTaskStatus.CONFIRMED,
                   ~Application.evaluation_attempts.any(EvaluationAttempt.status == "running")))


def _candidate_rows(session, candidate):
    eligible = set(session.scalars(_manual_screening_ids().where(Application.candidate_id == candidate.id)))
    return [_application_row(item, item.id in eligible) for item in candidate.applications]


def _application_row(application: Application, can_screen_manually: bool) -> dict[str, Any]:
    evaluation = _latest(application.evaluations)
    attempt = max(application.evaluation_attempts, key=lambda a: a.id) if application.evaluation_attempts else None
    interview = max(application.interviews, key=lambda item: item.booking_number, default=None)
    row = _summary_row(application, evaluation, attempt, interview, can_screen_manually)
    row["offer_id"] = max((item.id for item in application.offers), default=None)
    return row


def _attempt_summary(attempt: EvaluationAttempt | None) -> dict[str, Any] | None:
    if not attempt:
        return None
    return {"id": attempt.id, "status": attempt.status, "error": attempt.error, "evaluation_id": attempt.evaluation_id}


def _summary_row(application, evaluation, attempt, interview, can_screen_manually=False) -> dict[str, Any]:
    meeting_url, meeting_notice = meetings.meeting_entry(interview)
    running = bool(attempt and attempt.status == "running")
    screening = running and application.status == ApplicationStatus.CAPTURED
    return {
        "id": application.id,
        "candidate_id": application.candidate_id,
        "candidate_name": application.candidate.name or "待补充",
        "phone": application.candidate.phone or "未提供",
        "email": application.candidate.email or "未提供",
        "job_title": application.job.title,
        "recruitment_type": application.job.recruitment_type,
        "recruitment_type_label": RECRUITMENT_TYPES[application.job.recruitment_type],
        "status": application.status.value,
        "status_label": "AI 评估中" if screening else STATUS_LABELS.get(application.status.value, application.status.value),
        "owner": application.owner or "未分配",
        "channel": application.channel or "未知",
        "score": evaluation.total_score if evaluation else None,
        "evaluation_id": evaluation.id if evaluation else None,
        "can_screen_manually": can_screen_manually and not running,
        "evaluation_stale": evaluation.needs_reevaluation if evaluation else False,
        "evaluation_version": evaluation.evaluation_version if evaluation else None,
        "evaluation_attempt": _attempt_summary(attempt),
        "evaluation_running": running,
        "workflow_revision": (application.extra_data or {}).get("workflow_revision", 0),
        "exam_decisions": (application.extra_data or {}).get("exams", {}),
        "evaluation_reason": evaluation.reason if evaluation else None,
        "dimensions": evaluation.scores if evaluation else [],
        "missing_information": evaluation.missing_information if evaluation else [],
        "interview_id": interview.id if interview else None,
        "interview_status": interview.status.value if interview else None,
        "interview_time": interview.confirmed_start_at if interview and interview.status == InterviewStatus.CONFIRMED else None,
        "meeting_url": meeting_url,
        "meeting_notice": meeting_notice,
        "meeting_status": interview.meeting_status if interview else None,
        "updated_at": application.updated_at,
        "created_at": application.created_at,
    }


def _applications_query(ids):
    return (select(Application, Evaluation, EvaluationAttempt, Interview).select_from(Application)
        .outerjoin(Evaluation, Evaluation.id == latest_application_record_id(Evaluation, Evaluation.created_at.desc(), Evaluation.id.desc()))
        .outerjoin(EvaluationAttempt, EvaluationAttempt.id == latest_application_record_id(EvaluationAttempt, EvaluationAttempt.id.desc()))
        .outerjoin(Interview, Interview.id == latest_interview_id())
        .where(Application.id.in_(ids))
        .options(joinedload(Application.candidate).load_only(Candidate.name, Candidate.email, Candidate.phone),
                 joinedload(Application.job).load_only(Job.title, Job.recruitment_type),
                 defer(Evaluation.input_snapshot), defer(EvaluationAttempt.input_snapshot),
                 load_only(Interview.id, Interview.status, Interview.confirmed_start_at, Interview.confirmed_end_at, Interview.meeting_url,
                           Interview.meeting_status, Interview.meeting_request))
        .order_by(Application.updated_at.desc(), Application.id.desc()))


def _application_rows(session: Session, recruitment_type: str = "all", *, ids=None) -> list[dict[str, Any]]:
    query = _applications_query(_application_ids(recruitment_type) if ids is None else ids)
    query = query.add_columns(Application.id.in_(_manual_screening_ids()))
    return [_summary_row(*row) for row in session.execute(query)]


def _candidate_query(kind: str, params: CandidateListParams, *, board: bool = False):
    query = select(Application.id).select_from(Application).join(Application.job).join(Application.candidate)
    if board or params.archived != "all":
        query = query.where(Candidate.archived.is_(False if board else params.archived))
    if kind != "all":
        query = query.where(Job.recruitment_type == kind)
    if board:
        visible = set().union(*(states for key, _, _, states in STAGES
                                if kind != "internship" or key not in {"assessment", "written"}))
        query = query.where(Application.status.in_(visible))
    jobs = query.with_only_columns(Job.id, Job.title).distinct().order_by(Job.title, Job.id)
    if params.job_id is not None:
        query = query.where(Application.job_id == params.job_id)
    if params.status is not None:
        query = query.where(Application.status == params.status)
    keyword = params.q.strip()
    if keyword:
        query = query.where(or_(*(column.icontains(keyword, autoescape=True)
                                  for column in (Candidate.name, Candidate.phone, Job.title, Application.owner))))
    return query, jobs


def _candidate_page(session: Session, kind: str, params: CandidateListParams, *, board: bool = False):
    query, jobs = _candidate_query(kind, params, board=board)
    counts = dict(session.execute(query.with_only_columns(Application.status, func.count()).group_by(Application.status)).all())
    total = sum(counts.values())
    ids = query.order_by(Application.updated_at.desc(), Application.id.desc()).offset((params.page - 1) * params.limit).limit(params.limit)
    return {"params": params, "total": total, "pages": max(1, (total + params.limit - 1) // params.limit),
            "rows": _application_rows(session, ids=ids), "status_counts": counts, "job_options": jobs}


def _candidate_profile(candidate: Candidate, application: Application | None = None) -> dict[str, Any]:
    sources = application_sources(application) if application else candidate.sources
    resume = application_resume(application)
    structured, dedup_status = current_candidate_profile(candidate, resume)
    structured = structured or {}
    human_summary = structured.get("human_summary") if isinstance(structured, dict) else None
    editable = (resume or candidate_for_edit(candidate, sources=sources)[0])["candidate"] if isinstance(structured, dict) else {}
    skills = editable.get("skills") or []
    # 编辑框必须使用完整经历，摘要最多只有六条。
    projects = _profile_experiences(editable.get("project_experience"))

    raw_chat_lines: list[str] = []
    for source in sources:
        for message in source.raw_chat or []:
            content = message.get("content") if isinstance(message, dict) else None
            if content:
                raw_chat_lines.append(str(content))

    if isinstance(human_summary, dict):
        headline = human_summary.get("headline")
        education = human_summary.get("education") or []
        internships = human_summary.get("internships") or []
        work_experience = human_summary.get("work_experience") or []
        chat_summary = human_summary.get("chat_summary")
        availability = human_summary.get("availability")
        missing_fields = human_summary.get("missing_fields") or []
        warnings = human_summary.get("warnings") or []
    else:
        data = (structured.get("candidate") or structured) if isinstance(structured, dict) else {}
        headline = data.get("summary")
        education = _profile_list(data.get("education"))
        projects = projects or _profile_list(data.get("projects"))
        internships = _profile_experiences(data.get("internship_experience"))
        work_experience = _profile_experiences(data.get("work_experience"))
        chat = structured.get("chat") if isinstance(structured, dict) else {}
        chat_summary = chat.get("summary") if isinstance(chat, dict) else None
        availability = chat.get("availability") if isinstance(chat, dict) else None
        quality = structured.get("quality") if isinstance(structured, dict) else {}
        missing_fields = quality.get("missing_fields") if isinstance(quality, dict) else []
        warnings = quality.get("warnings") if isinstance(quality, dict) else []

    if isinstance(skills, str):
        skills = [skills]
    if not headline:
        latest_resume = next((source.raw_resume for source in sources if source.raw_resume), "")
        headline = latest_resume[:240] if latest_resume else "暂无简历摘要"
    if not chat_summary:
        chat_summary = "；".join(raw_chat_lines) if raw_chat_lines else "暂无聊天记录，本地上传任务可后续补充。"

    return {
        "sources": sources,
        "structured": structured,
        "dedup_status": dedup_status,
        "headline": headline,
        "skills": skills,
        "education": education,
        "projects": projects,
        "separate_projects": separate_experiences([experience_text(item) for item in projects if isinstance(item, dict)]),
        "internships": internships,
        "work_experience": work_experience,
        "chat_summary": chat_summary,
        "availability": availability or "待人工确认",
        "missing_fields": [{"candidate.name": "姓名", "candidate.phone": "手机", "candidate.email": "邮箱",
                            "candidate.skills": "技能", "job.title": "岗位名称"}.get(key, key) for key in missing_fields or []],
        "warnings": warnings or [],
        "note": editable.get("note") or "",
    }


def _profile_list(value: Any) -> list[str]:
    if not value:
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, list):
        result = []
        for item in value:
            if isinstance(item, str):
                result.append(item)
            elif isinstance(item, dict):
                result.append(
                    " / ".join(
                        str(part)
                        for part in (
                            item.get("school"),
                            item.get("degree"),
                            item.get("major"),
                            item.get("evidence"),
                        )
                        if part
                    )
                )
        return [item for item in result if item]
    return []


def _profile_experiences(value: Any) -> list[dict[str, str]]:
    if not isinstance(value, list):
        return []
    result = []
    for item in value:
        if not isinstance(item, dict):
            continue
        title = " / ".join(
            str(part)
            for part in (
                item.get("name"),
                item.get("company"),
                item.get("role"),
            )
            if part
        ) or "未命名经历"
        result.append(
            {
                "title": title,
                "description": experience_text(item),
                "evidence": item.get("evidence") or item.get("description") or "",
            }
        )
    return result


def _review_ids(recruitment_type: str, *, history: bool = False):
    ids, _ = _candidate_query(recruitment_type, CandidateListParams())
    if history:
        return ids.where(Application.status.not_in(REVIEW_STATUSES),
                         Application.evaluations.any() | Application.status.in_(
                             (ApplicationStatus.ON_HOLD, ApplicationStatus.PARSED, ApplicationStatus.DEDUPLICATED)))
    return ids.where(Application.status.in_(REVIEW_STATUSES))


def _notification_needs_retry():
    # 邮件按发放对象和版本取最后一次真实尝试，旧邮件也适用。
    mail = aliased(Notification)
    latest_mail_ids = select(func.max(mail.id)).where(
        mail.channel == "email", mail.status != NotificationStatus.MOCKED, mail.target_id.is_not(None)
    ).group_by(mail.owner_user_id, mail.target_type, mail.target_id, mail.template)
    old_mail = ((Notification.channel == "email") & Notification.target_id.is_not(None)
                & Notification.id.not_in(latest_mail_ids))
    # 同一对象可有多条独立的群提醒，只有相互关联的重试能替代原记录。
    retry = aliased(Notification)
    group_retry = select(retry.id).where(
        retry.id == Notification.provider_response["retry_id"].as_integer(), retry.id > Notification.id,
        retry.provider_response["retry_of"].as_integer() == Notification.id, retry.status != NotificationStatus.MOCKED,
        retry.owner_user_id == Notification.owner_user_id, retry.channel == "wecom",
        retry.target_type.is_not_distinct_from(Notification.target_type),
        retry.target_id.is_not_distinct_from(Notification.target_id),
    ).exists()
    return (Notification.status == NotificationStatus.FAILED) & ~old_mail & ~((Notification.channel == "wecom") & group_retry)


def _navigation_counts(session: Session, recruitment_type: str) -> dict[str, int]:
    ids = _application_ids(recruitment_type)
    pending = _review_ids(recruitment_type).with_only_columns(func.count(Application.id))
    overdue = select(func.count(FollowUpTask.id)).where(FollowUpTask.status == FollowUpStatus.OPEN,
        FollowUpTask.due_at <= datetime.now(timezone.utc))
    if recruitment_type != "all":
        overdue = overdue.where(followup_application_id().in_(ids))
    failed = select(func.count(Notification.id)).where(_notification_needs_retry())
    unknown = select(func.count(Notification.id)).where(Notification.status == NotificationStatus.UNKNOWN)
    return dict(session.execute(select(pending.scalar_subquery().label("pending_review"),
        overdue.scalar_subquery().label("overdue"), failed.scalar_subquery().label("notification_failed"),
        unknown.scalar_subquery().label("notification_unknown"))).mappings().one())


def _dashboard_data(session: Session, recruitment_type: str = "all", *, breakdown: bool = True) -> dict[str, Any]:
    ids = _application_ids(recruitment_type)
    scope = Application.id.in_(ids)
    statuses = dict(session.execute(select(Application.status, func.count()).where(scope).group_by(Application.status)).all())
    total = sum(statuses.values())
    candidate_count = (select(func.count(Candidate.id)) if recruitment_type == "all" else
                       select(func.count(Application.candidate_id.distinct())).where(scope))
    today = datetime.now(ZoneInfo("Asia/Shanghai")).replace(hour=0, minute=0, second=0, microsecond=0)
    new_today = session.scalar(select(func.count(Application.id)).where(scope,
        Application.created_at >= today.astimezone(timezone.utc), Application.created_at < (today + timedelta(days=1)).astimezone(timezone.utc)))
    # 同一投递可能多次进出某阶段，每个阶段只统计一次。
    logs = select(AuditLog.entity_id).where(AuditLog.entity_type == "application",
        AuditLog.action == "application.status_changed", AuditLog.entity_id.in_(ids))
    reached = select(Application.id.label("app_id"), Application.status.label("state")).where(scope).union_all(
        logs.add_columns(AuditLog.before_data["status"].as_string()), logs.add_columns(AuditLog.after_data["status"].as_string())).subquery()
    stages = {
        "screened": ["deduplicated", "evaluating", "evaluation_review"],
        "assessments": ["assessment_pending"], "written": ["written_pending"],
        "interviews": ["interview_pending", "scheduling", "interview_confirmed", "interviewed", "feedback_pending", "next_round"],
        "offers": ["offer_pending", "offer_sent", "offer_accepted", "offer_declined"],
    }
    funnel = dict(session.execute(select(*(func.count(reached.c.app_id.distinct()).filter(
        reached.c.state.in_(states)).label(name) for name, states in stages.items()))).mappings().one())
    funnel.update(applications=total, onboarded=statuses.get("joined", 0))
    # 旧版创建空草稿时也会生成待审记录，正式送审才有条款快照。
    submitted_once = Offer.approvals.any((OfferApproval.status == OfferApprovalStatus.PENDING)
                                         & (OfferApproval.snapshot["terms"]["revision"].as_integer() > 0))
    # 发放事实不随条款过期、撤销或新建草稿消失。旧单也可能只有送达时间或答复。
    # 一封已送达邮件只算一次，撤销链接后才核实的邮件也有回执，但没有 offer.sent 审计。
    releases = select(Notification.target_id.label("offer_id"), Notification.created_at).where(
        Notification.target_type == "offer", Notification.channel == "email", Notification.status == NotificationStatus.SENT
    ).union_all(select(AuditLog.entity_id, AuditLog.created_at).where(
        AuditLog.entity_type == "offer", AuditLog.action == "offer.link_issued")).subquery()
    issued = releases.c.offer_id.is_not(None) | Offer.sent_at.is_not(None) | Offer.status.in_(
        [OfferStatus.ACCEPTED, OfferStatus.SENT, OfferStatus.DECLINED])
    applications = func.count(Offer.application_id.distinct())
    total_offers, submitted, accepted, sent, resends = session.execute(select(
        func.count(Offer.id.distinct()), applications.filter(submitted_once),
        applications.filter(Offer.status == OfferStatus.ACCEPTED), applications.filter(issued),
        func.count().filter(issued) - applications.filter(issued),
    ).select_from(Offer).outerjoin(releases, (releases.c.offer_id == Offer.id) & (releases.c.created_at >= Offer.created_at))
        .where(Offer.application_id.in_(ids))).one()
    latest_delivery = select(Notification.status).where(Notification.target_type == "exam_dispatch",
        Notification.target_id == ExamDispatch.id).order_by(Notification.id.desc()).limit(1).scalar_subquery()
    delivered = dict(session.execute(select(ExamDispatch.kind, func.count(ExamDispatch.application_id.distinct())).where(
        ExamDispatch.application_id.in_(ids), latest_delivery == NotificationStatus.SENT).group_by(ExamDispatch.kind)).all())
    later = stages["interviews"] + stages["offers"] + ["onboarding", "joined", "onboarding_withdrawn"]
    exam_counts = {}
    for kind in ("assessment", "written"):
        decision = Application.extra_data["exams"][kind]
        outcome = decision["result"].as_string()
        fields = [func.count().filter(outcome == value).label(value) for value in ("passed", "failed", "skipped")]
        missing = func.coalesce(decision.as_string(), "{}") == "{}"
        counts = session.execute(select(*fields, func.count().filter(missing, Application.status.in_(later))
            .label("historical_unrecorded")).where(scope)).mappings().one()
        exam_counts[kind] = {"sent": delivered.get(kind, 0), **counts}

    def distribution(column):
        query = select(column, func.count()).select_from(Application).join(Job).where(scope).group_by(column).order_by(func.count().desc(), column)
        return [{"name": name, "count": count} for name, count in session.execute(query)]

    result = {
        "recruitment_type": recruitment_type, "exam_counts": exam_counts,
        "total_candidates": session.scalar(candidate_count), "new_today": new_today,
        "pending_schedule": statuses.get("interview_pending", 0) + statuses.get("scheduling", 0),
        "pending_feedback": session.scalar(select(func.count(Interview.id)).join(Interview.application)
                                            .where(scope, pending_feedback(datetime.now(timezone.utc)))),
        "total_offers": total_offers, "accepted_offers": accepted, "offer_resends": resends,
        "offer_acceptance_rate": round(accepted * 100 / sent, 1) if sent else 0,
        "offer_conversion_rate": round(submitted * 100 / total, 1) if total else 0,
        "onboarding_open": session.scalar(select(func.count(OnboardingTask.id)).where(
            OnboardingTask.status == OnboardingStatus.OPEN, OnboardingTask.application_id.in_(ids))),
        "joined_rate": round(statuses.get("joined", 0) * 100 / accepted, 1) if accepted else 0,
        "funnel": funnel, "status_counts": statuses, "channels": distribution(func.coalesce(func.nullif(Application.channel, ""), "未知")),
        "jobs": distribution(Job.title), **funnel, **_navigation_counts(session, recruitment_type),
    }
    if breakdown:
        actual = Application.extra_data["onboarding"]["actual_date"].as_string()
        arrivals = select(actual, func.count()).where(scope, Application.status == ApplicationStatus.JOINED)
        result["arrivals"] = [{"date": day, "count": count} for day, count in
                              session.execute(arrivals.group_by(actual).order_by(actual.desc()))] if funnel["onboarded"] else []
        if recruitment_type == "all":
            result["by_recruitment_type"] = {kind: _dashboard_data(session, kind, breakdown=False)
                                             for kind in ("autumn", "internship")}
    return result


def _preview_link(path: str) -> str | None:
    """配置不完整时，后台仍可核对历史记录，不能复制无效链接。"""
    try:
        return public_url(path)
    except ValueError:
        return None


def _offer_detail(session: Session, offer: Offer | None) -> dict[str, Any] | None:
    if offer is None:
        return None
    notifications = session.scalars(
        select(Notification)
        .where(
            Notification.target_type == "offer",
            Notification.target_id == offer.id,
        )
        .order_by(desc(Notification.created_at))
        .limit(20)
    ).all()
    audits = session.scalars(
        select(AuditLog)
        .where(AuditLog.entity_type == "offer", AuditLog.entity_id == offer.id)
        .order_by(desc(AuditLog.created_at))
        .limit(20)
    ).all()
    pending_terms = missing_offer_terms(offer)
    expired = expired_delivery(session, offer)
    approval_summary = (
        f"{offer.candidate_name} 已完成面试反馈流程，拟录用岗位为 {offer.job_title}。"
        f"当前条款版本：{(offer.terms or {}).get('revision', 0)}，修改后需重新审批。"
    )
    return {
        "pending_terms": pending_terms,
        "expired_delivery": expired,
        "replacement_id": session.scalar(select(func.max(Offer.id)).where(
            Offer.application_id == offer.application_id, Offer.id > offer.id)) if expired else None,
        "can_record_signature": offer.status == OfferStatus.ACCEPTED and offer.application.status in {
            ApplicationStatus.ONBOARDING, ApplicationStatus.JOINED},
        "reply_url": _preview_link(f"/offer/{offer.candidate_token}") if offer.candidate_token and offer_reply_status(session, offer) == OfferStatus.SENT else None,
        "approval_summary": approval_summary,
        "email_draft": offer.content,
        "notifications": notifications,
        "audits": audits,
    }


def _split_lines(value: str) -> list[str]:
    return [item.strip() for item in value.replace("；", "\n").splitlines() if item.strip()]


def _mask_email(value: str | None) -> str:
    if not value or "@" not in value:
        return ""
    name, domain = value.split("@", 1)
    return f"{name[:2]}***@{domain}"


def _candidate_manual_snapshot(data: dict[str, Any] | None) -> dict[str, Any]:
    source = data or {}
    human_summary = source.get("human_summary") if isinstance(source, dict) else {}
    if not isinstance(human_summary, dict):
        human_summary = {}
    return {
        "skills_count": len(human_summary.get("skills") or []),
        "projects_count": len(human_summary.get("projects") or []),
        "chat_summary_configured": bool(human_summary.get("chat_summary")),
        "note_configured": bool(human_summary.get("note")),
        "manual_supplement": source.get("manual_supplement") if isinstance(source, dict) else None,
    }


def _base_context(
    request: Request, session: Session, active_page: str, summary=None
) -> dict[str, Any]:
    recruitment_type = _recruitment_type(request)
    if summary is None:
        summary = _navigation_counts(session, recruitment_type)
    return {
        "recruitment_type": recruitment_type,
        "recruitment_types": RECRUITMENT_TYPES,
        "active_page": active_page,
        "ai_enabled": llm_provider() != "disabled",
        "meeting_configured": get_setting("MEETING_PROVIDER") == "tencent_mcp" and bool(get_setting("TENCENT_MEETING_TOKEN")),
        "pending_evaluations": summary["pending_review"],
        "overdue_count": summary["overdue"],
        "notification_count": summary["overdue"] + summary["notification_failed"] + summary["notification_unknown"],
        "notification_labels": NOTIFICATION_LABELS,
        "current_user": getattr(
            request.state,
            "current_user",
            {"username": "管理员"},
        ),
        "csrf_token": _csrf_token(request),
        "status_labels": STATUS_LABELS,
    }


def _render(
    request: Request,
    session: Session,
    template: str,
    active_page: str,
    **context: Any,
):
    merged = _base_context(request, session, active_page, context.get("summary"))
    merged.update(context)
    return templates.TemplateResponse(request=request, name=template, context=merged)


app.include_router(jobs_router(_render, _recruitment_type))


@app.get("/login")
def login_page(request: Request):
    if request.session.get("user_id"):
        return RedirectResponse("/", status_code=303)
    return templates.TemplateResponse(
        request=request,
        name="login.html",
        context={
            "csrf_token": _csrf_token(request),
        },
    )


@app.post("/login")
def login(
    request: Request,
    username: str = Form(...),
    password: str = Form(...),
    csrf_token: str = Form(""),
    session: Session = Depends(get_db),
):
    _ensure_csrf_form(request, csrf_token)
    if _login_rate_limited(request, username):
        return templates.TemplateResponse(
            request=request,
            name="login.html",
            context={
                "error": "登录尝试过多，请稍后再试",
                "username": username.strip(),
                "csrf_token": _csrf_token(request),
            },
            status_code=429,
        )
    user = session.scalar(
        select(User).where(
            User.normalized_username == normalize_username(username)
        )
    )
    if user is None or not user.is_active or not verify_password(password, user.password_hash):
        _record_login_failure(request, username)
        return templates.TemplateResponse(
            request=request,
            name="login.html",
            context={
                "error": "用户名或密码错误",
                "username": username.strip(),
                "csrf_token": _csrf_token(request),
            },
            status_code=401,
        )
    _clear_login_failures(request, username)
    auth_tag = _session_auth_tag(user)
    now = datetime.now(timezone.utc)
    sid = secrets.token_urlsafe(32)
    session.execute(delete(LoginSession).where(or_(
        LoginSession.expires_at <= now, LoginSession.id == request.session.get("sid"))))
    session.add(LoginSession(id=sid, user_id=user.id, expires_at=now + SESSION_LIFETIME))
    session.commit()
    request.session.clear()
    request.session["sid"] = sid
    request.session["user_id"] = user.id
    request.session["auth_tag"] = auth_tag
    _csrf_token(request)
    return RedirectResponse("/", status_code=303)


@app.api_route("/register", methods=["GET", "POST"], include_in_schema=False)
def registration_closed():
    raise HTTPException(403, "当前部署由管理员创建账号，未开放自由注册")


@app.post("/logout")
def logout(request: Request, csrf_token: str = Form(""), session: Session = Depends(get_db)):
    _ensure_csrf_form(request, csrf_token)
    session.execute(delete(LoginSession).where(LoginSession.id == request.session["sid"]))
    session.commit()
    request.session.clear()
    return RedirectResponse("/login", status_code=303)


def _login_key(request: Request, username: str) -> str:
    host = request.client.host if request.client else "local"
    return f"{host}:{normalize_username(username)}"


def _recent_login_failures(key: str) -> list[float]:
    now = time.time()
    attempts = [
        timestamp
        for timestamp in LOGIN_ATTEMPTS.get(key, [])
        if now - timestamp <= LOGIN_WINDOW_SECONDS
    ]
    LOGIN_ATTEMPTS[key] = attempts
    return attempts


def _login_rate_limited(request: Request, username: str) -> bool:
    return len(_recent_login_failures(_login_key(request, username))) >= LOGIN_MAX_FAILURES


def _record_login_failure(request: Request, username: str) -> None:
    key = _login_key(request, username)
    attempts = _recent_login_failures(key)
    attempts.append(time.time())
    LOGIN_ATTEMPTS[key] = attempts


def _clear_login_failures(request: Request, username: str) -> None:
    LOGIN_ATTEMPTS.pop(_login_key(request, username), None)


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok", "mode": llm_provider()}


@app.get("/")
def workbench(request: Request, filters: Annotated[CandidateListParams, Query()], session: Session = Depends(get_db)):
    recruitment_type = _recruitment_type(request)
    summary = _dashboard_data(session, recruitment_type, breakdown=False)
    summary["team_pending"] = _team_offers(session, request, count=True)
    pager = _candidate_page(session, recruitment_type, filters, board=True)
    rows = pager["rows"]
    return _render(
        request,
        session,
        "workbench.html",
        "workbench",
        summary=summary,
        pager=pager,
        jobs=session.execute(pager["job_options"]).all(),
        **build_workbench_context(session, rows, summary, recruitment_type=recruitment_type, status_counts=pager["status_counts"]),
    )


@app.get("/dashboard")
def dashboard(request: Request, session: Session = Depends(get_db)):
    return _render(
        request,
        session,
        "dashboard.html",
        "dashboard",
        summary=_dashboard_data(session, _recruitment_type(request)),
        calendar=_calendar_data(request, session),
    )


def _calendar_data(request: Request, session: Session) -> dict:
    try:
        return build_interview_calendar(
            session, month=request.query_params.get("calendar_month"),
            selected_date=request.query_params.get("calendar_date"),
            recruitment_type=_recruitment_type(request),
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="日历日期无效，请返回看板选择月份") from exc


@app.get("/candidates")
def candidates_page(request: Request, filters: Annotated[CandidateListParams, Query()], session: Session = Depends(get_db)):
    pager = _candidate_page(session, _recruitment_type(request), filters)
    return _render(
        request,
        session,
        "candidates.html",
        "candidates",
        rows=pager["rows"], pager=pager, jobs=session.execute(pager["job_options"]).all(),
    )


def _saved_exam_receipt(session: Session, application: Application, kind: str) -> str | None:
    decision = ((application.extra_data or {}).get("exams") or {}).get(kind)
    if not decision:
        return None
    paper_id = decision.get("resource_id")
    paper = f"对应试卷 #{paper_id}" if paper_id else "旧记录未注明试卷"
    if decision.get("dispatch_id"):
        dispatch = session.scalar(select(ExamDispatch).filter_by(
            id=decision["dispatch_id"], application_id=application.id, kind=kind, resource_id=paper_id))
        if dispatch and (title := dispatch.snapshot.get("title")):
            paper = f"对应《{title}》（试卷 #{paper_id}，发放记录 #{dispatch.id}）"
    outcome = {"passed": "通过", "failed": "不通过", "skipped": "跳过"}.get(decision.get("result"), "历史未记录")
    return f"已读取原{exams.KINDS[kind][0]}结论「{outcome}」，{paper}。"


@app.get("/candidates/{candidate_id}")
def candidate_detail(
    candidate_id: int, request: Request, application_id: int | None = None, import_task_id: int | None = None,
    session: Session = Depends(get_db),
):
    candidate = session.get(Candidate, candidate_id)
    if candidate is None:
        raise HTTPException(404, "候选人不存在")
    rows = _candidate_rows(session, candidate)
    selected = next((a for a in candidate.applications if a.id == application_id), None)
    kind = request.query_params.get("exam_receipt")
    exam_receipt = _saved_exam_receipt(session, selected, kind) if selected and kind in exams.KINDS else None
    import_receipt = None
    if selected and import_task_id:
        import_receipt = session.scalar(select(ImportTask.summary_json["import_receipt"].as_string()).filter_by(
            id=import_task_id, confirmed_application_id=selected.id, status=ImportTaskStatus.CONFIRMED))
    selected = selected or next(iter(candidate.applications), None)
    profile = _candidate_profile(candidate, selected)
    if selected:
        profile["chat_summary"] = application_chat(selected)
        pending = ((selected.extra_data or {}).get("confirmed_resume") or {}).get("unassigned_edits")
        if pending:
            edits = session.scalars(select(AuditLog).filter_by(entity_type="candidate", entity_id=candidate.id,
                action="candidate.supplemented").where(AuditLog.id.in_(pending.values()), AuditLog.purged_at.is_(None)))
            profile["unassigned"] = {k: v for e in edits for k, v in (e.after_data or {}).get("candidate", {}).items()
                                     if pending.get(k) == e.id}
    audits = session.scalars(
        select(AuditLog)
        .where(
            (AuditLog.entity_type == "candidate") & (AuditLog.entity_id == candidate_id) & (AuditLog.created_at >= candidate.created_at)
            | ((AuditLog.entity_type == "application") & AuditLog.entity_id.in_(select(Application.id).where(
                Application.candidate_id == candidate_id, Application.created_at <= AuditLog.created_at)))
        )
        .order_by(desc(AuditLog.created_at))
        .limit(20)
    ).all()
    return _render(
        request,
        session,
        "candidate_detail.html",
        "candidate_detail",
        candidate=candidate,
        other_owner_notice=other_owner_notice(session, candidate.name, candidate.phone),
        rejected_tasks=rejected_copies(session, candidate),
        profile=profile,
        current=next((row for row in rows if row["id"] == selected.id), None) if selected else None,
        exam_receipt=exam_receipt,
        import_receipt=import_receipt,
        rows=rows,
        audits=audits,
        evaluation_history=sorted([e for a in candidate.applications for e in a.evaluations], key=lambda e: e.id, reverse=True),
    )


@app.post("/api/candidates/{candidate_id}/profile", name="update_candidate_profile_api")
@app.post("/api/candidates/{candidate_id}/supplement")
def supplement_candidate_api(
    candidate_id: int,
    name: str | None = Form(None),
    phone: str | None = Form(None),
    email: str | None = Form(None),
    skills: str | None = Form(None),
    experience: str | None = Form(None),
    experience_items: list[str] | None = Form(None),
    keep_current_resume: bool = Form(False),
    chat_summary: str | None = Form(None),
    note: str | None = Form(None),
    version: int = Form(...),
    application_id: int | None = Form(None),
    session: Session = Depends(get_db),
) -> dict[str, Any]:
    candidate = session.get(Candidate, candidate_id)
    if candidate is None:
        raise HTTPException(404, "候选人不存在")
    changes = {key: value for key, value in {
        "name": name, "phone": phone, "email": email, "skills": skills,
        "experience": experience, "experience_items": experience_items, "chat_summary": chat_summary, "note": note,
    }.items() if value is not None}
    if keep_current_resume:
        changes["keep_current_resume"] = True
    try:
        changed = revise_candidate(session, candidate, changes, version=version, application_id=application_id)
        message = "资料已保存"
        if changed & {"name", "email"}:
            if meetings.renew_invitations(session, candidate.id):
                message += "。原待预约链接已作废，请核对新收件人后再发邀请"
            offers = session.scalars(select(Offer).join(Offer.application).where(
                Application.candidate_id == candidate.id, or_(Offer.candidate_token.is_not(None),
                    Offer.status.in_(OFFER_REAPPROVAL_STATUSES)))).all()
            for offer in offers:
                revoke_offer_link(session, offer, recipient_changed=True)
            if offers:
                message += "。原 Offer 链接已撤销，待答复的 Offer 需重新提交审批"
        if changed & {"name", "phone"} and (notice := other_owner_notice(session, candidate.name, candidate.phone)):
            message += "。" + notice
        session.commit()
    except ValueError as exc:
        session.rollback()
        raise HTTPException(409, str(exc)) from exc
    return {"ok": True, "message": message, "revision": candidate.structured_data["revision"]}


@app.post("/api/candidates/{candidate_id}/archive")
def archive_candidate(candidate_id: int, archived: bool = Form(...), session: Session = Depends(get_db)):
    candidate = session.get(Candidate, candidate_id)
    if candidate is None:
        raise HTTPException(404, "候选人不存在")
    set_candidate_archived(session, candidate, archived)
    session.commit()
    return {"ok": True, "redirect": "/candidates?archived=" + str(archived).lower()}


@app.post("/api/candidates/{candidate_id}/delete")
def delete_candidate_api(
    candidate_id: int,
    confirm: str = Form(""),
    session: Session = Depends(get_db),
) -> dict[str, Any]:
    return _delete_candidate(candidate_id, confirm, session)


@app.delete("/api/candidates/{candidate_id}")
def delete_candidate_rest_api(
    candidate_id: int,
    confirm: str = "",
    session: Session = Depends(get_db),
) -> dict[str, Any]:
    return _delete_candidate(candidate_id, confirm, session)


def _delete_candidate(
    candidate_id: int,
    confirm: str,
    session: Session,
) -> dict[str, Any]:
    # 与预约占用使用同一写锁，避免外部请求进行中删除恢复凭据。
    from sqlalchemy import update
    session.execute(update(Interview).where(Interview.id == -1).values(id=Interview.id))
    candidate = session.get(Candidate, candidate_id)
    if candidate is None:
        raise HTTPException(404, "候选人不存在")
    if confirm.strip() != "DELETE":
        raise HTTPException(422, "请输入 DELETE 确认删除")
    if any(i.meeting_status in meetings.PENDING or i.meeting_status == "real_created"
           for a in candidate.applications for i in a.interviews):
        raise HTTPException(409, "请先在面试排期核实会议。已完成的线上面试需核实腾讯会议已结束并结案")
    try:
        filenames = purge_candidate(session, candidate)
    except ValueError as exc:
        session.rollback()
        raise HTTPException(409, str(exc)) from exc
    return _purge_response(session, filenames, "/candidates")


def _purge_response(session: Session, filenames: set[str], redirect: str):
    if finish_file_removals(session, filenames):
        return JSONResponse({"ok": True, "message": "业务资料已清除，原件将在后台重试清理。", "redirect": redirect}, status_code=202)
    return {"ok": True, "message": "资料及关联原件已清除", "redirect": redirect}


@app.get("/import")
def import_page(request: Request, job_id: int | None = None, page: int = Query(1, ge=1, le=2_147_483_647),
                rejected_id: int | None = None, session: Session = Depends(get_db)):
    if job_id is not None and session.get(Job, job_id) is None:
        raise HTTPException(404, "所选岗位不存在")
    tasks = import_task_rows(session, limit=51, offset=(page - 1) * 50, rejected_id=rejected_id)
    return _render(
        request,
        session,
        "import.html",
        "import",
        import_tasks=tasks[:50], page=page, has_next=len(tasks) > 50,
        selected_job_id=job_id,
        jobs=session.scalars(select(Job).order_by(Job.id)).all(),
    )


@app.get("/evaluations")
def evaluations_page(request: Request, application_id: int | None = None, history: bool = False,
                     session: Session = Depends(get_db)):
    application = _linked_application(request, session, application_id)
    if application:
        history = application.status not in REVIEW_STATUSES
    rows = _application_rows(session, ids=_review_ids(_recruitment_type(request), history=history))
    selected = next((row for row in rows if row["id"] == application_id), None)
    if application_id is None and rows:
        selected = rows[0]
        if not history:
            selected = next((row for row in rows if not row["evaluation_running"] and (
                row["can_screen_manually"] or row["status"] == "evaluation_review")), selected)
    return _render(request, session, "evaluations.html", "evaluations", rows=rows, selected=selected, history=history)


def _valid_booking_link(interview: Interview, now: datetime) -> bool:
    expires = interview.booking_token_expires_at
    if not interview.booking_token or not expires or expires.replace(tzinfo=timezone.utc) <= now:
        return False
    try:
        return verify_booking_token(interview.booking_token, SESSION_SECRET).get("application_id") == interview.application_id
    except BookingTokenError:
        return False


@app.get("/interviews")
def interviews_page(request: Request, only_pending: bool = Query(False, alias="pending_feedback"),
                    history: bool = False, interview_id: int | None = Query(None, ge=1, le=2**63 - 1),
                    page: int = Query(1, ge=1, le=2_147_483_647), limit: int = Query(20, ge=1, le=200),
                    session: Session = Depends(get_db)):
    now = datetime.now(timezone.utc)
    kind = _recruitment_type(request)
    query = select(Interview).join(Interview.application).join(Application.job)
    if kind != "all":
        query = query.where(Job.recruitment_type == kind)
    if interview_id:
        query = query.where(Interview.id == interview_id)
    if only_pending:
        query = query.where(pending_feedback(now))
    elif not interview_id:
        finished = Interview.status.in_((InterviewStatus.COMPLETED, InterviewStatus.CANCELLED, InterviewStatus.NO_SHOW))
        # 保留未核实结案的线上会议，以及待重约或安排下一轮的最后一次预约。
        to_schedule = (Application.status.in_((ApplicationStatus.INTERVIEW_PENDING, ApplicationStatus.NEXT_ROUND))
                       & (Interview.id == latest_interview_id()))
        query = query.where(finished if history else ~finished | (Interview.meeting_status == "real_created") | to_schedule)
        if not history:
            query = query.order_by(finished, (Interview.confirmed_end_at <= appointment_time(now)).nulls_last())
    query = query.options(
        contains_eager(Interview.application).options(
            contains_eager(Application.job).load_only(Job.title, Job.recruitment_type),
            joinedload(Application.candidate).load_only(Candidate.name, Candidate.email)),
        selectinload(Interview.slots.and_(InterviewSlot.status == InterviewSlotStatus.AVAILABLE))
        .load_only(InterviewSlot.status, InterviewSlot.start_at, InterviewSlot.end_at))
    start = Interview.confirmed_start_at
    query = query.order_by((start.desc() if history else start).nulls_last(), Interview.created_at.desc(), Interview.id.desc())
    pager = _queue_page(session, query, ListParams(page=page, limit=limit))
    # 提交后，指定的面试或末页可能已移出待反馈队列。
    if only_pending and not pager["rows"] and (interview_id or page > 1):
        url = request.url.remove_query_params("interview_id").include_query_params(page=pager["pages"])
        return RedirectResponse(url.replace(fragment="main-content"))
    interviews = pager["rows"]
    invitations = [item for item in interviews if item.status in (InterviewStatus.DRAFT, InterviewStatus.INVITED)
                   and item.application.status == ApplicationStatus.SCHEDULING
                   and item.meeting_status not in meetings.PENDING and item.meeting_status != "real_failed"]
    valid = [item for item in invitations if _valid_booking_link(item, now)]
    available = meetings.available_slots_by_invite(session, valid, now)
    booking_urls = {
        item.id: _preview_link(f"/schedule/{item.booking_token}")
        for item in valid if available[item.id]
    }
    return _render(
        request,
        session,
        "interviews.html",
        "interviews",
        now=now, only_pending=only_pending, feedback_actions=FEEDBACK_ACTIONS,
        interviews=interviews, pager=pager, history=history, interview_id=interview_id,
        meeting_entry=meetings.meeting_entry,
        available_counts={item.id: len(available[item.id]) if item.id in available else None for item in invitations},
        booking_urls=booking_urls,
    )


def _active_reviewer_id(user_id: int):
    # 读取待审列表和写入审批决定时，都用当前权限，避免请求途中被撤权。
    return select(User.id).where(User.id == user_id, User.is_active,
                                 User.is_admin | User.can_approve_offers).correlate(None).scalar_subquery()


def _set_web_limit(request: Request, filters: ListParams):
    # 网页默认每页 20 条，接口保留原有的 200 条。
    if "limit" not in request.query_params:
        filters.limit = 20


def _queue_page(db, query, params, *, team=False):
    page = params.team_page if team else params.page
    total = db.scalar(select(func.count()).select_from(query.order_by(None).subquery()))
    result = db.execute(query.offset((page - 1) * params.limit).limit(params.limit))
    return {"params": params, "total": total, "pages": max(1, (total + params.limit - 1) // params.limit),
            "rows": result.all() if team else result.scalars().all()}


def _filter_offers(query, params: OfferListParams):
    if name := params.q.strip():
        query = query.where(Offer.candidate_name.icontains(name, autoescape=True)
                            | Offer.job_title.icontains(name, autoescape=True))
    if owner := params.owner.strip():
        query = query.where(User.username.icontains(owner, autoescape=True))
    if params.created_on:
        start = datetime.combine(params.created_on, datetime.min.time(), ZoneInfo("Asia/Shanghai")).astimezone(timezone.utc)
        query = query.where(Offer.created_at >= start, Offer.created_at < start + timedelta(days=1))
    return query


def _offer_page(session, kind, params):
    query = select(Offer).join(User, User.id == Offer.owner_user_id).where(Offer.application_id.in_(_application_ids(kind)))
    query = _filter_offers(query, params)
    expired = ((Offer.status == OfferStatus.EXPIRED) |
               (Offer.status.not_in((OfferStatus.ACCEPTED, OfferStatus.DECLINED))
                & Offer.expires_at.is_not(None) & (Offer.expires_at <= datetime.now(timezone.utc))))
    pending = (Offer.status == OfferStatus.PENDING_APPROVAL) & ~expired
    pending_count = session.scalar(query.with_only_columns(func.count(Offer.id)).where(pending))
    if params.status:
        query = query.where(expired if params.status == OfferStatus.EXPIRED else (Offer.status == params.status) & ~expired)
    query = query.options(joinedload(Offer.application).joinedload(Application.job))
    pager = _queue_page(session, query.order_by(pending.desc(), Offer.created_at.desc(), Offer.id.desc()), params)
    pager["pending"] = pending_count
    return pager


def _team_offers(session: Session, request: Request, params: OfferListParams | None = None, *, count: bool = False):
    """跨账号只投影指定经办人已提交的审批材料，不加载候选人档案和发放凭证。"""
    user = request.state.current_user
    if not user["can_approve_offers"] or (params and params.status not in ("", OfferStatus.PENDING_APPROVAL)):
        return 0 if count else None
    query = select(Offer.id, User.username, Offer.candidate_name, Offer.candidate_email, Offer.terms, Offer.content).join(
        User, User.id == Offer.owner_user_id).join(Offer.application).join(Application.job).where(
        User.offer_approver_id == _active_reviewer_id(user["id"]), User.is_active,
        Application.status == ApplicationStatus.OFFER_PENDING, Offer.status == OfferStatus.PENDING_APPROVAL,
        Offer.terms["revision"].as_integer() > 0, Offer.expires_at > datetime.now(timezone.utc))
    kind = _recruitment_type(request)
    if kind != "all":
        query = query.where(Job.recruitment_type == kind)
    if count:
        return session.connection().scalar(query.with_only_columns(func.count(Offer.id)))
    query = _filter_offers(query, params).order_by(Offer.updated_at, Offer.id)
    return _queue_page(session.connection(), query, params, team=True)


@app.get("/offers")
def offers_page(
    request: Request,
    filters: Annotated[OfferListParams, Query()],
    session: Session = Depends(get_db),
):
    _set_web_limit(request, filters)
    pager = _offer_page(session, _recruitment_type(request), filters)
    offers = pager["rows"]
    team = _team_offers(session, request, filters)
    selected_offer = session.get(Offer, filters.offer_id) if filters.offer_id else next(iter(offers), None)
    release_labels, reply_ids = offer_release_states(session, [*offers, selected_offer])
    return _render(
        request,
        session,
        "offers.html",
        "offers",
        offers=offers, pager=pager,
        team=team, team_offers=team["rows"] if team else [],
        expired_offer_ids={item.id for item in [*offers, selected_offer] if item and offer_expired(item)},
        release_labels=release_labels, reply_ids=reply_ids,
        selected_offer=selected_offer,
        offer_detail=_offer_detail(session, selected_offer) if selected_offer else None,
    )


def _onboarding_page(session, kind, params):
    query = (select(OnboardingTask).join(OnboardingTask.offer).join(Offer.application)
             .where(OnboardingTask.application_id.in_(_application_ids(kind))))
    if params.application_id:
        query = query.where(OnboardingTask.application_id == params.application_id)
    if params.task_id:
        query = query.where(OnboardingTask.id == params.task_id)
    if params.status:
        query = query.where(OnboardingTask.status == params.status)
    if keyword := params.q.strip():
        query = query.join(Application.candidate).where(or_(*(column.icontains(keyword, autoescape=True)
            for column in (Candidate.name, Offer.job_title, OnboardingTask.title))))
    query = query.options(joinedload(OnboardingTask.offer).joinedload(Offer.application).options(
        joinedload(Application.job), joinedload(Application.candidate)))
    return _queue_page(session, query.order_by((OnboardingTask.status == OnboardingStatus.OPEN).desc(),
                                              Application.status != ApplicationStatus.ONBOARDING,
                                              OnboardingTask.due_at, OnboardingTask.id), params)


@app.get("/onboarding")
def onboarding_page(request: Request, filters: Annotated[OnboardingListParams, Query()], session: Session = Depends(get_db)):
    _set_web_limit(request, filters)
    pager = _onboarding_page(session, _recruitment_type(request), filters)
    applications = {task.offer.application for task in pager["rows"]}
    current = next(iter(applications)) if len(applications) == 1 else None
    arrival_reference = None
    open_titles = []
    if current and current.status == ApplicationStatus.ONBOARDING:
        arrival_reference = arrival_reference_day(current)
        # 筛选或翻页不能遗漏将被取消的事项。
        open_titles = session.scalars(select(OnboardingTask.title).where(
            OnboardingTask.application_id == current.id, OnboardingTask.status == OnboardingStatus.OPEN
        ).order_by(OnboardingTask.id)).all()
    return _render(
        request,
        session,
        "onboarding.html",
        "onboarding",
        tasks=pager["rows"], pager=pager,
        applications=[current] if current else [], open_titles=open_titles, arrival_reference=arrival_reference,
    )


@app.get("/notifications")
def notifications_page(request: Request, before_id: int | None = None, status: NotificationStatus | Literal[""] = "",
                       session: Session = Depends(get_db)):
    query = select(Notification, ExamDispatch, _notification_needs_retry()).outerjoin(ExamDispatch,
        (Notification.target_type == "exam_dispatch") & (Notification.target_id == ExamDispatch.id))
    if status:
        query = query.where(Notification.status == status)
    if before_id is not None:
        anchor = session.get(Notification, before_id)
        if anchor is None:
            raise HTTPException(404, "未找到通知记录")
        query = query.where(tuple_(Notification.created_at, Notification.id) <= (anchor.created_at, anchor.id))
    notifications = session.execute(query.order_by(Notification.created_at.desc(), Notification.id.desc()).limit(201)).all()
    exports = session.scalars(
        select(ExportRun).order_by(desc(ExportRun.created_at)).limit(20)
    ).all()
    return _render(
        request,
        session,
        "notifications.html",
        "notifications",
        notifications=notifications[:200], before_id=before_id, selected_status=status,
        older_id=notifications[200][0].id if len(notifications) > 200 else None,
        exports=exports,
        smtp_sender=smtp_settings(request.state.current_user["id"])["SMTP_FROM"],
    )


def _followup_paused(task, archived):
    return (archived and task.target_type == "application" and task.rule_code in REVIEW_RULES
            and task.status in (FollowUpStatus.OPEN, FollowUpStatus.RESOLVED) and task.resolved_at is None)


def _followup_query(request, archived):
    recruitment_type = _recruitment_type(request)
    is_archived = func.coalesce(Candidate.archived, False)
    query = (select(FollowUpTask, is_archived.label("archived"),
                    func.coalesce(User.username, FollowUpTask.owner).label("owner"),
                    func.coalesce(OnboardingTask.title, FollowUpTask.reason).label("reason"))
             .select_from(FollowUpTask).outerjoin(Application, Application.id == followup_application_id())
             .outerjoin(OnboardingTask, (FollowUpTask.target_type == "onboarding")
                        & (OnboardingTask.id == FollowUpTask.target_id) & (OnboardingTask.application_id == Application.id))
             .outerjoin(User, User.id == Application.owner_user_id)
             .outerjoin(Application.candidate))
    if recruitment_type != "all":
        query = query.where(Application.id.in_(_application_ids(recruitment_type)))
    return query if archived is None else query.where(is_archived == archived)


def _followup_action(row):
    task = row.FollowUpTask
    scope = f"recruitment_type={row.recruitment_type}"
    if task.target_type == "interview" or (task.rule_code.startswith("interview_") and row.interview_id):
        ident = task.target_id if task.target_type == "interview" else row.interview_id
        label = "填写反馈" if task.rule_code == "interview_feedback_pending" else "查看预约"
        return label, f"/interviews?{scope}&interview_id={ident}#interview-{ident}"
    if task.target_type == "offer" or (task.rule_code.startswith("offer_") and row.offer_id):
        ident = task.target_id if task.target_type == "offer" else row.offer_id
        return "查看 Offer", f"/offers?{scope}&offer_id={ident}"
    if task.target_type == "onboarding" or task.rule_code.startswith("onboarding_"):
        if task.target_type == "onboarding":
            scope += f"&task_id={task.target_id}"
        return "办理入职", f"/onboarding?{scope}&application_id={row.application_id}#onboarding-{row.application_id}"
    if task.rule_code == "exam_pending":
        return "办理考试", f"/exams?{scope}&application_id={row.application_id}"
    return "处理投递", f"/candidates/{row.candidate_id}?application_id={row.application_id}#application-{row.application_id}"


@app.get("/follow-ups")
def followups_page(request: Request, session: Session = Depends(get_db)):
    query = _followup_query(request, None).outerjoin(Application.job).add_columns(
        Application.id.label("application_id"), Candidate.id.label("candidate_id"), Candidate.name,
        Job.title, Job.recruitment_type,
        latest_interview_id().label("interview_id"),
        latest_application_record_id(Offer, Offer.created_at.desc(), Offer.id.desc()).label("offer_id"))
    rows = session.execute(query.order_by(FollowUpTask.status, FollowUpTask.due_at)).all()
    return _render(request, session, "follow_ups.html", "follow_ups", tasks=rows,
                   followup_paused=_followup_paused, followup_action=_followup_action)


def _audit_page(session: Session, filters: AuditListParams):
    query = select(AuditLog)
    if keyword := filters.q.strip():
        query = query.where(or_(*(column.icontains(keyword, autoescape=True)
                                  for column in (AuditLog.actor, AuditLog.action, AuditLog.entity_type))))
    if actor := filters.actor.strip():
        query = query.where(AuditLog.actor.icontains(actor, autoescape=True))
    if filters.action:
        query = query.where(AuditLog.action == filters.action)
    if filters.entity_id:
        query = query.where(AuditLog.entity_id == filters.entity_id)
    beijing = ZoneInfo("Asia/Shanghai")
    if filters.date_from and filters.date_from > datetime.min.date():
        start = datetime.combine(filters.date_from, datetime.min.time(), beijing)
        query = query.where(AuditLog.created_at >= sqlite_timestamp(start.astimezone(timezone.utc)))
    if filters.date_to:
        end = datetime.combine(filters.date_to, datetime.max.time(), beijing)
        query = query.where(AuditLog.created_at <= end.astimezone(timezone.utc))
    return _queue_page(session, query.order_by(AuditLog.created_at.desc(), AuditLog.id.desc()), filters)


@app.get("/audit")
def audit_page(request: Request, filters: Annotated[AuditListParams, Query()], session: Session = Depends(get_db)):
    _set_web_limit(request, filters)
    pager = _audit_page(session, filters)
    actors = session.scalars(select(AuditLog.actor).distinct().order_by(AuditLog.actor)).all()
    actions = session.scalars(select(AuditLog.action).distinct().order_by(AuditLog.action)).all()
    return _render(request, session, "audit.html", "audit", logs=pager["rows"], pager=pager, actors=actors, actions=actions)


@app.get("/settings")
def settings_page(request: Request, session: Session = Depends(get_db)):
    return _render(
        request,
        session,
        "settings.html",
        "settings",
        settings=public_llm_settings(),
        integrations=public_integration_settings(request.state.current_user["id"]),
    )


@app.post("/settings")
def save_settings_page(
    request: Request,
    provider: str = Form(...),
    base_url: str = Form(""),
    model: str = Form(""),
    api_key: str = Form(""),
    csrf_token: str = Form(""),
    session: Session = Depends(get_db),
):
    _ensure_csrf_form(request, csrf_token)
    _save_settings(provider, base_url, model, api_key, session)
    return RedirectResponse("/settings?saved=1", status_code=303)


@app.post("/settings/llm/clear")
def clear_llm_settings_page(
    request: Request,
    csrf_token: str = Form(""),
    session: Session = Depends(get_db),
):
    _ensure_csrf_form(request, csrf_token)
    _clear_llm_settings(session)
    return RedirectResponse("/settings?api_key_cleared=1#model", status_code=303)


@app.post("/settings/wecom")
def save_wecom_settings_page(
    request: Request,
    webhook_url: str = Form(""),
    csrf_token: str = Form(""),
    session: Session = Depends(get_db),
):
    _ensure_csrf_form(request, csrf_token)
    save_app_setting("WECOM_WEBHOOK_URL", webhook_url.strip())
    write_audit_log(
        session,
        actor="本地管理员",
        action="settings.wecom_updated",
        entity_type="settings",
        after_data={"wecom_webhook_configured": bool(webhook_url.strip())},
    )
    session.commit()
    return RedirectResponse("/settings?section=wecom&wecom_saved=1", status_code=303)


@app.post("/api/settings/smtp")
def save_smtp_settings_api(
    request: Request,
    smtp_host: str = Form(""),
    smtp_port: int = Form(..., ge=1, le=65535),
    smtp_ssl: bool = Form(...),
    smtp_username: str = Form(""),
    smtp_password: str = Form(""),
    smtp_from: str = Form(""),
    session: Session = Depends(get_db),
) -> dict[str, Any]:
    try:
        save_smtp_settings(
            user_id=request.state.current_user["id"], host=smtp_host, port=smtp_port, use_ssl=smtp_ssl,
            username=smtp_username, password=smtp_password, from_address=smtp_from,
        )
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    write_audit_log(
        session, actor="HR", action="settings.smtp_updated", entity_type="user", entity_id=request.state.current_user["id"],
        after_data={"smtp_configured": bool(smtp_host.strip()), "smtp_password_configured": bool(smtp_settings(request.state.current_user["id"])["SMTP_PASSWORD"])},
    )
    session.commit()
    return {"ok": True, "message": "我的邮箱配置已保存，尚未验证连接或收件。", "redirect": "/settings?section=mail&smtp_saved=1#mail"}


@app.post("/api/settings/smtp/reset")
def reset_smtp_settings_api(request: Request, session: Session = Depends(get_db)) -> dict[str, Any]:
    user_id = request.state.current_user["id"]
    user_smtp_file(user_id).unlink(missing_ok=True)
    write_audit_log(session, actor="HR", action="settings.smtp_reset", entity_type="user", entity_id=user_id,
                    after_data={"smtp_source": "default"})
    session.commit()
    return {"ok": True, "message": "已清除我的邮箱配置，后续使用部署默认配置。", "redirect": "/settings?section=mail"}


@app.get("/api/settings/llm")
def get_llm_settings_api() -> dict[str, Any]:
    return public_llm_settings()


@app.post("/api/settings/llm")
def save_llm_settings_api(
    provider: str = Form(...),
    base_url: str = Form(""),
    model: str = Form(""),
    api_key: str = Form(""),
    session: Session = Depends(get_db),
) -> dict[str, Any]:
    return _save_settings(provider, base_url, model, api_key, session)


@app.post("/api/settings/llm/clear")
def clear_llm_settings_api(session: Session = Depends(get_db)) -> dict[str, Any]:
    settings = _clear_llm_settings(session)
    return {"ok": True, "message": "API Key 已清空，在线评估已停用", **settings}


@app.post("/api/settings/llm/clear-key")
def clear_llm_settings_key_api(session: Session = Depends(get_db)) -> dict[str, Any]:
    return clear_llm_settings_api(session)


def _clear_llm_settings(session: Session) -> dict[str, Any]:
    clear_llm_api_key()
    write_audit_log(
        session,
        actor="本地管理员",
        action="settings.llm_api_key_cleared",
        entity_type="settings",
        after_data={"provider": "disabled", "api_key_configured": False},
    )
    session.commit()
    return public_llm_settings()


def _save_settings(
    provider: str,
    base_url: str,
    model: str,
    api_key: str,
    session: Session,
) -> dict[str, Any]:
    normalized_provider = provider.strip().lower()
    if normalized_provider not in {"disabled", "openai_compatible", "openai-compatible", "openai", "compatible"}:
        raise HTTPException(422, "不支持的模型提供方")
    save_llm_settings(
        provider=normalized_provider,
        base_url=base_url.strip(),
        model=model.strip(),
        api_key=api_key.strip() or None,
    )
    write_audit_log(
        session,
        actor="本地管理员",
        action="settings.llm_updated",
        entity_type="settings",
        after_data={
            "provider": normalized_provider,
            "base_url": base_url.strip(),
            "model": model.strip(),
            "api_key_configured": public_llm_settings()["api_key_configured"],
        },
    )
    session.commit()
    return public_llm_settings()


@app.post("/api/import/files")
async def upload_import_files(
    request: Request,
    files: list[UploadFile] = File(...),
    job_id: int | None = Form(None),
    recruitment_type: str | None = Form(None),
    job_title: str = Form(""),
    jd_text: str = Form(""),
    channel: str = Form("本地上传"),
    owner: str = Form("HR"),
    session: Session = Depends(get_db),
) -> dict[str, Any]:
    if job_id is None and recruitment_type not in {"autumn", "internship"}:
        raise HTTPException(422, "新建岗位必须选择秋招或实习")
    new_job_source_id = f"local-batch-{secrets.token_hex(16)}" if job_id is None else None
    tasks, errors = [], []
    for file in files:
        stored = None
        try:
            stored = store_upload_bytes(
                original_filename=file.filename or "resume.txt",
                content=await file.read(int(get_setting("MAX_UPLOAD_BYTES", str(10 * 1024 * 1024))) + 1),
                content_type=file.content_type,
            )
            task = create_file_import_task(
                session, uploads=[stored], operator_id=request.session.get("user_id"),
                job_title=job_title, jd_text=jd_text, channel=channel, owner=owner, job_id=job_id,
                recruitment_type=recruitment_type or "autumn",
                new_job_source_id=new_job_source_id,
            )
            session.commit()
            tasks.append(serialize_import_task(task))
        except (ValueError, OSError) as exc:
            session.rollback()
            if stored:
                stored.file_path.unlink(missing_ok=True)
            errors.append({"filename": file.filename, "error": str(exc)})
        finally:
            await file.close()
    if not tasks:
        return JSONResponse({"ok": False, "tasks": [], "errors": errors, "detail": "没有文件成功上传"}, status_code=422)
    return {"ok": not errors, "message": f"已创建 {len(tasks)} 个独立任务，失败 {len(errors)} 个", "tasks": tasks, "errors": errors, "task": tasks[0]}


@app.get("/api/import/tasks")
def list_import_tasks(page: int = Query(1, ge=1, le=2_147_483_647), session: Session = Depends(get_db)) -> list[dict[str, Any]]:
    return import_task_rows(session, offset=(page - 1) * 50)


@app.get("/api/import/tasks/{task_id}")
def get_import_task(task_id: int, session: Session = Depends(get_db)) -> dict[str, Any]:
    task = session.get(ImportTask, task_id)
    if task is None:
        raise HTTPException(404, "导入任务不存在")
    payload, = current_import_previews(session, [task])
    if task.confirmed_application_id:
        payload["candidate_id"] = session.scalar(select(Application.candidate_id).where(Application.id == task.confirmed_application_id))
        payload["evaluation_attempt"] = _attempt_summary(import_evaluation_attempt(session, task))
    return payload


@app.post("/api/import/tasks/{task_id}/parse")
def parse_import_task_api(
    task_id: int, session: Session = Depends(get_db)
) -> dict[str, Any]:
    try:
        task = parse_import_task(session, task_id)
        session.commit()
        return {
            "ok": task.error_message is None,
            "message": task.error_message or "解析完成，请核对预览后确认入库。",
            "task": serialize_import_task(task),
        }
    except ValueError as exc:
        session.rollback()
        raise HTTPException(422, str(exc)) from exc


@app.post("/api/import/tasks/{task_id}/purge")
def purge_legacy_import(task_id: int, confirm: str = Form(""), session: Session = Depends(get_db)):
    if confirm != "DELETE":
        raise HTTPException(422, "请输入 DELETE 确认清除导入任务")
    try:
        task = lock_record(session, ImportTask, task_id)
        filenames = purge_orphan_import(session, task)
    except ValueError as exc:
        session.rollback()
        raise HTTPException(409, str(exc)) from exc
    return _purge_response(session, filenames, "/import")


@app.post("/api/import/tasks/{task_id}/supplement")
async def supplement_import_api(task_id: int, request: Request, session: Session = Depends(get_db)):
    form = dict(await request.form())
    try:
        version = int(form.pop("version"))
        task, review_required = supplement_import_task(session, task_id, form, version=version)
        session.commit()
        return {"ok": True, "task": serialize_import_task(task), "review_required": review_required,
                "message": "预览已保存，请核对并确认入库"}
    except (KeyError, ValueError) as exc:
        session.rollback()
        raise HTTPException(409, str(exc)) from exc


@app.post("/api/import/tasks/{task_id}/confirm")
def confirm_import_task_api(
    task_id: int,
    start_evaluation: bool = Form(False),
    restore_archived: bool = Form(False),
    version: int | None = Form(None),
    session: Session = Depends(get_db),
) -> dict[str, Any]:
    try:
        application = confirm_import_task(
            session,
            task_id,
            start_evaluation=start_evaluation,
            restore_archived=restore_archived,
            version=version,
        )
        notice = other_owner_notice(session, application.candidate.name, application.candidate.phone)
        if application.candidate.archived:
            notice += "档案已归档，请在候选人详情的「数据管理」中取消归档后继续。"
        # confirm_import_task 已锁定本任务。首次评估与入库记录一起提交，重复确认只读取原尝试。
        task = session.get(ImportTask, task_id)
        summary = task.summary_json or {}
        evaluation_result, evaluation_error = None, summary.get("evaluation_skipped")
        if (start_evaluation and summary.get("evaluation_requested")
                and not summary.get("evaluation_attempt_id") and not evaluation_error):
            try:
                evaluation_result = evaluate_application_record(session, application, import_task=task)
            except EvaluationInProgress:
                # 同岗的另一份简历正在评分。本次仅入库，重放确认不能稍后悄悄开始评分。
                evaluation_error = "入库时该投递已有其他评估，未重复调用模型。请核对最新资料后手动重评。"
                task.summary_json = {**summary, "evaluation_skipped": evaluation_error}
            except ValueError as exc:
                evaluation_error = str(exc)
        attempt = import_evaluation_attempt(session, task)
        if attempt and attempt.error:
            evaluation_error = attempt.error
        if attempt and attempt.evaluation_id and not evaluation_result:
            evaluation = session.get(Evaluation, attempt.evaluation_id)
            evaluation_result = evaluation_summary(evaluation, attempt, summary["evaluation_provider"])
        session.commit()
        if attempt and attempt.status == "running":
            notice += "正在进行 AI 评估，请稍后刷新查看结果。"
        elif evaluation_result:
            notice += "AI 评估已完成，可查看评估记录。"
        return {
            "ok": True,
            "message": (summary.get("import_receipt") or "已确认入库。") + notice + (evaluation_error or ""),
            "candidate_id": application.candidate_id,
            "application_id": application.id,
            "evaluation_attempt": _attempt_summary(attempt),
            "evaluation": evaluation_result,
            "evaluation_error": evaluation_error,
            "candidate_url": f"/candidates/{application.candidate_id}?application_id={application.id}",
        }
    except ValueError as exc:
        session.rollback()
        raise HTTPException(422, str(exc)) from exc


@app.post("/api/import/tasks/{task_id}/reject")
def reject_import_task_api(
    task_id: int, session: Session = Depends(get_db)
) -> dict[str, Any]:
    try:
        task = reject_import_task(session, task_id)
        session.commit()
        return {
            "ok": True,
            "message": "导入任务已废弃，不会写入候选人库。",
            "task": serialize_import_task(task),
        }
    except ValueError as exc:
        session.rollback()
        raise HTTPException(422, str(exc)) from exc


@app.get("/api/candidates")
def candidates_api(request: Request, response: Response, filters: Annotated[CandidateListParams, Query()],
                   session: Session = Depends(get_db)) -> list[dict[str, Any]]:
    pager = _candidate_page(session, _recruitment_type(request), filters)
    response.headers["X-Total-Count"] = str(pager["total"])
    return pager["rows"]


@app.get("/api/candidates/{candidate_id}")
def candidate_api(candidate_id: int, application_id: int | None = None, session: Session = Depends(get_db)) -> dict[str, Any]:
    candidate = session.get(Candidate, candidate_id)
    if candidate is None:
        raise HTTPException(404, "候选人不存在")
    selected = next((a for a in candidate.applications if application_id is None or a.id == application_id), None)
    if application_id is not None and selected is None:
        raise HTTPException(404, "投递记录不存在")
    structured, dedup_status = current_candidate_profile(candidate, application_resume(selected))
    return {
        "id": candidate.id,
        "name": candidate.name,
        "phone": candidate.phone,
        "email": candidate.email,
        "dedup_status": dedup_status.value,
        "structured_data": structured,
        "applications": _candidate_rows(session, candidate),
    }


@app.post("/api/applications/{application_id}/parse")
def parse_application(
    application_id: int, session: Session = Depends(get_db)
) -> dict[str, Any]:
    application = session.get(Application, application_id)
    if application is None:
        raise HTTPException(404, "投递记录不存在")
    source = application.source
    raw_chat = "\n".join(
        str(item.get("content", "")) for item in (source.raw_chat or [])
    ) if source else ""
    # 已确认资料仅重新展示；解析不能覆盖人工事实或倒退招聘阶段。
    structured, _ = current_candidate_profile(application.candidate, application_resume(application))
    if not structured:
        structured = build_rule_parse(source.raw_resume if source else "", job_title=application.job.title, jd_text=application.job_version.jd_raw)
        application.candidate.structured_data = structured
    write_audit_log(
        session,
        actor="解析Agent",
        action="application.parsed",
        entity_type="application",
        entity_id=application.id,
        details={"provider": structured.get("ai_meta", {}).get("provider")},
    )
    session.commit()
    return {"ok": True, "application_id": application.id, "structured": structured}


@app.post("/api/applications/{application_id}/evaluate")
def evaluate_application(
    application_id: int, session: Session = Depends(get_db)
) -> dict[str, Any]:
    application = session.get(Application, application_id)
    if application is None:
        raise HTTPException(404, "投递记录不存在")
    try:
        evaluation = evaluate_application_record(session, application)
    except ScoringInputError as exc:
        raise HTTPException(422, str(exc)) from exc
    except EvaluationInProgress as exc:
        raise HTTPException(409, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(502, str(exc)) from exc
    session.commit()
    return {
        "ok": True,
        "application_id": application.id,
        **evaluation,
    }


@app.post("/api/applications/{application_id}/decision")
def decide_application(
    application_id: int,
    status: str = Form(...),
    reason: str = Form(""),
    manual: bool = Form(False),
    session: Session = Depends(get_db),
) -> dict[str, Any]:
    try:
        if status not in {"assessment_pending", "interview_pending", "on_hold", "rejected"}:
            raise ValueError("请通过当前阶段的专用操作推进，不能跳过测评、笔试或入职确认")
        current = lock_record(session, Application, application_id)
        if manual:
            if not session.scalar(_manual_screening_ids().where(Application.id == current.id)):
                raise ValueError("仅已确认入库且尚未初筛的投递可直接人工初筛，请刷新查看当前阶段")
            if not reason.strip():
                raise ValueError("请填写人工初筛依据")
            reason = f"人工初筛：{reason.strip()}"
            transition_application(session, current.id, ApplicationStatus.EVALUATION_REVIEW,
                                   actor="HR", is_human_action=True, reason=reason)
        if current.status not in {ApplicationStatus.EVALUATION_REVIEW, ApplicationStatus.ON_HOLD}:
            raise ValueError("通用初筛决定仅用于评估审核或暂缓阶段，请使用当前阶段的专用操作")
        if status in {"assessment_pending", "interview_pending"}:
            expected = "interview_pending" if current.job.recruitment_type == "internship" else "assessment_pending"
            if status != expected:
                raise ValueError("请按岗位招聘类型推进初筛：实习进入面试，秋招进入测评")
            application = exams.advance_screening(session, application_id, reason=reason or "HR 人工确认初筛通过")
        else:
            application = transition_application(
                session, application_id, ApplicationStatus(status), actor="本地管理员",
                is_human_action=True, reason=reason or "HR 人工决定",
            )
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except (ValueError, HumanActionRequired) as exc:
        raise HTTPException(409, str(exc)) from exc
    session.commit()
    return {"ok": True, "status": application.status.value,
            "redirect": f"/candidates/{application.candidate_id}?application_id={application.id}#application-{application.id}"}


@app.post("/api/applications/{application_id}/schedule")
def schedule_application(
    application_id: int,
    request: Request,
    meeting_mode: str = Form(""),
    interviewer: str = Form(""),
    location: str = Form(""),
    booking_token: str = Form(""),
    session: Session = Depends(get_db),
) -> dict[str, Any]:
    try:
        application = lock_record(session, Application, application_id)
    except ValueError as exc:
        raise HTTPException(404, str(exc)) from exc
    if application.status in {ApplicationStatus.INTERVIEW_PENDING, ApplicationStatus.NEXT_ROUND}:
        transition_application(
            session,
            application.id,
            ApplicationStatus.SCHEDULING,
            actor="排期Agent",
        )
    if application.status != ApplicationStatus.SCHEDULING:
        raise HTTPException(409, "当前状态不允许排期，请先由 HR 选择进入面试")
    if any(i.meeting_status in meetings.PENDING for i in application.interviews):
        raise HTTPException(409, "建会结果待核实，已保留所选时段；请先处理已有建会记录")

    interview = max(
        (
            item
            for item in application.interviews
            if item.status in {InterviewStatus.DRAFT, InterviewStatus.INVITED}
            and item.confirmed_start_at is None
        ),
        key=lambda item: item.created_at,
        default=None,
    )
    # 无参数的检查或过期重签沿用原安排，修改已有安排必须带当前凭证。
    if booking_token or (interview and (meeting_mode or interviewer or location)):
        if not interview or interview.booking_token != booking_token:
            raise HTTPException(409, "预约安排已变化，请刷新后再修改")
    is_new = interview is None
    if is_new:
        if not interviewer.strip():
            raise HTTPException(409, "首次排期请填写面试官")
        token = create_booking_token(
            {"application_id": application.id},
            SESSION_SECRET,
        )
        last = max(application.interviews, key=lambda i: i.booking_number, default=None)
        round_number = last.round if last else 1
        if last and (last.feedback or {}).get("next_action") == "next_round":
            round_number += 1
        interview, _ = create_interview(
            session,
            application.id,
            InterviewCreate(
                round=round_number,
                booking_number=last.booking_number + 1 if last else 1,
                booking_token=token,
                booking_token_expires_at=datetime.now(timezone.utc) + timedelta(hours=48),
            ),
            actor="排期Agent",
        )
    elif interview.meeting_status == "real_failed":
        write_audit_log(session, actor="HR", action="interview.meeting_replanned", entity_type="interview", entity_id=interview.id)
        interview.meeting_status, interview.meeting_request = None, None
    try:
        changed = meetings.configure_interview(session, interview, meeting_mode, location, interviewer)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    if not is_new:
        token = interview.booking_token
        if changed or not _valid_booking_link(interview, datetime.now(timezone.utc)):
            token = create_booking_token(
                {"application_id": application.id},
                SESSION_SECRET,
            )
            interview.booking_token = token
            interview.booking_token_expires_at = datetime.now(timezone.utc) + timedelta(hours=48)
            for old_slot in interview.slots:
                old_slot.status = InterviewSlotStatus.RELEASED
            write_audit_log(session, actor="HR", action="interview.booking_reissued", entity_type="interview", entity_id=interview.id)
    busy = meetings.occupied_intervals(session, interview)
    # 其他候选人可能已占用旧时段；检查时段时按最新忙闲重新生成。
    for old_slot in interview.slots:
        if old_slot.status == InterviewSlotStatus.AVAILABLE:
            old_slot.status = InterviewSlotStatus.RELEASED
    now = datetime.now(timezone.utc)
    slots = generate_candidate_slots(
        now + timedelta(hours=12),
        now + timedelta(days=7),
        busy,
        limit=5,
        minimum_notice_minutes=60,
    )
    for slot in slots:
        saved_slot, _ = add_interview_slot(
            session,
            interview.id,
            InterviewSlotCreate(
                start_at=slot["start_at"], end_at=slot["end_at"]
            ),
            actor="排期Agent",
        )
        if saved_slot.status == InterviewSlotStatus.RELEASED:
            saved_slot.status = InterviewSlotStatus.AVAILABLE
    interview.status = InterviewStatus.INVITED
    try:
        booking_url = public_url(f"/schedule/{token}")
    except ValueError as exc:
        session.rollback()
        raise HTTPException(409, str(exc)) from exc
    session.commit()
    session.expire(interview, ["slots"])
    return {
        "ok": True,
        "interview_id": interview.id,
        "booking_url": booking_url,
        "redirect": f"/interviews?recruitment_type={application.job.recruitment_type}#interview-{interview.id}",
        "slots": [
            {
                "id": item.id,
                "start_at": item.start_at.isoformat(),
                "end_at": item.end_at.isoformat(),
            }
            for item in interview.slots if item.status == InterviewSlotStatus.AVAILABLE
        ],
    }


@app.post("/api/interviews/{interview_id}/feedback")
def submit_interview_feedback_api(
    interview_id: int,
    result: str = Form(...),
    comment: str = Form(""),
    next_action: str = Form(...),
    actual_end_at: datetime | Literal[""] = Form(""),
    actual_reason: str = Form("", max_length=300),
    actual_confirmed: bool = Form(False),
    session: Session = Depends(get_db),
) -> dict[str, Any]:
    try:
        payload = submit_interview_feedback(
            session,
            interview_id,
            result=result,
            comment=comment,
            next_action=next_action,
            actual_end_at=actual_end_at or None,
            actual_reason=actual_reason,
            actual_confirmed=actual_confirmed,
        )
        if payload.get("offer_id"):
            payload["redirect"] = f"/offers?offer_id={payload['offer_id']}"
        session.commit()
        return {"ok": True, **payload}
    except ValueError as exc:
        session.rollback()
        raise HTTPException(422, str(exc)) from exc


@app.post("/api/interviews/{interview_id}/meeting/retry")
def retry_interview_meeting(interview_id: int, session: Session = Depends(get_db)):
    try:
        interview = lock_record(session, Interview, interview_id)
        if interview.meeting_status != "real_failed" or not interview.meeting_request:
            raise ValueError("只有明确失败的建会记录可以重试；未知结果请先查询核实")
        slot = session.get(InterviewSlot, interview.meeting_request["slot_id"])
        if slot is None:
            raise ValueError("原预约时段不存在，请重新安排")
        meetings.create_real_booking(session, interview, slot, retry=True)
    except MeetingError as exc:
        raise HTTPException(503, str(exc)) from None
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from None
    return {"ok": True, "redirect": f"/interviews#interview-{interview_id}"}


@app.post("/api/interviews/{interview_id}/meeting/reconcile")
def reconcile_interview_meeting(interview_id: int, meeting_code: str = Form(""), session: Session = Depends(get_db)):
    try:
        meetings.reconcile_booking(session, interview_id, meeting_code=meeting_code)
    except MeetingError as exc:
        raise HTTPException(503, str(exc)) from None
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from None
    return {"ok": True, "redirect": f"/interviews#interview-{interview_id}"}


@app.post("/api/interviews/{interview_id}/meeting/change")
def change_interview_meeting(interview_id: int, action: str = Form(...), revision: str = Form(...),
                             reason: str = Form(..., max_length=300), start_at: datetime | None = Form(None),
                             end_at: datetime | None = Form(None), no_show_confirmed: bool = Form(False),
                             session: Session = Depends(get_db)):
    try:
        interview = meetings.change_booking(session, interview_id, action=action, revision=revision,
                                            reason=reason, start_at=start_at, end_at=end_at,
                                            no_show_confirmed=no_show_confirmed)
    except MeetingError as exc:
        raise HTTPException(503, str(exc)) from None
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from None
    # 另一标签页可能已经切换招聘类型，提交后仍应看到刚处理的预约。
    kind = interview.application.job.recruitment_type
    return {"ok": True, "redirect": f"/interviews?recruitment_type={kind}#interview-{interview_id}"}


@app.post("/api/interviews/{interview_id}/send-invite")
def send_interview_invite_api(
    interview_id: int,
    recipient: str = Form(""),
    booking_token: str = Form(""),
    session: Session = Depends(get_db),
) -> dict[str, Any]:
    try:
        interview = lock_record(session, Interview, interview_id)
    except ValueError as exc:
        raise HTTPException(404, "面试记录不存在") from exc
    if not interview.booking_token:
        raise HTTPException(409, "当前面试没有可发送的预约链接")
    if interview.meeting_status in meetings.PENDING or interview.meeting_status == "real_failed":
        raise HTTPException(409, "候选人已选择时段，请先处理已有建会记录")
    if (interview.status not in {InterviewStatus.DRAFT, InterviewStatus.INVITED}
            or interview.application.status != ApplicationStatus.SCHEDULING
            or not _valid_booking_link(interview, datetime.now(timezone.utc))):
        raise HTTPException(409, "预约已确认或链接已过期，请在原轮次重新生成时段")
    candidate = interview.application.candidate
    if not candidate.email:
        raise HTTPException(422, "候选人邮箱缺失，请先在候选人详情补充邮箱")
    token = interview.booking_token
    if recipient != candidate.email or booking_token != token:
        raise HTTPException(409, "请刷新页面，重新确认收件人和预约安排后再发送")
    if not meetings.available_slots(session, interview):
        raise HTTPException(409, "暂无可用时段，请重新生成时段后再发送预约邮件")
    mail = select(Notification).where(
        Notification.target_type == "interview", Notification.target_id == interview.id,
        Notification.channel == "email", Notification.status != NotificationStatus.MOCKED,
    )
    try:
        booking_url = public_url(f"/schedule/{token}")
        booking = interview.meeting_request or {}
        if booking.get("mode") == "onsite":
            instructions = f"面试地点：{booking['location']}。"
        else:
            TencentMeetingAdapter()  # 在发出预约链接前校验建会配置。
            instructions = "确认后请按预约结果页显示的会议信息参加面试。"
        subject = f"{interview.application.job.title} 面试时间确认"
        content = (
            f"{candidate.name or '同学'}，你好。\n\n"
            f"请打开以下链接选择一个面试时间。{instructions}\n\n"
            f"{booking_url}\n\n"
            "如时间不合适，请联系招聘负责人。"
        )
        template = "interview_invite_" + token[-24:]
        previous = session.scalar(mail.where(Notification.template == template).order_by(Notification.id.desc()).limit(1))
        # 兼容升级前已更正邮箱、旧链接仍在使用的邀请，不能重放旧邮件。
        if previous and (previous.recipient, previous.subject, previous.content) != (recipient, subject, content):
            meetings.replace_invitation(session, interview)
            session.commit()
            raise HTTPException(409, "旧预约链接已作废，请刷新后重新确认收件人和预约安排")
        unsettled = mail.where(Notification.status.in_([NotificationStatus.SENDING, NotificationStatus.UNKNOWN]))
        if session.scalar(select(unsettled.exists())):
            raise HTTPException(409, "本次面试仍有邮件发送中或结果未知，请先在通知中心核实")
        result = previous if previous and previous.status == NotificationStatus.SENT else send_email_notification(
            session, recipient=recipient, subject=subject, content=content,
            target_type="interview", target_id=interview.id, template=template,
        )
        # 发信会提交事务。登记群通知和审计前，再次核对面试及预约链接。
        if lock_record(session, Interview, interview_id).booking_token != token:
            raise ValueError("预约链接已变更，请先在通知中心核对发送结果，再刷新页面")
    except ValueError as exc:
        session.rollback()
        raise HTTPException(409, str(exc)) from exc
    sent = result.status == NotificationStatus.SENT
    # 邮件可能已落库，但进程在登记审计和群提醒前中断。旧审计只记了链接。
    mail_id = AuditLog.after_data["notification_id"].as_integer()
    receipt = select(AuditLog.id).filter_by(
        action="interview.invite_sent", entity_type="interview", entity_id=interview.id,
    ).where((mail_id == result.id) | (mail_id.is_(None) & (AuditLog.after_data["booking_url"].as_string() == booking_url)))
    if not sent or session.scalar(receipt) is None:
        write_audit_log(session, actor="排期Agent", action="interview.invite_sent" if sent else "interview.invite_attempted",
                        entity_type="interview", entity_id=interview.id,
                        after_data={"email": _mask_email(result.recipient), "notification_id": result.id,
                                    "notification_status": result.status.value, "booking_url": booking_url})
    if sent:
        notify_internal(
            session,
            title="面试预约链接已生成",
            content=f"{candidate.name or '候选人'} 的预约链接已发送：{booking_url}",
            target_type="interview",
            target_id=interview.id,
            dedupe_template=f"interview_invite_{result.id}",
        )
    session.commit()
    return {
        **notification_result(result, reused=result is previous),
        "booking_url": booking_url,
    }


@app.post("/api/applications/{application_id}/offer")
def create_offer_api(
    application_id: int, session: Session = Depends(get_db)
) -> dict[str, Any]:
    try:
        application = session.get(Application, application_id)
        if application is None:
            raise ValueError("投递记录不存在")
        if application.status == ApplicationStatus.FEEDBACK_PENDING:
            transition_application(
                session,
                application.id,
                ApplicationStatus.OFFER_PENDING,
                actor="本地管理员",
                is_human_action=True,
                reason="HR 手动创建 Offer",
            )
        offer = create_offer(session, application_id)
        session.commit()
        return {"ok": True, "offer_id": offer.id, "status": offer.status.value, "redirect": f"/offers?offer_id={offer.id}"}
    except ValueError as exc:
        session.rollback()
        raise HTTPException(422, str(exc)) from exc


def require_offer_approval(offer_id: int, request: Request, session: Session = Depends(get_db)) -> int:
    user = request.state.current_user
    if not user["can_approve_offers"]:
        raise HTTPException(403, "当前账号没有此操作权限")
    # 与审批写入共用事务。指定主管后，即使经办人另有审批权也不能自批。
    owners = select(User.id).where(User.is_active,
        func.coalesce(User.offer_approver_id, User.id) == _active_reviewer_id(user["id"]))
    owner_id = session.connection().scalar(update(Offer).where(
        Offer.id == offer_id, Offer.owner_user_id.in_(owners),
        or_(Offer.owner_user_id == user["id"], (Offer.status == OfferStatus.PENDING_APPROVAL)
            & (Offer.terms["revision"].as_integer() > 0)),
    ).values(updated_at=Offer.updated_at).returning(Offer.owner_user_id))
    if owner_id is None:
        raise HTTPException(403, "当前账号无权审批或该版本已不在待审列表，请刷新后核对")
    return owner_id


@app.post("/api/offers/{offer_id}/approve")
def approve_offer_api(
    offer_id: int,
    reason: str = Form("单级审批通过"),
    version: int = Form(...),
    owner_id: int = Depends(require_offer_approval),
    session: Session = Depends(get_db),
) -> dict[str, Any]:
    try:
        with account_scope(owner_id):
            offer = approve_offer(session, offer_id, reason=reason, version=version)
            session.commit()
        return {"ok": True, "offer_id": offer.id, "status": offer.status.value}
    except ValueError as exc:
        session.rollback()
        raise HTTPException(422, str(exc)) from exc


@app.post("/api/offers/{offer_id}/generate-draft")
def generate_offer_draft_api(
    offer_id: int,
    session: Session = Depends(get_db),
) -> dict[str, Any]:
    offer = session.get(Offer, offer_id)
    if offer is None:
        raise HTTPException(404, "Offer 不存在")
    detail = _offer_detail(session, offer)
    write_audit_log(
        session,
        actor="OfferAgent",
        action="offer.draft_generated",
        entity_type="offer",
        entity_id=offer.id,
        after_data={
            "approval_summary": detail["approval_summary"] if detail else "",
            "pending_terms": detail["pending_terms"] if detail else [],
        },
    )
    session.commit()
    return {
        "ok": True,
        "message": "Offer 草稿和审批摘要已生成，敏感条款仍待 HR 填写",
        "approval_summary": detail["approval_summary"] if detail else "",
        "pending_terms": detail["pending_terms"] if detail else [],
    }


@app.post("/api/offers/{offer_id}/share")
def share_offer(offer_id: int, version: int = Form(...), session: Session = Depends(get_db)):
    try:
        offer = issue_offer_link(session, offer_id, version=version)
        url = public_url(f"/offer/{offer.candidate_token}")
        session.commit()
        return {"ok": True, "offer_url": url, "message": "已生成答复链接，请单独转交给候选人"}
    except ValueError as exc:
        session.rollback()
        raise HTTPException(409, str(exc)) from exc


@app.post("/api/offers/{offer_id}/send")
def send_offer_api(
    offer_id: int, version: int = Form(...), recipient: str = Form(...), session: Session = Depends(get_db)
) -> dict[str, Any]:
    try:
        offer = send_offer(session, offer_id, version=version, recipient=recipient)
        if not offer.candidate_token or offer.terms.get("revision") != version:
            session.rollback()
            raise HTTPException(409, "发信期间原链接已撤销，请在通知中心核实邮件结果并重新审批")
        notification = session.scalar(select(Notification).where(
            Notification.target_type == "offer", Notification.target_id == offer.id, Notification.channel == "email",
            Notification.template == offer_email_template(offer), Notification.recipient == recipient,
            Notification.status != NotificationStatus.MOCKED).order_by(Notification.id.desc()).limit(1))
        if not notification:
            raise ValueError("本版 Offer 已结束，未发送邮件，请刷新后核对")
        session.commit()
        url = public_url(f"/offer/{offer.candidate_token}")
        if notification.status == NotificationStatus.SENT and url not in notification.content:
            raise ValueError("原邮件使用了其他访问地址，未重复发送。请撤销原链接并重新审批后补发")
        return {**notification_result(notification),
                "offer_id": offer.id, "status": offer.status.value, "candidate_email": offer.candidate_email,
                "offer_url": url}
    except ValueError as exc:
        session.rollback()
        raise HTTPException(422, str(exc)) from exc


@app.post("/api/offers/{offer_id}/revoke")
def revoke_sent_offer(offer_id: int, version: int = Form(...), session: Session = Depends(get_db)):
    try:
        offer = lock_record(session, Offer, offer_id)
        if (offer.status != OfferStatus.SENT or offer.application.status != ApplicationStatus.OFFER_SENT
                or offer_expired(offer) or (offer.terms or {}).get("revision") != version):
            raise ValueError("仅能撤销当前版本已发出且等待答复的链接，请刷新后核对")
        revoke_offer_link(session, offer, recipient_changed=False)
        session.commit()
        return {"ok": True, "message": "原链接已撤销，请核对访问地址并重新提交条款审批"}
    except ValueError as exc:
        session.rollback()
        raise HTTPException(409, str(exc)) from exc


@app.get("/api/offers")
def offers_api(request: Request, response: Response, filters: Annotated[OfferListParams, Query()],
               session: Session = Depends(get_db)) -> list[dict[str, Any]]:
    pager = _offer_page(session, _recruitment_type(request), filters)
    response.headers["X-Total-Count"] = str(pager["total"])
    response.headers["X-Pending-Count"] = str(pager["pending"])
    return [
        {
            "id": offer.id,
            "application_id": offer.application_id,
            "status": OfferStatus.EXPIRED.value if offer_expired(offer) else offer.status.value,
            "version": (offer.terms or {}).get("revision", 0),
            "candidate_name": offer.candidate_name,
            "candidate_email": offer.candidate_email,
            "job_title": offer.job_title,
            "recruitment_type": offer.application.job.recruitment_type,
            "sent_at": beijing_time(offer.sent_at).isoformat() if offer.sent_at else None,
            "candidate_token": offer.candidate_token,
            "created_at": beijing_time(offer.created_at).isoformat(),
        }
        for offer in pager["rows"]
    ]


@app.get("/offer/{token}")
def public_offer_page(token: str, request: Request, session: Session = Depends(get_db)):
    offer = session.scalar(select(Offer).where(Offer.candidate_token == token))
    if offer is None or not offer.recipient_matches:
        raise HTTPException(404, "Offer 链接不存在")
    reply_status = offer_reply_status(session, offer)
    if not reply_status and offer.status in {OfferStatus.DRAFT, OfferStatus.PENDING_APPROVAL, OfferStatus.APPROVED}:
        raise HTTPException(404, "Offer 链接已失效，请联系招聘负责人")
    return templates.TemplateResponse(
        request=request,
        name="offer_public.html",
        context={"offer": offer, "token": token, "public_status": (reply_status or offer.status).value,
                 "deadline_passed": offer_deadline_passed(offer),
                 "hire_conflict": reply_status == OfferStatus.SENT and has_hire_conflict(session, offer.application, offer.report_time)},
    )


@app.post("/offer/{token}/respond")
def respond_offer_page(
    token: str,
    accepted: Literal["true", "false"] = Form(...),
    note: str = Form(""),
    session: Session = Depends(get_db),
):
    try:
        offer = respond_offer(
            session,
            token,
            accepted=accepted == "true",
            note=note,
        )
        session.commit()
        return RedirectResponse(
            f"/offer/{token}?responded={offer.status.value}", status_code=303
        )
    except ValueError as exc:
        session.rollback()
        raise HTTPException(422, str(exc)) from exc


@app.post("/api/onboarding/{task_id}/complete")
def complete_onboarding_task_api(
    task_id: int,
    note: str = Form("HR 确认完成"),
    session: Session = Depends(get_db),
) -> dict[str, Any]:
    try:
        task = confirm_onboarding_task(session, task_id, note=note)
        session.commit()
        return {"ok": True, "task_id": task.id, "status": task.status.value}
    except ValueError as exc:
        session.rollback()
        raise HTTPException(422, str(exc)) from exc


@app.get("/api/onboarding")
def onboarding_api(request: Request, response: Response, filters: Annotated[OnboardingListParams, Query()],
                   session: Session = Depends(get_db)) -> list[dict[str, Any]]:
    pager = _onboarding_page(session, _recruitment_type(request), filters)
    response.headers["X-Total-Count"] = str(pager["total"])
    return [
        {
            "id": task.id,
            "offer_id": task.offer_id,
            "application_id": task.offer.application_id if task.offer else None,
            "candidate_name": task.offer.application.candidate.name or "",
            "recruitment_type": task.offer.application.job.recruitment_type,
            "title": task.title,
            "status": task.status.value,
            "due_at": beijing_time(task.due_at).isoformat() if task.due_at else None,
            "completed_at": beijing_time(task.completed_at).isoformat() if task.completed_at else None,
        }
        for task in pager["rows"]
    ]


@app.get("/schedule/{token}")
def booking_page(token: str, request: Request, session: Session = Depends(get_db)):
    try:
        payload = verify_booking_token(
            token, SESSION_SECRET
        )
    except BookingTokenError as exc:
        return templates.TemplateResponse(
            request=request,
            name="booking.html",
            context={"error": str(exc), "slots": [], "token": token},
            status_code=400,
        )
    interview = session.scalar(select(Interview).where(Interview.booking_token == token))
    if interview is None or payload.get("application_id") != interview.application_id:
        return templates.TemplateResponse(request=request, name="booking.html",
            context={"error": "此链接已失效或预约已完成。"}, status_code=404)
    if not interview.booking_token_expires_at or interview.booking_token_expires_at.replace(tzinfo=timezone.utc) <= datetime.now(timezone.utc):
        return templates.TemplateResponse(request=request, name="booking.html",
            context={"error": "预约链接已过期。"}, status_code=410)
    if interview.meeting_status in meetings.PENDING or interview.meeting_status == "real_failed":
        return templates.TemplateResponse(request=request, name="booking_success.html",
            context={"pending": True}, status_code=202)
    return templates.TemplateResponse(
        request=request,
        name="booking.html",
        context={
            "token": token,
            "interview": interview,
            "application": interview.application,
            "slots": meetings.available_slots(session, interview),
        },
    )


@app.post("/schedule/{token}/confirm")
def confirm_booking(
    token: str,
    request: Request,
    slot_id: int = Form(...),
    session: Session = Depends(get_db),
):
    # 先获取 SQLite 写锁，再按候选人、面试官和地点复查时段占用。
    from sqlalchemy import update
    session.execute(update(Interview).where(Interview.id == -1).values(id=Interview.id))
    try:
        verify_booking_token(
            token, SESSION_SECRET
        )
    except BookingTokenError as exc:
        raise HTTPException(400, str(exc)) from exc
    interview = session.scalar(select(Interview).where(Interview.booking_token == token))
    slot = session.get(InterviewSlot, slot_id)
    if interview is None or slot is None or slot.interview_id != interview.id:
        raise HTTPException(404, "预约时段不存在")
    if interview.meeting_status in meetings.PENDING or interview.meeting_status == "real_failed":
        return templates.TemplateResponse(request=request, name="booking_success.html",
            context={"pending": True}, status_code=202)
    if interview.confirmed_start_at or interview.status not in {InterviewStatus.DRAFT, InterviewStatus.INVITED}:
        raise HTTPException(409, "本轮预约已确认，不能覆盖")
    if not interview.booking_token_expires_at or interview.booking_token_expires_at.replace(tzinfo=timezone.utc) <= datetime.now(timezone.utc):
        raise HTTPException(410, "预约链接已过期，请联系 HR 重签")
    if appointment_time(slot.start_at) <= datetime.now(timezone.utc):
        raise HTTPException(409, "预约时段已过期")
    if slot.status != InterviewSlotStatus.AVAILABLE:
        raise HTTPException(409, "该时段已不可用")
    try:
        meetings.create_real_booking(session, interview, slot)
    except MeetingError as exc:
        raise HTTPException(503, str(exc)) from None
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from None
    return templates.TemplateResponse(request=request, name="booking_success.html",
        context={"meeting_url": interview.meeting_url, "interview": interview})


@app.get("/api/follow-ups")
def followups_api(request: Request, archived: bool | None = None, session: Session = Depends(get_db)) -> list[dict[str, Any]]:
    tasks = session.execute(_followup_query(request, archived).order_by(FollowUpTask.due_at))
    return [
        {
            "id": task.id,
            "status": task.status.value,
            "archived": is_archived,
            "paused": _followup_paused(task, is_archived),
            "owner": owner,
            "reason": reason,
            "suggested_action": task.suggested_action,
            "due_at": beijing_time(task.due_at).isoformat() if task.due_at else None,
        }
        for task, is_archived, owner, reason in tasks
    ]


@app.post("/api/follow-ups/{task_id}/resolve")
def resolve_followup(task_id: int, session: Session = Depends(get_db)) -> dict[str, Any]:
    try:
        task = resolve_follow_up(session, task_id, actor="本地管理员")
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    session.commit()
    return {"ok": True, "id": task.id, "status": task.status.value}


def _export_rows(session: Session, recruitment_type: str, filters: CandidateListParams) -> list[dict[str, Any]]:
    ids, _ = _candidate_query(recruitment_type, filters)
    records = []
    for application, evaluation, attempt, interview in session.execute(_applications_query(ids)):
        row = _summary_row(application, evaluation, attempt, interview)
        records.append({
            "candidate_name": row["candidate_name"],
            "job_title": row["job_title"],
            "recruitment_type": row["recruitment_type_label"],
            "status": row["status_label"],
            "total_score": None if row["evaluation_stale"] else row["score"],
            "score_status": "已过期，待重评" if row["evaluation_stale"] else (
                "有效" if row["score"] is not None else "评估中" if row["evaluation_running"] else "未评估"
            ),
            "owner": row["owner"],
            "interview_time": appointment_time(row["interview_time"]) if row["interview_time"] else None,
            "assessment": row["exam_decisions"].get("assessment", {}).get("result", "历史未记录 / 未办理"),
            "written": row["exam_decisions"].get("written", {}).get("result", "历史未记录 / 未办理"),
            "onboarding_state": (application.extra_data or {}).get("onboarding", {}).get("state", ""),
            "actual_date": (application.extra_data or {}).get("onboarding", {}).get("actual_date", ""),
            "updated_at": beijing_time(row["updated_at"]),
        })
    return records


@app.get("/api/exports/recruitment.xlsx")
def export_xlsx_api(request: Request, filters: Annotated[ExportParams, Query()], session: Session = Depends(get_db)) -> Response:
    rows = _export_rows(session, _recruitment_type(request), filters)
    content = export_recruitment_xlsx(rows)
    record_export_run(
        session,
        export_type="xlsx",
        status=ExportRunStatus.SUCCESS,
        file_name="recruitment.xlsx",
        row_count=len(rows),
        message="已生成腾讯文档兼容 XLSX 文件",
    )
    session.commit()
    return Response(
        content=content,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": 'attachment; filename="recruitment.xlsx"'},
    )


@app.get("/api/exports/recruitment.csv")
def export_csv_api(request: Request, filters: Annotated[ExportParams, Query()], session: Session = Depends(get_db)) -> Response:
    rows = _export_rows(session, _recruitment_type(request), filters)
    content = export_recruitment_csv(rows)
    record_export_run(
        session,
        export_type="csv",
        status=ExportRunStatus.SUCCESS,
        file_name="recruitment.csv",
        row_count=len(rows),
        message="已生成腾讯文档兼容 CSV 文件",
    )
    session.commit()
    return Response(
        content=content,
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="recruitment.csv"'},
    )


@app.get("/api/dashboard/summary")
def dashboard_summary(request: Request, session: Session = Depends(get_db)) -> dict[str, Any]:
    result = _dashboard_data(session, _recruitment_type(request))
    result["calendar_html"] = templates.env.get_template("interview_calendar.html").render(
        calendar=_calendar_data(request, session), recruitment_type=_recruitment_type(request),
    )
    return result


@app.get("/api/audit")
def audit_api(response: Response, filters: Annotated[AuditListParams, Query()],
              session: Session = Depends(get_db)) -> list[dict[str, Any]]:
    pager = _audit_page(session, filters)
    response.headers["X-Total-Count"] = str(pager["total"])
    return [
        {
            "id": log.id,
            "actor": log.actor,
            "action": log.action,
            "entity_type": log.entity_type,
            "entity_id": log.entity_id,
            "details": log.details,
            "created_at": beijing_time(log.created_at).isoformat(),
        }
        for log in pager["rows"]
    ]


from pathlib import Path
from fastapi.responses import FileResponse
from app.models import ExamResource, ExamDispatch
from app.services import exams


@app.get("/exams")
def exams_page(request: Request, application_id: int | None = None, resource_id: int | Literal[""] | None = None, session: Session = Depends(get_db)):
    application = _linked_application(request, session, application_id)
    recruitment_type = _recruitment_type(request)
    application_ids = _application_ids(recruitment_type)
    job_scope = True if recruitment_type == "all" else Job.recruitment_type == recruitment_type
    resource_scope = ExamResource.job_id.in_(select(Job.id).where(job_scope))
    resource = session.get(ExamResource, resource_id) if resource_id else None
    if application and recruitment_type != "all" and application.job.recruitment_type != recruitment_type:
        application = None
    if resource and recruitment_type != "all" and resource.job_id not in session.scalars(select(Job.id).where(job_scope)).all():
        resource = None
    preview, preview_error = None, None
    if application and resource:
        try:
            preview = exams.preview_dispatch(application, resource)
        except ValueError as exc:
            preview_error = str(exc)
    decision_kind = next((kind for kind, (_, stage, _) in exams.KINDS.items() if application and application.status == stage), None)
    decision_dispatch = (exams.delivered_dispatch_for_decision(session, application.id, decision_kind, resource_id or None)
                         if decision_kind else None)
    dispatches = session.scalars(select(ExamDispatch).where(ExamDispatch.application_id.in_(application_ids)).order_by(ExamDispatch.id.desc())).all()
    return _render(request, session, "exams.html", "exams", kinds=exams.KINDS,
        resources=session.scalars(select(ExamResource).where(resource_scope if recruitment_type != "all" else True).order_by(ExamResource.id.desc())).all(),
        jobs=session.scalars(select(Job).where(job_scope).order_by(Job.id)).all(),
        applications=session.scalars(select(Application).where(Application.id.in_(application_ids), Application.status.in_([ApplicationStatus.ASSESSMENT_PENDING, ApplicationStatus.WRITTEN_PENDING]))).all(),
        selected_application=application, selected_resource=resource, preview=preview, preview_error=preview_error, resource_request_key=secrets.token_hex(16),
        decision_kind=decision_kind if not resource_id or decision_dispatch else None, decision_dispatch=decision_dispatch,
        dispatches=[{"record": d, "notification": exams.dispatch_notification(session, d.id)} for d in dispatches])


@app.post("/api/exams/resources")
async def create_exam_resource(kind: str = Form(...), title: str = Form(...), url: str = Form(...), job_id: int = Form(...),
                               request_key: str | None = Form(None), file: UploadFile | None = File(None), session: Session = Depends(get_db)):
    stored = None
    try:
        exams.validate_resource(kind, title, url)
        if session.get(Job, job_id) is None:
            raise ValueError("请选择已有岗位")
        from hashlib import sha256
        from io import BytesIO
        from zipfile import ZipFile, BadZipFile
        content = b""
        if file and file.filename:
            if Path(file.filename).suffix.lower() not in {".pdf", ".docx"}:
                raise ValueError("内部试卷文件仅支持 PDF 或 DOCX")
            content = await file.read(int(get_setting("MAX_UPLOAD_BYTES", str(10 * 1024 * 1024))) + 1)
            if not content:
                raise ValueError("内部试卷文件不能为空")
            if Path(file.filename).suffix.lower() == ".pdf" and not content.startswith(b"%PDF-"):
                raise ValueError("文件内容不是 PDF")
            if Path(file.filename).suffix.lower() == ".docx":
                try:
                    with ZipFile(BytesIO(content)) as archive:
                        if "word/document.xml" not in archive.namelist():
                            raise ValueError("文件内容不是 DOCX")
                except BadZipFile as exc:
                    raise ValueError("DOCX 文件结构损坏") from exc
        signature = sha256(f"{job_id}|{kind}|{title.strip()}|{url.strip()}|".encode() + content).hexdigest()
        request_key = request_key or signature
        if len(request_key) > 64:
            raise ValueError("请求标识过长")
        lock_record(session, Job, job_id)
        existing = session.scalar(select(ExamResource).where(ExamResource.request_key == request_key))
        if existing:
            previous_content = Path(existing.file_path).read_bytes() if existing.file_path and Path(existing.file_path).is_file() else b""
            if (existing.job_id, existing.kind, existing.title, existing.url, previous_content) != (job_id, kind, title.strip(), url.strip(), content):
                raise ValueError("同一请求的资源内容已改变，请刷新页面后重新登记")
            return {"ok": True, "resource_id": existing.id, "redirect": "/exams", "message": "该请求已登记"}
        if file and file.filename:
            stored = store_upload_bytes(original_filename=file.filename, content=content, content_type=file.content_type)
        resource = ExamResource(kind=kind, title=title.strip(), url=url.strip(), job_id=job_id, request_key=request_key,
                                file_path=str(stored.file_path.resolve()) if stored else None,
                                filename=stored.original_filename if stored else None)
        session.add(resource)
        session.flush()
        write_audit_log(session, actor="HR", action="exam_resource.created", entity_type="exam_resource", entity_id=resource.id,
                        after_data={"kind": kind, "title": title, "url": url})
        session.commit()
        return {"ok": True, "resource_id": resource.id, "redirect": "/exams"}
    except ValueError as exc:
        session.rollback()
        if stored:
            stored.file_path.unlink(missing_ok=True)
        raise HTTPException(422, str(exc)) from exc
    finally:
        if file:
            await file.close()


@app.get("/api/exams/resources/{resource_id}/file")
def download_exam_resource(resource_id: int, session: Session = Depends(get_db)):
    resource = session.get(ExamResource, resource_id)
    if not resource or not resource.file_path or not Path(resource.file_path).is_file():
        raise HTTPException(404, "内部留存文件不存在")
    return FileResponse(resource.file_path, filename=resource.filename, media_type="application/octet-stream")


@app.post("/api/exams/resources/{resource_id}/delete")
def delete_exam_resource(resource_id: int, session: Session = Depends(get_db)):
    try:
        resource = session.get(ExamResource, resource_id)
        path = Path(resource.file_path) if resource and resource.file_path else None
        action = exams.delete_or_disable(session, resource_id)
        filenames = queue_upload_removals(session, [(path, path.name)]) if action == "deleted" and path else set()
        session.commit()
        if filenames and finish_file_removals(session, filenames):
            return JSONResponse({"ok": True, "message": "资源已删除，共用或占用中的附件将在后台重试清理。"}, status_code=202)
        return {"ok": True, "message": "资源已停用，历史发放保留" if action == "disabled" else "资源已删除"}
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc


@app.post("/api/applications/{application_id}/exams/send")
def send_exam_api(application_id: int, resource_id: int = Form(...), candidate_revision: int = Form(...), session: Session = Depends(get_db)):
    try:
        notification = exams.send_exam(session, application_id, resource_id, candidate_revision=candidate_revision)
        return notification_result(notification)
    except ValueError as exc:
        session.rollback()
        raise HTTPException(409, str(exc)) from exc


@app.post("/api/applications/{application_id}/exams/decision")
def decide_exam_api(application_id: int, kind: str = Form(...), result: str = Form(...), note: str = Form(...),
                    version: int = Form(...), resource_id: int | None = Form(None), session: Session = Depends(get_db)):
    try:
        application = exams.decide_exam(session, application_id, kind=kind, result=result, note=note, version=version, resource_id=resource_id)
        session.commit()
        redirect = f"/candidates/{application.candidate_id}?application_id={application.id}"
        message = "HR 结论已保存"
        if resource_id is None and result != "skipped":
            message = _saved_exam_receipt(session, application, kind)
            redirect += f"&exam_receipt={kind}"
        return {"ok": True, "status": application.status.value, "message": message, "redirect": redirect}
    except ValueError as exc:
        session.rollback()
        raise HTTPException(409, str(exc)) from exc


def notification_result(notification: Notification, *, reused: bool = False) -> dict:
    channel = "内部通知" if notification.channel == "wecom" else "邮件"
    sent = notification.status == NotificationStatus.SENT
    message = {"mocked": f"历史模拟{channel}记录，未实际发送", "sent": f"{channel}已发送",
               "failed": f"{channel}发送失败，可检查配置后重试", "sending": "发送处理中，请勿重复提交",
               "unknown": "送达结果未知，请先在通知中心核实"}[notification.status.value]
    if sent and reused:
        message = f"{channel}此前已发，本次没有重复发送"
    if sent and notification.channel == "email":
        message += f"。上次发送时间 {beijing_time(notification.created_at):%Y-%m-%d %H:%M:%S}（北京时间）"
    return {"ok": sent, "notification_id": notification.id, "status": notification.status.value, "message": message}


async def _offer_terms_form(request: Request):
    return dict(await request.form())


@app.post("/api/offers/{offer_id}/terms")
def edit_offer_terms_api(offer_id: int, form: dict = Depends(_offer_terms_form), session: Session = Depends(get_db)):
    try:
        offer = save_offer_terms(session, offer_id, form, version=int(form.pop("version")))
        notice = notify_offer_review(session, offer)
        session.commit()
        return {"ok": True, **notice, "revision": offer.terms["revision"]}
    except (ValueError, KeyError) as exc:
        session.rollback()
        raise HTTPException(409, str(exc)) from exc


@app.post("/api/offers/{offer_id}/return")
def return_offer_api(offer_id: int, version: int = Form(...), reason: str = Form(...),
                     owner_id: int = Depends(require_offer_approval), session: Session = Depends(get_db)):
    try:
        with account_scope(owner_id):
            offer = return_offer(session, offer_id, version=version, reason=reason)
            notice = notify_offer_review(session, offer)
            session.commit()
        return {"ok": True, **notice}
    except ValueError as exc:
        session.rollback()
        raise HTTPException(409, str(exc)) from exc


@app.post("/api/applications/{application_id}/onboarding")
async def onboarding_registration_api(application_id: int, request: Request, session: Session = Depends(get_db)):
    try:
        form = dict(await request.form())
        application = update_onboarding(session, application_id, action=form.pop("action"), version=int(form.pop("version")), values=form)
        session.commit()
        return {"ok": True, "status": application.status.value, "message": "入职办理记录已保存"}
    except (ValueError, KeyError) as exc:
        session.rollback()
        raise HTTPException(409, str(exc)) from exc


@app.post("/api/notifications/{notification_id}/verify")
def verify_delivery(notification_id: int, delivered: str = Form(...), note: str = Form(...), session: Session = Depends(get_db)):
    try:
        notification = lock_record(session, Notification, notification_id)
        if notification.status != NotificationStatus.UNKNOWN or delivered not in {"true", "false"} or not note.strip():
            raise ValueError("仅能核实未知送达记录，且必须填写人工核实依据")
        notification.status = NotificationStatus.SENT if delivered == "true" else NotificationStatus.FAILED
        write_audit_log(session, actor="HR", action="notification.verified", entity_type="notification", entity_id=notification.id,
                        after_data={"delivered": delivered, "note": note})
        if delivered == "true" and notification.channel == "email" and notification.target_type == "offer":
            record_offer_delivery(session, notification.target_id, notification)
        session.commit()
        return {"ok": True, "message": "核实已保存；确认未送达后可从原业务入口重试"}
    except ValueError as exc:
        session.rollback()
        raise HTTPException(409, str(exc)) from exc


@app.post("/api/notifications/{notification_id}/retry")
def retry_internal_notification(notification_id: int, session: Session = Depends(get_db)):
    try:
        previous = lock_record(session, Notification, notification_id)
        if previous.channel != "wecom" or previous.status != NotificationStatus.FAILED:
            raise ValueError("仅可重试失败的内部通知；邮件请从原业务入口处理")
        retry_id = (previous.provider_response or {}).get("retry_id")
        if retry_id:
            return notification_result(session.get(Notification, retry_id), reused=True)
        template, content = previous.template, previous.content
        if previous.target_type == "offer":
            template, content = retry_offer_message(session, previous)
        elif previous.target_type == "follow_up":
            task = session.get(FollowUpTask, previous.target_id)
            if not can_retry_followup(session, task):
                raise ValueError("该跟进事项已关闭或已不在提醒期内，无需重发提醒")
        notification = notify_internal(session, title=previous.subject or "内部提醒", content=content,
                                       target_type=previous.target_type, target_id=previous.target_id,
                                       dedupe_template=template, retry_of=previous)
        return notification_result(notification)
    except ValueError as exc:
        session.rollback()
        raise HTTPException(409, str(exc)) from exc


@app.post("/api/notifications/{notification_id}/authorize-resend")
def authorize_email_resend(notification_id: int, sender: str = Form(...), reason: str = Form(...), session: Session = Depends(get_db)):
    try:
        authorize_handover_resend(session, notification_id, sender=sender, reason=reason)
        session.commit()
        return {"ok": True, "message": "已确认当前发件邮箱，尚未发送；请回原业务页面重试。", "redirect": f"/notifications?before_id={notification_id}"}
    except ValueError as exc:
        session.rollback()
        raise HTTPException(409, str(exc)) from exc
