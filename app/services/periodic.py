"""单进程 Demo 定时扫描入口，无需打开业务页面。"""
from datetime import timedelta, timezone

from sqlalchemy import case, func, select, update
from sqlalchemy.orm import aliased, load_only

from app.models import Application, ApplicationStatus, AuditLog, Candidate, EvaluationAttempt, FollowUpStatus, FollowUpTask, Notification, NotificationStatus, Offer, OfferStatus, OnboardingTask, OnboardingStatus, Interview, sqlite_timestamp, utc_now
from app.services.followups import DEFAULT_FOLLOWUP_RULES, FollowUpRule, scan_followups
from app.services.meetings import renew_invitations
from app.services.onboarding import preparation_due, recover_supplement_tasks, reporting_day
from app.services.offers import notify_internal, offer_expired, record_offer_delivery
from app.services.workflow import get_or_create_follow_up, write_audit_log
from app.workbench import appointment_time, latest_application_record_id, pending_feedback

BATCH_SIZE = 500
REVIEW_STATUSES = (ApplicationStatus.CAPTURED, ApplicationStatus.NEEDS_REVIEW, ApplicationStatus.EVALUATION_REVIEW)
REVIEW_RULES = {r.code: r for r in DEFAULT_FOLLOWUP_RULES if set(r.statuses).intersection(REVIEW_STATUSES)}

RULES = DEFAULT_FOLLOWUP_RULES + (
    FollowUpRule("exam_pending", ("assessment_pending", "written_pending"), ("status_changed_at",), timedelta(hours=48),
                 "测评或笔试待跟进", "核实发放及 HR 结论", "{candidate_name} 的考试阶段需要 HR 核实"),
    FollowUpRule("offer_approval_pending", ("offer_pending",), ("offer_updated_at", "status_changed_at"), timedelta(hours=24),
                 "Offer 待审批", "请审批人核对已提交的条款", "有 Offer 等待审批超过 24 小时，请登录查看。"),
    FollowUpRule("offer_release_pending", ("offer_approved",), ("offer_updated_at",), timedelta(hours=48),
                 "已审批 Offer 待跟进", "核对有效期和转交情况，跟进候选人答复", "{candidate_name} 的 Offer 已审批，请核对发放和答复情况"),
    FollowUpRule("onboarding_pending", ("onboarding",), ("status_changed_at",), timedelta(days=2),
                 "入职办理待跟进", "核对材料、准备状态与到岗日期", "{candidate_name} 的入职准备需要核实"),
)


def _followup_target(model, *, keep_unknown=False):
    # 旧库可能复用编号。时间相同须有审计证明先建档、后提醒。
    task = FollowUpTask
    born, created = sqlite_timestamp(model.created_at), sqlite_timestamp(task.created_at)

    def event_id(aggregate, kind, key, action):
        return (select(aggregate(AuditLog.id)).where(
            AuditLog.owner_user_id == task.owner_user_id, AuditLog.entity_type == kind, AuditLog.entity_id == key,
            AuditLog.action == action, sqlite_timestamp(AuditLog.created_at) >= created)
            .correlate(task).scalar_subquery())

    target = event_id(func.max, task.target_type, task.target_id, task.target_type + ".created")
    reminder = event_id(func.min, "follow_up_task", task.id, "follow_up.created")
    if keep_unknown and model is Application:
        # 办结早于建档可以排除旧提醒，办结晚于建档不能证明归属。
        resolved = event_id(func.max, "follow_up_task", task.id, "follow_up.resolved")
        reminder = func.coalesce(reminder, case((task.status == FollowUpStatus.RESOLVED, resolved)))
    # 同秒缺少审计时，保留原待办和去重结果，但不开放档案或办理入口。
    ordered = func.coalesce(target < reminder, keep_unknown)
    return (model.id == task.target_id) & ((born < created) | ((born == created) & ordered))


