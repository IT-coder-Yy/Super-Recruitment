"""面试预约、改期和取消。线下安排只写本地日历，线上请求单独核实。"""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from sqlalchemy import case, func, literal, select, update
from sqlalchemy.orm import Session, aliased

from app.adapters.tencent_meeting import CLOSED_STATES, MeetingError, MeetingQuotaError, TencentMeetingAdapter, verified_meeting
from app.config import session_secret
from app.models import (Application, ApplicationStatus, Candidate, FollowUpStatus, FollowUpTask, Interview,
                        InterviewSlot, InterviewSlotStatus, InterviewStatus, Notification, NotificationStatus)
from app.services.auth import current_actor
from app.services.scheduling import (DEFAULT_BUFFER_MINUTES, BookingTokenError, create_booking_token, is_slot_available,
                                     verify_booking_token)
from app.services.workflow import add_interview_slot, lock_record, transition_application, write_audit_log
from app.workbench import appointment_time, calendar_end


CREATION_PENDING = {"real_creating", "real_unknown"}
CHANGE_PENDING = {"real_updating", "real_update_unknown", "real_cancelling", "real_cancel_unknown"}
PENDING = CREATION_PENDING | CHANGE_PENDING


def meeting_entry(interview: Interview | None) -> tuple[str | None, str | None]:
    """历史链接只作记录。超过预定时间不代表已核实外部会议结束。"""
    if not interview or interview.meeting_status != "real_created":
        return None, None
    if interview.status == InterviewStatus.NO_SHOW:
        return None, "候选人未到场，请核实腾讯会议是否已结束"
    if not interview.meeting_url or (interview.meeting_request or {}).get("ended"):
        return None, "腾讯会议已结束"
    if interview.confirmed_end_at and appointment_time(interview.confirmed_end_at) <= datetime.now(timezone.utc):
        return None, "已过预定时段，请核实会议状态"
    return interview.meeting_url, None


def replace_invitation(session: Session, interview: Interview, *, actor: str = "HR") -> None:
    interview.booking_token = create_booking_token({"application_id": interview.application_id}, session_secret())
    write_audit_log(session, actor=actor, action="interview.booking_reissued", entity_type="interview",
                    entity_id=interview.id, details={"reason": "收件人或预约内容变化"})


def renew_invitations(session: Session, candidate_id: int | None = None) -> bool:
    # 只换链接，保留原截止时间、时段和待核实的建会请求。
    pending = select(Interview).join(Interview.application).where(
        Application.status == ApplicationStatus.SCHEDULING,
        Interview.status.in_([InterviewStatus.DRAFT, InterviewStatus.INVITED]),
        Interview.confirmed_start_at.is_(None), Interview.booking_token.is_not(None),
        Interview.booking_token_expires_at > datetime.now(timezone.utc))
    if candidate_id is not None:
        pending = pending.where(Application.candidate_id == candidate_id)
    else:
        # 升级前可能已更正邮箱。只核对当前链接的实际邮件，忽略此前轮次。
        pending = pending.join(Application.candidate).where(select(Notification.id).where(
            Notification.target_type == "interview", Notification.target_id == Interview.id,
            Notification.channel == "email", Notification.status != NotificationStatus.MOCKED,
            Notification.template == "interview_invite_" + func.substr(Interview.booking_token, -24),
            Notification.recipient.is_distinct_from(Candidate.email)).exists())
    renewed = False
    for interview in session.scalars(pending):
        try:
            verify_booking_token(interview.booking_token, session_secret())
        except BookingTokenError:
            continue
        replace_invitation(session, interview, actor="HR" if candidate_id is not None else "系统恢复")
        renewed = True
    return renewed


