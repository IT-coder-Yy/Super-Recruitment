"""HR 登记与独立到岗确认，复用投递 JSON 和原有准备任务。"""
from copy import deepcopy
from datetime import date
from zoneinfo import ZoneInfo

from sqlalchemy import func, select

from app.models import (Application, ApplicationStatus, AuditLog, Candidate, FollowUpTask, FollowUpStatus, Job,
                        Notification, NotificationStatus, Offer, OfferStatus, OnboardingStatus, OnboardingTask, utc_now)
from app.services.workflow import lock_record, transition_application, write_audit_log
from app.services.scheduling import DEFAULT_TIMEZONE


def ensure_single_hire(session, application, report_date):
    """调用方已取得 SQLite 写锁。跨账号只查有无冲突，不读取其他档案。"""
    candidate = application.candidate
    same_person = Candidate.id == candidate.id
    if candidate.normalized_name and candidate.normalized_phone:
        same_person |= ((Candidate.normalized_name == candidate.normalized_name)
                        & (Candidate.normalized_phone == candidate.normalized_phone))
    registration = Application.extra_data["onboarding"]
    day = func.coalesce(registration["actual_date"].as_string(), registration["expected_date"].as_string(), Offer.report_time, "")
    # 手工签发不改变 approved 状态。SMTP 发送中或待核实也要占位，明确失败的邮件不占位。
    last_event = select(AuditLog.action).where(
        AuditLog.entity_type == "offer", AuditLog.entity_id == Offer.id,
        AuditLog.action.in_(("offer.link_issued", "offer.delivery_corrected", "offer.terms_revised", "offer.returned"))
    ).order_by(AuditLog.id.desc()).limit(1).scalar_subquery()
    mail = select(Notification.id).where(
        Notification.target_type == "offer", Notification.target_id == Offer.id, Notification.channel == "email",
        Notification.template == "offer_email_v" + Offer.terms["revision"].as_string(),
        Notification.status.in_((NotificationStatus.SENDING, NotificationStatus.UNKNOWN, NotificationStatus.SENT))
    ).exists()
    issued = ((Offer.status == OfferStatus.SENT) | ((Offer.status == OfferStatus.APPROVED)
              & Offer.candidate_token.is_not(None) & (last_event.in_(("offer.link_issued", "offer.delivery_corrected")) | mail)))
    hired = (Application.status.in_((ApplicationStatus.OFFER_ACCEPTED, ApplicationStatus.ONBOARDING, ApplicationStatus.JOINED))
             & ((Offer.status == OfferStatus.ACCEPTED) | Offer.id.is_(None)))
    conflict = (select(1).select_from(Application).join(Application.candidate).join(Application.job).outerjoin(Application.offers)
                .where(Application.id != application.id, same_person, Job.recruitment_type == application.job.recruitment_type,
                       hired | (issued & (Offer.expires_at.is_(None) | (Offer.expires_at > utc_now())))).limit(1))
    # 旧单缺少报到日期时，仍允许唯一一份录用办理；同类多份需先核实年份。
    if report_date and report_date[:4].isdigit():
        conflict = conflict.where(func.substr(day, 1, 4).in_([report_date[:4], ""]))
    if session.connection().scalar(conflict):
        raise ValueError("该候选人在相同招聘类型下已有录用或正在发放，请联系招聘负责人核实报到年份")


def update_onboarding(session, application_id: int, *, action: str, version: int, values: dict):
    application = lock_record(session, Application, application_id)
    data = deepcopy(application.extra_data or {})
    before = data.get("onboarding", {})
    note = values.get("note", "").strip()
    if application.status == ApplicationStatus.JOINED and action == "join" and before.get("actual_date") == values.get("actual_date"):
        return application
    signature = action in {"sign", "unsign"}
    allowed = application.status == ApplicationStatus.ONBOARDING or (signature and application.status == ApplicationStatus.JOINED)
    if not allowed or before.get("revision", 0) != version:
        raise ValueError("入职阶段或资料版本已变化，请刷新；已放弃的办理不能恢复")
    if action in {"needs_supplement", "defer", "withdraw", "join"} and not note:
        raise ValueError("请填写核实说明")
    now = utc_now()
    registration = {**before, "revision": version + 1, "updated_at": now.isoformat()}
    today = now.astimezone(ZoneInfo(DEFAULT_TIMEZONE)).date()
    if signature:
        offer_id = int(values["offer_id"])
        if not any(o.id == offer_id and o.status == OfferStatus.ACCEPTED for o in application.offers):
            raise ValueError("请核对该投递已接受的 Offer")
        registration["signed_offer_id"] = offer_id if action == "sign" else None
    elif action in {"update", "defer"}:
        expected = values.get("expected_date") or before.get("expected_date")
        if not expected or date.fromisoformat(expected) < today:
            raise ValueError("请填写今天或未来的预计到岗日期")
        location = values.get("location") or before.get("location")
        if not location:
            raise ValueError("请填写实际办理的报到地点")
        ensure_single_hire(session, application, expected)
        registration.update(expected_date=expected, location=location, state="deferred" if action == "defer" else "preparing")
    elif action == "needs_supplement":
        registration["state"] = "needs_supplement"
    elif action == "withdraw":
        registration["state"] = "withdrawn"
        for task in session.scalars(select(OnboardingTask).where(OnboardingTask.application_id == application.id, OnboardingTask.status == OnboardingStatus.OPEN)):
            task.status, task.note = OnboardingStatus.CANCELLED, note
        for task in session.scalars(select(FollowUpTask).where(FollowUpTask.target_type == "application", FollowUpTask.target_id == application.id, FollowUpTask.status == FollowUpStatus.OPEN)):
            task.status = FollowUpStatus.CANCELLED
        transition_application(session, application.id, ApplicationStatus.ONBOARDING_WITHDRAWN, actor="HR", is_human_action=True, reason=note)
    elif action == "join":
        actual = values.get("actual_date")
        if not actual or date.fromisoformat(actual) > today:
            raise ValueError("请核实已实际到岗的日期，不能填写未来日期")
        if not before.get("expected_date") or before.get("state") == "needs_supplement":
            raise ValueError("请先补齐入职登记和待补材料")
        if session.scalar(select(OnboardingTask.id).where(OnboardingTask.application_id == application.id, OnboardingTask.status != OnboardingStatus.DONE).limit(1)):
            raise ValueError("请先完成材料核对、账号和工位等准备事项")
        ensure_single_hire(session, application, actual)
        registration.update(actual_date=actual, state="joined")
        transition_application(session, application.id, ApplicationStatus.JOINED, actor="HR", is_human_action=True, reason=note)
    else:
        raise ValueError("未知入职操作")
    if not signature:
        registration["note"] = note
    data["onboarding"] = registration
    application.extra_data = data
    from app.services.periodic import close_legacy_followups
    close_legacy_followups(session)
    write_audit_log(session, actor="HR", action=f"onboarding.{action}", entity_type="application", entity_id=application.id,
                    before_data=before, after_data=registration)
    session.flush()
    return application
