"""按本账号的业务关联清除个人资料，保留不含快照的审计事件。"""
from datetime import timedelta
from pathlib import Path

from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.orm import Session

from app import config
from app.models import (AuditLog, Candidate, CandidateSource, Evaluation, ExamDispatch, ExamResource, FollowUpTask,
                        ImportFile, ImportTask, ImportTaskStatus, InterviewSlot, Notification, NotificationStatus,
                        OnboardingTask, PendingUploadRemoval, utc_now)
from app.services import imports
from app.services.workflow import write_audit_log


def _identities(records, *kinds):
    return [(kind, record.id, record.created_at) for record in records for kind in kinds]


def _matches(model, targets, end):
    kind, key = ((model.entity_type, model.entity_id) if model is AuditLog else (model.target_type, model.target_id))
    # 每个编号有自己的创建时间；分批避免 SQLite 的表达式深度限制。
    for offset in range(0, len(targets), 100):
        matches = []
        for target in targets[offset:offset + 100]:
            name, number, born = target[:3]
            match = (kind == name) & (key == number) & (model.created_at >= born)
            if model is AuditLog and len(target) == 4:
                match &= model.id >= target[3]
            matches.append(match)
        where = or_(*matches)
        if end is not None:
            where &= model.created_at <= end.created_at
            if model is AuditLog:
                where &= model.id <= end.id
        yield where


def _clear_history(session, targets, cleared_at, end=None):
    groups = [(targets, end)]
    for model, kinds in ((FollowUpTask, ("follow_up", "follow_up_task")), (Notification, ("notification",))):
        copies = {}
        for records, cutoff in groups:
            for where in _matches(model, records, cutoff):
                for row in session.execute(select(model.id, model.created_at, model.status).where(where)):
                    if model is Notification and row.status == NotificationStatus.SENDING:
                        raise ValueError("通知正在发送，请在发送结束后清除资料")
                    copies[row.id] = row
        if copies:
            # 这些提醒/通知至今仍在库中，删除候选人后产生的下游副本也属于它们。
            groups.append((_identities(copies.values(), *kinds), None))
            session.execute(delete(model).where(model.id.in_(copies)))
    for records, cutoff in groups:
        for where in _matches(AuditLog, records, cutoff):
            session.execute(update(AuditLog).where(where).values(before_data=None, after_data=None, details=None,
                            purged_at=func.coalesce(AuditLog.purged_at, cleared_at)))


def expire_purged_audits(session: Session) -> None:
    days = int(config.get_setting("AUDIT_RETENTION_DAYS", "7"))
    if days < 1:
        raise ValueError("AUDIT_RETENTION_DAYS 必须为正整数")
    session.execute(update(AuditLog).where(AuditLog.owner_user_id.is_(None), AuditLog.purged_at.is_not(None))
                    .values(purged_at=None))
    session.execute(delete(AuditLog).where(AuditLog.owner_user_id.is_not(None),
                    AuditLog.purged_at <= utc_now() - timedelta(days=days)))
    session.commit()


def _candidate_imports(session, candidate, app_ids):
    sources = {s.raw_payload["import_task_id"]: s.created_at for s in candidate.sources if s.platform == "file"
               and type((s.raw_payload or {}).get("import_task_id")) is int}
    tasks = select(ImportTask).where(ImportTask.owner_user_id == candidate.owner_user_id,
        ImportTask.status == ImportTaskStatus.CONFIRMED, or_(ImportTask.confirmed_application_id.in_(app_ids),
        ImportTask.confirmed_application_id.is_(None) & ImportTask.id.in_(sources)))
    result = []
    for task in session.scalars(tasks):
        if task.confirmed_application_id is None:
            source_time = sources[task.id]
            if task.created_at > source_time:
                continue
            last = session.scalar(select(AuditLog).where(AuditLog.owner_user_id == candidate.owner_user_id,
                AuditLog.entity_type == "import_task", AuditLog.entity_id == task.id, AuditLog.created_at >= task.created_at,
                AuditLog.action.in_(["import_task.created", "import_task.confirmed"])).order_by(AuditLog.id.desc()).limit(1))
            link = (last.after_data or {}) if last and last.action == "import_task.confirmed" else {}
            if link.get("candidate_id") is not None and link["candidate_id"] != candidate.id:
                continue
            if task.created_at == source_time and not (last and last.created_at >= source_time
                    and link.get("candidate_id") == candidate.id and link.get("application_id") in app_ids):
                raise ValueError(f"导入 #{task.id} 与来源的创建时间相同，缺少可核对的投递确认记录")
        result.append(task)
    return result