def configure_interview(session: Session, interview: Interview, meeting_mode: str, location: str, interviewer: str) -> bool:
    """重签不带参数时沿用原安排。变更方式、地点或面试官时需换发链接。"""
    mode, location, interviewer = meeting_mode.strip(), location.strip(), interviewer.strip()
    if not (mode or location or interviewer):
        return False
    if mode not in {"onsite", "tencent"}:
        raise ValueError("请选择腾讯会议或线下面试")
    if mode == "onsite" and not (location and interviewer):
        raise ValueError("线下面试请填写面试地点和面试官")
    if not interviewer:
        raise ValueError("请填写面试官")
    if mode == "tencent" and location:
        raise ValueError("线上面试无需地点，请清空地点或选择线下面试")
    if len(location) > 300 or len(interviewer) > 100 or any(c in location + interviewer for c in "\r\n"):
        raise ValueError("面试地点最多 300 字，面试官最多 100 字，均请填写单行文字")
    request = {"mode": mode, "location": location} if mode == "onsite" else None
    people = [{"name": interviewer}]
    if interview.meeting_request == request and (interview.interviewers or []) == people:
        return False
    interview.meeting_request, interview.interviewers = request, people
    write_audit_log(session, actor="HR", action="interview.arranged", entity_type="interview",
                    entity_id=interview.id, after_data={"mode": mode, "location": location, "interviewer": interviewer})
    return True


def _same_resource(invite):
    def names(record):
        people = func.json_each(record.interviewers).table_valued("value")
        name = func.trim(func.json_extract(people.c.value, "$.name")).collate("NOCASE")
        return select(name.label("name")).select_from(people).where(name != "").correlate(record)

    requested = names(invite)
    people = names(Interview)
    same_interviewer = people.where(people.selected_columns.name.in_(requested)).exists()
    # 旧记录未填面试官时，保留原有的同账号占用规则。
    same_owner = Interview.owner_user_id.is_not_distinct_from(invite.owner_user_id)
    unspecified = same_owner & (~requested.exists() | ~people.exists())
    room = func.trim(invite.meeting_request["location"].as_string())
    same_room = (room != "") & (func.trim(Interview.meeting_request["location"].as_string()).collate("NOCASE") == room)
    # 一人可投递多个岗位。只按本账号的档案编号判断，不在账号间匹配姓名或联系方式。
    target = aliased(Application)
    same_candidate = select(1).join_from(Application, target, Application.candidate_id == target.candidate_id).where(
        Application.id == Interview.application_id, target.id == invite.application_id,
    ).exists()
    return unspecified | same_interviewer | same_room | (same_owner & same_candidate)


def _occupied_by_invite(session: Session, ids: list[int] | None, *, window: tuple[datetime, datetime] | None = None):
    request = Interview.meeting_request
    # 线上会议在平台核实结束之前仍保留原占用，即便已提交提前反馈。
    end_at = case((Interview.meeting_status == "real_created", Interview.confirmed_end_at), else_=calendar_end())
    query = select(
        Interview.confirmed_start_at, end_at, Interview.meeting_status,
        request["start_time"].as_string(), request["end_time"].as_string(),
        request["change", "start_time"].as_string(), request["change", "end_time"].as_string(),
    ).where(
        Interview.status != InterviewStatus.CANCELLED,
        (Interview.status != InterviewStatus.NO_SHOW) | (Interview.meeting_status == "real_created"),
        (Interview.confirmed_start_at.is_not(None)) | Interview.meeting_status.in_(PENDING),
    )
    if window:
        # 只核对本页时段及其缓冲区。变更中的会议另有拟改时间，仍须保留新旧两段。
        start, end = window
        overlap = (Interview.confirmed_end_at > start) & (Interview.confirmed_start_at < end)
        query = query.where(overlap | Interview.meeting_status.in_(PENDING))
    if ids is not None:
        # 一次查完本页各邀请共用资源的忙闲，不跨账号读取人员或会议内容。
        invite = aliased(Interview)
        query = query.add_columns(invite.id).join_from(Interview, invite, Interview.id != invite.id).where(
            invite.id.in_(ids), _same_resource(invite))
        rows = session.connection().execute(query)
    else:
        rows = session.execute(query.add_columns(literal(None)))
    grouped = defaultdict(list)
    for start, end, status, held_start, held_end, new_start, new_end, key in rows:
        intervals = grouped[key]
        if start and end and end <= start:
            continue
        if start:
            intervals.append({"start_at": start, "end_at": end})
        elif held_start:
            intervals.append({"start_at": datetime.fromisoformat(held_start), "end_at": datetime.fromisoformat(held_end)})
        if status in CHANGE_PENDING and new_start:
            intervals.append({"start_at": datetime.fromisoformat(new_start), "end_at": datetime.fromisoformat(new_end)})
    return grouped


