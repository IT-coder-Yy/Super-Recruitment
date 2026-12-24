"""本机维护命令的部分交接。仅移动选中投递的关联记录，不改变请求的账号权限。"""
from uuid import uuid4

from sqlalchemy import String, case, cast, delete, func, insert, or_, select, update
from sqlalchemy.orm import aliased

from app.models import (Application, ApplicationSource, AuditLog, Candidate, CandidateSource, Evaluation,
                        EvaluationAttempt, ExamDispatch, ExamResource, FollowUpTask, ImportFile, ImportTask, ImportTaskStatus,
                        Interview, InterviewSlot, Job, JobVersion, Notification, Offer, OfferApproval,
                        OnboardingTask, ResumeParseRun, sqlite_timestamp)
from app.ownership import session_account
from app.services.onboarding import check_candidate_hires
from app.services.privacy import _identities, _matches, latest_import_confirmation, linked_candidate_targets


def transfer_conflicts(session, source, target, *, legacy_only=False):
    if session_account(session) is not None or source.id == target.id:
        raise ValueError("请在本机维护命令中指定不同的来源与接收账号")
    other = aliased(Candidate)
    return session.execute(select(Candidate.id, other.id).join(other,
        (other.normalized_name == Candidate.normalized_name)
        & (func.normalize_phone(other.normalized_phone) == func.normalize_phone(Candidate.normalized_phone))
    ).where(Candidate.owner_user_id == source.id, other.owner_user_id == target.id,
            Candidate.normalized_phone != other.normalized_phone if legacy_only else True).order_by(Candidate.id, other.id)).all()


def _link_candidate(session, old, new):
    # 关联不能悄悄改变已审批收件人，也不能恢复已归档的投递。
    if (old.name, old.email, old.archived) != (new.name, new.email, new.archived):
        raise ValueError(f"档案 #{old.id} 和 #{new.id} 的姓名、邮箱或归档状态不同，请先核对")
    check_candidate_hires(session, old)
    jobs = select(Application.job_id).where(Application.candidate_id == old.id)
    if session.scalar(select(Application.id).where(Application.candidate_id == new.id, Application.job_id.in_(jobs))):
        raise ValueError(f"档案 #{old.id} 和 #{new.id} 已有同一岗位的投递，请先核实，交接已取消")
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
        last = latest_import_confirmation(session, task)
        link = (last.after_data or {}) if last else {}
        if aid not in apps or (link.get("candidate_id"), link.get("application_id")) != (cid, aid):
            raise ValueError(f"导入 #{task.id} 缺少一致的投递确认记录，交接已取消")
        session.execute(update(ImportTask).where(ImportTask.id == task.id)
                        .values(confirmed_application_id=aid, updated_at=ImportTask.updated_at))


def _import_for_job(job):
    metadata = ImportTask.summary_json
    return or_(metadata["job_id"].as_integer() == job.id, metadata["new_job_source_id"].as_string() == job.source_job_id)


def _legacy_job_sources(session, source, target):
    # 旧版副本只记录上一手。按生成顺序追溯同一创建时间的副本，原件已移走时仍保留其编号。
    origins, legacy = {}, {}
    # 收尾可能连续合并了多个中间岗位。倒查合并记录，且不把后来复用的编号认成原岗。
    retired = {}
    merged = (select(AuditLog.before_data["job_id"].as_integer(), AuditLog.entity_id, Job.created_at, Job.platform, Job.source_job_id)
              .outerjoin(Job, (Job.id == AuditLog.entity_id) & (sqlite_timestamp(Job.created_at) <= sqlite_timestamp(AuditLog.created_at)))
              .where(AuditLog.action == "job.linked", AuditLog.entity_type == "job").order_by(AuditLog.id.desc()))
    for old, key, created, platform, code in session.execute(merged):
        if created is not None:
            origin = code.partition("-")[0] if platform == "handover" else str(key)
        elif key in retired:
            created, origin = retired[key]
        else:
            continue
        retired[old] = created, origin
        origins[str(old), created] = origin
    copies = select(Job.id, Job.created_at, Job.source_job_id, Job.owner_user_id).where(Job.platform == "handover")
    for key, created, previous, owner in session.execute(copies.order_by(Job.id)):
        parent, _, suffix = previous.partition("-")
        origin = origins.get((parent, created), parent)
        origins[str(key), created] = origin
        if origin != parent and owner in (source.id, target.id):
            legacy[key] = f"{origin}-{suffix}"
    return legacy


