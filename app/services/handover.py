"""本机维护命令的部分交接。仅移动选中投递的关联记录，不改变请求的账号权限。"""
from uuid import uuid4

from sqlalchemy import delete, insert, or_, select, update
from sqlalchemy.orm import aliased

from app.models import (Application, ApplicationSource, AuditLog, Candidate, CandidateSource, Evaluation,
                        EvaluationAttempt, ExamDispatch, ExamResource, FollowUpTask, ImportFile, ImportTask, ImportTaskStatus,
                        Interview, InterviewSlot, Job, JobVersion, Notification, Offer, OfferApproval,
                        OnboardingTask, ResumeParseRun)
from app.ownership import session_account
from app.services.privacy import _identities, _import_events, _matches, linked_candidate_targets


def transfer_conflicts(session, source, target):
    if session_account(session) is not None or source.id == target.id:
        raise ValueError("请在本机维护命令中指定不同的来源与接收账号")
    other = aliased(Candidate)
    return dict(session.execute(select(Candidate.id, other.id).join(other,
        (other.normalized_name == Candidate.normalized_name) & (other.normalized_phone == Candidate.normalized_phone)
    ).where(Candidate.owner_user_id == source.id, other.owner_user_id == target.id).order_by(Candidate.id)).all())


def _link_candidate(session, old, new):
    # 关联不能悄悄改变已审批收件人，也不能恢复已归档的投递。
    if (old.name, old.email, old.archived) != (new.name, new.email, new.archived):
        raise ValueError(f"档案 #{old.id} 和 #{new.id} 的姓名、邮箱或归档状态不同，请先核对")
    origins = [(old.id, old.created_at.isoformat())]
    origins.extend((key, born.isoformat()) for _, key, born in linked_candidate_targets(session, [old.id]))
    snapshot = {"phone": old.phone, "profile": old.structured_data, "dedup_status": old.dedup_status.value,
                "updated_at": old.updated_at.isoformat()}
    session.add(AuditLog(owner_user_id=new.owner_user_id, actor="本机账号管理", action="candidate.linked",
        entity_type="candidate", entity_id=new.id, before_data=snapshot, after_data={"origins": origins}))
    if old.structured_data != new.structured_data:
        old_apps = select(Application.id).where(Application.candidate_id == old.id)
        session.execute(update(Evaluation).where(Evaluation.application_id.in_(old_apps)).values(
            is_stale=True, updated_at=Evaluation.updated_at))
    for model in (Application, CandidateSource):
        session.execute(update(model).where(model.candidate_id == old.id, model.owner_user_id == old.owner_user_id)
                        .values(candidate_id=new.id, updated_at=model.updated_at))
    if session.scalar(select(CandidateSource.id).where(CandidateSource.candidate_id == old.id).limit(1)):
        raise ValueError("原件关联账号异常，交接已取消")
    # 原件和各岗位的投递已关联接收方，原档案快照留在其审计中。
    session.execute(delete(Candidate.__table__).where(Candidate.id == old.id))


def _reconnect_imports(session, source, candidates, apps):
    """旧库偶有确认外键丢失。来源、投递和确认审计一致时，原件才能随投递交接。"""
    missing = (select(ImportTask, CandidateSource.candidate_id, ApplicationSource.application_id)
        .select_from(CandidateSource)
        .join(ImportTask, ImportTask.id == CandidateSource.raw_payload["import_task_id"].as_integer())
        .outerjoin(ApplicationSource, ApplicationSource.source_id == CandidateSource.id)
        .where(CandidateSource.candidate_id.in_(candidates), CandidateSource.platform == "file",
               CandidateSource.owner_user_id == source.id, ImportTask.owner_user_id == source.id,
               ImportTask.status == ImportTaskStatus.CONFIRMED, ImportTask.confirmed_application_id.is_(None)))
    for task, cid, aid in session.execute(missing):
        last = session.scalar(_import_events(task).where(AuditLog.action.in_(["import_task.created", "import_task.confirmed"]))
                              .order_by(AuditLog.id.desc()).limit(1))
        link = (last.after_data or {}) if last and last.action == "import_task.confirmed" else {}
        if aid not in apps or (link.get("candidate_id"), link.get("application_id")) != (cid, aid):
            raise ValueError(f"导入 #{task.id} 缺少一致的投递确认记录，交接已取消")
        session.execute(update(ImportTask).where(ImportTask.id == task.id)
                        .values(confirmed_application_id=aid, updated_at=ImportTask.updated_at))