def occupied_intervals(session: Session, interview: Interview | None = None) -> list[dict]:
    if interview is None:
        return _occupied_by_invite(session, None)[None]
    return _occupied_by_invite(session, [interview.id])[interview.id]


def available_slots_by_invite(session: Session, interviews: list[Interview], now: datetime) -> dict[int, list[InterviewSlot]]:
    """HR 列表和候选人预约页使用同一时钟、占用范围和缓冲时间。"""
    upcoming = {item.id: [slot for slot in item.slots if slot.status == InterviewSlotStatus.AVAILABLE
                          and appointment_time(slot.start_at) > now] for item in interviews}
    slots = [slot for group in upcoming.values() for slot in group]
    if not slots:
        return upcoming
    buffer = timedelta(minutes=DEFAULT_BUFFER_MINUTES)
    window = (min(appointment_time(slot.start_at) for slot in slots) - buffer,
              max(appointment_time(slot.end_at) for slot in slots) + buffer)
    busy = _occupied_by_invite(session, [key for key, group in upcoming.items() if group], window=window)
    return {key: sorted((slot for slot in group if is_slot_available(
        slot.start_at, slot.end_at, busy[key], buffer_minutes=DEFAULT_BUFFER_MINUTES
    )), key=lambda slot: slot.start_at) for key, group in upcoming.items()}


def available_slots(session: Session, interview: Interview) -> list[InterviewSlot]:
    """打开邀请时排除过期及已占用的时段。正式确认仍会加锁后复查。"""
    return available_slots_by_invite(session, [interview], datetime.now(timezone.utc))[interview.id]


def release_slots(interview: Interview) -> None:
    for slot in interview.slots:
        slot.status = InterviewSlotStatus.RELEASED


def resolve_feedback_reminders(session: Session, interview: Interview, now: datetime) -> None:
    session.execute(update(FollowUpTask).where(
        FollowUpTask.target_type == "application", FollowUpTask.target_id == interview.application_id,
        FollowUpTask.rule_code == "interview_feedback_pending", FollowUpTask.status == FollowUpStatus.OPEN,
    ).values(status=FollowUpStatus.RESOLVED, resolved_at=now))


def complete_booking(session: Session, interview: Interview, slot: InterviewSlot, url: str | None):
    onsite = (interview.meeting_request or {}).get("mode") == "onsite"
    for item in interview.slots:
        item.status = InterviewSlotStatus.CONFIRMED if item.id == slot.id else InterviewSlotStatus.RELEASED
    interview.confirmed_start_at, interview.confirmed_end_at = slot.start_at, slot.end_at
    interview.status, interview.meeting_url = InterviewStatus.CONFIRMED, url
    interview.meeting_status = "onsite_confirmed" if onsite else "real_created"
    interview.calendar_status = "local_created"
    interview.booking_token = None
    if interview.application.status == ApplicationStatus.SCHEDULING:
        transition_application(session, interview.application_id, ApplicationStatus.INTERVIEW_CONFIRMED,
                               actor="候选人预约")
    write_audit_log(session, actor="候选人", action="interview.confirmed", entity_type="interview",
                    entity_id=interview.id, after_data={"start_at": slot.start_at.isoformat(), "meeting_mode": "onsite" if onsite else "real"})


def _audit(session, interview, action, **details):
    write_audit_log(session, actor="会议程序", action=f"interview.meeting_{action}",
                    entity_type="interview", entity_id=interview.id,
                    details={"attempt_id": (interview.meeting_request or {}).get("attempt_id"), **details})