def purge_candidate(session: Session, candidate: Candidate) -> set[str]:
    applications = candidate.applications
    app_ids = [item.id for item in applications]
    interviews = [item for app in applications for item in app.interviews]
    tasks = _candidate_imports(session, candidate, app_ids)
    targets = (_identities([candidate], "candidate") + _identities(applications, "application")
               + _identities(candidate.sources, "candidate_source") + _identities(tasks, "import_task")
               + _identities(interviews, "interview") + _identities((o for app in applications for o in app.offers), "offer"))
    for model, condition, kinds in (
        (InterviewSlot, InterviewSlot.interview_id.in_([i.id for i in interviews]), ("interview_slot",)),
        (OnboardingTask, OnboardingTask.application_id.in_(app_ids), ("onboarding", "onboarding_task")),
        (ExamDispatch, ExamDispatch.application_id.in_(app_ids), ("exam_dispatch",)),
        (Evaluation, Evaluation.application_id.in_(app_ids), ("evaluation",)),
    ):
        targets.extend(_identities(session.execute(select(model.id, model.created_at).where(condition)), *kinds))
    cleared_at = utc_now()
    _clear_history(session, targets, cleared_at)
    session.execute(update(ImportTask).where(ImportTask.duplicate_json["candidate_id"].as_integer() == candidate.id,
                    ImportTask.updated_at >= candidate.created_at).values(duplicate_json=None))
    filenames = _remove_import_tasks(session, tasks)
    write_audit_log(session, actor="HR", action="candidate.deleted", entity_type="candidate", entity_id=candidate.id).purged_at = cleared_at
    session.delete(candidate)
    session.commit()
    return filenames


def _remove_import_tasks(session, tasks):
    filenames = queue_upload_removals(session, ((item.file_path, item.stored_filename)
                                     for task in tasks for item in task.files))
    for task in tasks:
        session.delete(task)
    return filenames


def queue_upload_removals(session, files):
    filenames = set()
    upload_dir = imports.UPLOAD_DIR.resolve()
    for file_path, name in files:
        path = config.ROOT_DIR / file_path
        if path.parent.resolve() != upload_dir or path.resolve().parent != upload_dir or path.name != name:
            raise ValueError("附件位置与上传记录不符，请检查存储目录后重试")
        filenames.add(name)
    for filename in filenames:
        session.merge(PendingUploadRemoval(filename=filename))
    return filenames


