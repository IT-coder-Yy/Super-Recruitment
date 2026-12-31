"""Read-only presentation data for the recruitment workbench."""

from __future__ import annotations

from datetime import datetime, time, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import JSON, DateTime, case, func, select
from sqlalchemy.orm import Session, joinedload

from app.models import (
    Application, Candidate, FollowUpStatus, FollowUpTask, Interview, InterviewStatus, Job,
    Notification, NotificationStatus, Offer, OfferStatus, OnboardingStatus, OnboardingTask,
)
from app.services.offers import offer_expired
from app.services.onboarding import issued_link, reporting_day
from app.services.scheduling import DEFAULT_TIMEZONE


STAGES = (
    ("review", "初筛与复核", "资料确认、评估审核与暂缓", {
        "captured", "parsing", "needs_review", "parsed", "deduplicated",
        "evaluating", "evaluation_review", "on_hold",
    }),
    ("assessment", "测评", "外部试卷发放与 HR 结论", {"assessment_pending"}),
    ("written", "笔试", "外部试卷发放与 HR 结论", {"written_pending"}),
    ("interview", "面试", "排期、面试与反馈", {
        "interview_pending", "scheduling", "interview_confirmed", "interviewed",
        "feedback_pending", "next_round",
    }),
    ("offer", "Offer", "方案审批与候选人确认", {"offer_pending", "offer_sent"}),
    ("onboarding", "入职", "入职前的资料与事项", {"offer_accepted", "onboarding"}),
)

OFFER_LABELS = {
    "draft": "Offer 草稿", "pending_approval": "待人工审批", "approved": "已审批，待发放",
    "sent": "邮件已发送，待答复", "accepted": "Offer 已接受", "declined": "Offer 已拒绝",
    "expired": "Offer 已过期",
}


def offer_release_states(session: Session, offers, *, now: datetime | None = None) -> tuple[dict[int, str], set[int]]:
    """批量核对当前答复链接。旧档案的收件人可能已变更，发信失败也可能留下令牌。"""
    active = [item.id for item in offers if item and item.status in {OfferStatus.APPROVED, OfferStatus.SENT}
              and not offer_expired(item, now=now)]
    if not active:
        return {}, set()
    issued = ((Offer.candidate_token != "") & (Offer.candidate_name == Candidate.name)
              & Offer.candidate_email.is_not_distinct_from(Candidate.email)
              & ((Offer.status == OfferStatus.SENT) | issued_link()))
    latest_mail = select(Notification.status).where(
        Notification.channel == "email", Notification.target_type == "offer", Notification.target_id == Offer.id,
        Notification.template == "offer_email_v" + Offer.terms["revision"].as_string(),
        Notification.recipient == Offer.candidate_email, Notification.status != NotificationStatus.MOCKED,
    ).order_by(Notification.id.desc()).limit(1).scalar_subquery()
    rows = select(Offer.id, Offer.status, issued, latest_mail).join(Offer.application).join(
        Application.candidate).where(Offer.id.in_(active))
    labels, reply_ids = {}, set()
    for key, status, can_reply, delivery in session.execute(rows):
        if can_reply:
            reply_ids.add(key)
        if delivery == NotificationStatus.UNKNOWN:
            labels[key] = "邮件待核实，链接有效" if can_reply else "邮件送达待核实"
        elif status == OfferStatus.SENT:
            labels[key] = OFFER_LABELS["sent"] if can_reply else "邮件已发送，链接失效"
        else:
            labels[key] = "链接已签发，待答复" if can_reply else OFFER_LABELS["approved"]
    return labels, reply_ids


def month_day_label(value: datetime) -> str:
    return f"{value.month:02d}月{value.day:02d}日"


def _utc(value: datetime) -> datetime:
    # SQLite drops timezone information from the project's UTC timestamps.
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def appointment_time(value: datetime) -> datetime:
    # 排期生成器写入北京时间；SQLite 去掉时区但保留这个本地钟面时间。
    zone = ZoneInfo(DEFAULT_TIMEZONE)
    return value.replace(tzinfo=zone) if value.tzinfo is None else value.astimezone(zone)


def latest_application_record_id(model, *ordering):
    return (select(model.id).where(model.application_id == Application.id)
            .order_by(*ordering).limit(1).correlate(Application).scalar_subquery())


def latest_interview_id():
    return latest_application_record_id(Interview, Interview.booking_number.desc())