def create_real_booking(session: Session, interview: Interview, slot: InterviewSlot, *, retry: bool = False):
    interview = lock_record(session, Interview, interview.id)
    if interview.status not in {InterviewStatus.DRAFT, InterviewStatus.INVITED} or interview.confirmed_start_at:
        raise ValueError("本轮预约已处理，不能重复建会")
    if interview.meeting_status in PENDING or interview.meeting_id:
        raise ValueError("已有建会请求待核实，请查询已有会议，勿重新创建")
    if retry != (interview.meeting_status == "real_failed"):
        raise ValueError("请由 HR 从失败记录明确重试")
    if slot.interview_id != interview.id or slot.status != InterviewSlotStatus.AVAILABLE:
        raise ValueError("预约时段已不可用")
    if interview.application.status != ApplicationStatus.SCHEDULING:
        raise ValueError("投递已不在预约阶段")
    start, end = appointment_time(slot.start_at), appointment_time(slot.end_at)
    if start <= datetime.now(timezone.utc):
        raise ValueError("预约时段已过期，请重新安排")
    if not is_slot_available(start, end, occupied_intervals(session, interview), buffer_minutes=DEFAULT_BUFFER_MINUTES):
        raise ValueError("该时段已被占用，请重新选择")
    previous = interview.meeting_request or {}
    if previous.get("mode") == "onsite":
        interview.meeting_request = {**previous, "revision": uuid4().hex, "slot_id": slot.id}
        complete_booking(session, interview, slot, None)
        session.commit()
        return interview
    adapter = TencentMeetingAdapter()
    if retry and previous.get("account_fingerprint") != adapter.account_fingerprint:
        raise ValueError("会议账号配置已变化，请恢复原配置后重试")
    attempt = uuid4().hex
    snapshot = {
        "attempt_id": attempt, "slot_id": slot.id,
        "subject": f"{interview.application.job.title[:60]}面试 · TF-{attempt}",
        "start_time": start.isoformat(), "end_time": end.isoformat(),
        "account_fingerprint": adapter.account_fingerprint,
    }
    interview.meeting_request, interview.meeting_status = snapshot, "real_creating"
    _audit(session, interview, "requested", retry=retry, previous_attempt=previous.get("attempt_id"),
           request={key: snapshot[key] for key in ("slot_id", "subject", "start_time", "end_time")})
    interview_id = interview.id
    # 先持久化占用，再释放 SQLite 写锁；中断后也不能重发。
    session.commit()
    try:
        result = adapter.create_meeting(snapshot)
    except Exception as exc:
        interview = lock_record(session, Interview, interview_id)
        if (interview.meeting_request or {}).get("attempt_id") == attempt and interview.meeting_status in CREATION_PENDING:
            certain_failure = isinstance(exc, MeetingError) and not exc.uncertain
            interview.meeting_status = "real_failed" if certain_failure else "real_unknown"
            if isinstance(exc, MeetingQuotaError):
                interview.meeting_request = {**snapshot, "quota_exhausted": True}
            _audit(session, interview, "failed" if certain_failure else "unknown", error_type=type(exc).__name__)
            session.commit()
        raise MeetingError("建会未确认，请联系 HR 查看建会记录并核实结果") from None
    return _accept_result(session, interview_id, snapshot, result, remember_id=True)


def _accept_result(session, interview_id, snapshot, result, *, remember_id=False):
    interview = lock_record(session, Interview, interview_id)
    if (interview.meeting_request or {}).get("attempt_id") != snapshot["attempt_id"]:
        raise ValueError("建会记录已变化，请重新核实")
    meeting_id, url = None, None
    try:
        ended = not remember_id and datetime.fromisoformat(snapshot["end_time"]) <= datetime.now(timezone.utc)
        meeting_id, url = verified_meeting(result, snapshot, interview.meeting_id, ended=ended)
        if session.scalar(select(Interview.id).where(Interview.meeting_id == meeting_id, Interview.id != interview_id)):
            raise MeetingError("该会议已关联其他面试，请核实")
    except MeetingError:
        if interview.meeting_status in CREATION_PENDING:
            # 只保留可安全解析且未被其他面试使用的ID，不持久化未校验的链接。
            proposed = str(result.get("meeting_id") or "")
            if (remember_id and not interview.meeting_id and proposed.isascii() and proposed.isdigit() and len(proposed) <= 20
                    and not session.scalar(select(Interview.id).where(Interview.meeting_id == proposed))):
                interview.meeting_id = proposed
            interview.meeting_status = "real_unknown"
            _audit(session, interview, "unknown", error_type="verification_failed")
            session.commit()
        raise
    if interview.meeting_status == "real_created":
        return interview  # 同一次创建与人工查询并发到达，复用已完成记录。
    if interview.meeting_status not in CREATION_PENDING:
        raise ValueError("本次建会状态已变化，不能覆盖")
    slot = session.get(InterviewSlot, snapshot["slot_id"])
    if slot is None or slot.interview_id != interview.id or interview.application.status != ApplicationStatus.SCHEDULING:
        raise ValueError("预约资料已变化，请人工核实")
    interview.meeting_id = meeting_id
    # 迟核实的会议只补登记，保留结束状态供审计，不再提供入会入口。
    complete_booking(session, interview, slot, None if ended else url)
    _audit(session, interview, "confirmed", meeting_id=meeting_id, ended=ended)
    session.commit()
    return interview


