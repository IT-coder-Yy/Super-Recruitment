from __future__ import annotations

import hashlib
import re
import uuid
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sqlalchemy import select, tuple_
from sqlalchemy.orm import Session, defer, object_session, selectinload

from app.backup_paths import usable_path
from app.config import ROOT_DIR, UPLOAD_DIR, get_setting
from app.models import (
    Application,
    AuditLog,
    ImportFile,
    ImportFileStatus,
    ImportTask,
    ImportTaskStatus,
    ParseRunStatus,
    ResumeParseRun,
    Job,
    User,
    utc_now,
)
from app.schemas import ApplicationCreate, CandidateCreate, CandidateSourceCreate, JobCreate
from app.services.candidates import (RESUME_FIELDS, application_chat_input, build_resume_snapshot, ingest_candidate,
                                     matching_candidates, normalize_name, normalize_phone, other_owner_notices,
                                     resume_snapshot, set_candidate_archived, validate_email, validate_identity, weak_matches,
                                     with_current_missing_fields)
from app.services.redaction import iter_contacts
from copy import deepcopy
from app.services.workflow import create_application, get_or_create_job_version, hash_jd_content, lock_record, write_audit_log


SUPPORTED_EXTENSIONS = {"txt", "md", "pdf", "docx"}
PARSER_VERSION = "local-rule-2.9"
_PREVIEW_FIELDS = {"name": "name", "phone": "phone", "email": "email", **RESUME_FIELDS}


@dataclass(frozen=True)
class StoredUpload:
    original_filename: str
    stored_filename: str
    file_path: Path
    file_type: str
    content_type: str | None
    size_bytes: int


def store_upload_bytes(
    *,
    original_filename: str,
    content: bytes,
    content_type: str | None,
) -> StoredUpload:
    extension = _extension(original_filename)
    if extension not in SUPPORTED_EXTENSIONS:
        raise ValueError("仅支持 txt、md、pdf、docx 文件")
    if not content:
        raise ValueError("上传文件不能为空")
    if len(content) > int(get_setting("MAX_UPLOAD_BYTES", str(10 * 1024 * 1024))):
        raise ValueError("文件超过允许的大小")

    stored_filename = f"{uuid.uuid4().hex}.{extension}"
    file_path = usable_path(UPLOAD_DIR / stored_filename)
    file_path.parent.mkdir(parents=True, exist_ok=True)
    file_path.write_bytes(content)
    return StoredUpload(
        original_filename=Path(original_filename).name or stored_filename,
        stored_filename=stored_filename,
        file_path=file_path,
        file_type=extension,
        content_type=content_type,
        size_bytes=len(content),
    )


def _import_job_id(session: Session, metadata: dict) -> int | None:
    # 同批首份入库后，其余任务也必须沿用并核对这个岗位的最新版本。
    if metadata.get("job_id") or not metadata.get("new_job_source_id"):
        return metadata.get("job_id")
    return session.scalar(select(Job.id).where(
        Job.platform == "file", Job.source_job_id == metadata["new_job_source_id"],
    ))


def _selected_job(session: Session, job_id: int):
    job = session.get(Job, job_id)
    if job is None:
        raise ValueError("所选岗位不存在")
    current = next((v for v in reversed(job.versions) if v.is_current), None)
    if current is None:
        raise ValueError("所选岗位没有有效 JD 版本")
    return job, current


def create_file_import_task(
    session: Session,
    *,
    uploads: list[StoredUpload],
    operator_id: int | None,
    job_title: str | None = None,
    jd_text: str | None = None,
    channel: str | None = None,
    owner: str | None = None,
    job_id: int | None = None,
    recruitment_type: str = "autumn",
    new_job_source_id: str | None = None,
) -> ImportTask:
    if len(uploads) != 1:
        raise ValueError("每个导入任务只能包含一份简历")
    if job_id is not None:
        job, current = _selected_job(session, job_id)
        job_title, jd_text, owner, recruitment_type = job.title, current.jd_raw, job.owner, job.recruitment_type
    if recruitment_type not in {"autumn", "internship"}:
        raise ValueError("请选择秋招或实习招聘类型")

    task = ImportTask(
        source_type="file",
        status=ImportTaskStatus.UPLOADED,
        operator_id=operator_id,
        job_title=_clean(job_title, limit=200),
        jd_text=_clean(jd_text, limit=10000),
        channel=_clean(channel, limit=100) or "本地上传",
        owner=_clean(owner, limit=120) or "HR",
        summary_json={
            "job_id": job_id,
            "recruitment_type": recruitment_type,
            "new_job_source_id": new_job_source_id if job_id is None else None,
            "file_count": len(uploads),
            "supported_types": sorted(SUPPORTED_EXTENSIONS),
            "message": "文件已上传，尚未解析；点击开始解析后才会生成入库预览。",
        },
    )
    session.add(task)
    session.flush()
    for upload in uploads:
        session.add(
            ImportFile(
                task_id=task.id,
                original_filename=upload.original_filename,
                stored_filename=upload.stored_filename,
                file_path=str(upload.file_path.resolve()),
                file_type=upload.file_type,
                content_type=upload.content_type,
                size_bytes=upload.size_bytes,
            )
        )
    session.flush()
    write_audit_log(
        session,
        actor="本地管理员",
        action="import_task.created",
        entity_type="import_task",
        entity_id=task.id,
        after_data={
            "source_type": task.source_type,
            "file_count": len(uploads),
            "status": task.status.value,
        },
    )
    return task


def _preview_changes(before: dict, after: dict) -> set[str]:
    def value(preview, key):
        field = preview["candidate"].get(key)
        if key == "project_experience":
            return [p.get("description") or p.get("evidence") or p.get("name") or "" for p in field or []]
        return field or ""

    return {name for name, key in _PREVIEW_FIELDS.items() if value(before, key) != value(after, key)}


