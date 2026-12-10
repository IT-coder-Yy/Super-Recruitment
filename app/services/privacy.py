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
        where = or_(*((kind == name) & (key == number) & (model.created_at >= born)
                      for name, number, born in targets[offset:offset + 100]))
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
    session.execute(delete(AuditLog).where(AuditLog.purged_at <= utc_now() - timedelta(days=days)))
    session.commit()


def purge_candidate(session: Session, candidate: Candidate) -> set[str]:
    applications = candidate.applications
    app_ids = [item.id for item in applications]
    interviews = [item for app in applications for item in app.interviews]
    source_tasks = [(source.raw_payload or {}).get("import_task_id") for source in candidate.sources if source.platform == "file"]
    legacy_source = ImportTask.id.in_([key for key in source_tasks if isinstance(key, int)])
    tasks = session.scalars(select(ImportTask).where(or_(
        ImportTask.confirmed_application_id.in_(app_ids),
        ImportTask.confirmed_application_id.is_(None) & legacy_source,
    ))).all()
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
    filenames = set()
    for task in tasks:
        for item in task.files:
            path = config.ROOT_DIR / item.file_path
            if path.resolve().parent != imports.UPLOAD_DIR.resolve() or path.name != item.stored_filename:
                raise ValueError("附件位置与上传记录不符，请检查存储目录后重试")
            filenames.add(item.stored_filename)
        session.delete(task)
    for filename in filenames:
        session.merge(PendingUploadRemoval(filename=filename))
    return filenames


def purge_orphan_import(session: Session, task: ImportTask) -> set[str]:
    """通过确认与删除事件界定旧投递的生命周期，在清除快照前提取关联编号。"""
    live_source = select(CandidateSource.id).where(CandidateSource.platform == "file",
        CandidateSource.raw_payload["import_task_id"].as_integer() == task.id)
    if task.status != ImportTaskStatus.CONFIRMED or task.confirmed_application_id or session.scalar(live_source.limit(1)):
        raise ValueError("只有候选人已删除的遗留导入可在这里清除")
    events = select(AuditLog).where(AuditLog.entity_type == "import_task", AuditLog.entity_id == task.id,
                                    AuditLog.created_at >= task.created_at, AuditLog.action == "import_task.confirmed")
    confirmed = session.scalar(events.order_by(AuditLog.id.desc()).limit(1))
    link = (confirmed.after_data or {}) if confirmed else {}
    cid, aid = link.get("candidate_id"), link.get("application_id")
    if not isinstance(cid, int) or not isinstance(aid, int):
        raise ValueError("缺少可核对的投递确认记录，已保留遗留导入")
    candidate_events = select(AuditLog).where(AuditLog.entity_type == "candidate", AuditLog.entity_id == cid)
    end = session.scalar(candidate_events.where(AuditLog.id > confirmed.id, AuditLog.action.in_(
        ["candidate.created", "candidate.deleted"])).order_by(AuditLog.id).limit(1))
    if end is None or end.action != "candidate.deleted":
        raise ValueError("无法核对候选人的删除时段，已保留遗留导入")
    prior_delete = session.scalar(candidate_events.with_only_columns(func.max(AuditLog.id)).where(
        AuditLog.action == "candidate.deleted", AuditLog.id < confirmed.id)) or 0
    births = select(AuditLog).where(AuditLog.id > prior_delete, AuditLog.id <= confirmed.id).order_by(AuditLog.id.desc()).limit(1)
    candidate = session.scalar(births.where(AuditLog.entity_type == "candidate", AuditLog.entity_id == cid,
                                            AuditLog.action == "candidate.created"))
    app = session.scalar(births.where(AuditLog.entity_type == "application", AuditLog.entity_id == aid,
                                      AuditLog.action == "application.created"))
    if app and (app.after_data or {}).get("candidate_id", cid) != cid:
        raise ValueError("历史投递与确认记录的候选人不一致")
    if session.scalar(select(AuditLog.id).where(AuditLog.entity_type == "application", AuditLog.entity_id == aid,
            AuditLog.action == "application.created", AuditLog.id > confirmed.id, AuditLog.id < end.id).limit(1)):
        raise ValueError("删除前投递编号已被复用，请先核对关联记录")
    candidate_start, app_start = candidate or confirmed, app or confirmed
    targets = [("candidate", cid, candidate_start.created_at), ("application", aid, app_start.created_at)]
    related = select(AuditLog.entity_type, AuditLog.entity_id, AuditLog.created_at,
                     AuditLog.after_data["dispatch_id"].as_integer().label("dispatch_id")).where(
        AuditLog.id <= end.id, or_(
            (AuditLog.id >= app_start.id) & (AuditLog.action.in_(["offer.created", "interview.created", "evaluation.created"]))
            & (AuditLog.after_data["application_id"].as_integer() == aid),
            (AuditLog.id >= app_start.id) & (AuditLog.entity_type == "application") & (AuditLog.entity_id == aid)
            & (AuditLog.action == "exam.dispatched"),
            (AuditLog.id >= candidate_start.id) & (AuditLog.action == "candidate_source.created")
            & (AuditLog.after_data["candidate_id"].as_integer() == cid)))
    for kind, key, born, dispatch_id in session.execute(related):
        if kind == "application" and isinstance(dispatch_id, int):
            targets.append(("exam_dispatch", dispatch_id, born))
        elif kind != "application":
            targets.append((kind, key, born))
    for kind, key, born in tuple(targets):
        if kind == "interview":
            slots = select(AuditLog.entity_id, AuditLog.created_at).where(AuditLog.action == "interview_slot.created",
                AuditLog.after_data["interview_id"].as_integer() == key, AuditLog.created_at >= born, AuditLog.id <= end.id)
            targets.extend(("interview_slot", slot, created) for slot, created in session.execute(slots))
    cleared_at = utc_now()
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


def _file_identity(path: Path):
    try:
        info = path.stat()
    except FileNotFoundError:
        return path.resolve()
    return (info.st_dev, info.st_ino) if info.st_ino else path.resolve()


def finish_file_removals(session: Session, filenames: set[str] | None = None) -> int:
    """提交清除事务后才删除原件。文件暂时被占用或进程中断时，待办留给下次执行。"""
    pending = select(PendingUploadRemoval.filename)
    if filenames is not None:
        pending = pending.where(PendingUploadRemoval.filename.in_(filenames))
    remaining = 0
    shared_files = None
    for name in session.scalars(pending).all():
        path = imports.UPLOAD_DIR / name
        resolved = path.resolve()
        if Path(name).name != name or resolved.parent != imports.UPLOAD_DIR.resolve():
            remaining += 1
            continue
        # 先认领再操作文件。事务提交前崩溃会留下待办，且备份期间不能移走附件。
        claimed = session.execute(delete(PendingUploadRemoval).where(PendingUploadRemoval.filename == name))
        if not claimed.rowcount:
            continue
        # 只读取存储路径。旧记录可使用相对路径、不同大小写或指向原件的链接。
        try:
            if shared_files is None:
                files, resources = ImportFile.__table__, ExamResource.__table__
                references = select(files.c.file_path).union_all(select(resources.c.file_path).where(resources.c.file_path.is_not(None)))
                shared_files = {_file_identity(config.ROOT_DIR / ref) for ref in session.scalars(references)}
            if _file_identity(path) not in shared_files:
                path.unlink(missing_ok=True)
        except (OSError, RuntimeError):
            session.add(PendingUploadRemoval(filename=name))
            remaining += 1
    session.commit()
    return remaining