def reconcile_booking(session: Session, interview_id: int, *, meeting_code: str = ""):
    interview = lock_record(session, Interview, interview_id)
    if interview.meeting_status in CHANGE_PENDING:
        return reconcile_change(session, interview)
    prior_status = interview.status
    closing = prior_status in {InterviewStatus.COMPLETED, InterviewStatus.NO_SHOW} and interview.meeting_status == "real_created"
    if interview.meeting_status in {"real_created", "real_closed"} and not closing:
        return interview
    if closing and not interview.meeting_id:
        raise ValueError("缺少原会议 ID，无法核实结案")
    if (not closing and interview.meeting_status not in PENDING) or not interview.meeting_request:
        raise ValueError("只有待核实的建会记录可以查询恢复")
    snapshot = dict(interview.meeting_request)
    adapter = TencentMeetingAdapter()
    if adapter.account_fingerprint != snapshot.get("account_fingerprint"):
        raise ValueError("会议账号配置已变化，请恢复原配置后核实")
    meeting_id = interview.meeting_id
    if not meeting_id and not meeting_code:
        raise ValueError("请在原账号核实本次主题与时间，填写对应会议号")
    _audit(session, interview, "query_requested")
    session.commit()
    try:
        result = adapter.get_meeting(meeting_id=meeting_id, meeting_code=meeting_code)
        if closing and (str(result.get("meeting_id")) != meeting_id or result.get("status") not in CLOSED_STATES):
            raise MeetingError("尚未确认本次会议已结束")
    except Exception as exc:
        interview = lock_record(session, Interview, interview_id)
        _audit(session, interview, "query_failed", error_type=type(exc).__name__)
        session.commit()
        if closing:
            raise MeetingError("未核实本次会议已结束，继续保留资料，请在腾讯会议核实后重试") from None
        raise MeetingError("查询未确认已有会议，保留占用；请核实，不会自动重建") from None
    if closing:
        interview = lock_record(session, Interview, interview_id)
        if (interview.meeting_status != "real_created" or interview.status != prior_status
                or interview.meeting_id != meeting_id or interview.meeting_request != snapshot):
            raise ValueError("会议记录已变化，请刷新后重新核实")
        interview.meeting_status = "real_closed"
        release_slots(interview)
        _audit(session, interview, "closed", meeting_id=meeting_id, status=result["status"])
        session.commit()
        return interview
    return _accept_result(session, interview_id, snapshot, result)


def _record_no_show(session: Session, interview: Interview, reason: str, now: datetime):
    """只登记缺席，已开始的线上会议仍需单独核实结束。"""
    actor = current_actor.get() or "HR"
    record = {"reason": reason, "actor": actor, "recorded_at": appointment_time(now).isoformat()}
    interview.status = InterviewStatus.NO_SHOW
    interview.calendar_status = "local_no_show"
    interview.meeting_request = {**interview.meeting_request, "no_show": record, "revision": uuid4().hex}
    if interview.meeting_status == "onsite_confirmed":
        interview.meeting_status = "onsite_no_show"
        release_slots(interview)
    transition_application(session, interview.application_id, ApplicationStatus.INTERVIEW_PENDING,
                           actor=actor, is_human_action=True, reason=reason)
    resolve_feedback_reminders(session, interview, now)
    write_audit_log(session, actor=actor, action="interview.no_show", entity_type="interview",
                    entity_id=interview.id, after_data=record)
    session.commit()
    return interview