def parse_import_task(session: Session, task_id: int) -> ImportTask:
    task = lock_record(session, ImportTask, task_id)
    if task.status == ImportTaskStatus.CONFIRMED:
        raise ValueError("已入库的导入任务不能重复解析")
    if task.status == ImportTaskStatus.REJECTED:
        raise ValueError("已废弃的导入任务不能解析")
    if len(task.files) != 1:
        raise ValueError("历史多文件任务只读，请按一人一份重新导入")
    previous = deepcopy(task.preview_json or {})
    metadata = dict(task.summary_json or {})
    if job_id := _import_job_id(session, metadata):
        job, current = _selected_job(session, job_id)
        task.job_title, task.jd_text, task.owner = job.title, current.jd_raw, job.owner or "HR"
        metadata.update(job_id=job_id, job_version_id=current.id, recruitment_type=job.recruitment_type)

    task.status = ImportTaskStatus.EXTRACTING_TEXT
    task.error_message = None
    session.flush()

    raw_text_parts: list[str] = []
    for item in task.files:
        try:
            text = extract_text_from_file(ROOT_DIR / item.file_path, item.file_type)
            if not text.strip():
                raise ValueError("未提取到可解析文本；扫描 PDF 暂不支持 OCR，请补充文本文件")
        except Exception as exc:  # noqa: BLE001 - 需要把解析失败写回任务，供 HR 处理
            item.extract_status = ImportFileStatus.FAILED
            item.error_message = str(exc)
            task.status = ImportTaskStatus.FAILED
            task.error_message = f"{item.original_filename} 文本提取失败：{exc}"
            _record_parse_run(
                session,
                task_id=task.id,
                parser_name="text_extractor",
                status=ParseRunStatus.FAILED,
                error_message=task.error_message,
            )
            session.flush()
            return task
        item.raw_text = text
        item.raw_text_hash = hashlib.sha256(text.encode("utf-8")).hexdigest()
        item.extract_status = ImportFileStatus.EXTRACTED
        raw_text_parts.append(text)

    raw_text = "\n\n".join(raw_text_parts).strip()
    if not raw_text:
        task.status = ImportTaskStatus.FAILED
        task.error_message = "未提取到可解析文本；扫描版 PDF/OCR 暂标注为待接入。"
        _record_parse_run(
            session,
            task_id=task.id,
            parser_name="text_extractor",
            status=ParseRunStatus.FAILED,
            error_message=task.error_message,
        )
        session.flush()
        return task

    _record_parse_run(
        session,
        task_id=task.id,
        parser_name="text_extractor",
        status=ParseRunStatus.SUCCESS,
        confidence=0.9,
        output_json={"text_length": len(raw_text), "file_count": len(task.files)},
    )

    task.status = ImportTaskStatus.RULE_PARSING
    partial = build_rule_parse(raw_text, job_title=task.job_title, jd_text=task.jd_text)
    _record_parse_run(
        session,
        task_id=task.id,
        parser_name="resume_rule_parser",
        status=ParseRunStatus.SUCCESS,
        confidence=partial["quality"]["confidence"],
        output_json=partial,
    )

    structured = deepcopy(partial)
    structured["parser_version"] = PARSER_VERSION
    manual = _PREVIEW_FIELDS.keys() & (previous.get("manual_fields") or [])
    if manual and previous.get("parser_version") != PARSER_VERSION:
        # 旧版整表回传会把默认值也标为手改，按实际修改记录区分默认值和主动清空。
        edits = session.scalars(select(AuditLog).filter_by(owner_user_id=task.owner_user_id,
            entity_type="import_task", entity_id=task.id, action="import_task.supplemented", purged_at=None))
        changes = [_preview_changes(e.before_data, e.after_data) for e in edits
                   if (e.before_data or {}).get("candidate") and (e.after_data or {}).get("candidate")]
        if changes:
            manual &= set.union(*changes)
    if manual:
        for field in manual:
            key = _PREVIEW_FIELDS[field]
            structured["candidate"][key] = previous["candidate"][key]
        structured["manual_fields"] = sorted(manual)
        structured = with_current_missing_fields(structured)
    structured["revision"] = int(previous.get("revision", 0)) + 1
    structured["human_summary"] = build_human_summary(structured, raw_text=raw_text)

    task.preview_json = structured
    task.duplicate_json = _duplicate_preview(session, task)
    task.summary_json = {
        **metadata,
        "human_summary": structured.get("human_summary", {}),
        "missing_fields": structured.get("quality", {}).get("missing_fields", []),
        "warnings": structured.get("quality", {}).get("warnings", []),
        "confidence": structured.get("quality", {}).get("confidence"),
    }
    task.status = ImportTaskStatus.NEEDS_REVIEW
    session.flush()
    return task


def _preview_rule_warning(preview: dict, raw_text: str) -> str | None:
    version = preview.get("parser_version")
    if version == PARSER_VERSION:
        return None
    if version not in ("local-rule-2.6", "local-rule-2.7", "local-rule-2.8"):
        return "解析规则已更新，请重新解析并核对，已保存的人工补充将保留"
    # 2.6 起已记录实际手改字段，只复核与新规则结果不一致的自动邮箱。
    if ("email" not in (preview.get("manual_fields") or [])
            and preview["candidate"].get("email") != _resume_identity(raw_text)[0].get("email")):
        return "邮箱提取规则已更新，请核对原文并更正邮箱或重新解析，已保存的人工补充将保留"
    return None