def followup_application_id():
    def linked(model):
        field = model.id if model is Application else model.application_id
        return select(field).where(_followup_target(model)).correlate(FollowUpTask).scalar_subquery()

    return case({"application": linked(Application), "offer": linked(Offer),
                 "onboarding": linked(OnboardingTask), "interview": linked(Interview)}, value=FollowUpTask.target_type)


def archive_review_tasks(session, candidate_id, archived):
    # 归档暂停的任务没有完成时间。人工完成或已转入下一阶段的任务不能重新打开。
    rows = (select(FollowUpTask, Application.status, Application.owner)
            .join(Application, _followup_target(Application))
            .where(Application.candidate_id == candidate_id, FollowUpTask.target_type == "application",
                   FollowUpTask.rule_code.in_(REVIEW_RULES), FollowUpTask.resolved_at.is_(None),
                   FollowUpTask.status == (FollowUpStatus.OPEN if archived else FollowUpStatus.RESOLVED)))
    if not archived:
        # 旧库会同时保留多天的提醒，只恢复最后一期，最后一期已人工完成时不重开前一期。
        newer = aliased(FollowUpTask)
        rows = rows.where(~select(newer.id).where(
            newer.target_type == FollowUpTask.target_type, newer.target_id == FollowUpTask.target_id,
            newer.rule_code == FollowUpTask.rule_code, newer.window_key > FollowUpTask.window_key).exists())
    for task, status, owner in session.execute(rows):
        if archived:
            task.status = FollowUpStatus.RESOLVED
        elif status.value in REVIEW_RULES[task.rule_code].statuses:
            task.status, task.owner = FollowUpStatus.OPEN, owner


def _arrival_due(application, day, now):
    record = {"id": application.id, "status": application.status.value, "onboarding_date": day}
    return next((item["due_at"].astimezone(timezone.utc) for item in scan_followups([record], now=now)
                 if item["rule_code"] == "onboarding_approaching"), None)


def reschedule_arrival(session, application, registration, now):
    """改期时即刻调整未结提醒，同一窗口不重复发通知。人工完成记录始终保留。"""
    tasks = session.scalars(select(FollowUpTask).join(Application, _followup_target(Application)).where(
        Application.id == application.id, FollowUpTask.target_type == "application",
        FollowUpTask.rule_code == "onboarding_approaching", FollowUpTask.status == FollowUpStatus.OPEN
    ).order_by(FollowUpTask.id.desc())).all()
    due = _arrival_due(application, registration["expected_date"], now)
    if tasks and due:
        tasks.pop(0).due_at = due
    else:
        # 当天重新调回近期时，只为新的报到安排生成一次提醒。
        registration["date_revision"] = registration["revision"]
    for task in tasks:
        task.status, task.resolved_at = FollowUpStatus.RESOLVED, now


def can_retry_followup(session, task):
    if not task or task.status != FollowUpStatus.OPEN:
        return False
    app = session.scalar(select(Application).join(FollowUpTask, Application.id == followup_application_id())
                         .where(FollowUpTask.id == task.id))
    if not app:
        return False
    if task.target_type != "application" or (task.rule_code not in REVIEW_RULES and task.rule_code != "onboarding_approaching"):
        return True
    if task.rule_code in REVIEW_RULES:
        return not app.candidate.archived and app.status.value in REVIEW_RULES[task.rule_code].statuses
    # 报到日可能在两次扫描之间变化，重试时复用扫描规则。
    offer = next((o for o in app.offers if o.status == OfferStatus.ACCEPTED), None)
    day = reporting_day((app.extra_data or {}).get("onboarding", {}), offer)
    return task.due_at is not None and _arrival_due(app, day, utc_now()) == _utc(task.due_at)


def run_account_followups(session_factory, *, now=None):
    from app.models import User
    from app.ownership import account_scope
    from app.services.auth import current_user_id
    with session_factory() as session:
        user_ids = session.scalars(select(User.id).where(User.is_active.is_(True))).all()
    total = 0
    for user_id in user_ids:
        token = current_user_id.set(user_id)
        try:
            with account_scope(user_id):
                total += run_followups(session_factory, now=now)
        finally:
            current_user_id.reset(token)
    return total


