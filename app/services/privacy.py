"""按本账号的业务关联清除个人资料，保留不含快照的审计事件。"""
from datetime import datetime, timedelta
from pathlib import Path

from sqlalchemy import and_, delete, func, or_, select, union_all, update
from sqlalchemy.orm import Session, aliased

from app import config
from app.backup_paths import file_identity, path_key, storage_path, usable_path
from app.models import (AuditLog, Candidate, CandidateSource, Evaluation, ExamDispatch, ExamResource, FollowUpTask,
                        ImportFile, ImportTask, ImportTaskStatus, InterviewSlot, Notification, NotificationStatus,
                        OnboardingTask, PendingPurgeAudit, PendingPurgeFile, PendingUploadRemoval, sqlite_timestamp, utc_now)
from app.services import imports
from app.services.candidates import normalize_name, normalize_phone
from app.services.workflow import write_audit_log


def _identities(records, *kinds):
    return [(kind, record.id, record.created_at) for record in records for kind in kinds]


def linked_candidate_targets(session, candidate_ids):
    """已确认关联的旧主档仍保留原始审计编号。"""
    links = select(AuditLog.after_data).where(AuditLog.action == "candidate.linked",
        AuditLog.entity_type == "candidate", AuditLog.entity_id.in_(candidate_ids))
    return [("candidate", key, datetime.fromisoformat(born)) for data in session.scalars(links) if data
            for key, born in data["origins"]]


def _import_events(task):
    return select(AuditLog).where(AuditLog.owner_user_id == task.owner_user_id, AuditLog.entity_type == "import_task",
                                  AuditLog.entity_id == task.id, AuditLog.created_at >= sqlite_timestamp(task.created_at))


def latest_import_confirmation(session, task):
    last = session.scalar(_import_events(task).where(AuditLog.action.in_(["import_task.created", "import_task.confirmed"]))
                          .order_by(AuditLog.id.desc()).limit(1))
    return last if last and last.action == "import_task.confirmed" else None


def _import_creation_id(task):
    return _import_events(task).with_only_columns(func.max(AuditLog.id)).where(
        AuditLog.action == "import_task.created").correlate(ImportTask)


def _matches(model, targets, end):
    kind, key = ((model.entity_type, model.entity_id) if model is AuditLog else (model.target_type, model.target_id))
    # 每个编号有自己的创建时间；分批避免 SQLite 的表达式深度限制。
    for offset in range(0, len(targets), 100):
        matches = []
        for target in targets[offset:offset + 100]:
            name, number, born = target[:3]
            match = (kind == name) & (key == number) & (model.created_at >= sqlite_timestamp(born))
            if model is AuditLog and len(target) == 4:
                match &= model.id >= target[3]
            matches.append(match)
        where = or_(*matches)
        if end is not None:
            where &= model.created_at <= end.created_at
            if model is AuditLog:
                where &= model.id <= end.id
        yield where


def _retry_link(parent):
    # 只接受同账号、同业务对象、同渠道且双向一致的重试记录。
    return and_(parent.provider_response["retry_id"].as_integer() == Notification.id,
        Notification.provider_response["retry_of"].as_integer() == parent.id, Notification.owner_user_id == parent.owner_user_id,
        Notification.target_type == parent.target_type, Notification.target_id == parent.target_id,
        Notification.channel == parent.channel, Notification.id > parent.id)


def _include_retries(session, copies):
    parent = aliased(Notification)
    linked = select(Notification.id, Notification.created_at, Notification.status).join(parent, _retry_link(parent))
    chain = linked.where(parent.id.in_(copies)).cte(recursive=True)
    chain = chain.union_all(linked.join(chain, parent.id == chain.c.id))
    copies.update((row.id, row) for row in session.execute(select(chain)))