def _copied_from(job, legacy):
    key = case(legacy, value=job.id, else_=job.source_job_id) if legacy else job.source_job_id
    return case((job.platform == "handover", func.substr(key, 1, func.instr(key, "-") - 1)))


def transfer_jobs(session, source, target, apps=None):
    """后续批次和整户收尾复用接收方的岗位副本。普通独立岗位直接随账号交接。"""
    if apps is None:
        session.execute(update(Job).where(Job.id == -1).values(id=Job.id))
        # 整户交接的唯一约束只能拦截字形完全相同的号码。
        if transfer_conflicts(session, source, target, legacy_only=True):
            raise ValueError("同名同手机的历史档案存在冲突，请先核对交接清单")
    legacy = _legacy_job_sources(session, source, target)
    prior = aliased(Job)
    origin, previous = _copied_from(Job, legacy), _copied_from(prior, legacy)
    query = select(Job, prior).outerjoin(prior, (prior.owner_user_id == target.id)
        & (sqlite_timestamp(prior.created_at) == sqlite_timestamp(Job.created_at))
        & ((previous == cast(Job.id, String)) | (origin == cast(prior.id, String)) | (origin == previous))
    ).where(Job.owner_user_id == source.id)
    if apps is None:
        query = query.where(prior.id.is_not(None))
    else:
        pending = select(ImportTask.id).where(ImportTask.owner_user_id == source.id,
            ImportTask.confirmed_application_id.is_(None), _import_for_job(Job)).exists()
        query = query.where(Job.applications.any(Application.id.in_(apps)),
            prior.id.is_not(None) | Job.applications.any(Application.id.not_in(apps)) | pending)
    seen = set()
    for job, existing in session.execute(query).all():
        if job.id in seen:
            raise ValueError(f"岗位 #{job.id} 已有多个交接副本，请先核实")
        seen.add(job.id)
        if existing and existing.id in legacy:
            # 整户收尾会删除中间岗位，接收方的旧副本须先记住原岗。
            existing.source_job_id = legacy[existing.id]
        _copy_job(session, job, source, target, apps, existing, legacy.get(job.id, job.source_job_id))


