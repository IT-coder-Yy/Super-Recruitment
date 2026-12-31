"""HR 登记与独立到岗确认，复用投递 JSON 和原有准备任务。"""
from copy import deepcopy
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import func, select

from app.models import (Application, ApplicationStatus, AuditLog, Candidate, FollowUpTask, FollowUpStatus, Job,
                        Notification, NotificationStatus, Offer, OfferStatus, OnboardingStatus, OnboardingTask, utc_now)
from app.services.candidates import normalize_phone
from app.services.workflow import lock_record, transition_application, write_audit_log
from app.services.scheduling import DEFAULT_TIMEZONE


def issued_link():
    """手工签发不改变 approved 状态，只有最近一次签发的当前链接有效。"""
    latest = select(AuditLog.id).where(
        AuditLog.entity_type == "offer", AuditLog.entity_id == Offer.id,
        AuditLog.action.in_(("offer.link_issued", "offer.delivery_corrected", "offer.terms_revised", "offer.returned"))
    ).order_by(AuditLog.id.desc()).limit(1).correlate(Offer).scalar_subquery()
    # 已执行过 v8 迁移的库没有链接指纹，旧版模拟邮件末尾保留了当时的链接。
    suffix = "/offer/" + Offer.candidate_token
    legacy = select(1).where(
        Notification.target_type == "offer", Notification.target_id == Offer.id, Notification.channel == "email",
        Notification.status == NotificationStatus.MOCKED, func.substr(Notification.content, -func.length(suffix)) == suffix
    ).correlate(Offer).exists()
    matches = AuditLog.after_data["candidate_link_sha256"].as_string() == func.sha256_hex(Offer.candidate_token)
    event = select(1).where(AuditLog.id == latest, AuditLog.action.in_(("offer.link_issued", "offer.delivery_corrected")),
        matches | (func.json_type(AuditLog.after_data, "$.candidate_link_sha256").is_(None) & legacy)).correlate(Offer).exists()
    return ((Offer.status == OfferStatus.APPROVED) & (Application.status == ApplicationStatus.OFFER_PENDING)
            & (Offer.candidate_token != "") & event)


def _active_hires():
    registration = Application.extra_data["onboarding"]
    day = func.coalesce(registration["actual_date"].as_string(), registration["expected_date"].as_string(), Offer.report_time, "")
    # SMTP 发送中或待核实也要占位，明确失败的邮件不占位。
    mail = select(Notification.id).where(
        Notification.target_type == "offer", Notification.target_id == Offer.id, Notification.channel == "email",
        Notification.template == "offer_email_v" + Offer.terms["revision"].as_string(),
        Notification.status.in_((NotificationStatus.SENDING, NotificationStatus.UNKNOWN, NotificationStatus.SENT))
    ).exists()
    issued = ((Offer.status == OfferStatus.SENT) | issued_link()
              | ((Offer.status == OfferStatus.APPROVED) & Offer.candidate_token.is_not(None) & mail))
    hired = (Application.status.in_((ApplicationStatus.OFFER_ACCEPTED, ApplicationStatus.ONBOARDING, ApplicationStatus.JOINED))
             & ((Offer.status == OfferStatus.ACCEPTED) | Offer.id.is_(None)))
    return (select(Application.id, day.label("report_day")).select_from(Application)
            .join(Application.candidate).join(Application.job).outerjoin(Application.offers)
            .where(hired | (issued & (Offer.expires_at.is_(None) | (Offer.expires_at > utc_now())))))


def has_hire_conflict(session, application, report_date):
    """跨账号只查有无冲突，不读取其他档案。"""
    candidate = application.candidate
    same_person = Candidate.id == candidate.id
    if candidate.normalized_name and candidate.normalized_phone:
        same_person |= ((Candidate.normalized_name == candidate.normalized_name)
                        & (func.normalize_phone(Candidate.normalized_phone) == normalize_phone(candidate.normalized_phone)))
    conflict = _active_hires().where(Application.id != application.id, same_person,
                                     Job.recruitment_type == application.job.recruitment_type)
    # 旧单缺少报到日期时，仍允许唯一一份录用办理；同类多份需先核实年份。
    year = func.calendar_year(report_date)
    other_year = func.calendar_year(conflict.selected_columns.report_day)
    conflict = conflict.where(year.is_(None) | other_year.is_(None) | (year == other_year))
    return session.connection().scalar(select(conflict.exists()))


def ensure_single_hire(session, application, report_date):
    if has_hire_conflict(session, application, report_date):
        raise ValueError("该候选人在相同招聘类型下已有录用或正在发放，请联系招聘负责人核实报到年份")