def _clear_history(session, targets, cleared_at, end=None):
    cleared = set()
    groups = [(targets, end)]
    for model, kinds in ((FollowUpTask, ("follow_up", "follow_up_task")), (Notification, ("notification",))):
        copies = {}
        # 提醒或通知恰好落在编号复用的时刻，上一笔可能早在数天前就已创建。
        copied_at = sqlite_timestamp(model.created_at)
        born = sqlite_timestamp(AuditLog.created_at)
        conflict = select(func.max(AuditLog.id)).where(
            AuditLog.owner_user_id == model.owner_user_id, AuditLog.entity_type == model.target_type,
            AuditLog.entity_id == model.target_id, AuditLog.action == model.target_type + ".created",
            born <= copied_at
        ).having(func.count() > 1, func.max(born) == copied_at).scalar_subquery()
        query = select(model.id, model.created_at, model.status, conflict.label("conflict"))
        if model is Notification:
            # 重试可能晚于删除，甚至晚于下一人建档。按首条通知的时点判断归属。
            parent = aliased(Notification)
            query = query.where(~select(parent.id).where(_retry_link(parent)).exists())
        for records, cutoff in groups:
            for where in _matches(model, records, cutoff):
                for row in session.execute(query.where(where)):
                    if row.conflict is not None:
                        label = "通知" if model is Notification else "跟进提醒"
                        raise ValueError(f"同一秒内编号被复用，请先核对{label} #{row.id} 和审计 #{row.conflict}")
                    copies[row.id] = row
        if copies and model is Notification:
            _include_retries(session, copies)
            if any(row.status == NotificationStatus.SENDING for row in copies.values()):
                raise ValueError("通知正在发送，请在发送结束后清除资料")
        if copies:
            # 这些提醒/通知至今仍在库中，删除候选人后产生的下游副本也属于它们。
            groups.append((_identities(copies.values(), *kinds), None))
            session.execute(delete(model).where(model.id.in_(copies)))
    for records, cutoff in groups:
        for where in _matches(AuditLog, records, cutoff):
            cleared.update(session.scalars(update(AuditLog).where(where).values(before_data=None, after_data=None, details=None,
                           purged_at=func.coalesce(AuditLog.purged_at, cleared_at)).returning(AuditLog.id)))
    return cleared


def _record_purge(session, action, kind, key, cleared_at, filenames, audit_ids):
    receipt = write_audit_log(session, actor="HR", action=action, entity_type=kind, entity_id=key)
    receipt.purged_at = cleared_at
    if not filenames:
        return
    session.flush()
    session.execute(PendingPurgeFile.__table__.insert(), [{"filename": name, "receipt_id": receipt.id} for name in filenames])
    ids = list(audit_ids | {receipt.id})
    for offset in range(0, len(ids), 500):
        held = session.scalars(update(AuditLog).where(AuditLog.id.in_(ids[offset:offset + 500]),
            AuditLog.purged_at == cleared_at).values(purged_at=None).returning(AuditLog.id)).all()
        if held:
            session.execute(PendingPurgeAudit.__table__.insert(), [{"audit_id": key, "receipt_id": receipt.id} for key in held])


def expire_purged_audits(session: Session) -> None:
    days = int(config.get_setting("AUDIT_RETENTION_DAYS", "7"))
    if days < 1:
        raise ValueError("AUDIT_RETENTION_DAYS 必须为正整数")
    session.execute(update(AuditLog).where(AuditLog.owner_user_id.is_(None), AuditLog.purged_at.is_not(None))
                    .values(purged_at=None))
    session.execute(delete(AuditLog).where(AuditLog.owner_user_id.is_not(None), ~AuditLog.id.in_(select(PendingPurgeAudit.audit_id)),
                    AuditLog.purged_at <= utc_now() - timedelta(days=days)))
    session.commit()


def _candidate_imports(session, candidate, app_ids):
    sources = {s.raw_payload["import_task_id"]: s.created_at for s in candidate.sources if s.platform == "file"
               and type((s.raw_payload or {}).get("import_task_id")) is int}
    # 旧版并发废弃可能改写状态，但已确认的投递外键仍能证明归属。
    tasks = select(ImportTask, _import_creation_id(ImportTask).scalar_subquery()).where(ImportTask.owner_user_id == candidate.owner_user_id,
        or_(ImportTask.confirmed_application_id.in_(app_ids), (ImportTask.status == ImportTaskStatus.CONFIRMED)
            & ImportTask.confirmed_application_id.is_(None) & ImportTask.id.in_(sources)))
    result, targets = [], []
    for task, birth_id in session.execute(tasks):
        if task.confirmed_application_id is None:
            source_time = sources[task.id]
            if task.created_at > source_time:
                continue
            last = latest_import_confirmation(session, task)
            link = (last.after_data or {}) if last else {}
            if link.get("candidate_id") is not None and link["candidate_id"] != candidate.id:
                continue
            if task.created_at == source_time and not (last and last.created_at >= source_time
                    and link.get("candidate_id") == candidate.id and link.get("application_id") in app_ids):
                raise ValueError(f"导入 #{task.id} 与来源的创建时间相同，缺少可核对的投递确认记录")
        if birth_id is None:
            # 缺少创建事件时，只能认领唯一且匹配的确认。补录等其他记录须先核对。
            events = session.scalars(_import_events(task).order_by(AuditLog.id).limit(2)).all()
            if events:
                first = events[0]
                link = first.after_data if isinstance(first.after_data, dict) else {}
                if (len(events) > 1 or first.action != "import_task.confirmed"
                        or link.get("candidate_id") != candidate.id or link.get("application_id") not in app_ids):
                    raise ValueError(f"缺少导入 #{task.id} 的创建记录，请先核对审计 #{first.id}")
                birth_id = first.id
        result.append(task)
        targets.append(("import_task", task.id, task.created_at, birth_id or 0))
    return result, targets