def purge_orphan_import(session: Session, task: ImportTask) -> set[str]:
    """通过确认与删除事件界定旧投递的生命周期，在清除快照前提取关联编号。"""
    live_source = select(CandidateSource.id).where(CandidateSource.platform == "file", CandidateSource.created_at >= task.created_at,
        CandidateSource.raw_payload["import_task_id"].as_integer() == task.id)
    if task.status != ImportTaskStatus.CONFIRMED or task.confirmed_application_id or session.scalar(live_source.limit(1)):
        raise ValueError("只有候选人已删除的遗留导入可在这里清除")
    events = select(AuditLog).where(AuditLog.entity_type == "import_task", AuditLog.entity_id == task.id,
                                    AuditLog.created_at >= task.created_at, AuditLog.action == "import_task.confirmed")
    confirmed = session.scalar(events.order_by(AuditLog.id.desc()).limit(1))
    link = (confirmed.after_data or {}) if confirmed else {}
    cid, aid = link.get("candidate_id"), link.get("application_id")
    if type(cid) is not int or type(aid) is not int:
        raise ValueError("缺少可核对的投递确认记录，已保留遗留导入")
    candidate_events = select(AuditLog).where(AuditLog.entity_type == "candidate", AuditLog.entity_id == cid)
    end = session.scalar(candidate_events.where(AuditLog.id > confirmed.id, AuditLog.action.in_(
        ["candidate.created", "candidate.deleted"])).order_by(AuditLog.id).limit(1))
    if end is None or end.action != "candidate.deleted" or end.created_at < confirmed.created_at:
        raise ValueError("无法核对候选人的删除时段，已保留遗留导入")
    prior_delete = session.scalar(candidate_events.with_only_columns(func.max(AuditLog.id)).where(
        AuditLog.action == "candidate.deleted", AuditLog.id < confirmed.id)) or 0
    births = select(AuditLog).where(AuditLog.id > prior_delete, AuditLog.id <= confirmed.id,
        AuditLog.created_at <= confirmed.created_at).order_by(AuditLog.id.desc()).limit(1)
    candidate = session.scalar(births.where(AuditLog.entity_type == "candidate", AuditLog.entity_id == cid,
                                            AuditLog.action == "candidate.created"))
    app = session.scalar(births.where(AuditLog.entity_type == "application", AuditLog.entity_id == aid,
                                      AuditLog.action == "application.created"))
    if app and candidate and (app.id < candidate.id or app.created_at < candidate.created_at):
        app = None
    app_candidate = (app.after_data or {}).get("candidate_id") if app else None
    if app_candidate is not None and app_candidate != cid:
        raise ValueError("历史投递与确认记录的候选人不一致")
    if session.scalar(select(AuditLog.id).where(AuditLog.entity_type == "application", AuditLog.entity_id == aid,
            AuditLog.action == "application.created", AuditLog.id > confirmed.id, AuditLog.id < end.id).limit(1)):
        raise ValueError("删除前投递编号已被复用，请先核对关联记录")
    candidate_start = candidate or confirmed
    app_start = app if app_candidate == cid and candidate else confirmed
    targets = [("candidate", cid, candidate_start.created_at, candidate_start.id),
               ("application", aid, app_start.created_at, app_start.id)]
    related = select(AuditLog.entity_type, AuditLog.entity_id, AuditLog.created_at, AuditLog.id,
                     AuditLog.after_data["dispatch_id"].as_integer().label("dispatch_id")).where(
        AuditLog.id <= end.id, or_(
            (AuditLog.id >= app_start.id) & (AuditLog.action.in_(["offer.created", "interview.created", "evaluation.created"]))
            & (AuditLog.after_data["application_id"].as_integer() == aid),
            (AuditLog.id >= app_start.id) & (AuditLog.entity_type == "application") & (AuditLog.entity_id == aid)
            & (AuditLog.action == "exam.dispatched"),
            (AuditLog.id >= candidate_start.id) & (AuditLog.action == "candidate_source.created")
            & (AuditLog.after_data["candidate_id"].as_integer() == cid)))
    for kind, key, born, event_id, dispatch_id in session.execute(related):
        if kind == "application" and isinstance(dispatch_id, int):
            targets.append(("exam_dispatch", dispatch_id, born, event_id))
        elif kind != "application":
            targets.append((kind, key, born, event_id))
    for kind, key, born, event_id in tuple(targets):
        if kind == "interview":
            slots = select(AuditLog.entity_id, AuditLog.created_at, AuditLog.id).where(AuditLog.action == "interview_slot.created",
                AuditLog.after_data["interview_id"].as_integer() == key, AuditLog.id.between(event_id, end.id))
            targets.extend(("interview_slot", slot, created, log_id) for slot, created, log_id in session.execute(slots))
    cleared_at = utc_now()
    _clear_onboarding_notes(session, aid, app_start, end, cleared_at)
    # 若还有同一人同一时期的孤立导入，其确认记录仍需要这些生命周期边界。
    sibling = session.scalar(select(ImportTask.id).join(AuditLog, AuditLog.entity_id == ImportTask.id).where(
        ImportTask.id != task.id, ImportTask.confirmed_application_id.is_(None), ImportTask.status == ImportTaskStatus.CONFIRMED,
        AuditLog.entity_type == "import_task", AuditLog.action == "import_task.confirmed", AuditLog.id > prior_delete,
        AuditLog.id <= end.id, AuditLog.created_at >= ImportTask.created_at,
        AuditLog.after_data["candidate_id"].as_integer() == cid).limit(1))
    _clear_history(session, targets, cleared_at, end)
    _clear_history(session, _identities([task], "import_task"), cleared_at)
    if sibling:
        boundaries = [end.id] + ([candidate.id] if candidate is not None else [])
        session.execute(update(AuditLog).where(AuditLog.id.in_(boundaries)).values(purged_at=None))
    filenames = _remove_import_tasks(session, [task])
    write_audit_log(session, actor="HR", action="import_task.purged", entity_type="import_task", entity_id=task.id).purged_at = cleared_at
    session.commit()
    return filenames