def change_booking(session: Session, interview_id: int, *, action: str, revision: str, reason: str,
                   start_at: datetime | None = None, end_at: datetime | None = None,
                   no_show_confirmed: bool = False):
    """HR 改期、取消或登记未到场，重复表单不能再次发出写请求。"""
    interview = lock_record(session, Interview, interview_id)
    snapshot = dict(interview.meeting_request or {})
    onsite = interview.meeting_status == "onsite_confirmed"
    if (interview.status != InterviewStatus.CONFIRMED or interview.feedback or not interview.confirmed_start_at
            or interview.application.status != ApplicationStatus.INTERVIEW_CONFIRMED
            or not (onsite or (interview.meeting_status == "real_created" and interview.meeting_id))
            or not revision or revision != snapshot.get("revision", snapshot.get("attempt_id"))):
        raise ValueError("会议状态或操作版本已变化，请刷新；结果未知时只能查询核实")
    now = datetime.now(timezone.utc)
    started = appointment_time(interview.confirmed_start_at) <= now
    if action == "no_show":
        if not started:
            raise ValueError("面试尚未开始，请协商改期或取消")
        if not no_show_confirmed or not reason.strip():
            raise ValueError("请先核实本轮未面试并填写未到场原因")
        return _record_no_show(session, interview, reason.strip(), now)
    if action not in {"update", "cancel"} or not reason.strip():
        raise ValueError("请选择改期或取消，并填写原因")
    if started:
        raise ValueError("已到开始时间的面试不能在此改期或取消。若已核实未面试，请刷新后登记未到场")
    change = {"id": uuid4().hex, "action": action, "reason": reason.strip()[:300]}
    if action == "update":
        if start_at is None or end_at is None:
            raise ValueError("改期须填写完整起止时间")
        start, end = appointment_time(start_at), appointment_time(end_at)
        if start <= datetime.now(timezone.utc) or end <= start:
            raise ValueError("改期须为未来时段，结束时间须晚于开始时间")
        if start == appointment_time(interview.confirmed_start_at) and end == appointment_time(interview.confirmed_end_at):
            raise ValueError("新时间与原安排相同，无需改期")
        if not is_slot_available(start, end, occupied_intervals(session, interview), buffer_minutes=DEFAULT_BUFFER_MINUTES):
            raise ValueError("新时段已被占用，请重新选择")
        change.update(start_time=start.isoformat(), end_time=end.isoformat())
    if onsite:
        return _apply_change(session, interview, snapshot, change)
    adapter = TencentMeetingAdapter()
    if adapter.account_fingerprint != snapshot.get("account_fingerprint"):
        raise ValueError("会议账号配置已变化，请恢复原配置后操作")
    snapshot["change"] = change
    interview.meeting_request = snapshot
    interview.meeting_status = "real_updating" if action == "update" else "real_cancelling"
    meeting_id = interview.meeting_id
    _audit(session, interview, f"{action}_requested", change=change, previous_revision=revision)
    session.commit()
    accepted = False
    url = None
    try:
        if action == "update":
            result = adapter.update_meeting(meeting_id, change)
            accepted = True
            if str(result.get("meeting_id")) != meeting_id:
                raise MeetingError("改期响应不能确认本场会议")
            # 官方修改响应只保证ID，不保证新时间；额外查询一次核对，不重试。
            result = adapter.get_meeting(meeting_id=meeting_id)
            url = _verify_update(result, snapshot, meeting_id)
        else:
            result = adapter.cancel_meeting(meeting_id)
            if result.get("cancelled") is not True:
                raise MeetingError("取消结果无法确认")
    except Exception as exc:
        interview = lock_record(session, Interview, interview_id)
        current = dict(interview.meeting_request or {})
        if (current.get("change") or {}).get("id") == change["id"] and interview.meeting_status in CHANGE_PENDING:
            definite = not accepted and isinstance(exc, MeetingError) and not exc.uncertain
            interview.meeting_status = "real_created" if definite else f"real_{action}_unknown"
            if definite:
                current.pop("change")
                current["revision"] = change["id"]
                interview.meeting_request = current
            _audit(session, interview, f"{action}_failed" if definite else f"{action}_unknown", error_type=type(exc).__name__)
            session.commit()
        if not accepted and isinstance(exc, MeetingQuotaError):
            raise
        raise MeetingError("会议变更未完成，请刷新查看；待核实状态不会自动重发") from None
    return _complete_change(session, interview_id, snapshot, meeting_id, url)