def _current_targets(session, candidate_id, targets):
    # 秒级旧库中，多个同号对象可能拥有相同时间戳。以本次创建的审计编号为下限。
    starts = {}
    for where in _matches(AuditLog, targets, None):
        events = select(AuditLog.action, AuditLog.entity_id, func.max(AuditLog.id)).where(where, or_(
            AuditLog.action == AuditLog.entity_type + ".created", AuditLog.action == "candidate.deleted"
        )).group_by(AuditLog.action, AuditLog.entity_id)
        for action, number, event_id in session.execute(events):
            starts[action, number] = event_id
    birth = starts.get(("candidate.created", candidate_id), 0)
    previous = starts.get(("candidate.deleted", candidate_id), 0)
    if previous > birth:
        raise ValueError(f"候选人 #{candidate_id} 的创建记录不完整，请先核对删除审计 #{previous}")
    # 手工关联前，原账号的投递和审批可能早于接收方建档。
    birth = min(starts.get(("candidate.created", key), 0) for name, key, _ in targets if name == "candidate")
    return [(name, number, born, max(birth, starts.get((name + ".created", number), 0)))
            for name, number, born in targets]


def _clear_duplicate_snapshots(session, candidate_id):
    # 改任务状态也会改 updated_at。只有同号在库候选人的资料仍与快照相符，才能保留查重结果。
    data = ImportTask.duplicate_json
    live = select(Candidate.id).where(Candidate.id == candidate_id,
        sqlite_timestamp(Candidate.created_at) <= sqlite_timestamp(ImportTask.updated_at),
        Candidate.name.is_not_distinct_from(data["name"].as_string()),
        Candidate.phone.is_not_distinct_from(data["phone"].as_string())).exists()
    session.execute(update(ImportTask).where(data["candidate_id"].as_integer() == candidate_id, ~live)
                    .values(duplicate_json=None, updated_at=ImportTask.updated_at))


def purge_candidate(session: Session, candidate: Candidate) -> set[str]:
    applications = candidate.applications
    app_ids = [item.id for item in applications]
    interviews = [item for app in applications for item in app.interviews]
    tasks, import_targets = _candidate_imports(session, candidate, app_ids)
    targets = (_identities([candidate], "candidate") + _identities(applications, "application")
               + _identities(candidate.sources, "candidate_source")
               + _identities(interviews, "interview") + _identities((o for app in applications for o in app.offers), "offer"))
    for model, condition, kinds in (
        (InterviewSlot, InterviewSlot.interview_id.in_([i.id for i in interviews]), ("interview_slot",)),
        (OnboardingTask, OnboardingTask.application_id.in_(app_ids), ("onboarding", "onboarding_task")),
        (ExamDispatch, ExamDispatch.application_id.in_(app_ids), ("exam_dispatch",)),
        (Evaluation, Evaluation.application_id.in_(app_ids), ("evaluation",)),
    ):
        targets.extend(_identities(session.execute(select(model.id, model.created_at).where(condition)), *kinds))
    cleared_at = utc_now()
    targets.extend(linked_candidate_targets(session, [candidate.id]))
    cleared = _clear_history(session, import_targets + _current_targets(session, candidate.id, targets), cleared_at)
    filenames = _remove_import_tasks(session, tasks)
    _record_purge(session, "candidate.deleted", "candidate", candidate.id, cleared_at, filenames, cleared)
    session.delete(candidate)
    session.flush()
    _clear_duplicate_snapshots(session, candidate.id)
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
    upload_dir = storage_path(imports.UPLOAD_DIR)
    for file_path, name in files:
        path = config.ROOT_DIR / file_path
        if storage_path(path.parent) != upload_dir or storage_path(path).parent != upload_dir or path.name != name:
            raise ValueError("附件位置与上传记录不符，请检查存储目录后重试")
        if name in filenames:
            continue
        filenames.add(name)
        try:
            identity = file_identity(path)
        except OSError:
            identity = None
        session.merge(PendingUploadRemoval(filename=name, file_identity=identity))
    return filenames