def check_candidate_hires(session, candidate):
    """只复核本人已经生效的录用，未发放的其他投递仍允许保留。"""
    for app_id, day in session.execute(_active_hires().where(Application.candidate_id == candidate.id)):
        ensure_single_hire(session, session.get(Application, app_id), day)


def reporting_day(registration: dict, offer: Offer | None) -> str | None:
    """登记优先，尚未登记时参考已接受的条款。旧版报到时间可能是自由文本。"""
    value = registration.get("expected_date")
    if not value and offer and offer.status == OfferStatus.ACCEPTED:
        value = offer.report_time
    try:
        return datetime.fromisoformat(value).date().isoformat() if value else None
    except (TypeError, ValueError):
        return None


def arrival_reference_day(application: Application) -> date:
    """按北京时间对照投递和接受 Offer 的日期，不限制早于预计报到日的正常到岗。"""
    from app.services.offers import beijing_time

    dates = [application.applied_at or application.created_at]
    dates.extend(o.responded_at or o.sent_at or o.created_at for o in application.offers
                 if o.status == OfferStatus.ACCEPTED)
    return max(beijing_time(stamp).date() for stamp in dates)


def preparation_due(day: str | None, started_at: datetime) -> datetime:
    """准备工作仍限三天内完成，近期报到时提前到北京时间报到日零点。"""
    deadline = started_at + timedelta(days=3)
    if not day:
        return deadline
    report = datetime.fromisoformat(day).replace(tzinfo=ZoneInfo(DEFAULT_TIMEZONE))
    return min(deadline, report.astimezone(timezone.utc))


def _add_supplement_task(session, application, registration, offer, now):
    task = OnboardingTask(application_id=application.id, offer_id=offer.id,
                          title="补充入职材料", owner=application.owner or "HR",
                          due_at=preparation_due(reporting_day(registration, offer), now))
    session.add(task)
    session.flush()
    registration["supplement_task_id"] = task.id


def recover_supplement_tasks(session):
    """旧版只记录了补件状态，启动时为仍在办理的投递补上对应事项。"""
    info = Application.extra_data["onboarding"]
    missing = select(Application, Offer).join(Application.offers).where(
        Application.status == ApplicationStatus.ONBOARDING, Offer.status == OfferStatus.ACCEPTED,
        info["state"].as_string() == "needs_supplement", info["supplement_task_id"].as_integer().is_(None))
    for application, offer in session.execute(missing):
        data = deepcopy(application.extra_data)
        _add_supplement_task(session, application, data["onboarding"], offer, utc_now())
        application.extra_data = data
    session.flush()


def _save_arrangement(session, application, registration, action, values, now):
    from app.services.periodic import reschedule_arrival

    missing = registration.get("state") == "needs_supplement"
    if action == "confirm_supplement" and not missing:
        raise ValueError("当前没有待补材料，请刷新后核实")
    offer = next((o for o in application.offers if o.status == OfferStatus.ACCEPTED), None)
    previous = reporting_day(registration, offer)
    expected = values.get("expected_date", previous)
    expected = date.fromisoformat(expected) if expected else None
    day = expected.isoformat() if expected else None
    # 补件跨天、修正已登记的地点时可沿用原日期，改期不能填过去的日期。
    supplement = missing or action == "needs_supplement"
    keep_day = action != "defer" and day == previous and (supplement or bool(registration.get("expected_date")))
    if not expected or (expected < now.astimezone(ZoneInfo(DEFAULT_TIMEZONE)).date() and not keep_day):
        raise ValueError("请填写今天或未来的预计到岗日期")
    default_location = registration.get("location") or (offer.report_location if offer else "")
    location = (values.get("location", default_location) or "").strip()
    if not location:
        raise ValueError("请填写实际办理的报到地点")
    ensure_single_hire(session, application, day)
    registration.update(expected_date=day, location=location)
    if day != previous:
        due = preparation_due(day, now)
        for task in session.scalars(select(OnboardingTask).where(
                OnboardingTask.application_id == application.id, OnboardingTask.status == OnboardingStatus.OPEN)):
            task.due_at = due
        reschedule_arrival(session, application, registration, now)

    if supplement and action != "confirm_supplement":
        registration["state"] = "needs_supplement"
        if not registration.get("supplement_task_id"):
            if not offer:
                raise ValueError("请核实该投递已接受的 Offer")
            _add_supplement_task(session, application, registration, offer, now)
        return

    if action == "confirm_supplement" and (task_id := registration.pop("supplement_task_id", None)):
        task = session.get(OnboardingTask, task_id)
        if not task or task.application_id != application.id or task.status != OnboardingStatus.OPEN:
            raise ValueError("补件事项已变化，请刷新后核实")
        task.status, task.completed_at, task.note = OnboardingStatus.DONE, now, values.get("note", "").strip()
    registration["state"] = "deferred" if action == "defer" else "preparing"