def _copy_job(session, job, source, target, apps, existing, origin):
    """分批时保留原账号的岗位、JD 和试卷，整户收尾才合并原件。"""
    def copy(row, **changes):
        table = row.__table__
        values = {c.name: getattr(row, c.name) for c in table.c if not c.primary_key}
        return session.scalar(insert(table).values({**values, **changes, "owner_user_id": target.id}).returning(table.c.id))

    if existing and existing.recruitment_type != job.recruitment_type:
        raise ValueError(f"岗位 #{job.id} 与已交接岗位的招聘类型不同，请先核实")
    whole = apps is None
    if whole:
        apps = list(session.scalars(select(Application.id).where(Application.job_id == job.id, Application.owner_user_id == source.id)))
    if job.platform != "handover":
        origin = f"{job.id}-{uuid4().hex}"
    job_id = existing.id if existing else copy(job, platform="handover", source_job_id=origin,
        owner=target.username if job.owner == source.username else job.owner)
    previous = existing.versions if existing else []
    known = {v.version_hash: v.id for v in previous}
    current = next((v.id for v in previous if v.is_current), None)
    last = max((v.version_number for v in previous), default=0)
    versions = {}
    for version in job.versions:
        # 双方可能独立编辑过 JD。按内容复用，新增的历史版本不覆盖接收方当前版本。
        new_id = known.get(version.version_hash)
        if not new_id:
            last += 1
            changes = {"version_number": last, "is_current": False} if existing else {}
            new_id = copy(version, job_id=job_id, **changes)
        versions[version.id] = new_id
        session.execute(update(Application).where(Application.id.in_(apps), Application.job_version_id == version.id)
                        .values(job_id=job_id, job_version_id=new_id, updated_at=Application.updated_at))
        stale = existing and (existing.title != job.title or new_id != current)
        session.execute(update(Evaluation).where(Evaluation.application_id.in_(apps), Evaluation.job_version_id == version.id)
                        .values(job_version_id=new_id, is_stale=True if stale else Evaluation.is_stale, updated_at=Evaluation.updated_at))
    related = ImportTask.confirmed_application_id.in_(
        select(Application.id).where(Application.job_id == job_id, Application.id.in_(apps)))
    if whole:
        related |= _import_for_job(job)
    for task in session.scalars(select(ImportTask).where(ImportTask.owner_user_id == source.id, related)):
        data = task.summary_json or {}
        task.summary_json = {**data, "job_id": job_id, "job_version_id": versions.get(data.get("job_version_id"))}
    copies = {}
    # 分批只带走实际使用的试卷。整户交接还要保留没有发放过的试卷。
    papers = select(ExamResource).where(ExamResource.owner_user_id == source.id, ExamResource.job_id == job.id)
    if not whole:
        papers = papers.where(ExamResource.id.in_(select(ExamDispatch.resource_id).where(ExamDispatch.application_id.in_(apps))))
    for paper in session.scalars(papers):
        saved = session.scalar(select(ExamResource.id).where(
            ExamResource.owner_user_id == target.id, ExamResource.job_id == job_id,
            sqlite_timestamp(ExamResource.created_at) == sqlite_timestamp(paper.created_at), ExamResource.kind == paper.kind,
            ExamResource.title == paper.title, ExamResource.url == paper.url, ExamResource.file_path == paper.file_path))
        if whole and not saved:
            paper.job_id = job_id
        else:
            copies[paper.id] = saved or copy(paper, job_id=job_id, request_key=None)
    for dispatch in session.scalars(select(ExamDispatch).where(
            ExamDispatch.application_id.in_(apps), ExamDispatch.resource_id.in_(copies))):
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
    if whole:
        # 同一事务内先重接所有引用，保留新旧编号对照和文件。剩余引用会阻止删除并回滚。
        session.add(AuditLog(owner_user_id=target.id, actor="本机账号管理", action="job.linked",
            entity_type="job", entity_id=job_id, before_data={"job_id": job.id, "title": job.title},
            after_data={"versions": versions, "resources": copies}))
        session.execute(delete(ExamResource.__table__).where(ExamResource.id.in_(copies)))
        session.execute(delete(Job.__table__).where(Job.id == job.id))


def transfer_scope(session, source, target, *, skip_conflicts, links):
    """在写事务中复核每一对档案，先固定关联记录的编号再交接，避免更新归属改变查询范围。"""
    session.execute(update(Candidate).where(Candidate.id == -1).values(id=Candidate.id))
    conflicts = transfer_conflicts(session, source, target)
    if not set(links.items()).issubset(conflicts):
        raise ValueError("指定的档案不在当前冲突清单中，请重新预览")
    candidates = set(links)
    if skip_conflicts:
        candidates.update(session.scalars(select(Application.candidate_id).where(
            Application.owner_user_id == source.id, Application.candidate_id.not_in({old for old, _ in conflicts}))))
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

    transfer_jobs(session, source, target, apps)
    job_ids = select(Application.job_id).where(Application.id.in_(apps))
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