def confirm_import_task(
    session: Session,
    task_id: int,
    *,
    start_evaluation: bool = False,
    restore_archived: bool = False,
    version: int | None = None,
) -> Application:
    task = lock_record(session, ImportTask, task_id)
    if task.status == ImportTaskStatus.CONFIRMED and task.confirmed_application_id:
        application = session.get(Application, task.confirmed_application_id)
        if application is None:
            raise ValueError("已确认任务关联的投递记录不存在")
        return application
    if task.status != ImportTaskStatus.NEEDS_REVIEW or not task.preview_json:
        raise ValueError("请先完成解析预览，再确认入库")
    if version is None or version != task.preview_json.get("revision"):
        raise ValueError("预览版本缺失或已更新，请刷新后确认")

    raw_text = "\n\n".join(file.raw_text or "" for file in task.files).strip()
    if warning := _preview_rule_warning(task.preview_json, raw_text):
        raise ValueError(warning)

    # 旧预览可能漏记缺失技能。确认时任务和档案共用核对结果，原始解析记录不变。
    task.preview_json = with_current_missing_fields(task.preview_json)
    if not task.preview_json.get("human_summary"):
        task.preview_json["human_summary"] = build_human_summary(task.preview_json)
    structured = deepcopy(task.preview_json)
    structured["confirmed"] = True
    candidate_data = structured.get("candidate") or {}
    validate_identity(candidate_data)
    previous = task.duplicate_json or {}
    current = _duplicate_preview(session, task)
    if current["status"] == "ambiguous":
        raise ValueError(current["label"])
    if _match_changed(previous, current):
        raise ValueError("查重结果已变化，请重新解析并核对候选人、同岗投递阶段、归档状态和邮箱。已保存的人工补充会保留")
    if _chat_changed(previous, current.get("chat_hash")):
        raise ValueError("同岗沟通记录已变化，请重新解析并核对后确认")
    if current.get("archived") and not restore_archived:
        raise ValueError("候选人已归档，请确认恢复档案后再入库，或取消本次导入")
    task.duplicate_json = current
    name = candidate_data["name"]
    job_data = structured.get("job") or {}
    job_title = (
        _clean(task.job_title, limit=200)
        or _clean(job_data.get("title"), limit=200)
        or "待补充岗位"
    )
    jd_raw = task.jd_text or _build_jd_text(job_title, job_data)

    candidate, source, candidate_created = ingest_candidate(
        session,
        candidate_data=CandidateCreate(
            name=name,
            phone=_clean(candidate_data.get("phone"), limit=40),
            email=_clean(candidate_data.get("email"), limit=255),
            structured_data=structured,
        ),
        source_data=CandidateSourceCreate(
            platform="file",
            source_candidate_id=f"import-candidate-{task.id}",
            source_application_id=f"import-task-{task.id}",
            channel=task.channel or "本地上传",
            raw_payload={
                "import_task_id": task.id,
                "files": [
                    {
                        "name": item.original_filename,
                        "type": item.file_type,
                        "size": item.size_bytes,
                    }
                    for item in task.files
                ],
            },
            raw_resume=raw_text,
            raw_chat=[],
            captured_at=utc_now(),
        ),
        actor="本地导入",
    )
    metadata = task.summary_json or {}
    if selected_job_id := _import_job_id(session, metadata):
        job, job_version = _selected_job(session, selected_job_id)
        preview_version = metadata.get("job_version_id")
        jd_changed = (preview_version != job_version.id if preview_version
                      else hash_jd_content(jd_raw) != job_version.version_hash)
        if jd_changed or job_title != job.title or metadata.get("recruitment_type") != job.recruitment_type:
            raise ValueError("岗位或 JD 已更新，请重新解析并核对，已保存的人工补充将保留")
        task.owner = job.owner or "HR"
    else:
        job, job_version, _ = get_or_create_job_version(
            session,
            JobCreate(
                platform="file",
                source_job_id=metadata.get("new_job_source_id") or f"local-import-{task.id}",
                title=job_title,
                recruitment_type=metadata.get("recruitment_type", "autumn"),
                department=None,
                owner=task.owner,
                jd_raw=jd_raw,
                structured_jd=job_data,
            ),
            actor="本地导入",
        )
    application, application_created = create_application(
        session,
        ApplicationCreate(
            candidate_id=candidate.id,
            job_id=job.id,
            job_version_id=job_version.id,
            source_id=source.id,
            channel=task.channel or "本地上传",
            owner=session.get(User, task.owner_user_id).username if task.owner_user_id else task.owner or "HR",
            applied_at=utc_now(),
            extra_data={
                "import_task_id": task.id,
                "start_evaluation_requested": start_evaluation,
            },
        ),
        actor="本地导入",
    )

    if not candidate_created:
        # 身份沿用主档。本岗取本次确认的简历，旧原件和预览仍可通过来源记录追溯。
        resume = build_resume_snapshot(structured, source.id)
        profile = candidate.structured_data or {}
        previous_resume = resume_snapshot(application, exclude_source_id=source.id) or profile
        previous_facts = previous_resume.get("candidate") or {}
        if not application_created and any(previous_facts.get(key) != candidate_data.get(key)
                                           for key in ("skills", "project_experience")):
            # 同岗编辑项已变，旧详情页不能把原来的编辑框内容写回新版本。
            candidate.structured_data = {**profile, "revision": int(profile.get("revision", 0)) + 1}
        application.extra_data = {**(application.extra_data or {}), "confirmed_resume": resume}
    if current.get("archived"):
        set_candidate_archived(session, candidate, False)
        task.duplicate_json = {**current, "archived": False, "label": "已按确认恢复原档案并保留历史投递"}
    task.status = ImportTaskStatus.CONFIRMED
    task.confirmed_application_id = application.id
    if not application_created:
        receipt = f"已向原投递 #{application.id} 追加简历，保留原办理记录。"
    elif not candidate_created:
        receipt = f"已复用候选人档案，新建投递 #{application.id}。"
    else:
        receipt = f"已新建候选人档案和投递 #{application.id}。"
    task.summary_json = {**metadata, "evaluation_requested": start_evaluation, "import_receipt": receipt,
                         "missing_fields": structured["quality"]["missing_fields"], "human_summary": structured["human_summary"]}
    write_audit_log(
        session,
        actor="本地管理员",
        action="import_task.confirmed",
        entity_type="import_task",
        entity_id=task.id,
        after_data={
            "candidate_id": candidate.id,
            "application_id": application.id,
            "start_evaluation_requested": start_evaluation,
        },
    )
    session.flush()
    return application


def supplement_import_task(session: Session, task_id: int, changes: dict[str, Any], *, version: int) -> tuple[ImportTask, bool]:
    task = lock_record(session, ImportTask, task_id)
    if task.status != ImportTaskStatus.NEEDS_REVIEW or not task.preview_json:
        raise ValueError("请先解析并打开待核对的预览")
    before = deepcopy(task.preview_json)
    if version != int(before.get("revision", 0)):
        raise ValueError("预览已更新，请刷新后再保存")
    updated = deepcopy(before)
    for key in ("name", "phone", "email"):
        if key in changes:
            updated["candidate"][key] = str(changes[key]).strip()
    if updated["candidate"].get("email"):
        validate_email(updated["candidate"]["email"])
    if "skills" in changes:
        updated["candidate"]["skills"] = [v.strip() for v in re.split(r"[\n,，;；]", changes["skills"]) if v.strip()]
    if "experience" in changes:
        updated["candidate"]["project_experience"] = [{"name": "人工确认经历", "description": v.strip(), "evidence": v.strip()}
                                                       for v in changes["experience"].splitlines() if v.strip()]
    updated["revision"] = version + 1
    edited = _preview_changes(before, updated)
    if "experience" in changes and "experience" not in edited:
        updated["candidate"]["project_experience"] = before["candidate"].get("project_experience", [])
    updated["manual_fields"] = sorted(set(updated.get("manual_fields", [])) | edited)
    updated = with_current_missing_fields(updated)
    missing = updated["quality"]["missing_fields"]
    updated["human_summary"] = build_human_summary(updated)
    task.preview_json = updated
    previous = task.duplicate_json or {}
    task.duplicate_json = _duplicate_preview(session, task)
    review_required = (_match_changed(previous, task.duplicate_json)
                       or _chat_changed(previous, task.duplicate_json.get("chat_hash")))
    task.summary_json = {**(task.summary_json or {}), "missing_fields": missing, "human_summary": updated["human_summary"]}
    write_audit_log(session, actor="HR", action="import_task.supplemented", entity_type="import_task", entity_id=task.id,
                    before_data=before, after_data=updated)
    session.flush()
    return task, review_required