def recover_inflight(session):
    renew_invitations(session)
    for item in session.scalars(select(Interview).where(Interview.meeting_status == "real_creating")):
        item.meeting_status = "real_unknown"
        write_audit_log(session, actor="系统恢复", action="interview.meeting_interrupted", entity_type="interview", entity_id=item.id)
    for item in session.scalars(select(Interview).where(Interview.meeting_status.in_(["real_updating", "real_cancelling"]))):
        item.meeting_status = "real_update_unknown" if item.meeting_status == "real_updating" else "real_cancel_unknown"
        write_audit_log(session, actor="系统恢复", action="interview.meeting_change_interrupted", entity_type="interview", entity_id=item.id)
    for item in session.scalars(select(Notification).where(Notification.status == NotificationStatus.SENDING)):
        item.status, item.error_message = NotificationStatus.UNKNOWN, "上次发送中断，需人工核实送达后才能重试"
        write_audit_log(session, actor="系统恢复", action="notification.interrupted", entity_type="notification", entity_id=item.id)
    receipts = select(Notification).join(Offer, Notification.target_id == Offer.id).where(
        Notification.channel == "email", Notification.target_type == "offer", Notification.status == NotificationStatus.SENT,
        Offer.sent_at.is_(None), Offer.candidate_token.is_not(None),
        Notification.template == "offer_email_v" + Offer.terms["revision"].as_string(),
        Offer.status.in_((OfferStatus.APPROVED, OfferStatus.ACCEPTED, OfferStatus.DECLINED, OfferStatus.EXPIRED)),
    ).order_by(Notification.created_at, Notification.id)
    for mail in session.scalars(receipts):
        record_offer_delivery(session, mail.target_id, mail, actor="系统恢复")
    session.execute(update(EvaluationAttempt).where(EvaluationAttempt.status == "running").values(status="failed", error="上次评估中断，可重新评估"))
    recover_supplement_tasks(session)
    _recover_onboarding_deadlines(session)


def _recover_onboarding_deadlines(session):
    """旧版延期只改登记。校准未结事项，重启不能顺延原有的三天期限。"""
    now = utc_now()
    active = (select(Application, Offer).join(Application.offers)
              .where(Application.status == ApplicationStatus.ONBOARDING, Offer.status == OfferStatus.ACCEPTED)
              .options(load_only(Application.status, Application.owner, Application.extra_data,
                                 Application.created_at, Application.status_changed_at),
                       load_only(Offer.status, Offer.report_time)))
    tasks = active.add_columns(OnboardingTask).join(Offer.onboarding_tasks).where(
        OnboardingTask.status == OnboardingStatus.OPEN)
    for app, offer, task in session.execute(tasks):
        day = reporting_day((app.extra_data or {}).get("onboarding", {}), offer)
        if day:
            due = preparation_due(day, now)
            if not task.due_at or _utc(task.due_at) > due:
                task.due_at = due

    # 旧版自动关闭和人工办结都有完成时间，只有后者记办结审计。两种提醒均按天去重。
    events = select(AuditLog.id).where(
        AuditLog.owner_user_id == FollowUpTask.owner_user_id, AuditLog.entity_type == "follow_up_task",
        AuditLog.entity_id == FollowUpTask.id,
        sqlite_timestamp(AuditLog.created_at) >= sqlite_timestamp(FollowUpTask.created_at))
    auto_closed = ((FollowUpTask.status == FollowUpStatus.RESOLVED)
                   & (FollowUpTask.window_key >= (now - timedelta(days=1)).isoformat())
                   & events.where(AuditLog.action == "follow_up.created").exists()
                   & ~events.where(AuditLog.action == "follow_up.resolved").exists())
    reminders = active.add_columns(FollowUpTask).join(FollowUpTask, _followup_target(Application)).where(
        FollowUpTask.target_type == "application",
        FollowUpTask.rule_code.in_(("onboarding_approaching", "onboarding_pending")),
        (FollowUpTask.status == FollowUpStatus.OPEN) | auto_closed)
    for app, offer, task in session.execute(reminders):
        info = (app.extra_data or {}).get("onboarding", {})
        row = {"id": app.id, "status": app.status.value, "onboarding_date": reporting_day(info, offer),
               "status_changed_at": _utc(app.status_changed_at)}
        desired = {d["rule_code"]: d for d in scan_followups([row], rules=RULES, now=now)}
        current = desired.get("onboarding_approaching") or desired.get("onboarding_pending")
        if not current or current["rule_code"] != task.rule_code:
            if task.status == FollowUpStatus.OPEN:
                task.status = FollowUpStatus.RESOLVED
                task.resolved_at = None if current and task.rule_code == "onboarding_pending" else now
            continue
        if task.status == FollowUpStatus.RESOLVED:
            if not _same_window(task, _window_key(current, app.created_at, info.get("date_revision"))):
                continue
            task.status, task.resolved_at, task.owner = FollowUpStatus.OPEN, None, app.owner
        due = current["due_at"].astimezone(timezone.utc)
        if _utc(task.due_at) != due:
            task.due_at = due


