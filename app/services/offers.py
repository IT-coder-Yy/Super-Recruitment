from __future__ import annotations

import hashlib
import os
import secrets
import smtplib
import ssl
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import desc, select, update
from sqlalchemy.orm import Session

from app.adapters.notifications import send_wecom_notification
from app.config import smtp_settings
from app.services.auth import current_actor, current_user_id
from app.services.onboarding import ensure_single_hire, issued_link, preparation_due, reporting_day
from app.models import (
    Application,
    ApplicationStatus,
    AuditLog,
    ExportRun,
    ExportRunStatus,
    Interview,
    InterviewStatus,
    Notification,
    NotificationStatus,
    Offer,
    OfferApproval,
    OfferApprovalStatus,
    OfferStatus,
    OnboardingStatus,
    OnboardingTask,
    User,
    utc_now,
)
from app.services.workflow import (
    InvalidStatusTransition,
    lock_record,
    get_or_create_follow_up,
    transition_application,
    write_audit_log,
)


FEEDBACK_ACTIONS = {"通过": ("next_round", "offer"), "不通过": ("reject",)}
OFFER_TEMPLATE_VERSION = "testin-offer-2026-06"
OFFER_REAPPROVAL_STATUSES = (OfferStatus.PENDING_APPROVAL, OfferStatus.APPROVED, OfferStatus.SENT)
REVIEW_TEMPLATES = {status: f"offer_{status.value}_v" for status in (OfferStatus.PENDING_APPROVAL, OfferStatus.DRAFT)}


def submit_interview_feedback(
    session: Session,
    interview_id: int,
    *,
    result: str,
    comment: str,
    next_action: str,
    actual_end_at: datetime | None = None,
    actual_reason: str = "",
    actual_confirmed: bool = False,
    actor: str = "本地管理员",
) -> dict[str, Any]:
    from app.services.meetings import CHANGE_PENDING, release_slots, resolve_feedback_reminders
    from app.workbench import appointment_time

    interview = lock_record(session, Interview, interview_id)
    now = utc_now()
    feedback: dict[str, Any] = {"result": result, "comment": comment, "next_action": next_action}
    if actual_end_at or actual_reason or actual_confirmed:
        if not actual_confirmed or not actual_reason.strip() or not actual_end_at:
            raise ValueError("请确认面试已完成，填写实际结束时间和提前或补录原因")
        actual_end_at = appointment_time(actual_end_at)
        if actual_end_at > now:
            raise ValueError("实际结束时间不能晚于当前时间")
        feedback.update(actual_end_at=actual_end_at.isoformat(),
                        actual_reason=actual_reason.strip(), actual_confirmed=True)
    if interview.feedback:
        if all(interview.feedback.get(k) == v for k, v in feedback.items()):
            return {"application_id": interview.application_id, "status": interview.application.status.value}
        raise ValueError("本轮已有反馈，不能覆盖旧结论")
    if interview.status != InterviewStatus.CONFIRMED:
        raise ValueError("请先完成本轮面试预约")
    if interview.meeting_status in CHANGE_PENDING:
        raise ValueError("请先核实会议变更，再提交面试反馈")
    if next_action not in FEEDBACK_ACTIONS.get(result, ()):
        raise ValueError("请核对面试结论和下一步，通过后可进入下一轮或拟定 Offer，不通过只能淘汰")
    if not actual_end_at and (not interview.confirmed_end_at or appointment_time(interview.confirmed_end_at) > now):
        raise ValueError("面试尚未到预约结束时间或缺少排期，请确认已完成并填写实际结束时间和原因")
    actor = current_actor.get() or actor
    application = interview.application
    interview.feedback = {**feedback, "actor": actor, "submitted_at": now.isoformat()}
    interview.status = InterviewStatus.COMPLETED
    if (interview.meeting_status == "onsite_confirmed" and actual_end_at and interview.confirmed_end_at
            and actual_end_at < appointment_time(interview.confirmed_end_at)):
        release_slots(interview)
        interview.calendar_status = "local_completed"

    _move_to_feedback_pending(session, application, actor=actor)
    if next_action == "next_round":
        transition_application(
            session,
            application.id,
            ApplicationStatus.NEXT_ROUND,
            actor=actor,
            is_human_action=True,
            reason=comment or "面试反馈建议进入下一轮",
        )
    elif next_action == "reject":
        transition_application(
            session,
            application.id,
            ApplicationStatus.REJECTED,
            actor=actor,
            is_human_action=True,
            reason=comment or "面试反馈不通过",
        )
    else:
        transition_application(
            session,
            application.id,
            ApplicationStatus.OFFER_PENDING,
            actor=actor,
            is_human_action=True,
            reason=comment or "面试反馈通过，进入 Offer 流程",
        )
        offer = create_offer(session, application.id, actor=actor)

    resolve_feedback_reminders(session, interview, now)
    write_audit_log(
        session,
        actor=actor,
        action="interview.feedback_submitted",
        entity_type="interview",
        entity_id=interview.id,
        after_data=interview.feedback,
    )
    session.flush()
    return {"application_id": application.id, "status": application.status.value,
            "offer_id": offer.id if next_action == "offer" else None}