def reject_import_task(session: Session, task_id: int) -> ImportTask:
    task = lock_record(session, ImportTask, task_id)
    if task.status == ImportTaskStatus.CONFIRMED or task.confirmed_application_id is not None:
        raise ValueError("已入库的导入任务不能废弃")
    task.status = ImportTaskStatus.REJECTED
    write_audit_log(
        session,
        actor="本地管理员",
        action="import_task.rejected",
        entity_type="import_task",
        entity_id=task.id,
        after_data={"status": task.status.value},
    )
    session.flush()
    return task


def import_task_rows(session: Session, *, limit: int = 50, offset: int = 0, rejected_id: int | None = None) -> list[dict[str, Any]]:
    tasks = session.scalars(
        select(ImportTask).options(
            selectinload(ImportTask.files).defer(ImportFile.raw_text), defer(ImportTask.jd_text)
        ).where((ImportTask.id == rejected_id) & (ImportTask.status == ImportTaskStatus.REJECTED) if rejected_id is not None else True)
        .order_by(ImportTask.created_at.desc(), ImportTask.id.desc()).offset(offset).limit(limit)
    ).unique().all()
    return current_import_previews(session, tasks, include_detail=False)


def current_import_previews(session, tasks, *, include_detail=True):
    # 清除档案时会同时清除查重快照，此时保留“待查重”，查看页面不重新关联。
    pending = [task for task in tasks if task.status == ImportTaskStatus.NEEDS_REVIEW and task.duplicate_json]
    current = _duplicate_previews(session, pending)
    matches = {task.id: result for task, result in zip(pending, current)}
    return [serialize_import_task(task, include_detail=include_detail, duplicate=matches.get(task.id)) for task in tasks]


def _match_changed(previous, current):
    # 原档案被清除时，其查重快照也会清除。旧页面不能静默重建档案。
    return (not previous or current.get("candidate_id") != previous.get("candidate_id")
            or current.get("application_id") != previous.get("application_id")
            or current.get("application_status") != previous.get("application_status")
            or (previous.get("status") == "weak") != (current.get("status") == "weak")
            or current.get("archived", False) != previous.get("archived", False)
            or (previous.get("status") == "ambiguous") != (current.get("status") == "ambiguous")
            or current.get("email_conflict", False) != previous.get("email_conflict", False))


def serialize_import_task(
    task: ImportTask,
    *,
    include_detail: bool = True,
    duplicate: dict | None = None,
) -> dict[str, Any]:
    preview = task.preview_json
    show_missing = task.status in (ImportTaskStatus.NEEDS_REVIEW, ImportTaskStatus.CONFIRMED)
    if show_missing:
        preview = with_current_missing_fields(preview)
    candidate = (preview or {}).get("candidate", {})
    # 仅刷新展示。保留上次核对的快照，过时的表单仍须重新确认。
    duplicate = duplicate or task.duplicate_json or {"status": "unchecked", "label": "待查重"}
    quality = (preview or {}).get("quality", {})
    row: dict[str, Any] = {
        "id": task.id,
        "status": task.status.value,
        "status_label": IMPORT_STATUS_LABELS.get(task.status.value, task.status.value),
        "error_message": task.error_message,
        "job_title": task.job_title or (task.preview_json or {}).get("job", {}).get("title") or "待补充岗位",
        "recruitment_type": (task.summary_json or {}).get("recruitment_type", "autumn"),
        "channel": task.channel or "本地上传",
        "owner": task.owner or "HR",
        "candidate_name": candidate.get("name") or "待解析",
        "phone": candidate.get("phone") or "待解析",
        "confidence": quality.get("confidence"),
        "missing_fields": quality.get("missing_fields") or [],
        "warnings": quality.get("warnings") or [],
        "duplicate": duplicate,
        "duplicate_changed": task.status == ImportTaskStatus.NEEDS_REVIEW and _match_changed(task.duplicate_json, duplicate),
        "files": [
            {
                "id": item.id,
                "name": item.original_filename,
                "type": item.file_type,
                "size_bytes": item.size_bytes,
                "status": item.extract_status.value,
                "error_message": item.error_message,
            }
            for item in task.files
        ],
        "created_at": task.created_at,
        "updated_at": task.updated_at,
        "confirmed_application_id": task.confirmed_application_id,
    }
    if include_detail:
        summary = task.summary_json
        resume_text = "\n".join(item.raw_text or "" for item in task.files)
        if task.status == ImportTaskStatus.NEEDS_REVIEW and preview:
            if warning := _preview_rule_warning(preview, resume_text):
                row["warnings"] = [*row["warnings"], warning]
        if show_missing and preview:
            summary = {**(summary or {}), "missing_fields": row["missing_fields"], "human_summary": preview.get("human_summary")}
        if task.status == ImportTaskStatus.NEEDS_REVIEW and not row["duplicate_changed"]:
            row["prior_chat"] = _prior_chat(object_session(task), duplicate)
            row["duplicate_changed"] = _chat_changed(task.duplicate_json, _chat_hash(row["prior_chat"]))
        row.update(
            {
                "preview": preview,
                "resume_text": resume_text,
                "summary": summary,
                "parse_runs": [
                    {
                        "parser_name": run.parser_name,
                        "status": run.status.value,
                        "confidence": run.confidence,
                        "error_message": run.error_message,
                        "output_json": run.output_json,
                        "created_at": run.created_at,
                    }
                    for run in task.parse_runs
                ],
            }
        )
    return row