def rejected_copies(session: Session, candidate: Candidate) -> list[int]:
    """仅提示可能的副本，不把独立导入纳入候选人清除范围。"""
    original = aliased(ImportFile)
    unparsed = (ImportFile.raw_text_hash.is_(None) & (ImportFile.original_filename == original.original_filename)
                & (ImportFile.size_bytes == original.size_bytes))
    matched = select(1).select_from(original).join(original.task).where(
        ImportTask.confirmed_application_id.in_([a.id for a in candidate.applications]),
        (original.raw_text_hash == ImportFile.raw_text_hash) | unparsed).correlate(ImportFile).exists()
    known = matched | (ImportTask.duplicate_json["candidate_id"].as_integer() == candidate.id)
    # 更早废弃的版本还没有档案编号，只取预览中的姓名和手机核对。
    fields = ImportTask.preview_json["candidate"]
    rows = select(ImportTask.id, known, fields["name"].as_string(), fields["phone"].as_string()).join(
        ImportTask.files).where(ImportTask.status == ImportTaskStatus.REJECTED,
                                ImportTask.confirmed_application_id.is_(None))
    return sorted({key for key, linked, name, phone in session.execute(rows)
                   if linked or (candidate.normalized_name and candidate.normalized_phone
                                 and normalize_name(name) == candidate.normalized_name
                                 and normalize_phone(phone) == normalize_phone(candidate.normalized_phone))})


def purge_orphan_import(session: Session, task: ImportTask) -> set[str]:
    """通过确认与删除事件界定旧投递的生命周期，在清除快照前提取关联编号。"""
    live_source = select(CandidateSource.id).where(CandidateSource.platform == "file",
        CandidateSource.created_at >= sqlite_timestamp(task.created_at),
        CandidateSource.raw_payload["import_task_id"].as_integer() == task.id)
    if (task.status not in {ImportTaskStatus.CONFIRMED, ImportTaskStatus.REJECTED}
            or task.confirmed_application_id or session.scalar(live_source.limit(1))):
        raise ValueError("仅可单独清除已废弃的任务或候选人已删除的遗留导入")
    birth_id = session.scalar(_import_creation_id(task))
    if birth_id is None:
        raise ValueError(f"缺少导入 #{task.id} 的创建记录，已保留遗留导入")
    events = _import_events(task).where(AuditLog.id > birth_id, AuditLog.action == "import_task.confirmed")
    confirmed = session.scalar(events.order_by(AuditLog.id.desc()).limit(1))
    if task.status == ImportTaskStatus.REJECTED:
        if confirmed:
            raise ValueError("该任务曾确认入库，请先核对关联档案")
        cleared_at = utc_now()
        cleared = _clear_history(session, [("import_task", task.id, task.created_at, birth_id)], cleared_at)
        filenames = _remove_import_tasks(session, [task])
        _record_purge(session, "import_task.purged", "import_task", task.id, cleared_at, filenames, cleared)
        session.commit()
        return filenames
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
    cleared = _clear_onboarding_notes(session, aid, app_start, end, cleared_at)
    # 若还有同一人同一时期的孤立导入，其确认记录仍需要这些生命周期边界。
    sibling = session.scalar(select(ImportTask.id).join(AuditLog, AuditLog.entity_id == ImportTask.id).where(
        ImportTask.id != task.id, ImportTask.confirmed_application_id.is_(None), ImportTask.status == ImportTaskStatus.CONFIRMED,
        AuditLog.entity_type == "import_task", AuditLog.action == "import_task.confirmed", AuditLog.id > prior_delete,
        AuditLog.id <= end.id, AuditLog.created_at >= sqlite_timestamp(ImportTask.created_at),
        AuditLog.id > _import_creation_id(ImportTask).scalar_subquery(),
        AuditLog.after_data["candidate_id"].as_integer() == cid).limit(1))
    cleared.update(_clear_history(session, targets, cleared_at, end))
    cleared.update(_clear_history(session, [("import_task", task.id, task.created_at, birth_id)], cleared_at))
    _clear_duplicate_snapshots(session, cid)
    filenames = _remove_import_tasks(session, [task])
    # 用原删除凭证串起同一人的多笔遗留导入。最后一笔还要等待前面被占用的原件。
    pending = sibling is not None or session.scalar(select(
        select(PendingPurgeFile.filename).where(PendingPurgeFile.receipt_id == end.id).exists()))
    if pending:
        boundaries = [end.id] + ([candidate.id] if candidate is not None else [])
        session.execute(update(AuditLog).where(AuditLog.id.in_(boundaries)).values(purged_at=None))
    _record_purge(session, "import_task.purged", "import_task", task.id, cleared_at, filenames, cleared)
    if pending:
        for filename in filenames:
            session.merge(PendingPurgeFile(receipt_id=end.id, filename=filename))
        if sibling is None:
            session.add_all(PendingPurgeAudit(receipt_id=end.id, audit_id=key) for key in boundaries)
    session.commit()
    return filenames