def update_onboarding(session, application_id: int, *, action: str, version: int, values: dict):
    application = lock_record(session, Application, application_id)
    data = deepcopy(application.extra_data or {})
    before = data.get("onboarding", {})
    note = values.get("note", "").strip()
    if action == "join":
        actual = date.fromisoformat(values["actual_date"]) if values.get("actual_date") else None
        if (application.status == ApplicationStatus.JOINED and before.get("actual_date")
                and actual == date.fromisoformat(before["actual_date"])):
            return application
    signature = action in {"sign", "unsign"}
    allowed = application.status == ApplicationStatus.ONBOARDING or (signature and application.status == ApplicationStatus.JOINED)
    if not allowed or before.get("revision", 0) != version:
        raise ValueError("入职阶段或资料版本已变化，请刷新；已放弃的办理不能恢复")
    if action in {"needs_supplement", "defer", "join"} and not note:
        raise ValueError("请填写核实说明")
    now = utc_now()
    registration = {**before, "revision": version + 1, "updated_at": now.isoformat()}
    today = now.astimezone(ZoneInfo(DEFAULT_TIMEZONE)).date()
    if signature:
        offer_id = int(values["offer_id"])
        if not any(o.id == offer_id and o.status == OfferStatus.ACCEPTED for o in application.offers):
            raise ValueError("请核对该投递已接受的 Offer")
        registration["signed_offer_id"] = offer_id if action == "sign" else None
    elif action in {"update", "defer", "needs_supplement", "confirm_supplement"}:
        _save_arrangement(session, application, registration, action, values, now)
    elif action == "withdraw":
        note = values.get("withdraw_reason", "").strip()
        if not note:
            raise ValueError("请单独填写本次放弃入职的原因")
        if values.get("withdraw_confirmed") != "on":
            raise ValueError("请确认放弃入职，未完成事项将取消且办理不能恢复")
        registration.update(state="withdrawn", withdraw_reason=note)
        for task in session.scalars(select(OnboardingTask).where(OnboardingTask.application_id == application.id, OnboardingTask.status == OnboardingStatus.OPEN)):
            task.status, task.note = OnboardingStatus.CANCELLED, note
        transition_application(session, application.id, ApplicationStatus.ONBOARDING_WITHDRAWN, actor="HR", is_human_action=True, reason=note)
    elif action == "join":
        if not actual or actual > today:
            raise ValueError("请核实已实际到岗的日期，不能填写未来日期")
        if not before.get("expected_date") or before.get("state") == "needs_supplement":
            raise ValueError("请先补齐入职登记和待补材料")
        if not (before.get("location") or "").strip():
            raise ValueError("请先登记有效的报到地点，再确认到岗")
        if session.scalar(select(OnboardingTask.id).where(OnboardingTask.application_id == application.id, OnboardingTask.status != OnboardingStatus.DONE).limit(1)):
            raise ValueError("请先完成材料核对、账号和工位等准备事项")
        reference = arrival_reference_day(application)
        if actual < reference:
            if values.get("confirm_actual_date") != actual.isoformat():
                raise ValueError(f"实际到岗日期早于投递或接受 Offer 的日期（{reference}），请核实后确认历史补录")
            registration["early_arrival_confirmed"] = True
        actual = actual.isoformat()
        ensure_single_hire(session, application, actual)
        registration.update(actual_date=actual, state="joined")
        transition_application(session, application.id, ApplicationStatus.JOINED, actor="HR", is_human_action=True, reason=note)
    else:
        raise ValueError("未知入职操作")
    if action in {"withdraw", "join"}:
        for task in session.scalars(select(FollowUpTask).where(FollowUpTask.target_type == "application",
                FollowUpTask.target_id == application.id, FollowUpTask.status == FollowUpStatus.OPEN)):
            if action == "withdraw":
                task.status = FollowUpStatus.CANCELLED
            else:
                task.status, task.resolved_at = FollowUpStatus.RESOLVED, now
    if not signature and action != "withdraw":
        registration["note"] = note
    data["onboarding"] = registration
    application.extra_data = data
    from app.services.periodic import close_legacy_followups
    close_legacy_followups(session)
    write_audit_log(session, actor="HR", action=f"onboarding.{action}", entity_type="application", entity_id=application.id,
                    before_data=before, after_data=registration)
    session.flush()
    return application