def create_offer(
    session: Session,
    application_id: int,
    *,
    actor: str = "本地管理员",
) -> Offer:
    application = lock_record(session, Application, application_id)
    existing = session.scalar(select(Offer).where(Offer.application_id == application.id)
                              .order_by(Offer.created_at.desc(), Offer.id.desc()).limit(1))
    if existing and expired_delivery(session, existing):
        if _delivery_blocks_change(session, existing, allow_sent=True):
            raise ValueError("请先核实原邮件的送达结果，再补发 Offer")
        _expire_offer(session, existing)
        if application.status == ApplicationStatus.OFFER_SENT:
            transition_application(session, application.id, ApplicationStatus.OFFER_PENDING, actor=actor,
                                   is_human_action=True, reason="原 Offer 到期，重新拟定条款并审批")
    if application.status != ApplicationStatus.OFFER_PENDING:
        raise ValueError("只有面试通过并进入 Offer 阶段才能创建录用通知")
    if existing and existing.status not in {OfferStatus.DECLINED, OfferStatus.EXPIRED}:
        return existing

    candidate = application.candidate
    content = build_offer_content(
        candidate_name=candidate.name or "同学",
        company_name="Testin",
        job_title=application.job.title,
        report_time="",
        report_location="",
        office_location="",
    )
    offer = Offer(
        application_id=application.id,
        status=OfferStatus.DRAFT,
        candidate_name=candidate.name or "待补充姓名",
        candidate_email=candidate.email,
        company_name="Testin",
        job_title=application.job.title,
        content=content,
        report_time="",
        report_location="",
        office_location="",
        expires_at=utc_now() + timedelta(days=7),
    )
    session.add(offer)
    session.flush()
    write_audit_log(
        session,
        actor=actor,
        action="offer.created",
        entity_type="offer",
        entity_id=offer.id,
        after_data={"application_id": application.id, "job_title": offer.job_title},
    )
    session.flush()
    return offer


def offer_snapshot(offer: Offer) -> dict:
    return {"terms": offer.terms or {}, "job_title": offer.job_title, "company_name": offer.company_name,
            "report_time": offer.report_time, "report_location": offer.report_location, "office_location": offer.office_location,
            "expires_at": _as_utc_aware(offer.expires_at).isoformat() if offer.expires_at else None,
            "candidate_name": offer.candidate_name, "candidate_email": offer.candidate_email, "content": offer.content}


def revoke_offer_link(session: Session, offer: Offer, *, recipient_changed: bool) -> None:
    """保留原审批和邮件记录。已答复的只撤销访问，未答复的退回草稿。"""
    before = {"status": offer.status.value, "version": (offer.terms or {}).get("revision", 0),
              "sent_at": offer.sent_at.isoformat() if offer.sent_at else None}
    if expired_delivery(session, offer):
        _expire_offer(session, offer)
    offer.candidate_token = None
    if offer.status in OFFER_REAPPROVAL_STATUSES:
        if offer.status == OfferStatus.SENT and offer.application.status == ApplicationStatus.OFFER_SENT:
            reason = "收件人已变更" if recipient_changed else "更正候选人访问地址"
            transition_application(session, offer.application_id, ApplicationStatus.OFFER_PENDING, actor="HR",
                                   is_human_action=True, reason=reason + "，撤销原 Offer 链接并重新审批")
        offer.status, offer.sent_at = OfferStatus.DRAFT, None
    action = "offer.recipient_changed" if recipient_changed else "offer.link_revoked"
    write_audit_log(session, actor="HR", action=action, entity_type="offer", entity_id=offer.id,
                    before_data=before, after_data={"status": offer.status.value})


def offer_email_template(offer: Offer) -> str:
    return f"offer_email_v{(offer.terms or {}).get('revision', 0)}"


def _delivery_blocks_change(session: Session, offer: Offer, *, allow_sent: bool = False) -> bool:
    # 结果未知的邮件须先核实。已撤销的历史投递不能阻止新版本重审和发放。
    blocked = Notification.status.in_([NotificationStatus.SENDING, NotificationStatus.UNKNOWN])
    if not allow_sent and offer.status != OfferStatus.DRAFT:
        blocked |= (Notification.status == NotificationStatus.SENT) & (Notification.template == offer_email_template(offer))
    return session.scalar(select(Notification.id).where(
        Notification.target_type == "offer", Notification.target_id == offer.id,
        Notification.channel == "email", blocked).limit(1)) is not None


def missing_offer_terms(offer: Offer) -> list[str]:
    values = {"薪资": (offer.terms or {}).get("salary"), "补贴（无补贴请填无）": (offer.terms or {}).get("subsidy"),
              "公司": offer.company_name, "岗位": offer.job_title, "报到日期": offer.report_time, "报到地址": offer.report_location,
              "办公地址": offer.office_location, "有效期": offer.expires_at, "收件邮箱": offer.candidate_email}
    placeholders = {"", "待定", "待确定", "待通知", "待填", "待填写", "未填写", "待确认",
                    "待补充", "待补充岗位", "待HR确认", "待HR填写"}
    return [name for name, value in values.items()
            if "".join(str(value or "").split()).strip("【】（）()[]{}［］「」『』“”‘’\"'＂＇").upper() in placeholders]


def _reviewer_name(session: Session, owner: User | None) -> str:
    reviewer = session.get(User, owner.offer_approver_id) if owner and owner.offer_approver_id else owner
    if reviewer and reviewer.is_active and (reviewer.is_admin or reviewer.can_approve_offers):
        return reviewer.username
    return ""