def _window_key(entry, created_at, date_revision):
    # 旧库可能复用投递编号。加上投递创建时间，交接经办人时仍是同一份投递。
    revision = f"@{date_revision}" if entry["rule_code"] == "onboarding_approaching" and date_revision else ""
    return f"{entry['window_key']}{revision}/{created_at.isoformat()}"


def _same_window(task, window):
    return task.window_key in (window, window.partition("/")[0])


def run_followups(session_factory, *, now=None):
    started_at = utc_now()
    now = now or started_at
    with session_factory() as session:
        close_legacy_followups(session, now=now)
        session.commit()
        return _scan_applications(session, now, started_at)


def _scan_applications(session, now, started_at):
    # 保留已结束的最新单据，避免过期后退回到仅按投递时间催审批。
    latest_offer = latest_application_record_id(Offer, Offer.created_at.desc(), Offer.id.desc())
    # 归档后停止初筛和评估催办，仍需办理的面试、签发和入职不受影响。
    trackable = Candidate.archived.is_(False) | Application.status.not_in(REVIEW_STATUSES)
    statuses = [s for s in ApplicationStatus if any(s.value in rule.statuses for rule in RULES)]
    query = (select(Application, Candidate.name, Offer, Interview.confirmed_end_at).join(Application.candidate)
             .outerjoin(Offer, Offer.id == latest_offer)
             .outerjoin(Interview, pending_feedback(now))
             .where(trackable, Application.status.in_(statuses) | Interview.id.is_not(None))
             .options(load_only(Offer.status, Offer.updated_at, Offer.expires_at, Offer.report_time))
             .order_by(Application.id).limit(BATCH_SIZE))
    new = after_id = 0
    while True:
        # 发通知前读完本批并释放游标。按编号续查，期间删除或归档投递也不会跳行。
        batch = session.execute(query.where(Application.id > after_id)).all()
        last_id = batch[-1][0].id if len(batch) == BATCH_SIZE else None
        rows = []
        sources = {}
        date_revisions = {}
        for application, name, offer, end in batch:
            extra = (application.extra_data or {}).get("onboarding", {})
            if extra.get("date_revision"):
                date_revisions[application.id] = extra["date_revision"]
            status = application.status.value
            if (offer and application.status in {ApplicationStatus.OFFER_PENDING, ApplicationStatus.OFFER_SENT}
                    and offer_expired(offer, now=now)):
                continue
            if application.status == ApplicationStatus.OFFER_PENDING and offer:
                if offer.status not in {OfferStatus.PENDING_APPROVAL, OfferStatus.APPROVED}:
                    continue
                if offer.status == OfferStatus.APPROVED:
                    status = "offer_approved"
            if end:
                status = "feedback_pending"
            sources[application.id] = (application.created_at, application.updated_at, application.candidate_id, name)
            rows.append({"id": application.id, "status": status, "candidate_name": name,
                         "offer_updated_at": _utc(offer.updated_at) if offer else None,
                         "owner": application.owner, "created_at": _utc(application.created_at), "applied_at": _utc(application.applied_at),
                         "status_changed_at": _utc(application.status_changed_at), "onboarding_date": reporting_day(extra, offer),
                         "interview_end_at": appointment_time(end) if end else None})
        desired = scan_followups(rows, rules=RULES, now=now)
        # 临近入职时优先显示有具体报到日的提醒，不再叠加通用催办。
        approaching = {d["target_id"] for d in desired if d["rule_code"] == "onboarding_approaching"}
        desired = [d for d in desired if d["rule_code"] != "onboarding_pending" or d["target_id"] not in approaching]
        for entry in desired:
            key = entry["target_id"]
            entry["window_key"] = _window_key(entry, sources[key][0], date_revisions.get(key))
        existing = _reconcile_followups(session, desired, after_id, last_id, now=now, started_at=started_at,
                                        approaching=approaching)
        session.commit()
        for entry in desired:
            if (entry["target_id"], entry["rule_code"]) in existing:
                continue
            task, created = get_or_create_follow_up(session, {
                "target_type": "application", "target_id": entry["target_id"], "rule_code": entry["rule_code"],
                "window_key": entry["window_key"], "owner": entry["owner"],
                "due_at": entry["due_at"].astimezone(timezone.utc), "reason": entry["reason"],
                "suggested_action": entry["suggested_action"], "reminder_draft": entry["message_draft"],
                "next_check_at": entry["next_check_at"].astimezone(timezone.utc),
            }, actor="定时跟进程序")
            if created:
                # 新提醒已取得写锁。重新核对扫描来源，避免发送上一条期间投递已被清除或换人。
                current = session.execute(select(Application.created_at, Application.updated_at, Application.candidate_id,
                    Candidate.name).join(Application.candidate).where(Application.id == task.target_id, trackable)).first()
                if current != sources[task.target_id]:
                    session.rollback()
                    continue
                # 与提醒一起提交“发送中”，再释放写锁调用企业微信。
                notify_internal(session, title=task.reason, content=task.reminder_draft, target_type="follow_up",
                                target_id=task.id, dedupe_template="internal_status")
                new += 1
        session.commit()
        if last_id is None:
            return new
        after_id = last_id


