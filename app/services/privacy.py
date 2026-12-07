"""按本账号的业务关联清除个人资料，保留不含快照的审计事件。"""
from pathlib import Path

from sqlalchemy import delete, or_, select, update
from sqlalchemy.orm import Session

from app import config
from app.models import (AuditLog, Candidate, CandidateSource, Evaluation, ExamDispatch, ExamResource, FollowUpTask,
                        ImportFile, ImportTask, ImportTaskStatus, InterviewSlot, Notification, NotificationStatus,
                        OnboardingTask, PendingUploadRemoval)
from app.services import imports
from app.services.workflow import write_audit_log


def _related(kind, record_id, targets):
    return or_(*((kind == name) & record_id.in_(ids) for name, ids in targets.items() if ids))


def purge_candidate(session: Session, candidate: Candidate) -> set[str]:
    applications = candidate.applications
    app_ids = [item.id for item in applications]
    interview_ids = [item.id for app in applications for item in app.interviews]
    source_tasks = [(source.raw_payload or {}).get("import_task_id") for source in candidate.sources if source.platform == "file"]
    legacy_source = ImportTask.id.in_([key for key in source_tasks if isinstance(key, int)])
    tasks = session.scalars(select(ImportTask).where(or_(
        ImportTask.confirmed_application_id.in_(app_ids),
        ImportTask.confirmed_application_id.is_(None) & legacy_source,
    ))).all()
    targets = {
        "candidate": [candidate.id], "application": app_ids, "candidate_source": [s.id for s in candidate.sources],
        "import_task": [t.id for t in tasks], "interview": interview_ids,
        "offer": [item.id for app in applications for item in app.offers],
        "interview_slot": session.scalars(select(InterviewSlot.id).where(InterviewSlot.interview_id.in_(interview_ids))).all(),
        "onboarding": session.scalars(select(OnboardingTask.id).where(OnboardingTask.application_id.in_(app_ids))).all(),
        "exam_dispatch": session.scalars(select(ExamDispatch.id).where(ExamDispatch.application_id.in_(app_ids))).all(),
        "evaluation": session.scalars(select(Evaluation.id).where(Evaluation.application_id.in_(app_ids))).all(),
    }
    targets["onboarding_task"] = targets["onboarding"]
    followups = _related(FollowUpTask.target_type, FollowUpTask.target_id, targets)
    targets["follow_up"] = targets["follow_up_task"] = session.scalars(select(FollowUpTask.id).where(followups)).all()
    notices = _related(Notification.target_type, Notification.target_id, targets)
    if session.scalar(select(Notification.id).where(notices, Notification.status == NotificationStatus.SENDING).limit(1)):
        raise ValueError("通知正在发送，请在发送结束后清除资料")
    targets["notification"] = session.scalars(select(Notification.id).where(notices)).all()
    session.execute(update(AuditLog).where(_related(AuditLog.entity_type, AuditLog.entity_id, targets))
                    .values(before_data=None, after_data=None, details=None))
    session.execute(delete(Notification).where(notices))
    session.execute(delete(FollowUpTask).where(followups))
    # 未确认的独立导入只移除查重提示，不能凭姓名或手机号删除别人的文件。
    session.execute(update(ImportTask).where(ImportTask.duplicate_json["candidate_id"].as_integer() == candidate.id)
                    .values(duplicate_json=None))
    filenames = _remove_import_tasks(session, tasks)
    write_audit_log(session, actor="HR", action="candidate.deleted", entity_type="candidate", entity_id=candidate.id)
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
    """旧版删除留下的已确认任务。仅凭明确关联及当时的删除事件处理历史快照。"""
    live_source = select(CandidateSource.id).where(CandidateSource.platform == "file",
        CandidateSource.raw_payload["import_task_id"].as_integer() == task.id)
    if task.status != ImportTaskStatus.CONFIRMED or task.confirmed_application_id or session.scalar(live_source.limit(1)):
        raise ValueError("只有候选人已删除的遗留导入可在这里清除")
    task_events = (AuditLog.entity_type == "import_task") & (AuditLog.entity_id == task.id)
    confirmed = session.scalar(select(AuditLog).where(task_events, AuditLog.action == "import_task.confirmed").order_by(AuditLog.id.desc()))
    erase = task_events
    if confirmed and confirmed.after_data:
        candidate_id = confirmed.after_data.get("candidate_id")
        app_id = confirmed.after_data.get("application_id")
        deleted = select(AuditLog.id).where(AuditLog.entity_type == "candidate", AuditLog.entity_id == candidate_id,
                                            AuditLog.action == "candidate.deleted")
        end = session.scalar(deleted.where(AuditLog.id > confirmed.id).order_by(AuditLog.id).limit(1))
        if end:
            start = session.scalar(deleted.where(AuditLog.id < confirmed.id).order_by(AuditLog.id.desc()).limit(1)) or 0
            erase |= (AuditLog.id > start) & (AuditLog.id <= end) & _related(
                AuditLog.entity_type, AuditLog.entity_id, {"candidate": [candidate_id], "application": [app_id]})
    session.execute(update(AuditLog).where(erase).values(before_data=None, after_data=None, details=None))
    filenames = _remove_import_tasks(session, [task])
    write_audit_log(session, actor="HR", action="import_task.purged", entity_type="import_task", entity_id=task.id)
    session.commit()
    return filenames


def finish_file_removals(session: Session, filenames: set[str] | None = None) -> int:
    """提交清除事务后才删除原件。文件暂时被占用或进程中断时，待办留给下次执行。"""
    pending = select(PendingUploadRemoval.filename)
    if filenames is not None:
        pending = pending.where(PendingUploadRemoval.filename.in_(filenames))
    remaining = 0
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
        # 仅检查其他账号是否仍引用这个物理文件，不读取其资料。
        files, resources = ImportFile.__table__, ExamResource.__table__
        paths = {str(resolved), resolved.as_posix()}
        if resolved.is_relative_to(config.ROOT_DIR):
            relative = resolved.relative_to(config.ROOT_DIR)
            paths.update((str(relative), relative.as_posix()))
        shared = session.scalar(select(files.c.id).where(or_(files.c.stored_filename == name, files.c.file_path.in_(paths))).limit(1))
        shared_exam = session.scalar(select(resources.c.id).where(resources.c.file_path.in_(paths)).limit(1))
        try:
            if not shared and not shared_exam:
                path.unlink(missing_ok=True)
        except OSError:
            session.add(PendingUploadRemoval(filename=name))
            remaining += 1
    session.commit()
    return remaining