def save_offer_terms(session: Session, offer_id: int, values: dict, *, version: int) -> Offer:
    offer = lock_record(session, Offer, offer_id)
    if offer.status == OfferStatus.SENT and not offer.recipient_matches:
        revoke_offer_link(session, offer, recipient_changed=True)  # 升级前已改过档案的发放记录
    if offer.status not in {OfferStatus.DRAFT, OfferStatus.PENDING_APPROVAL, OfferStatus.APPROVED} or expired_delivery(session, offer):
        raise ValueError("已发放或已结束的 Offer 条款不可修改")
    current = int((offer.terms or {}).get("revision", 0))
    if version != current:
        raise ValueError("Offer 条款已更新，请刷新后再保存")
    if _delivery_blocks_change(session, offer):
        raise ValueError("邮件已发送或送达待核实，不能改写条款")
    before = offer_snapshot(offer)
    report = datetime.fromisoformat(values["report_time"])
    if "expires_local" in values:
        expiry = datetime.fromisoformat(values["expires_local"]).replace(tzinfo=ZoneInfo("Asia/Shanghai")).astimezone(timezone.utc)
    else:
        expiry = _as_utc_aware(datetime.fromisoformat(values["expires_at"]))
    if report.date() < beijing_time(utc_now()).date() or expiry <= utc_now():
        raise ValueError("报到日期不能早于今天，Offer 有效期须在未来")
    for key in ("job_title", "company_name", "office_location", "report_location"):
        setattr(offer, key, values[key].strip())
    offer.report_time, offer.expires_at = report.date().isoformat(), expiry
    candidate = offer.application.candidate
    if ((not offer.recipient_matches and not {"candidate_name", "candidate_email"}.issubset(values))
            or values.get("candidate_name", offer.candidate_name or "") != (candidate.name or "")
            or values.get("candidate_email", offer.candidate_email or "") != (candidate.email or "")):
        raise ValueError("姓名或邮箱已变化，请刷新后重新核对收件人")
    if not candidate.name:
        raise ValueError("请先补充候选人姓名")
    offer.candidate_name, offer.candidate_email = candidate.name, candidate.email
    offer.terms = {"revision": current + 1, "salary": values["salary"].strip(), "subsidy": values["subsidy"].strip()}
    missing = missing_offer_terms(offer)
    if missing:
        raise ValueError("请补齐条款：" + "、".join(missing))
    offer.content = build_offer_content(candidate_name=offer.candidate_name, company_name=offer.company_name,
        job_title=offer.job_title, report_time=offer.report_time, report_location=offer.report_location, office_location=offer.office_location)
    offer.content += f"\n【薪资】{offer.terms['salary']}\n【补贴】{offer.terms['subsidy']}\n【有效期】{beijing_time(expiry):%Y-%m-%d %H:%M}（北京时间）"
    offer.status, offer.candidate_token = OfferStatus.PENDING_APPROVAL, None
    owner = session.get(User, offer.owner_user_id) if offer.owner_user_id else None
    session.add(OfferApproval(offer_id=offer.id, status=OfferApprovalStatus.PENDING, snapshot=offer_snapshot(offer),
                              approver=_reviewer_name(session, owner)))
    write_audit_log(session, actor="HR", action="offer.terms_revised", entity_type="offer", entity_id=offer.id,
                    before_data=before, after_data=offer_snapshot(offer))
    session.flush()
    return offer


def _offer_review_message(session: Session, offer: Offer) -> tuple[str, str]:
    # 每次发送都按当前经办和审批权限确定办理人，历史审批及通知原文保持不变。
    owner = session.get(User, offer.owner_user_id) if offer.owner_user_id else None
    submitted = offer.status == OfferStatus.PENDING_APPROVAL
    target = _reviewer_name(session, owner) if submitted else owner.username if owner else ""
    action = "审核条款" if submitted else "查看退回原因并修改"
    version = offer.terms["revision"]
    content = f"请 {target} 登录 Offer 页面{action}（#{offer.id}，第 {version} 版）。" if target else ""
    return f"{REVIEW_TEMPLATES[offer.status]}{version}", content


def retry_offer_message(session: Session, previous: Notification) -> tuple[str | None, str]:
    # 旧版重试统一写入 internal_status，沿重试记录找回原来的审批版本。
    while previous.template == "internal_status" and (key := (previous.provider_response or {}).get("retry_of")):
        original = session.get(Notification, key)
        if (not original or original.id >= previous.id or original.channel != "wecom"
                or original.target_type != "offer" or original.target_id != previous.target_id):
            raise ValueError("原提醒无法核实，请刷新后查看")
        previous = original
    offer = session.get(Offer, previous.target_id)
    if not offer or offer.application.status in (ApplicationStatus.ONBOARDING_WITHDRAWN, ApplicationStatus.JOINED):
        raise ValueError("该 Offer 的办理已结束，无需重发提醒")
    if not (previous.template or "").startswith(tuple(REVIEW_TEMPLATES.values())):
        return previous.template, previous.content
    if offer.status not in REVIEW_TEMPLATES or offer.application.status != ApplicationStatus.OFFER_PENDING or offer_expired(offer):
        raise ValueError("该 Offer 已不需要此提醒")
    template, content = _offer_review_message(session, offer)
    if template != previous.template or not content:
        raise ValueError("Offer 版本、状态或审批权限已变化，请核实后再处理")
    return template, content