def extract_text_from_file(path: Path, file_type: str) -> str:
    if file_type in {"txt", "md"}:
        return _read_text(path)
    if file_type == "pdf":
        try:
            from pypdf import PdfReader
        except ImportError as exc:  # pragma: no cover - 依赖缺失时给明确错误
            raise RuntimeError("缺少 pypdf 依赖，无法解析 PDF") from exc
        reader = PdfReader(str(path))
        text = "\n".join(page.extract_text() or "" for page in reader.pages)
        return text.strip()
    if file_type == "docx":
        try:
            from docx import Document
        except ImportError as exc:  # pragma: no cover
            raise RuntimeError("缺少 python-docx 依赖，无法解析 DOCX") from exc
        document = Document(str(path))
        from docx.table import Table
        parts = []
        containers = [document]
        if document.sections:
            section = document.sections[0]
            containers.insert(0, section.first_page_header if section.different_first_page_header_footer else section.header)
        for container in containers:
            for block in container.iter_inner_content():
                if isinstance(block, Table):
                    parts.extend("\t".join(cell.text for cell in row.cells) for row in block.rows)
                else:
                    parts.append(block.text)
        return "\n".join(parts).strip()
    raise ValueError("不支持的文件类型")


def build_rule_parse(
    raw_text: str,
    *,
    job_title: str | None = None,
    jd_text: str | None = None,
) -> dict[str, Any]:
    identity, warnings = _resume_identity(raw_text)
    name, phone, email = (identity.get(key) for key in ("name", "phone", "email"))
    skills = _extract_known_skills(raw_text)
    education = _experience_lines(raw_text, ("教育", "教育背景", "教育经历", "学历", "Education"), limit=4)
    if not education:
        education = _section_lines(raw_text, ("大学", "学院", "本科", "硕士", "博士"), limit=4)
    projects = _experience_lines(raw_text, ("项目", "项目经历", "项目经验", "Project", "Projects"), limit=6)
    internships = _experience_lines(raw_text, ("实习", "实习经历", "Internship", "Internships"), limit=4)
    works = _experience_lines(raw_text, ("工作", "工作经历", "任职", "Work Experience"), limit=4)
    if not email and ("@" in raw_text or "＠" in raw_text):
        warnings.append("未能自动确定候选人邮箱，请核对原文")

    evidence_count = sum(bool(value) for value in (name, phone, email, skills, education, projects, internships, works))
    confidence = min(0.35 + evidence_count * 0.07, 0.88)
    return with_current_missing_fields({
        "schema_version": "1.0",
        "candidate": {
            "name": name,
            "phone": phone,
            "email": email,
            "summary": _snippet(raw_text, 500),
            "skills": skills,
            "education": [{"evidence": line, "school": None, "major": None, "degree": None} for line in education],
            "project_experience": [{"name": None, "role": None, "description": line, "evidence": line} for line in projects],
            "internship_experience": [{"company": None, "role": None, "description": line, "evidence": line} for line in internships],
            "work_experience": [{"company": None, "role": None, "description": line, "evidence": line} for line in works],
        },
        "chat": {
            "summary": None,
            "intent": None,
            "availability": None,
            "start_date": None,
            "evidence": [],
        },
        "job": {
            "title": job_title,
            "raw_jd": jd_text or "",
            "responsibilities": _section_lines(jd_text or "", ("负责", "职责", "工作内容"), limit=5),
            "required_skills": _extract_known_skills(jd_text or ""),
            "preferred_skills": _section_lines(jd_text or "", ("优先", "加分"), limit=5),
            "experience_requirements": _section_lines(jd_text or "", ("经验", "经历"), limit=5),
            "education_requirements": _section_lines(jd_text or "", ("学历", "本科", "硕士", "博士"), limit=5),
            "domain": _labeled_value(jd_text or "", ("业务领域", "行业", "domain")),
            "other_requirements": _section_lines(jd_text or "", ("要求", "requirement"), limit=10),
        },
        "quality": {
            "confidence": round(confidence, 2),
            "missing_fields": [] if job_title or jd_text else ["job.title"],
            "warnings": warnings + ["本地规则仅提取明确标签与肯定技能；未识别或有歧义的经历保留在原文，入库前请人工确认"],
        },
    })


def build_human_summary(
    structured: dict[str, Any],
    *,
    raw_text: str = "",
) -> dict[str, Any]:
    candidate = structured.get("candidate") or {}
    chat = structured.get("chat") or {}
    quality = structured.get("quality") or {}
    projects = _experience_summary(candidate.get("project_experience") or [], key="name")
    internships = _experience_summary(candidate.get("internship_experience") or [], key="company")
    works = _experience_summary(candidate.get("work_experience") or [], key="company")
    education = [
        _compact_join(item.get("school"), item.get("degree"), item.get("major"), item.get("evidence"))
        for item in candidate.get("education") or []
        if isinstance(item, dict)
    ]
    return {
        "headline": candidate.get("summary") or _snippet(raw_text, 240) or "暂无简历摘要",
        "contact": {
            "phone": candidate.get("phone") or "待补充",
            "email": candidate.get("email") or "待补充",
        },
        "skills": candidate.get("skills") or [],
        "education": [item for item in education if item][:5],
        "projects": projects,
        "internships": internships,
        "work_experience": works,
        "chat_summary": chat.get("summary") or "本地上传未提供聊天记录",
        "availability": chat.get("availability") or "待人工确认",
        "missing_fields": quality.get("missing_fields") or [],
        "warnings": quality.get("warnings") or [],
    }


IMPORT_STATUS_LABELS = {
    "uploaded": "已上传",
    "extracting_text": "提取文本中",
    "rule_parsing": "规则解析中",
    "ai_normalizing": "AI 修复中",
    "needs_review": "待人工确认",
    "confirmed": "已入库",
    "rejected": "已废弃",
    "failed": "解析失败",
}


def _record_parse_run(
    session: Session,
    *,
    task_id: int,
    parser_name: str,
    status: ParseRunStatus,
    confidence: float | None = None,
    output_json: dict[str, Any] | None = None,
    error_message: str | None = None,
) -> None:
    session.add(
        ResumeParseRun(
            task_id=task_id,
            parser_name=parser_name,
            parser_version=PARSER_VERSION,
            status=status,
            confidence=confidence,
            output_json=output_json,
            error_message=error_message,
        )
    )
    session.flush()


def _prior_chat(session: Session, duplicate: dict) -> str:
    from app.ai.service import eligibility_chat_text

    if application_id := duplicate.get("application_id"):
        application = session.get(Application, application_id)
        if application and application.candidate_id == duplicate["candidate_id"]:
            return eligibility_chat_text(application_chat_input(application))
    return ""


def _chat_hash(text: str) -> str | None:
    return hashlib.sha256(text.encode()).hexdigest() if text else None


def _chat_changed(previous: dict, current_hash: str | None) -> bool:
    return previous.get("chat_hash") != current_hash