def calendar_end():
    """在读日程时截短已提前结束的预约，历史记录仍保留原计划。"""
    # 反馈时间带时区，SQLite 中的排期存的是北京时间钟面值。
    actual = func.datetime(Interview.feedback["actual_end_at"].as_string(), "+08:00", type_=DateTime)
    early = (Interview.status == InterviewStatus.COMPLETED) & (actual < Interview.confirmed_end_at)
    return case((early, actual), else_=Interview.confirmed_end_at)


def on_calendar():
    # 已在原定开始时间前面完的场次不再出现在原日程中。
    return Interview.status.in_([InterviewStatus.CONFIRMED, InterviewStatus.COMPLETED]) & (
        Interview.confirmed_end_at.is_(None) | (calendar_end() > Interview.confirmed_start_at))


def pending_feedback(now: datetime):
    """预约时间按北京时间存储。只取当前轮已结束、还没提交反馈的面试。"""
    return (
        (Interview.id == latest_interview_id())
        & (Interview.status == InterviewStatus.CONFIRMED)
        & (Interview.confirmed_end_at <= _utc(now).astimezone(ZoneInfo(DEFAULT_TIMEZONE)))
        & (Interview.feedback.is_(None) | (Interview.feedback == JSON.NULL) | (Interview.feedback == {}))
    )