def notify_offer_review(session: Session, offer: Offer) -> dict:
    submitted = offer.status == OfferStatus.PENDING_APPROVAL
    template, content = _offer_review_message(session, offer)
    if not content:
        return {"message": "条款已保存，请联系管理员指定审批人", "warning": True}
    notice = notify_internal(session, title="Offer 待审批" if submitted else "Offer 已退回", content=content,
                             target_type="offer", target_id=offer.id, dedupe_template=template)
    message = "条款已提交审批" if submitted else "已退回修改"
    if notice.status == NotificationStatus.FAILED:
        who = "审批人" if submitted else "经办人"
        return {"message": f"{message}。企业微信提醒发送失败，请手动通知{who}。", "warning": True}
    return {"message": message}


def offer_deadline_passed(offer: Offer, *, now: datetime | None = None) -> bool:
    return offer.expires_at is not None and _as_utc_aware(offer.expires_at) <= (now or utc_now())


def offer_expired(offer: Offer, *, now: datetime | None = None) -> bool:
    """过期不覆盖候选人已作出的最终答复。"""
    return (offer.status not in {OfferStatus.ACCEPTED, OfferStatus.DECLINED}
            and offer_deadline_passed(offer, now=now))


def expired_delivery(session: Session, offer: Offer) -> bool:
    """未发放的过期草稿和条款可直接更新，已发放的须保留原件。"""
    return offer.status == OfferStatus.EXPIRED or (
        offer_expired(offer) and (offer.status == OfferStatus.SENT or _has_issued_link(session, offer)))


def _expire_offer(session: Session, offer: Offer) -> None:
    if offer.status != OfferStatus.EXPIRED:
        offer.status = OfferStatus.EXPIRED
        write_audit_log(session, actor="系统", action="offer.expired", entity_type="offer", entity_id=offer.id,
                        after_data={"expires_at": offer.expires_at.isoformat()})


def approve_offer(session: Session, offer_id: int, *, version: int, approver: str = "管理员", reason: str = "单级审批通过") -> Offer:
    offer = lock_record(session, Offer, offer_id)
    if offer.status != OfferStatus.PENDING_APPROVAL or version != (offer.terms or {}).get("revision"):
        raise ValueError("该版本已不在待审列表，请刷新后重新核对")
    if not offer.recipient_matches or offer.application.status != ApplicationStatus.OFFER_PENDING:
        raise ValueError("投递状态或收件人已变化，请刷新并重新提交审批")
    missing = missing_offer_terms(offer)
    if missing:
        raise ValueError("审批前请补齐：" + "、".join(missing))
    if offer_expired(offer):
        raise ValueError("Offer 已过期，请更新条款后重新审批")
    snapshot = offer_snapshot(offer)
    approval = OfferApproval(offer_id=offer.id, status=OfferApprovalStatus.APPROVED, approver=current_actor.get() or approver,
                            decision_reason=reason, decided_at=utc_now(), snapshot=snapshot)
    session.add(approval)
    offer.status = OfferStatus.APPROVED
    write_audit_log(session, actor=approver, action="offer.approved", entity_type="offer", entity_id=offer.id, after_data=snapshot)
    session.flush()
    return offer


def return_offer(session: Session, offer_id: int, *, version: int, reason: str) -> Offer:
    offer = lock_record(session, Offer, offer_id)
    if offer.status not in {OfferStatus.PENDING_APPROVAL, OfferStatus.APPROVED} or version != (offer.terms or {}).get("revision", 0) or not reason.strip():
        raise ValueError("请在当前条款版本下填写退回原因")
    if expired_delivery(session, offer):
        raise ValueError("请保留已过期的发放记录，重新拟定 Offer")
    if _delivery_blocks_change(session, offer):
        raise ValueError("发送结果待核实或已送达，不能退回")
    offer.status, offer.candidate_token = OfferStatus.DRAFT, None
    session.add(OfferApproval(offer_id=offer.id, status=OfferApprovalStatus.REJECTED, approver=current_actor.get() or "HR",
                             decision_reason=reason, decided_at=utc_now(), snapshot=offer_snapshot(offer)))
    write_audit_log(session, actor="HR", action="offer.returned", entity_type="offer", entity_id=offer.id, after_data={"reason": reason, "version": version})
    return offer


def _check_release(session: Session, offer: Offer) -> None:
    if offer.status != OfferStatus.APPROVED:
        raise ValueError("请先审批 Offer，再发放")
    if offer.application.status != ApplicationStatus.OFFER_PENDING:
        raise ValueError("投递已离开 Offer 阶段，禁止发信")
    if not offer.recipient_matches:
        raise ValueError("候选人姓名或邮箱已变化，请保存条款并重新审批收件人")
    approval = session.scalar(select(OfferApproval).where(OfferApproval.offer_id == offer.id, OfferApproval.status == OfferApprovalStatus.APPROVED).order_by(OfferApproval.id.desc()))
    snapshot = offer_snapshot(offer)
    if approval and "candidate_name" not in (approval.snapshot or {}):
        snapshot.pop("candidate_name")  # 旧快照的姓名只在邮件正文中
    if not approval or approval.snapshot != snapshot:
        raise ValueError("当前条款没有对应审批快照，请重新审批")
    if missing_offer_terms(offer) or offer_expired(offer):
        raise ValueError("Offer 条款缺失或已过期")
    ensure_single_hire(session, offer.application, offer.report_time)