def _duplicate_preview(session: Session, task: ImportTask) -> dict[str, Any]:
    duplicate = _duplicate_previews(session, [task])[0]
    # 查重快照只保存核对凭据，不把已有沟通原文复制到另一份导入任务。
    if chat := _prior_chat(session, duplicate):
        duplicate["chat_hash"] = _chat_hash(chat)
    return duplicate


def _duplicate_previews(session, tasks):
    fields = [(task.preview_json or {}).get("candidate", {}) for task in tasks]
    contacts = [(normalize_name(row.get("name")), normalize_phone(row.get("phone"))) for row in fields]
    keys = {key for key in contacts if all(key)}
    matches = matching_candidates(session, keys) if keys else {}
    weak = weak_matches(session, keys - matches.keys())
    notices = other_owner_notices(session, keys) if keys else {}
    results = [_match_label(row, matches.get(key, []), notices.get(key, ""), key in weak) for row, key in zip(fields, contacts)]
    matched = [(task.summary_json or {}, item) for task, item in zip(tasks, results) if item.get("candidate_id")]
    if matched:
        _add_existing_applications(session, matched)
    return results


def _add_existing_applications(session: Session, matched: list) -> None:
    # 批量解析时岗位可能还未创建。按批次标识找回首份简历入库的岗位，不能仅凭岗位名合并。
    batches = {meta["new_job_source_id"] for meta, _ in matched if not meta.get("job_id") and meta.get("new_job_source_id")}
    batch_jobs = dict(session.execute(select(Job.source_job_id, Job.id).where(
        Job.platform == "file", Job.source_job_id.in_(batches))).all()) if batches else {}
    pending = defaultdict(list)
    for meta, item in matched:
        job_id = meta.get("job_id") or batch_jobs.get(meta.get("new_job_source_id"))
        if job_id:
            pending[item["candidate_id"], job_id].append(item)
    if not pending:
        return
    # 和 create_application 一致，历史重复投递取编号最小的一条。
    query = select(Application.candidate_id, Application.job_id, Application.id, Application.status).where(
        tuple_(Application.candidate_id, Application.job_id).in_(list(pending))).order_by(Application.id)
    for cid, jid, aid, status in session.execute(query):
        for item in pending.pop((cid, jid), []):
            item.update(application_id=aid, application_status=status.value)


def _match_label(fields, matches, notice, weak):
    if len(matches) > 1:
        return {"status": "ambiguous", "label": "同名同手机对应多份历史档案，请先人工核对"}
    if not matches:
        if weak:
            return {"status": "weak", "label": notice + "存在同名或同手机号的其他记录，请核对身份。确认后单独建档，不会自动合并。"}
        if notice:
            return {"status": "other_owner", "label": notice + "可以继续投递"}
        return {"status": "none", "label": "未发现重复候选人"}
    candidate = matches[0]
    conflict = candidate.email != fields.get("email")
    return {
        "status": "matched",
        "label": notice + ("该候选人已归档。" if candidate.archived else "")
                 + ("邮箱与已有档案不同，请核对。确认后将沿用原档案邮箱" if conflict else "疑似重复，确认后将复用候选人主记录"),
        "archived": candidate.archived,
        "email_conflict": conflict,
        "candidate_id": candidate.id,
        "name": candidate.name,
        "phone": candidate.phone,
    }


def _read_text(path: Path) -> str:
    data = path.read_bytes()
    encodings = ("utf-16",) if data.startswith((b"\xff\xfe", b"\xfe\xff")) else ("utf-8-sig", "gb18030")
    for encoding in encodings:
        try:
            return data.decode(encoding).replace("\r\n", "\n").replace("\r", "\n").strip()
        except UnicodeDecodeError:
            continue
    raise ValueError("无法识别文本编码，请另存为 UTF-8 后重新上传")


def _extension(filename: str) -> str:
    return Path(filename).suffix.lower().lstrip(".")


def _clean(value: Any, *, limit: int) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text[:limit] if text else None


def _resume_identity(text: str) -> tuple[dict[str, str | None], list[str]]:
    labels = {"name": "姓名", "phone": "手机号", "email": "邮箱"}
    identity, conflicts = {}, set()
    fields, lines = [], []
    for raw in text.splitlines():
        # 每行独立取值，空姓名不能吞掉下一行；不要使用证明人、紧急联系人的资料。
        # 只去掉成对的 Markdown 加粗标记，不能把邮箱开头或内部的字符删掉。
        line = re.sub(r"(?<!\w)\*\*([^*]+)\*\*(?!\w)", r"\1", raw).strip(" •")
        reference = re.search(r"紧急联系人|推荐人|证明人|紧急电话|Emergency Contact", line, re.I)
        if reference:
            before, after = line[:reference.start()], line[reference.end():]
            if not before.strip(" #•-"):
                if fields or not after.strip(":： \t") or any(iter_contacts("\n".join(lines))):
                    break
                if not re.search(r"[@＠]", after):
                    lines.append(reference.group())
                continue
            # 保留邮箱后的“（推荐人）”等归属说明，排除另一人的联系方式。
            if after.strip(" \t）)】]|｜"):
                line = before
        lines.append(line)
        line = line.strip(" #-")
        match = re.search(r"(?:^|[\s|｜,，;；])(?:(?:候选人)?姓\s*名|候选人|Name) *(?:[:：|｜\t]| )\s*", line, re.I)
        if match:
            value = re.split(
                r"[\t|｜,，;；（(]|\s{2,}|\s(?=[+＋\d]|[男女](?:\s|$)|\S+[@＠]|\w{1,12}[:：])"
                r"|性别|年\s*龄|学历|电话|手机|联系|邮箱|电子邮件|\b(?:email|phone|tel)\b",
                line[match.end():], 1, re.I,
            )[0].strip()
            if (value not in {"未填写", "未知", "待补充", "无", "简历", "姓名"} and re.fullmatch(r"[\w·.' -]{1,60}", value)
                    and any(c.isalpha() for c in value)):
                fields.append(("name", value))
    # 姓名按行取值，邮箱归属需要保留跨行的联系人标签（含 DOCX 表格）。
    fields.extend(iter_contacts("\n".join(lines)))
    for key, value in fields:
        if identity.setdefault(key, value) != value and identity[key]:
            conflicts.add(labels[key])
    if "name" not in identity and (name := _guess_name(text)):
        identity["name"] = name
    warnings = [f"识别到多个{label}，已保留第一项，请核对" for label in sorted(conflicts)]
    return identity, warnings