def _reconcile_followups(session, desired, after_id, last_id, *, now, started_at, approaching):
    """关闭失效提醒，返回本期已经提醒过的投递和规则，手工完成的也不重发。"""
    active = {(d["target_id"], d["rule_code"]): d["window_key"] for d in desired}
    codes = {r.code for r in RULES}
    # 按同一编号区间核对，覆盖中间和末尾已不符合规则的投递及被删除的投递。
    existing = set()
    relevant = FollowUpTask.status == FollowUpStatus.OPEN
    if active:
        # 同一投递的旧提醒只有窗口时间，手动完成后也要参与去重。
        relevant |= FollowUpTask.window_key.between(min(active.values()).partition("/")[0], max(active.values()))
    # 外连接保留失效提醒。若编号已被另一份投递复用，旧提醒匹配不到当前投递。
    tasks = (select(FollowUpTask.id, Application.id.label("application_id"), FollowUpTask.rule_code,
                    FollowUpTask.window_key, FollowUpTask.status, FollowUpTask.resolved_at)
             .outerjoin(Application, _followup_target(Application, keep_unknown=True))
             .where(FollowUpTask.target_type == "application", FollowUpTask.target_id > after_id, relevant))
    if last_id is not None:
        tasks = tasks.where(FollowUpTask.target_id <= last_id)
    for group in session.execute(tasks.execution_options(yield_per=BATCH_SIZE)).partitions():
        closing, resuming = [], []
        for task in group:
            key = (task.application_id, task.rule_code)
            window = active.get(key)
            if window and _same_window(task, window):
                existing.add(key)
                if (task.rule_code == "onboarding_pending" and task.status == FollowUpStatus.RESOLVED
                        and task.resolved_at is None):
                    resuming.append(task.id)
            elif (task.status == FollowUpStatus.OPEN and task.rule_code in codes
                  and (window is None or task.rule_code in REVIEW_RULES
                       or task.rule_code in {"onboarding_approaching", "onboarding_pending"})):
                closing.append(task.id)
        if resuming:
            owner = select(Application.owner).where(_followup_target(Application)).scalar_subquery()
            session.execute(update(FollowUpTask).where(
                FollowUpTask.id.in_(resuming), FollowUpTask.status == FollowUpStatus.RESOLVED,
                FollowUpTask.resolved_at.is_(None), FollowUpTask.updated_at <= started_at
            ).values(status=FollowUpStatus.OPEN, owner=owner))
        if closing:
            # 旧库归档后仍有未办提醒。与直接归档一样只暂停，不写完成时间。
            archived = select(Application.id).join(Application.candidate).where(
                Candidate.archived, Application.status.in_(REVIEW_STATUSES))
            paused = FollowUpTask.rule_code.in_(REVIEW_RULES) & FollowUpTask.target_id.in_(archived)
            # 临近提醒仅暂停通用催办，同一窗口内恢复原待办，不重复通知。
            paused |= (FollowUpTask.rule_code == "onboarding_pending") & FollowUpTask.target_id.in_(approaching)
            # 只关闭扫描开始后未变动的任务，避免覆盖刚恢复的提醒或人工处理结果。
            close = update(FollowUpTask).where(FollowUpTask.id.in_(closing),
                FollowUpTask.status == FollowUpStatus.OPEN, FollowUpTask.updated_at <= started_at
            ).values(status=FollowUpStatus.RESOLVED, resolved_at=case((paused, None), else_=now))
            session.execute(close.execution_options(synchronize_session="fetch"))
    return existing