def issue_offer_link(session: Session, offer_id: int, *, version: int) -> Offer:
    """HR 手动转交的链接。只开放答复，不登记邮件送达。"""
    offer = lock_record(session, Offer, offer_id)
    if version != (offer.terms or {}).get("revision", 0):
        raise ValueError("条款已更新，请刷新后核对")
    _check_release(session, offer)
    if _has_issued_link(session, offer):
        return offer
    if _delivery_blocks_change(session, offer):
        raise ValueError("请先核实邮件发送结果，避免重复发放")
    offer.candidate_token = secrets.token_urlsafe(24)
    write_audit_log(session, actor="HR", action="offer.link_issued", entity_type="offer", entity_id=offer.id,
                    after_data={"version": version, "candidate_link_sha256": hashlib.sha256(offer.candidate_token.encode()).hexdigest()})
    return offer


def send_offer(session: Session, offer_id: int, *, version: int, recipient: str, actor: str = "本地管理员") -> Offer:
    offer = lock_record(session, Offer, offer_id)
    if version != (offer.terms or {}).get("revision") or recipient != offer.candidate_email or not offer.recipient_matches:
        raise ValueError("Offer 版本或收件人已变化，请刷新后核对薪资和收件人")
    if offer.status == OfferStatus.SENT and offer_expired(offer):
        raise ValueError("原 Offer 已过期，请创建新版并重新审批")
    if offer.status in {OfferStatus.SENT, OfferStatus.ACCEPTED, OfferStatus.DECLINED}:
        return offer
    _check_release(session, offer)
    if not offer.candidate_token:
        offer.candidate_token = secrets.token_urlsafe(24)
    from app.config import public_url
    result = send_email_notification(session, recipient=offer.candidate_email,
        subject=f"欢迎加入 {offer.company_name}｜{offer.job_title} 录用通知",
        content=f"{offer.content}\n\n请打开确认链接：{public_url('/offer/' + offer.candidate_token)}",
        target_type="offer", target_id=offer.id, template=offer_email_template(offer))
    # SMTP 调用期间已释放写锁，任何送达结果都要重新读取当前链接。
    offer = record_offer_delivery(session, offer_id, result, actor=actor)
    session.flush()
    return offer


def record_offer_delivery(session: Session, offer_id: int, notification: Notification, *, actor: str = "HR") -> Offer:
    """记录已核实的历史发送事实；即使核实时过期，也不再发信或复活已终止投递。"""
    offer = lock_record(session, Offer, offer_id)
    if (notification.channel != "email" or notification.status != NotificationStatus.SENT
            or notification.template != offer_email_template(offer) or not offer.candidate_token):
        return offer
    if offer.status == OfferStatus.APPROVED:
        offer.status = OfferStatus.SENT
        if offer.application.status == ApplicationStatus.OFFER_PENDING:
            transition_application(session, offer.application_id, ApplicationStatus.OFFER_SENT, actor=actor,
                                   is_human_action=True, reason="Offer 送达已确认")
        if offer_expired(offer):
            _expire_offer(session, offer)
    elif offer.sent_at is not None or offer.status not in (OfferStatus.ACCEPTED, OfferStatus.DECLINED, OfferStatus.EXPIRED):
        return offer
    offer.sent_at = notification.created_at
    write_audit_log(session, actor=actor, action="offer.sent", entity_type="offer", entity_id=offer.id,
                    after_data={"notification_id": notification.id, "email_status": notification.status.value, "offer_status": offer.status.value})
    return offer


def _has_issued_link(session: Session, offer: Offer) -> bool:
    return session.scalar(select(Offer.id).join(Offer.application).where(Offer.id == offer.id, issued_link())) is not None


def offer_reply_status(session: Session, offer: Offer) -> OfferStatus | None:
    """返回已发放且尚未答复的链接在当前时刻的状态。"""
    if not offer.recipient_matches or (offer.status != OfferStatus.SENT and not _has_issued_link(session, offer)):
        return None
    return OfferStatus.EXPIRED if offer_expired(offer) else OfferStatus.SENT


def respond_offer(
    session: Session,
    token: str,
    *,
    accepted: bool,
    note: str = "",
) -> Offer:
    offer = session.scalar(select(Offer).where(Offer.candidate_token == token))
    if offer is None:
        raise ValueError("Offer 链接无效")
    offer = lock_record(session, Offer, offer.id)
    if offer.candidate_token != token or not offer.recipient_matches:
        raise ValueError("Offer 链接无效")
    if offer.status == (OfferStatus.ACCEPTED if accepted else OfferStatus.DECLINED):
        return offer
    reply_status = offer_reply_status(session, offer)
    if reply_status is None:
        raise ValueError("当前 Offer 状态不允许该确认")
    if reply_status == OfferStatus.EXPIRED:
        _expire_offer(session, offer)
        return offer
    if accepted:
        ensure_single_hire(session, offer.application, offer.report_time)

    if offer.status == OfferStatus.APPROVED:
        transition_application(session, offer.application_id, ApplicationStatus.OFFER_SENT, actor="候选人",
                               is_human_action=True, reason="候选人通过已签发的 Offer 链接答复")
    offer.responded_at = utc_now()
    offer.response_note = note
    if accepted:
        offer.status = OfferStatus.ACCEPTED
        transition_application(
            session,
            offer.application_id,
            ApplicationStatus.OFFER_ACCEPTED,
            actor="候选人",
            is_human_action=True,
            reason="候选人接受 Offer",
        )
        _ensure_onboarding_tasks(session, offer)
        transition_application(
            session,
            offer.application_id,
            ApplicationStatus.ONBOARDING,
            actor="系统",
            is_human_action=True,
            reason="Offer 接受后进入入职准备",
        )
        notify_internal(
            session,
            title="候选人已接受 Offer",
            content=f"{offer.candidate_name} 已接受 {offer.job_title} Offer，请准备入职事项。",
            target_type="offer",
            target_id=offer.id,
        )
    else:
        offer.status = OfferStatus.DECLINED
        transition_application(
            session,
            offer.application_id,
            ApplicationStatus.OFFER_DECLINED,
            actor="候选人",
            is_human_action=True,
            reason=note or "候选人拒绝 Offer",
        )
        notify_internal(
            session,
            title="候选人拒绝 Offer",
            content=f"{offer.candidate_name} 已拒绝 {offer.job_title} Offer。",
            target_type="offer",
            target_id=offer.id,
        )
    session.flush()
    return offer