def _labeled_value(text: str, labels: tuple[str, ...]) -> str | None:
    label_pattern = "|".join(re.escape(label) for label in labels)
    match = re.search(rf"(?:^|\n)\s*(?:{label_pattern})\s*[:：]\s*([^\n]+)", text, re.IGNORECASE)
    if not match:
        return None
    value = match.group(1).strip()
    return value[:60] if value else None


def _guess_name(text: str) -> str | None:
    # 简历标题也可能是 Markdown 的「# 姓名 - 岗位」。
    headings = (line.strip(" \t#*") for line in text.splitlines())
    first = next((line for line in headings if line not in {"", "简历", "个人简历", "求职简历"}), "")
    first = re.split(r"[-—|｜/,，]|\s(?=[+＋\d]|\S+[@＠])", first, 1)[0].strip()
    if re.fullmatch(r"[\u4e00-\u9fff]{2,5}", first) and not re.search(
        r"姓名|电话|手机|邮箱|简历|项目|技能|教育|个人|信息|求职|意向|经历|经验|评价|资料|工程师|实习|开发|联系人|推荐人|证明人", first
    ):
        return first
    return None


def _extract_known_skills(text: str) -> list[str]:
    return known_skills("\n".join(_positive_fragments(text, for_skills=True)))


def known_skills(text: str) -> list[str]:
    skills = [
        "Python",
        "Java",
        "JavaScript",
        "TypeScript",
        "CSS",
        "React",
        "Vue",
        "FastAPI",
        "Django",
        "Flask",
        "Spring Boot",
        "REST API",
        "pytest",
        "JUnit",
        "Playwright",
        "接口测试",
        "SQL",
        "SQLAlchemy",
        "MySQL",
        "PostgreSQL",
        "SQLite",
        "Redis",
        "Docker",
        "Kubernetes",
        "Linux",
        "Git",
        "PyTorch",
        "TensorFlow",
        "机器学习",
        "深度学习",
        "大模型",
        "RAG",
        "LLM",
        "LangChain",
        "Prompt Engineering",
        "自然语言处理",
        "向量检索",
        "Agent",
        "数据分析",
        "数据清洗",
        "Pandas",
        "Excel",
    ]
    return [skill for skill in skills if _contains_term(text, skill)]


def _contains_term(text: str, term: str) -> bool:
    return bool(re.search(rf"(?<![A-Za-z0-9_]){re.escape(term)}(?:\d+(?:\.\d+)*)?(?![A-Za-z0-9_])", text, re.IGNORECASE))


_SKILL_VERB = r"(?:会用|会写|能写|在用|学会|常用|使用|用过|熟悉|熟练|精通|擅长|掌握|了解|懂)"
_NON_PERSONAL_OR_NEGATIVE = re.compile(
    rf"未|没有|[不没](?:[是算]?(?:[太很大够甚]|特别|非常|十分|怎么)|算)?(?:{_SKILL_VERB}|会|熟|学|用|接触|具备|涉及|能|可以)"
    r"|无(?!障碍)|队友|他人|同事|其他成员|(?:非|不[是由])(?:我|本人)|计划|希望|打算"
    r"|\b(?:not|no|never|without|teammate)\b", re.IGNORECASE,
)
_OTHER_PERSON = (r"(?:队友|他人|别人|同事|同学|导师|组长|组员|主管|项目负责人|"
                 r"(?:(?:团队|小组|同组|组)[里内中]?的?)?其他(?:成员|同事|同学|人)|(?:团队|小组|同组)成员)")
_PERSONAL_SUBJECT = re.compile(
    rf"(?:本人|我)(?:[和与及跟、]|担任|作为|是){_OTHER_PERSON}|{_OTHER_PERSON}[和与及跟、](?:本人|我)"
)
_OTHER_SUBJECT = re.compile(rf"{_OTHER_PERSON}|团队(?=使用|采用|负责)|由(?!本人|我|于)[\u4e00-\u9fff]{{1,8}}(?:使用|负责|维护|开发|实现)")
_SKILL_DENIAL = re.compile(
    rf"{_NON_PERSONAL_OR_NEGATIVE.pattern}|{_OTHER_SUBJECT.pattern}|一窍不通|^(?:非(?!常)|不是)"
    rf"|没(?!问题|关系)|不(?!仅|只|但|止|少|同)[\u4e00-\u9fff]{{0,6}}?(?:{_SKILL_VERB}|曾|会|熟|学|用|写|接触|知道|具备|涉及|能|可以|负责)",
    re.IGNORECASE,
)
_POSITIVE_SKILL = re.compile(
    rf"(?:^|[:：])\s*(?:本人|我)?(?:[只仅]|已(?:经)?|经常|共同|一起)?(?:{_SKILL_VERB}|会|用|负责|独立|具备|可以|能|有[^:：、]+经验)"
    r"|(?:本人|我)(?:的(?:任务|职责|工作)是)?(?:独立|负责|维护|实现|使用|用|写|开发)|[只仅](?:会|用|使用)"
    r"|^(?:就|已(?:经)?)?在使用"
    r"|(?:项目|实习|工作)[中里](?:使用|用|负责)"
    rf"|[都均皆](?:能|可以|已经|已)?(?:{_SKILL_VERB}|用|有[^:：、]*经验)"
    rf"|(?:{_SKILL_VERB}|能用|可以用|[都均皆我也]会|(?<![\u4e00-\u9fff])会)了?$"
)
_SHARED_PREDICATE = re.compile(rf"[都均皆]|全(?=[部不没未无会])|由(?:本人|我|{_OTHER_PERSON})")


def _negative_skill(text: str) -> re.Match[str] | None:
    # 只排除正在学习的技术，不影响“在学习平台使用 Java”或同句的出勤和项目。
    if learning := re.search(r"在学习\s*", text):
        subject = text[learning.end():].casefold()
        if any(subject.startswith(s.casefold()) for s in known_skills(subject)):
            return learning
    return _SKILL_DENIAL.search(text)