def _clear_onboarding_notes(session, application_id, start, end, cleared_at):
    notes = select(AuditLog, OnboardingTask.application_id).outerjoin(OnboardingTask,
        (OnboardingTask.id == AuditLog.entity_id) & (sqlite_timestamp(OnboardingTask.created_at) <= AuditLog.created_at)
        & (OnboardingTask.owner_user_id == AuditLog.owner_user_id)).where(
        AuditLog.entity_type == "onboarding_task", AuditLog.action == "onboarding_task.completed",
        AuditLog.id.between(start.id, end.id), AuditLog.created_at.between(sqlite_timestamp(start.created_at), end.created_at))
    unresolved, cleared = [], set()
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
            cleared.add(log.id)
    if unresolved:
        raise ValueError(f"无法确认入职备注所属投递，请核对审计 {'、'.join(unresolved)} 后重试")
    return cleared


def finish_file_removals(session: Session, filenames: set[str] | None = None) -> int:
    """提交清除事务后才删除原件。文件暂时被占用或进程中断时，待办留给下次执行。"""
    # 先认领本次文件和已登记的硬链接，在同一写事务中核对业务引用。
    claim = update(PendingUploadRemoval).values(filename=PendingUploadRemoval.filename)
    if filenames is not None:
        if not filenames:
            return 0
        direct = PendingUploadRemoval.filename.in_(filenames)
        aliases = select(PendingUploadRemoval.file_identity).where(direct)
        claim = claim.where(direct | PendingUploadRemoval.file_identity.in_(aliases))
    groups = {}
    remaining = 0
    for name in session.scalars(claim.returning(PendingUploadRemoval.filename)):
        path = usable_path(imports.UPLOAD_DIR / name)
        try:
            if Path(name).name != name or storage_path(path).parent != storage_path(imports.UPLOAD_DIR):
                remaining += 1
                continue
            # 缓存只用于缩小认领范围。文件迁移后必须按当前物理标识合并硬链接。
            groups.setdefault(file_identity(path), []).append(path)
        except (OSError, RuntimeError):
            remaining += 1
    receipts = set()
    for identity, paths in groups.items():
        names = [p.name for p in paths]
        try:
            # 按路径保护同名替换的文件，按物理标识保护硬链接。跨账号只查这两组索引。
            keys = {path_key(p) for p in paths}
            references = union_all(*(select(t.c.file_key, t.c.file_path).where(
                t.c.file_key.in_(keys) | (t.c.file_identity == identity)) for t in (ImportFile.__table__, ExamResource.__table__)))
            # 硬链接可能已换成另一份文件，只复核命中的别名。
            # 升级时不可读的别名可能尚未进入索引，仍有未认领的硬链接时保留待办。
            if (any(key in keys or file_identity(config.ROOT_DIR / ref) == identity for key, ref in session.execute(references))
                    or any(p.exists() and p.stat().st_nlink > len(names) for p in paths)):
                remaining += len(names)
                continue
            for path in paths:
                path.unlink(missing_ok=True)
        except (OSError, RuntimeError):
            remaining += len(names)
            continue
        receipts.update(session.scalars(delete(PendingPurgeFile).where(PendingPurgeFile.filename.in_(names))
                        .returning(PendingPurgeFile.receipt_id)))
        session.execute(delete(PendingUploadRemoval).where(PendingUploadRemoval.filename.in_(names)))
    _complete_file_audits(session, list(receipts))
    session.commit()
    return remaining


def _complete_file_audits(session, receipts):
    # 最后一个引用可能由其他账号释放，仅更新关联的匿名审计的完成时间。
    audit, held, files = AuditLog.__table__, PendingPurgeAudit.__table__, PendingPurgeFile.__table__
    waiting = select(held.c.audit_id).join(files, files.c.receipt_id == held.c.receipt_id).where(held.c.audit_id == audit.c.id).exists()
    completed_at = utc_now()
    for offset in range(0, len(receipts), 500):
        batch = held.c.receipt_id.in_(receipts[offset:offset + 500])
        session.execute(audit.update().where(audit.c.id.in_(select(held.c.audit_id).where(batch)),
                        audit.c.owner_user_id.is_not(None), ~waiting).values(purged_at=completed_at))
        session.execute(held.delete().where(batch, ~held.c.receipt_id.in_(select(files.c.receipt_id))))