def confirm_onboarding_task(
    session: Session,
    task_id: int,
    *,
    actor: str = "本地管理员",
    note: str = "HR 确认完成",
) -> OnboardingTask:
    task = session.get(OnboardingTask, task_id)
    if task is None:
        raise ValueError("入职任务不存在")
    application = lock_record(session, Application, task.application_id)
    if application.status != ApplicationStatus.ONBOARDING:
        raise ValueError("该投递已结束入职办理，不能修改遗留任务")
    session.refresh(task)
    if task.status == OnboardingStatus.DONE:
        return task
    if (application.extra_data or {}).get("onboarding", {}).get("supplement_task_id") == task.id:
        raise ValueError("请在办理操作中选择「确认材料已补齐」")
    task.status = OnboardingStatus.DONE
    task.completed_at = utc_now()
    task.note = note
    from app.services.periodic import close_legacy_followups
    close_legacy_followups(session)
    write_audit_log(
        session,
        actor=actor,
        action="onboarding_task.completed",
        entity_type="onboarding_task",
        entity_id=task.id,
        after_data={"note": note, "application_id": task.application_id},
    )
    session.flush()
    return task


def build_offer_content(
    *,
    candidate_name: str,
    company_name: str,
    job_title: str,
    report_time: str,
    report_location: str,
    office_location: str,
) -> str:
    return (
        f"欢迎你加入 {company_name}！\n\n"
        f"{candidate_name}，你好，恭喜你顺利通过了 {job_title} 的面试。"
        f"现向你发出正式录用通知，真诚邀请你加入 {company_name}。\n\n"
        "请在 Offer 有效期内打开确认链接，查看录用信息，并确认是否接受录用。\n\n"
        f"【报到时间】{report_time}\n"
        f"【报到地址】{report_location}\n"
        f"【办公地址】{office_location}\n\n"
        "点击“接受”后，系统将记录你的答复。逾期未确认，Offer 将自动失效。"
    )


def _smtp_sender(config: dict) -> dict:
    return {"smtp_source": config["source"],
            "smtp_owner_id": current_user_id.get() if config["source"] == "personal" else None,
            "smtp_from": config["SMTP_FROM"], "smtp_username": config["SMTP_USERNAME"]}


def authorize_handover_resend(session: Session, notification_id: int, *, sender: str, reason: str) -> None:
    previous = lock_record(session, Notification, notification_id)
    metadata = previous.provider_response or {}
    handover_id = previous.current_handover_audit_id
    handover = session.get(AuditLog, handover_id) if handover_id else None
    if (previous.channel != "email" or previous.status != NotificationStatus.FAILED
            or not handover or handover.action not in {"account.data_transferred", "account.legacy_assigned"}
            or handover.entity_id != current_user_id.get() or previous.owner_user_id != current_user_id.get()):
        raise ValueError("仅可确认交接给当前账号、且已明确失败的邮件")
    latest = session.scalar(select(Notification.id).where(
        Notification.channel == "email", Notification.status != NotificationStatus.MOCKED,
        Notification.target_type == previous.target_type, Notification.target_id == previous.target_id,
        Notification.template == previous.template).order_by(Notification.id.desc()).limit(1))
    if latest != previous.id:
        raise ValueError("已有更新的发送记录，请刷新通知中心")
    identity = _smtp_sender(smtp_settings(current_user_id.get()))
    if not reason.strip() or not sender.strip() or sender.strip() != identity["smtp_from"]:
        raise ValueError("请填写重发原因，并重新核对当前发件邮箱")
    authorization = {"user_id": current_user_id.get(), "sender": identity, "handover_audit_id": handover.id}
    if all((metadata.get("resend_authorization") or {}).get(key) == value for key, value in authorization.items()):
        return
    audit = write_audit_log(session, actor="HR", action="notification.resend_authorized", entity_type="notification",
        entity_id=previous.id, before_data={key: metadata.get(key) for key in identity}, after_data=identity,
        details={"reason": reason.strip(), "handover_audit_id": handover.id})
    previous.provider_response = {**metadata, "resend_authorization": {**authorization, "audit_id": audit.id}}