def _utc(value):
    return value.replace(tzinfo=timezone.utc) if value and value.tzinfo is None else value


def close_legacy_followups(session, *, now=None):
    now = (now or utc_now()).astimezone(timezone.utc)
    session.flush()  # 将刚办完的入职事项纳入本次查询。
    offer = select(Offer.id).where(_followup_target(Offer, keep_unknown=True),
        Offer.status.in_((OfferStatus.PENDING_APPROVAL, OfferStatus.SENT)),
        (FollowUpTask.rule_code != "offer_approval_pending") | (Offer.status == OfferStatus.PENDING_APPROVAL),
        (FollowUpTask.rule_code != "offer_confirmation_pending") | (Offer.status == OfferStatus.SENT),
        Offer.expires_at.is_(None) | (Offer.expires_at > now)).exists()
    onboarding = select(OnboardingTask.id).join(OnboardingTask.offer).join(Offer.application).where(
        _followup_target(OnboardingTask, keep_unknown=True), OnboardingTask.status == OnboardingStatus.OPEN,
        Application.status == ApplicationStatus.ONBOARDING).exists()
    closed = ((FollowUpTask.target_type == "offer") & ~offer) | ((FollowUpTask.target_type == "onboarding") & ~onboarding)
    tasks = select(FollowUpTask).where(FollowUpTask.status == FollowUpStatus.OPEN, closed)
    for group in session.scalars(tasks.execution_options(yield_per=BATCH_SIZE)).partitions():
        for task in group:
            task.status, task.resolved_at = FollowUpStatus.RESOLVED, now
        session.flush()