def _clear_onboarding_notes(session, application_id, start, end, cleared_at):
    notes = select(AuditLog, OnboardingTask.application_id).outerjoin(OnboardingTask,
        (OnboardingTask.id == AuditLog.entity_id) & (OnboardingTask.created_at <= AuditLog.created_at)
        & (OnboardingTask.owner_user_id == AuditLog.owner_user_id)).where(
        AuditLog.entity_type == "onboarding_task", AuditLog.action == "onboarding_task.completed",
        AuditLog.id.between(start.id, end.id), AuditLog.created_at.between(start.created_at, end.created_at))
    unresolved = []
    for log, live_application in session.execute(notes):
        if not any((log.before_data, log.after_data, log.details)):
            continue
        owners = {data["application_id"] for data in (log.before_data, log.after_data, log.details)
                  if isinstance(data, dict) and type(data.get("application_id")) is int}
        if live_application is not None:
            owners.add(live_application)
        if len(owners) != 1:
            unresolved.append(f"#{log.id}")
        elif application_id in owners:
            log.before_data = log.after_data = log.details = None
            log.purged_at = cleared_at
    if unresolved:
        raise ValueError(f"无法确认入职备注所属投递，请核对审计 {'、'.join(unresolved)} 后重试")


def _file_identity(path: Path):
    try:
        info = path.stat()
    except FileNotFoundError:
        return path.resolve()
    return (info.st_dev, info.st_ino) if info.st_ino else path.resolve()


def finish_file_removals(session: Session, filenames: set[str] | None = None) -> int:
    """提交清除事务后才删除原件。文件暂时被占用或进程中断时，待办留给下次执行。"""
    pending = select(PendingUploadRemoval.filename)
    if filenames is not None and not filenames:
        return 0
    remaining = set()
    shared_files = None
    for name in session.scalars(pending).all():
        path = imports.UPLOAD_DIR / name
        if Path(name).name != name:
            remaining.add(name)
            continue
        # 先认领再操作文件。事务提交前崩溃会留下待办，且备份期间不能移走附件。
        claimed = session.execute(update(PendingUploadRemoval).where(PendingUploadRemoval.filename == name).values(filename=name))
        if not claimed.rowcount:
            continue
        # 只读取存储路径。旧记录可使用相对路径、不同大小写或指向原件的链接。
        try:
            if path.resolve().parent != imports.UPLOAD_DIR.resolve():
                remaining.add(name)
                continue
            if shared_files is None:
                files, resources = ImportFile.__table__, ExamResource.__table__
                references = select(files.c.file_path).union_all(select(resources.c.file_path).where(resources.c.file_path.is_not(None)))
                shared_files = {_file_identity(config.ROOT_DIR / ref) for ref in session.scalars(references)}
            if _file_identity(path) in shared_files:
                remaining.add(name)
                continue
            path.unlink(missing_ok=True)
            session.execute(delete(PendingUploadRemoval).where(PendingUploadRemoval.filename == name))
        except (OSError, RuntimeError):
            remaining.add(name)
    session.commit()
    return len(remaining if filenames is None else remaining & filenames)