def send_email_notification(
    session: Session,
    *,
    recipient: str,
    subject: str,
    content: str,
    target_type: str | None = None,
    target_id: int | None = None,
    template: str = "offer_email",
) -> Notification:
    # 先持久化发送声明，崩溃后按待核实处理，避免刷新或重试重复发信。
    session.flush()
    session.execute(update(Notification).where(Notification.id == -1).values(id=Notification.id))
    history = select(Notification).where(
        Notification.channel == "email", Notification.target_type == target_type,
        Notification.target_id == target_id, Notification.status != NotificationStatus.MOCKED,
    )
    if target_type not in {"interview", "offer"}:
        history = history.where(Notification.template == template)
    latest = session.scalar(history.order_by(Notification.id.desc()).limit(1)) if target_id is not None else None
    previous = latest if latest and latest.template == template else None
    if previous and previous.status != NotificationStatus.FAILED:
        return previous
    smtp_config = smtp_settings(current_user_id.get())
    smtp_host = smtp_config["SMTP_HOST"].strip()
    if not smtp_host or not smtp_config["SMTP_FROM"].strip():
        raise ValueError("发件邮箱尚未配置，请先在设置中填写 SMTP 服务器和发件地址")
    sender = _smtp_sender(smtp_config)
    # 换链或重审后的新邮件独立发出，交接失败邮件的发件人确认仍须保留。
    source = previous
    if latest and latest.status == NotificationStatus.FAILED and latest.current_handover_audit_id:
        source = latest
    metadata = (source.provider_response or {}) if source else {}
    handover_id = source.current_handover_audit_id if source else None
    authorization = metadata.get("resend_authorization") or {}
    authorized = (handover_id is not None and authorization.get("handover_audit_id") == handover_id
                  and authorization.get("user_id") == current_user_id.get() and authorization.get("sender") == sender)
    # 只有上一次发送已在本次交接下进行，同一发件身份才能沿用确认。
    new_handover = metadata.get("current_handover_audit_id") != metadata.get("handover_audit_id")
    sender_changed = (handover_id is not None or "smtp_source" in metadata) and any(
        metadata.get(key) != value for key, value in sender.items())
    if (new_handover or sender_changed) and not authorized:
        if handover_id:
            raise ValueError("请先在通知中心为本次交接确认当前发件邮箱")
        raise ValueError("原发送邮箱与当前配置不同，请恢复原发件身份后重试")
    # Offer 和预约邀请均使用本次确认的收件人与链接，试卷等仍按原快照重试。
    if previous and target_type not in {"offer", "interview"}:
        recipient, subject, content = previous.recipient, previous.subject, previous.content
    delivery = {**sender, "retry_of": previous.id} if previous else sender
    if handover_id:
        delivery.update(handover_audit_id=handover_id, current_handover_audit_id=handover_id)
    if authorized:
        delivery["resend_authorization_id"] = authorization["audit_id"]
    notification = Notification(channel="email", recipient=recipient, subject=subject, content=content,
        target_type=target_type, target_id=target_id, template=template, status=NotificationStatus.SENDING,
        provider_response=delivery)
    session.add(notification)
    if previous:
        session.flush()
        previous.provider_response = {**metadata, "retry_id": notification.id}
    session.commit()
    sending_data, accepted = False, False
    try:
        message = EmailMessage()
        message["Subject"] = subject
        message["From"] = smtp_config["SMTP_FROM"]
        message["To"] = recipient
        message.set_content(content)
        use_ssl = smtp_config["SMTP_SSL"].lower() in {"true", "1", "yes"}
        port = int(smtp_config["SMTP_PORT"])
        factory = smtplib.SMTP_SSL if use_ssl else smtplib.SMTP
        tls_options = {"context": ssl.create_default_context()}
        with factory(smtp_host, port, timeout=10, **(tls_options if use_ssl else {})) as smtp:
            if not use_ssl:
                smtp.starttls(**tls_options)
            if smtp_config["SMTP_USERNAME"]:
                smtp.login(smtp_config["SMTP_USERNAME"], smtp_config["SMTP_PASSWORD"])
            sending_data = True
            refused = smtp.send_message(message)
            if refused:
                raise smtplib.SMTPRecipientsRefused(refused)
            accepted = True
        notification.status = NotificationStatus.SENT
    except Exception as exc:
        definitive = isinstance(exc, (smtplib.SMTPRecipientsRefused, smtplib.SMTPDataError, smtplib.SMTPSenderRefused))
        notification.status = NotificationStatus.SENT if accepted else (
            NotificationStatus.UNKNOWN if sending_data and not definitive else NotificationStatus.FAILED)
        notification.error_message = f"SMTP {type(exc).__name__}；" + ("送达结果待 HR 核实" if notification.status == NotificationStatus.UNKNOWN else "请检查设置后重试")
    notification.provider_response = {**delivery, "mode": "smtp", "transport": "ssl" if smtp_config["SMTP_SSL"].lower() in {"true", "1", "yes"} else "starttls"}
    write_audit_log(session, actor="通知程序", action="notification.attempted", entity_type="notification", entity_id=notification.id,
                    after_data={"status": notification.status.value, "target_type": target_type, "target_id": target_id})
    session.commit()
    return notification