def _copy_job(session, job, source, target, apps):
    """同一岗位还有留在原账号的投递时，双方分别持有岗位、JD 和已用试卷。"""
    def copy(row, **changes):
        table = row.__table__
        values = {c.name: getattr(row, c.name) for c in table.c if not c.primary_key}
        return session.scalar(insert(table).values({**values, **changes, "owner_user_id": target.id}).returning(table.c.id))

    job_id = copy(job, platform="handover", source_job_id=f"{job.id}-{uuid4().hex}",
                  owner=target.username if job.owner == source.username else job.owner)
    versions = {}
    for version in job.versions:
        new_id = versions[version.id] = copy(version, job_id=job_id)
        session.execute(update(Application).where(Application.id.in_(apps), Application.job_version_id == version.id)
                        .values(job_id=job_id, job_version_id=new_id, updated_at=Application.updated_at))
        session.execute(update(Evaluation).where(Evaluation.application_id.in_(apps), Evaluation.job_version_id == version.id)
                        .values(job_version_id=new_id, updated_at=Evaluation.updated_at))
    for task in session.scalars(select(ImportTask).join(Application, ImportTask.confirmed_application_id == Application.id)
                                .where(ImportTask.owner_user_id == source.id, Application.job_id == job_id)):
        data = task.summary_json or {}
        task.summary_json = {**data, "job_id": job_id, "job_version_id": versions.get(data.get("job_version_id"))}
    copies = {}
    for dispatch in session.scalars(select(ExamDispatch).join(ExamDispatch.resource).where(
            ExamDispatch.application_id.in_(apps), ExamResource.job_id == job.id)):
        if dispatch.resource_id not in copies:
            copies[dispatch.resource_id] = copy(dispatch.resource, job_id=job_id, request_key=None)
        resource_id = copies[dispatch.resource_id]
        dispatch.resource_id = resource_id
        dispatch.snapshot = {**dispatch.snapshot, "resource_id": resource_id}
        data = dispatch.application.extra_data or {}
        exams = data.get("exams", {})
        decision = exams.get(dispatch.kind, {})
        if decision.get("dispatch_id") == dispatch.id:
            dispatch.application.extra_data = {**data, "exams": {
                **exams, dispatch.kind: {**decision, "resource_id": resource_id}}}
    session.flush()


def transfer_scope(session, source, target, *, skip_conflicts, links):
    """在写事务中复核每一对档案，先固定关联记录的编号再交接，避免更新归属改变查询范围。"""
    session.execute(update(Candidate).where(Candidate.id == -1).values(id=Candidate.id))
    conflicts = transfer_conflicts(session, source, target)
    if any(conflicts.get(old) != new for old, new in links.items()):
        raise ValueError("指定的档案不在当前冲突清单中，请重新预览")
    candidates = set(links)
    if skip_conflicts:
        candidates.update(session.scalars(select(Application.candidate_id).where(
            Application.owner_user_id == source.id, Application.candidate_id.not_in(conflicts))))
    if not candidates:
        raise ValueError("没有可移交的投递，冲突档案仍归原账号")
    scope, events = {}, []

    def include(model, condition, *kinds):
        table = model.__table__
        key, = table.primary_key
        query = select(key, table.c.created_at) if kinds else select(key)
        rows = session.execute(query.where(table.c.owner_user_id == source.id, condition)).all()
        if kinds:
            events.extend(_identities(rows, *kinds))
        ids = [row[0] for row in rows]
        scope[table] = key.in_(ids)
        return ids

    include(Candidate, Candidate.id.in_(candidates), "candidate")
    events.extend(linked_candidate_targets(session, candidates))
    include(CandidateSource, CandidateSource.candidate_id.in_(candidates), "candidate_source")
    apps = include(Application, Application.candidate_id.in_(candidates), "application")
    include(ApplicationSource, ApplicationSource.application_id.in_(apps))
    _reconnect_imports(session, source, candidates, apps)
    imports = include(ImportTask, ImportTask.confirmed_application_id.in_(apps), "import_task")
    for model in (ImportFile, ResumeParseRun):
        include(model, model.task_id.in_(imports))
    include(Evaluation, Evaluation.application_id.in_(apps), "evaluation")
    include(EvaluationAttempt, EvaluationAttempt.application_id.in_(apps))
    include(ExamDispatch, ExamDispatch.application_id.in_(apps), "exam_dispatch")
    interviews = include(Interview, Interview.application_id.in_(apps), "interview")
    include(InterviewSlot, InterviewSlot.interview_id.in_(interviews), "interview_slot")
    offers = include(Offer, Offer.application_id.in_(apps), "offer")
    include(OfferApproval, OfferApproval.offer_id.in_(offers))
    include(OnboardingTask, OnboardingTask.application_id.in_(apps), "onboarding", "onboarding_task")

    job_ids = select(Application.job_id).where(Application.id.in_(apps))
    pending = select(ImportTask.id).where(ImportTask.owner_user_id == source.id,
        ImportTask.confirmed_application_id.is_(None), or_(ImportTask.summary_json["job_id"].as_integer() == Job.id,
        ImportTask.summary_json["new_job_source_id"].as_string() == Job.source_job_id)).exists()
    shared = select(Job).where(Job.owner_user_id == source.id, Job.id.in_(job_ids),
                               Job.applications.any(Application.id.not_in(apps)) | pending)
    for job in session.scalars(shared).all():
        _copy_job(session, job, source, target, apps)
    jobs = include(Job, Job.id.in_(job_ids), "job")
    include(JobVersion, JobVersion.job_id.in_(jobs), "job_version")
    include(ExamResource, ExamResource.job_id.in_(jobs), "exam_resource")

    # 这些表按业务类型和编号关联。复用清理逻辑的时间下界，排除旧库中复用编号的历史。
    for model, kinds in ((FollowUpTask, ("follow_up", "follow_up_task")), (Notification, ("notification",)), (AuditLog, ())):
        ids = [key for condition in _matches(model, events, None)
               for key in session.scalars(select(model.id).where(model.owner_user_id == source.id, condition))]
        include(model, model.id.in_(ids), *kinds)
    for old, new in links.items():
        _link_candidate(session, session.get(Candidate, old), session.get(Candidate, new))
    return scope