def _verify_update(result, snapshot, meeting_id):
    change = snapshot["change"]
    ended = datetime.fromisoformat(change["end_time"]) <= datetime.now(timezone.utc)
    _, url = verified_meeting(result, {**snapshot, **change}, meeting_id, ended=ended)
    return None if ended else url


def _complete_change(session: Session, interview_id: int, requested: dict, meeting_id: str, url: str | None):
    change = requested["change"]
    interview = lock_record(session, Interview, interview_id)
    snapshot = dict(interview.meeting_request or {})
    if snapshot.get("revision") == change["id"] and interview.meeting_status not in CHANGE_PENDING:
        return interview
    if snapshot != requested or interview.meeting_id != meeting_id or interview.meeting_status not in CHANGE_PENDING:
        raise ValueError("会议变更已被处理，请刷新")
    if change["action"] == "update":
        # 响应已按收到时的时间核实，等待写锁跨过结束时间不应改变结果。
        if url is None:
            snapshot["ended"] = True  # 保留历史链接，停止提供入会和改期入口。
        else:
            interview.meeting_url = url
        interview.meeting_status = "real_created"
    return _apply_change(session, interview, snapshot, change)


def _apply_change(session, interview, snapshot, change):
    if change["action"] == "cancel":
        interview.status = InterviewStatus.CANCELLED
        interview.meeting_status = "onsite_cancelled" if snapshot.get("mode") == "onsite" else "real_cancelled"
        interview.calendar_status, interview.booking_token = "local_cancelled", None
        release_slots(interview)
        transition_application(session, interview.application_id, ApplicationStatus.INTERVIEW_PENDING,
                               actor="HR", is_human_action=True, reason=change["reason"])
    else:
        # SQLite内沿用北京时间钟面，与已有排期和日历一致。
        start = appointment_time(datetime.fromisoformat(change["start_time"])).replace(tzinfo=None)
        end = appointment_time(datetime.fromisoformat(change["end_time"])).replace(tzinfo=None)
        interview.confirmed_start_at, interview.confirmed_end_at = start, end
        for slot in interview.slots:
            if slot.status == InterviewSlotStatus.CONFIRMED:
                slot.status = InterviewSlotStatus.RELEASED
        # 改到原先的备选时段时复用该行，避免与本轮的时段唯一约束冲突。
        slot, _ = add_interview_slot(session, interview.id, {"start_at": start, "end_at": end}, actor="HR")
        slot.status = InterviewSlotStatus.CONFIRMED
        snapshot.update(start_time=change["start_time"], end_time=change["end_time"], slot_id=slot.id)
    snapshot.pop("change", None)
    snapshot["revision"] = change["id"]
    interview.meeting_request = snapshot
    _audit(session, interview, f"{change['action']}_confirmed", change=change)
    session.commit()
    return interview


def reconcile_change(session: Session, interview: Interview):
    snapshot = dict(interview.meeting_request or {})
    change = dict(snapshot.get("change") or {})
    adapter = TencentMeetingAdapter()
    if not change or adapter.account_fingerprint != snapshot.get("account_fingerprint"):
        raise ValueError("会议操作或账号配置已变化，请恢复原配置后核实")
    interview_id, meeting_id = interview.id, interview.meeting_id
    _audit(session, interview, "change_query_requested", change_id=change["id"])
    session.commit()
    url = None
    try:
        result = adapter.get_meeting(meeting_id=meeting_id)
        if change["action"] == "cancel":
            if str(result.get("meeting_id")) != meeting_id or result.get("status") != "MEETING_STATE_CANCELLED":
                raise MeetingError("尚未确认取消；保留原占用")
        else:
            url = _verify_update(result, snapshot, meeting_id)
    except Exception as exc:
        interview = lock_record(session, Interview, interview_id)
        _audit(session, interview, "change_query_failed", error_type=type(exc).__name__)
        session.commit()
        raise MeetingError("查询未确认变更，保留占用；不会重发改期或取消请求") from None
    return _complete_change(session, interview_id, snapshot, meeting_id, url)