def notify_internal(
    session: Session,
    *,
    title: str,
    content: str,
    target_type: str | None = None,
    target_id: int | None = None,
    dedupe_template: str | None = None,
    retry_of: Notification | None = None,
) -> Notification:
    if dedupe_template and not retry_of:
        session.flush()
        session.execute(update(Notification).where(Notification.id == -1).values(id=Notification.id))
        previous = session.scalar(select(Notification).where(
            Notification.channel == "wecom", Notification.target_type == target_type,
            Notification.target_id == target_id, Notification.template == dedupe_template,
        ).order_by(Notification.id.desc()))
        if previous:
            return previous  # 结果不论成功或失败，重复业务提交都不再次发群通知。
    # 业务变更、发送记录和重试关联一起落库，调用企业微信时不占用写锁。
    notification = Notification(channel="wecom", recipient="内部招聘群", target_type=target_type,
        target_id=target_id, template=dedupe_template or "internal_status", status=NotificationStatus.SENDING,
        subject=title, content=content)
    session.add(notification)
    if retry_of:
        notification.provider_response = {"retry_of": retry_of.id}
        session.flush()
        retry_of.provider_response = {**(retry_of.provider_response or {}), "retry_id": notification.id}
        write_audit_log(session, actor="HR", action="notification.retry_started", entity_type="notification",
                        entity_id=notification.id, details={"previous_id": retry_of.id})
    session.commit()
    result = send_wecom_notification(f"{title}\n{content}")
    notification.status = NotificationStatus.SENT if result["ok"] else NotificationStatus.FAILED
    notification.provider_response = {**(notification.provider_response or {}), **result}
    notification.error_message = (result.get("error") or {}).get("message")
    if retry_of:
        write_audit_log(session, actor="HR", action="notification.retried", entity_type="notification", entity_id=notification.id,
                        details={"previous_id": retry_of.id, "status": notification.status.value})
    session.commit()
    return notification


def record_export_run(
    session: Session,
    *,
    export_type: str,
    status: ExportRunStatus,
    file_name: str | None = None,
    file_path: str | None = None,
    row_count: int = 0,
    sync_target: str | None = None,
    message: str | None = None,
) -> ExportRun:
    run = ExportRun(
        export_type=export_type,
        status=status,
        file_name=file_name,
        file_path=file_path,
        row_count=row_count,
        sync_target=sync_target,
        message=message,
    )
    session.add(run)
    session.flush()
    return run


def scan_offer_onboarding_reminders(session: Session) -> None:
    now = utc_now()
    pending_offers = session.scalars(
        select(Offer).where(Offer.status.in_([OfferStatus.PENDING_APPROVAL, OfferStatus.SENT]))
    ).all()
    for offer in pending_offers:
        if offer_expired(offer, now=now):
            continue
        code = "offer_approval_pending" if offer.status == OfferStatus.PENDING_APPROVAL else "offer_confirmation_pending"
        get_or_create_follow_up(
            session,
            {
                "target_type": "offer",
                "target_id": offer.id,
                "rule_code": code,
                "window_key": f"{code}:{offer.id}",
                "owner": offer.application.owner or "HR",
                "due_at": now,
                "reason": "Offer 等待处理",
                "suggested_action": "检查审批或候选人确认状态",
                "reminder_draft": f"{offer.candidate_name} 的 {offer.job_title} Offer 需要跟进。",
            },
            actor="follow_up_agent",
        )
    onboarding = session.scalars(
        select(OnboardingTask).where(OnboardingTask.status == OnboardingStatus.OPEN)
    ).all()
    for task in onboarding:
        get_or_create_follow_up(
            session,
            {
                "target_type": "onboarding",
                "target_id": task.id,
                "rule_code": "onboarding_pending",
                "window_key": f"onboarding_pending:{task.id}",
                "owner": task.owner or "HR",
                "due_at": task.due_at,
                "reason": "入职事项待完成",
                "suggested_action": "确认候选人到岗和入职材料",
                "reminder_draft": task.title,
            },
            actor="follow_up_agent",
        )


def list_offers(session: Session, *, limit: int = 200) -> list[Offer]:
    return (
        session.scalars(select(Offer).order_by(desc(Offer.updated_at)).limit(limit))
        .unique()
        .all()
    )


def list_onboarding_tasks(session: Session, *, limit: int = 200) -> list[OnboardingTask]:
    return session.scalars(
        select(OnboardingTask)
        .order_by(OnboardingTask.status, OnboardingTask.due_at)
        .limit(limit)
    ).unique().all()


def _move_to_feedback_pending(
    session: Session,
    application: Application,
    *,
    actor: str,
) -> None:
    for target in (
        ApplicationStatus.INTERVIEWED,
        ApplicationStatus.FEEDBACK_PENDING,
    ):
        if application.status == target:
            continue
        try:
            transition_application(
                session,
                application.id,
                target,
                actor=actor,
                is_human_action=True,
                reason="面试反馈提交",
            )
        except InvalidStatusTransition:
            continue


def beijing_time(value: datetime) -> datetime:
    return _as_utc_aware(value).astimezone(ZoneInfo("Asia/Shanghai"))


def _as_utc_aware(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _ensure_onboarding_tasks(session: Session, offer: Offer) -> None:
    existing = session.scalar(select(OnboardingTask).where(OnboardingTask.offer_id == offer.id).limit(1))
    if existing:
        return
    due = preparation_due(reporting_day({}, offer), utc_now())
    tasks = [
        "确认入职时间与报到地址",
        "核对入职材料",
        "准备账号",
        "准备工位",
    ]
    for title in tasks:
        session.add(
            OnboardingTask(
                offer_id=offer.id,
                application_id=offer.application_id,
                title=title,
                owner=offer.application.owner or "HR",
                due_at=due,
            )
        )
    session.flush()


def _get_application(session: Session, application_id: int) -> Application:
    application = session.get(Application, application_id)
    if application is None:
        raise ValueError("投递记录不存在")
    return application


def _get_offer(session: Session, offer_id: int) -> Offer:
    offer = session.get(Offer, offer_id)
    if offer is None:
        raise ValueError("Offer 不存在")
    return offer