def build_workbench_context(
    session: Session,
    rows: list[dict[str, Any]],
    summary: dict[str, Any],
    *,
    now: datetime | None = None,
    recruitment_type: str = "all",
    status_counts: dict | None = None,
) -> dict[str, Any]:
    now = _utc(now or datetime.now(timezone.utc))
    local_zone = ZoneInfo(DEFAULT_TIMEZONE)
    today = now.astimezone(local_zone).date()
    day_start = datetime.combine(today, time.min, tzinfo=local_zone)
    day_end = day_start + timedelta(days=1)

    application_ids = [row["id"] for row in rows]
    details = select(Application.id, Application.job_id, Interview.id).outerjoin(
        Interview, pending_feedback(now)).where(Application.id.in_(application_ids))
    jobs_and_feedback = {key: (job, pending) for key, job, pending in session.execute(details)} if application_ids else {}
    offers = select(Offer).select_from(Application).join(Offer, Offer.id == latest_application_record_id(
        Offer, Offer.created_at.desc(), Offer.id.desc())).where(Application.id.in_(application_ids))
    scope = select(Application.id).join(Job).where(Job.recruitment_type == recruitment_type)
    pending_offers = session.scalar(select(func.count(Offer.id)).where(Offer.status == OfferStatus.PENDING_APPROVAL,
        Offer.expires_at.is_(None) | (Offer.expires_at > now),
        True if recruitment_type == "all" else Offer.application_id.in_(scope)))
    latest_offers = {offer.application_id: offer for offer in session.scalars(offers)}
    release_labels, _ = offer_release_states(session, latest_offers.values(), now=now)
    onboarding = {key: (registration or {}, count) for key, registration, count in session.execute(
        select(Application.id, Application.extra_data["onboarding"], func.count(OnboardingTask.id))
        .outerjoin(OnboardingTask, (OnboardingTask.application_id == Application.id)
                   & (OnboardingTask.status == OnboardingStatus.OPEN))
        .where(Application.id.in_(application_ids), Application.status.in_(("offer_accepted", "onboarding")))
        .group_by(Application.id))}
    overdue_count = summary.get("overdue")
    if overdue_count is None:
        overdue_count = session.scalar(select(func.count(FollowUpTask.id)).where(
            FollowUpTask.status == FollowUpStatus.OPEN, FollowUpTask.due_at <= now)) or 0

    columns = []
    jobs: dict[int, str] = {}
    for stage_key, label, description, statuses in STAGES:
        if recruitment_type == "internship" and stage_key in {"assessment", "written"}:
            continue
        cards = []
        for row in rows:
            if row["status"] not in statuses:
                continue
            card = dict(row)
            card["job_id"], pending_interview = jobs_and_feedback[row["id"]]
            card["stage"] = stage_key
            card["href"] = f"/candidates/{row['candidate_id']}?recruitment_type={row.get('recruitment_type', 'autumn')}&application_id={row['id']}"
            card["action"] = "查看资料"
            card["action_href"] = card["href"]
            card["tone"] = "neutral"
            card["note"] = ""
            card["facts"] = []
            card["updated_label"] = (
                month_day_label(_utc(row["updated_at"]).astimezone(local_zone))
                if row.get("updated_at") else ""
            )
            if stage_key == "review":
                card["note"] = row.get("evaluation_reason") or {
                    "captured": "简历已入库，请核对岗位要求并完成初筛。",
                    "parsing": "简历正在解析，请稍后查看结果。",
                    "needs_review": "资料需要人工确认，请检查原始证据。",
                    "parsed": "简历已解析，可继续检查资料并评估。",
                    "deduplicated": "已完成查重，可继续评估。",
                    "evaluating": "正在生成辅助评估，请稍后查看结果。",
                    "evaluation_review": "辅助评估已完成，等待人工复核。",
                    "on_hold": "当前投递已暂缓，可查看已有决策记录。",
                }[row["status"]]
                if row.get("evaluation_running"):
                    card["note"] = "已入库，正在进行 AI 评估。可稍后刷新查看结果。"
                elif row.get("can_screen_manually"):
                    card["action"] = "处理初筛"
                elif row["status"] in {"needs_review", "evaluation_review"}:
                    card["tone"] = "warning"
                    card["action"] = "复核证据"
                if row.get("missing_information"):
                    card["facts"].append(("待确认", "；".join(row["missing_information"])))
            elif stage_key in {"assessment", "written"}:
                card["note"] = "发放外部试卷，由 HR 核实并记录结论。"
                card["action"] = "办理考试"
                card["action_href"] = f"/exams?recruitment_type={row.get('recruitment_type', 'autumn')}&application_id={row['id']}"
            elif stage_key == "interview":
                card["tone"] = "info"
                if pending_interview:
                    card["status"], card["status_label"] = "feedback_pending", "待反馈"
                if row.get("interview_id") and row["status"] != "interview_pending":
                    card["action_href"] = f"/interviews?recruitment_type={row.get('recruitment_type', 'autumn')}#interview-{row['interview_id']}"
                    card["action"] = "补充反馈" if card["status"] == "feedback_pending" else "查看面试"
                else:
                    card["action"] = "安排面试"
                if row.get("interview_time"):
                    interview_time = appointment_time(row["interview_time"])
                    card["facts"].append(("面试时间", f"{month_day_label(interview_time)} {interview_time:%H:%M}"))
                card["facts"].append(("负责人", row.get("owner") or "未分配"))
                card["note"] = {
                    "interview_pending": "等待安排面试时段。", "scheduling": "正在协调面试时间。",
                    "interview_confirmed": "面试时间已确认。", "interviewed": "面试已结束，请查看记录。",
                    "feedback_pending": "等待面试官补充面试结论。", "next_round": "等待安排下一轮面试。",
                }[card["status"]]
            elif stage_key == "offer":
                offer = latest_offers.get(row["id"])
                if offer:
                    card["status_label"] = release_labels.get(offer.id, OFFER_LABELS[offer.status.value])
                    card["action_href"] = f"/offers?recruitment_type={row.get('recruitment_type', 'autumn')}&offer_id={offer.id}"
                    card["facts"].append(("预计报到", offer.report_time or "待确认"))
                    card["note"] = "方案经人工审批后发放。" if offer.status in {OfferStatus.DRAFT, OfferStatus.PENDING_APPROVAL} else "查看 Offer 内容与候选人回复。"
                    if offer_expired(offer, now=now):
                        card["status_label"] = OFFER_LABELS["expired"]
                        if offer.status not in {OfferStatus.SENT, OfferStatus.EXPIRED}:
                            card["note"] = "更新有效期后重新提交审批。"
                else:
                    card["note"] = "待准备 Offer 方案，可查看候选人的面试结论。"
                card["action"] = "查看方案" if offer else "查看候选人"
                card["tone"] = "warning"
            else:
                registration, count = onboarding.get(row["id"], ({}, 0))
                if registration.get("state") == "needs_supplement":
                    card["note"] = f"{count} 项入职事项待完成，需补充材料。"
                    card["tone"] = "warning"
                else:
                    card["note"] = f"{count} 项入职事项待完成。" if count else "当前没有未完成的入职事项。"
                card["action"] = "入职跟进"
                card["action_href"] = f"/onboarding?recruitment_type={row.get('recruitment_type', 'autumn')}&application_id={row['id']}"
                card["facts"].append(("负责人", row.get("owner") or "未分配"))
                if day := reporting_day(registration, latest_offers.get(row["id"])):
                    card["facts"].append(("预计报到", day))
            jobs[card["job_id"]] = row["job_title"]
            cards.append(card)
        count = len(cards) if status_counts is None else sum(status_counts.get(status, 0) for status in statuses)
        columns.append({"key": stage_key, "label": label, "description": description, "cards": cards, "count": count})

    order = (Interview.confirmed_start_at, Interview.id)
    today_filter = (
        on_calendar(),
        Interview.confirmed_start_at >= day_start,
        Interview.confirmed_start_at < day_end,
        True if recruitment_type == "all" else Interview.application_id.in_(scope),
    )
    upcoming = (Interview.status == InterviewStatus.CONFIRMED) & (
        func.coalesce(Interview.confirmed_end_at, Interview.confirmed_start_at) >= now.astimezone(local_zone))
    # 总数、下一场和三张卡片取自同一条查询，避免并发增删使位置偏移。
    ranked = select(
        Interview.id, func.row_number().over(order_by=order).label("position"), upcoming.label("upcoming"),
    ).where(*today_filter).subquery()
    schedule = select(
        ranked.c.id, ranked.c.position, func.count().over().label("total"),
        func.min(case((ranked.c.upcoming, ranked.c.position))).over().label("next_position"),
    ).subquery()
    # 下一场靠近末尾时向前补足三条，全天已结束则展示前三条。
    visible = select(schedule).where(
        (schedule.c.position >= func.coalesce(schedule.c.next_position, 1)) |
        (schedule.c.position > schedule.c.total - 3)
    ).order_by(schedule.c.position).limit(3).subquery()
    appointments = session.execute(select(
        Interview, visible.c.total, visible.c.position, visible.c.next_position,
    ).join(visible, Interview.id == visible.c.id).options(
        joinedload(Interview.application).joinedload(Application.candidate).load_only(Candidate.name),
        joinedload(Interview.application).joinedload(Application.job).load_only(Job.title, Job.recruitment_type),
    ).order_by(visible.c.position)).all()
    interview_count = appointments[0].total if appointments else 0
    interviews = [{
        "id": item.id,
        "time": appointment_time(item.confirmed_start_at).strftime("%H:%M"),
        "datetime": appointment_time(item.confirmed_start_at).isoformat(),
        "name": item.application.candidate.name or "待补充姓名",
        "job": item.application.job.title,
        "round": item.round,
        "is_next": position == next_position,
        "timing_label": "当前时段" if appointment_time(item.confirmed_start_at) <= now else "下一场",
        "is_completed": item.status == InterviewStatus.COMPLETED,
        "href": f"/interviews?recruitment_type={item.application.job.recruitment_type}#interview-{item.id}",
    } for item, _, position, next_position in appointments]

    flow = [{"key": key, "label": label, "icon": icon, "count": summary.get("funnel", summary).get(key, 0), "href": href}
        for key, label, icon, href in [
            ("applications", "简历", "file", "/candidates"),
            ("screened", "初筛", "checklist", "/evaluations"),
            ("assessments", "测评", "checklist", "/exams"),
            ("written", "笔试", "file", "/exams"),
            ("interviews", "面试", "calendar", "/interviews"),
            ("offers", "Offer", "audit", "/offers"),
            ("onboarded", "入职", "users", "/onboarding"),
        ] if recruitment_type != "internship" or key not in {"assessments", "written"}]
    return {"workbench": {
        "today": today.isoformat(),
        "date_label": f"{today.month}月{today.day}日 · 周{'一二三四五六日'[today.weekday()]}",
        "timezone": DEFAULT_TIMEZONE,
        "flow": flow,
        "columns": columns,
        "active_count": sum(column["count"] for column in columns),
        "jobs": [{"id": key, "title": title} for key, title in sorted(jobs.items(), key=lambda item: item[1])],
        "interviews": interviews,
        "interview_count": interview_count,
        "overdue_count": overdue_count,
        "reminders": [
            {"label": "待复核", "description": "查看资料与评估证据", "count": summary.get("pending_review", 0), "href": f"/evaluations?recruitment_type={recruitment_type}", "icon": "file"},
            {"label": "待反馈", "description": "补充面试结论", "count": summary.get("pending_feedback", 0), "href": f"/interviews?pending_feedback=true&recruitment_type={recruitment_type}", "icon": "calendar"},
            {"label": "待审批", "description": "查看 Offer 方案", "count": pending_offers + summary.get("team_pending", 0), "href": "/offers", "icon": "audit"},
        ],
    }}