def _skill_fragments(clause: str):
    # 联合主语包括本人。“队友会 Java”与“我和队友都会 Java”应区别处理。
    clause = _PERSONAL_SUBJECT.sub("本人", clause)
    pending = []
    groups = re.split(r"[，,]|而(?!且)|并(?=正?在学习)|[而并]且(?=没|未|不)|[并也](?=[没未不][\u4e00-\u9fff]{0,6}\s*[a-zA-Z])"
                      r"|(?:的?同时|期间|之[前后])(?=(?:就|已(?:经)?)?在?(?:我|本人|使用|负责|独立))", clause)
    for i, group in enumerate(groups):
        # “不会 Python、Java，Redis 都会用”中，后半句只有一个技能名，需向前找“都”的范围。
        following = groups[i + 1] if "、" in group and i + 1 < len(groups) else ""
        shared = _SHARED_PREDICATE.search(following)
        parts = [part.strip() for part in group.split("、")]
        marks = [_negative_skill(p) or _POSITIVE_SKILL.search(p) for p in parts]
        if (sum(map(bool, marks)) < 2 and not any(m and m.start() == 0 for m in marks[1:])
                and not (shared and len(known_skills(following[:shared.start()])) == 1)):
            parts = [group.strip()]
        for index, part in enumerate(parts):
            # “Java，Redis 都会用”和“Java，Redis 都不太熟悉”都要等读到末尾才知道范围。
            negative = _negative_skill(part)
            mark = negative or _POSITIVE_SKILL.search(part)
            if not mark:
                pending.append(part)
                continue
            shared = negative or _SHARED_PREDICATE.search(part)
            if pending and (mark.group() == part or (index and mark.start())
                            or (shared and (mark.end() == len(part) or known_skills(part[:mark.start()])))):
                part = "、".join([*pending, part])
            else:
                yield from pending
            pending.clear()
            yield part
    yield from pending


def _positive_fragments(text: str, *, for_skills: bool = False) -> list[str]:
    result = []
    intent_section = False
    negative_list = False
    exclude = _negative_skill if for_skills else _NON_PERSONAL_OR_NEGATIVE.search
    for line in text.splitlines():
        if for_skills:
            # 求职意向中的技术名不是技能自述，但此处的到岗天数仍可供意向校验使用。
            line = line.lstrip(" \t-•*").rstrip(" \t；;。!?！？")
            heading = line.strip(" #*\t")
            if heading in {"意向", "求职意向", "应聘岗位"}:
                intent_section = True
            elif re.match(r"^(?:#{1,3}\s|[\w /]{1,24}[:：\t])", line) or heading.endswith(("经历", "技能", "教育背景")):
                intent_section = False
                negative_list = False
            if intent_section or re.match(r"^#\s+\S.*\s[-—|｜]", line) or re.match(
                r"(?:求职意向|应聘岗位|邮箱|电子邮件)\s*[:：\t]", heading
            ):
                continue
        if re.match(r"\s*(?:声明|意向|求职|应聘|岗位|职位|目标|计划)\s*[:：\t]", line):
            continue
        # 逗号、顿号可连接同一个否定列表。转折、新句或明确的肯定陈述才结束否定。
        for index, clause in enumerate(re.split(r"[；;。!?！？]|但是?|然而|\bbut\b", line, flags=re.IGNORECASE)):
            denied = negative_list and index == 0
            other_subject = False
            for fragment in _skill_fragments(clause) if for_skills else re.split(r"[，,]", clause):
                fragment = fragment.strip()
                if not fragment:
                    continue
                if exclude(fragment):
                    denied = for_skills
                    other_subject = for_skills and bool(_OTHER_SUBJECT.search(fragment))
                    continue
                if denied and (not _POSITIVE_SKILL.search(fragment) or (other_subject and not re.search("我|本人", fragment))):
                    continue
                denied = False
                result.append(fragment)
        # 只有明确引出的清单或尚未列完的枚举才跨行延续。
        negative_list = denied and (negative_list or bool(re.search(r"以下|下列|[，,、:：]\s*$", line)))
    return result


def _experience_lines(text: str, labels: tuple[str, ...], *, limit: int) -> list[str]:
    label = "|".join(re.escape(value) for value in labels)
    result: list[str] = []
    in_section = False
    for raw in text.splitlines():
        line = raw.lstrip(" \t-•#*").rstrip(" \t*")
        match = re.match(rf"^(?:{label})(?:\s*[:：\t]\s*(.*)|\s*)$", line, re.IGNORECASE)
        if match:
            content = (match.group(1) or "").strip()
            in_section = not content
        elif in_section and re.match(r"^(?:项目名称|项目描述|项目职责|工作内容|岗位职责|主要职责|学校|专业|主修课程)[:：\t]", line):
            content = line
        elif (re.match(r"^#{1,2}\s", raw) or re.match(r"^[\w /]{1,24}[:：\t]", line)
              or re.fullmatch(r"(?:Education|(?:Technical )?Skills|Projects?|Internships?|(?:Work |Professional )?Experience"
                              r"|Certifications?|Languages?|Awards?|Summary|References)", line, re.I)
              or re.fullmatch(r".*(?:经历|经验|技能|教育|教育背景|意向|自我评价|个人优势|沟通摘要)", line)):
            in_section = False
            continue
        elif in_section:
            content = line
        else:
            continue
        first_clause = re.split(r"[，,；;。]", content)[0]
        if not content or not _positive_fragments(first_clause):
            continue
        if _positive_fragments(content) and line[:500] not in result:
            result.append(line[:500])
        if len(result) >= limit:
            break
    return result


def _section_lines(text: str, keywords: tuple[str, ...], *, limit: int) -> list[str]:
    result: list[str] = []
    for raw_line in text.splitlines():
        line = raw_line.strip(" \t-•")
        if len(line) < 4:
            continue
        if any(keyword.casefold() in line.casefold() for keyword in keywords):
            result.append(line[:500])
        if len(result) >= limit:
            break
    return result


def _snippet(text: str, limit: int) -> str | None:
    compact = " ".join(text.split())
    return compact[:limit] if compact else None


def _experience_summary(items: list[dict[str, Any]], *, key: str) -> list[dict[str, str]]:
    result = []
    for item in items[:6]:
        if not isinstance(item, dict):
            continue
        result.append(
            {
                "title": _compact_join(item.get(key), item.get("role")) or "未命名经历",
                "description": item.get("description") or item.get("evidence") or "待补充描述",
                "evidence": item.get("evidence") or item.get("description") or "",
            }
        )
    return result


def _compact_join(*values: Any) -> str:
    return " / ".join(str(value).strip() for value in values if value)


def _build_jd_text(job_title: str, job_data: dict[str, Any]) -> str:
    parts = [f"岗位：{job_title}"]
    for key in ("responsibilities", "required_skills", "preferred_skills", "experience_requirements", "education_requirements"):
        values = job_data.get(key) or []
        if values:
            parts.append(f"{key}：" + "；".join(str(item) for item in values))
    return "\n".join(parts)


def _slug(value: str) -> str:
    digest = hashlib.sha1(value.encode("utf-8")).hexdigest()[:10]
    return digest
