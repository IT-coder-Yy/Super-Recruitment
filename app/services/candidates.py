from __future__ import annotations

import re
import unicodedata
from collections import defaultdict
from collections.abc import Mapping
from typing import Any

from sqlalchemy import func, or_, select, tuple_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, object_session

from app.models import (Application, AuditLog, Candidate, CandidateSource, DedupStatus, ImportTask, ImportTaskStatus,
                        sqlite_timestamp)
from app.ownership import session_account
from app.services.auth import current_actor
from app.services.redaction import CANDIDATE_EMAIL
from copy import deepcopy
from app.schemas import CandidateCreate, CandidateSourceCreate


def normalize_name(name: str | None) -> str | None:
    if not name:
        return None
    normalized = unicodedata.normalize("NFKC", name).strip()
    normalized = "".join(character for character in normalized if character.isalnum())
    normalized = normalized.casefold()
    return normalized or None


def normalize_phone(phone: str | None) -> str | None:
    if not phone:
        return None
    digits = unicodedata.normalize("NFKC", phone)
    if not (digits.isascii() and digits.isdecimal()):
        digits = "".join(str(unicodedata.decimal(c)) for c in digits if c.isdecimal())
    if digits.startswith("0086") and len(digits) == 15:
        digits = digits[4:]
    elif digits.startswith("86") and len(digits) == 13:
        digits = digits[2:]
    return digits or None


def _contact_filter(keys):
    return tuple_(Candidate.normalized_name, func.normalize_phone(Candidate.normalized_phone)).in_(keys)


def matching_candidates(session, keys):
    matches = defaultdict(list)
    for candidate in session.scalars(select(Candidate).where(_contact_filter(keys))):
        matches[candidate.normalized_name, normalize_phone(candidate.normalized_phone)].append(candidate)
    return matches


# 保留旧档和审计记录中的固定提示。界面文案可单独调整。
_LEGACY_WEAK_WARNING = "存在同名或同手机号的其他记录，请 HR 核对身份；未自动合并"
WEAK_MATCH_WARNING = _LEGACY_WEAK_WARNING


def weak_matches(session: Session, keys: set[tuple[str, str]], *, exclude_id: int | None = None) -> set[tuple[str, str]]:
    """强匹配已排除。批量核对本账号的单项冲突，不返回其他档案的资料。"""
    if not keys:
        return set()
    names, phones = zip(*keys)
    phone = func.normalize_phone(Candidate.normalized_phone)
    statement = select(Candidate.normalized_name, phone).where(or_(Candidate.normalized_name.in_(names), phone.in_(phones)))
    if exclude_id is not None:
        statement = statement.where(Candidate.id != exclude_id)
    found_names, found_phones = set(), set()
    for name, number in session.execute(statement):
        found_names.add(name)
        found_phones.add(number)
    return {(name, number) for name, number in keys if name in found_names or number in found_phones}


def _can_recheck_match(candidate: Candidate) -> bool:
    # 身份补齐、弱匹配出现或消失都可重算，其他原因的人工核对不能自动解除。
    if candidate.dedup_status == DedupStatus.CONFIRMED or not (candidate.normalized_name and candidate.normalized_phone):
        return True
    structured = candidate.structured_data
    if not isinstance(structured, dict):
        return False
    if "dedup_reason" in structured:
        return structured["dedup_reason"] == "weak"
    return _LEGACY_WEAK_WARNING in ((structured.get("quality") or {}).get("warnings") or [])


def _recheck_match(session: Session, key: tuple[str, str], *, exclude_id: int) -> tuple[DedupStatus, bool]:
    weak = bool(weak_matches(session, {key}, exclude_id=exclude_id))
    status = DedupStatus.NEEDS_REVIEW if weak else DedupStatus.CONFIRMED
    return status, weak


def _set_match_warning(structured: dict, weak: bool, *, warning: str = _LEGACY_WEAK_WARNING) -> None:
    if weak:
        structured["dedup_reason"] = "weak"
    elif structured.get("dedup_reason") == "weak":
        del structured["dedup_reason"]
    for section in ("quality", "human_summary"):
        if section == "human_summary" and not structured.get(section):
            continue
        data = structured.get(section) or {}
        original = data.get("warnings") or []
        warnings = [item for item in original if item != _LEGACY_WEAK_WARNING]
        if weak:
            warnings.append(warning)
        if warnings != original:
            structured[section] = {**data, "warnings": warnings}


def other_owner_notices(session, keys):
    """跨账号只核实传入的姓名、手机号组合，不返回对方的档案或账号。"""
    query = select(Candidate.normalized_name, func.normalize_phone(Candidate.normalized_phone)).where(
        Candidate.owner_user_id != session_account(session), _contact_filter(keys)).distinct()
    return {tuple(key): "已有其他经办人，请联系主管核实。" for key in session.connection().execute(query)}


def other_owner_notice(session: Session, name: str | None, phone: str | None) -> str:
    key = normalize_name(name), normalize_phone(phone)
    return other_owner_notices(session, [key]).get(key, "") if all(key) else ""


def set_candidate_archived(session: Session, candidate: Candidate, archived: bool) -> None:
    from app.services.periodic import archive_review_tasks
    from app.services.workflow import write_audit_log

    if candidate.archived == archived:
        return
    candidate.archived = archived
    session.flush()
    archive_review_tasks(session, candidate.id, archived)
    write_audit_log(session, actor="HR", action="candidate.archived" if archived else "candidate.restored",
                    entity_type="candidate", entity_id=candidate.id)


def find_duplicate_candidate(
    session: Session,
    *,
    name: str | None,
    phone: str | None,
) -> Candidate | None:
    normalized_name = normalize_name(name)
    normalized_phone = normalize_phone(phone)
    if not normalized_name or not normalized_phone:
        return None
    key = normalized_name, normalized_phone
    matches = matching_candidates(session, [key])[key]
    if len(matches) > 1:
        raise ValueError("姓名与手机号对应多份历史档案，请先人工核对")
    return matches[0] if matches else None


def get_or_create_candidate(
    session: Session,
    data: CandidateCreate | Mapping[str, Any],
    *,
    actor: str = "system",
) -> tuple[Candidate, bool]:
    values = _to_dict(data)
    normalized_name = normalize_name(values.get("name"))
    normalized_phone = normalize_phone(values.get("phone"))

    weak_match = False
    if normalized_name and normalized_phone:
        existing = find_duplicate_candidate(session, name=normalized_name, phone=normalized_phone)
        if existing:
            return existing, False
        weak_match = bool(weak_matches(session, {(normalized_name, normalized_phone)}))
    if weak_match:
        structured = deepcopy(values.get("structured_data") or {})
        _set_match_warning(structured, True)
        values["structured_data"] = structured
    candidate = Candidate(
        name=values.get("name"),
        normalized_name=normalized_name,
        phone=values.get("phone"),
        normalized_phone=normalized_phone,
        email=values.get("email"),
        structured_data=values.get("structured_data"),
        dedup_status=(
            DedupStatus.CONFIRMED
            if normalized_name and normalized_phone and not weak_match
            else DedupStatus.NEEDS_REVIEW
        ),
    )

    try:
        with session.begin_nested():
            session.add(candidate)
            session.flush()
    except IntegrityError:
        if not normalized_name or not normalized_phone:
            raise
        existing = find_duplicate_candidate(session, name=normalized_name, phone=normalized_phone)
        if existing is None:
            raise
        return existing, False

    _write_audit(
        session,
        actor=actor,
        action="candidate.created",
        entity_type="candidate",
        entity_id=candidate.id,
        after_data={
            "name": candidate.name,
            "normalized_name": candidate.normalized_name,
            "normalized_phone": candidate.normalized_phone,
            "dedup_status": candidate.dedup_status.value,
        },
    )
    return candidate, True


def get_or_create_source_record(
    session: Session,
    *,
    candidate_id: int,
    data: CandidateSourceCreate | Mapping[str, Any],
    actor: str = "system",
) -> tuple[CandidateSource, bool]:
    values = _to_dict(data)
    platform = str(values["platform"]).strip().casefold()
    source_application_id = str(values["source_application_id"]).strip()

    existing = session.scalar(
        select(CandidateSource).where(
            CandidateSource.platform == platform,
            CandidateSource.source_application_id == source_application_id,
        )
    )
    if existing:
        if existing.candidate_id != candidate_id:
            raise ValueError("同一来源投递记录不能关联到不同候选人")
        return existing, False

    source = CandidateSource(
        candidate_id=candidate_id,
        platform=platform,
        source_candidate_id=values.get("source_candidate_id"),
        source_application_id=source_application_id,
        channel=values.get("channel"),
        raw_payload=values.get("raw_payload"),
        raw_resume=values.get("raw_resume"),
        raw_chat=values.get("raw_chat"),
        captured_at=values.get("captured_at"),
    )
    try:
        with session.begin_nested():
            session.add(source)
            session.flush()
    except IntegrityError:
        existing = session.scalar(
            select(CandidateSource).where(
                CandidateSource.platform == platform,
                CandidateSource.source_application_id == source_application_id,
            )
        )
        if existing is None:
            raise
        if existing.candidate_id != candidate_id:
            raise ValueError("同一来源投递记录不能关联到不同候选人")
        return existing, False

    _write_audit(
        session,
        actor=actor,
        action="candidate_source.created",
        entity_type="candidate_source",
        entity_id=source.id,
        after_data={
            "candidate_id": source.candidate_id,
            "platform": source.platform,
            "source_application_id": source.source_application_id,
        },
    )
    return source, True


def ingest_candidate(
    session: Session,
    *,
    candidate_data: CandidateCreate | Mapping[str, Any],
    source_data: CandidateSourceCreate | Mapping[str, Any],
    actor: str = "system",
) -> tuple[Candidate, CandidateSource, bool]:
    source_values = _to_dict(source_data)
    platform = str(source_values["platform"]).strip().casefold()
    source_application_id = str(source_values["source_application_id"]).strip()
    existing_source = session.scalar(
        select(CandidateSource).where(
            CandidateSource.platform == platform,
            CandidateSource.source_application_id == source_application_id,
        )
    )
    if existing_source:
        return existing_source.candidate, existing_source, False

    candidate_values = _to_dict(candidate_data)
    validate_identity(candidate_values)
    candidate, candidate_created = get_or_create_candidate(
        session, candidate_values, actor=actor
    )
    source, _ = get_or_create_source_record(
        session,
        candidate_id=candidate.id,
        data=source_data,
        actor=actor,
    )
    return candidate, source, candidate_created


def _to_dict(data: Any) -> dict[str, Any]:
    if hasattr(data, "model_dump"):
        return data.model_dump()
    return dict(data)


def _write_audit(
    session: Session,
    *,
    actor: str,
    action: str,
    entity_type: str,
    entity_id: int | None,
    after_data: dict[str, Any],
) -> None:
    session.add(
        AuditLog(
            actor=current_actor.get() or actor,
            action=action,
            entity_type=entity_type,
            entity_id=entity_id,
            after_data=after_data,
        )
    )
    session.flush()


CANDIDATE_EMAIL_PATTERN = CANDIDATE_EMAIL.pattern


def validate_email(email: str) -> None:
    if not CANDIDATE_EMAIL.fullmatch(email):
        raise ValueError("邮箱格式不正确，请填写完整邮箱地址，末尾不要加标点")


def validate_identity(values: dict[str, Any]) -> None:
    name = str(values.get("name") or "").strip()
    phone = normalize_phone(values.get("phone")) or ""
    email = str(values.get("email") or "").strip()
    if not normalize_name(name) or name in {"待补充", "待补充姓名", "未知"}:
        raise ValueError("请填写有效姓名")
    if not re.fullmatch(r"1[3-9]\d{9}", phone):
        raise ValueError("请填写有效手机号（支持中国大陆手机号及 +86／0086 前缀）")
    validate_email(email)
    values.update(name=name, phone=phone, email=email)


def with_current_missing_fields(structured: dict, *, identity: dict | None = None) -> dict:
    """按当前简历重算可编辑字段，保留岗位等其他缺失项，不修改历史快照。"""
    if not isinstance(structured, dict):
        return structured
    facts = structured.get("candidate") or {}
    summary = structured.get("human_summary") or {}
    if "skills" not in facts and "skills" not in summary:
        return structured
    fields = {"skills": summary.get("skills"), **facts, **(identity or {})}
    quality = structured.get("quality") or {}
    keys = ("name", "phone", "email", "skills")
    missing = [f"candidate.{key}" for key in keys if not fields.get(key)]
    previous = quality.get("missing_fields", summary.get("missing_fields")) or []
    missing.extend(key for key in previous if key.removeprefix("candidate.") not in keys)
    result = {**structured, "quality": {**quality, "missing_fields": missing}}
    if summary and (missing or "missing_fields" in summary):
        result["human_summary"] = {**summary, "missing_fields": missing}
    return result


def _profile_missing_fields(candidate: Candidate, structured: dict) -> dict:
    # 老版本可能只把技能放入简历。姓名和联系方式始终取当前主档。
    identity = {"name": candidate.name, "phone": candidate.phone, "email": candidate.email}
    return with_current_missing_fields(structured, identity=identity)


def current_candidate_profile(candidate: Candidate, resume: dict | None) -> tuple[dict | None, DedupStatus]:
    structured = resume or candidate.structured_data
    if not resume and isinstance(structured, dict) and structured:
        if structured.get("manual_supplement") and structured.get("candidate"):
            structured = deepcopy(structured)
            _apply_legacy_supplement(structured)
        structured = _profile_missing_fields(candidate, structured)
    status = candidate.dedup_status
    # 另一份档案也可能新增或解除冲突。只在当前详情副本上复核，不改写其他投递。
    key = candidate.normalized_name, normalize_phone(candidate.normalized_phone)
    session = object_session(candidate)
    if session and all(key) and _can_recheck_match(candidate):
        status, weak = _recheck_match(session, key, exclude_id=candidate.id)
        if isinstance(structured, dict) and structured:
            structured = dict(structured)
            _set_match_warning(structured, weak, warning=WEAK_MATCH_WARNING)
    return structured, status


def candidate_facts(candidate: Candidate, *, sources: list[CandidateSource] | None = None) -> tuple[dict[str, Any], set[str]]:
    """兼容旧人工补充，只返回副本；新版明确修改（包括清空）始终优先。"""
    from app.services.imports import build_rule_parse

    structured = deepcopy(candidate.structured_data or {})
    if not structured.get("candidate"):
        sources = candidate.sources if sources is None else sources
        parsed = build_rule_parse("\n".join(source.raw_resume or "" for source in sources))
        structured = {**parsed, **structured, "candidate": parsed["candidate"]}
    migrated = _apply_legacy_supplement(structured)
    return _profile_missing_fields(candidate, structured), migrated


def _apply_legacy_supplement(structured: dict) -> set[str]:
    legacy = structured.get("manual_supplement") or {}
    if not legacy:
        return set()
    facts = structured["candidate"]
    summary = structured.get("human_summary") or {}
    fields = set(legacy.get("fields") or [])
    # 旧 fields 只记录最后一次提交；这些差异/标记能识别更早的人工补充。
    if summary.get("skills") and summary["skills"] != facts.get("skills", []):
        fields.add("skills")
    projects = summary.get("projects") or []
    if projects and all(re.fullmatch(r"人工补充经历 \d+", project.get("title", "")) for project in projects):
        fields.add("experience")
    if summary.get("note"):
        fields.add("note")
    fields -= set(structured.get("manual_fields") or [])
    migrated = set()
    if "skills" in fields and "skills" in summary:
        facts["skills"] = deepcopy(summary["skills"])
        migrated.add("skills")
    if "experience" in fields and "projects" in summary:
        facts["project_experience"] = [{"name": project.get("title", "人工确认经历"),
                                        "description": project.get("description", ""),
                                        "evidence": project.get("description", "")} for project in projects]
        migrated.add("experience")
    if "note" in fields and "note" in summary:
        facts["note"] = summary["note"]
        migrated.add("note")
    if migrated:
        structured["manual_fields"] = sorted(set(structured.get("manual_fields") or []) | migrated)
    return migrated


def build_resume_snapshot(preview: dict, source_id: int | None) -> dict:
    return {
        "resume_source_id": source_id,
        "preview_revision": preview.get("revision"),
        "schema_version": preview.get("schema_version", "1.0"),
        "candidate": {k: v for k, v in preview["candidate"].items() if k not in {"name", "phone", "email", "note"}},
        "job": preview.get("job", {}),
        "quality": preview.get("quality", {}),
        "manual_fields": preview.get("manual_fields", []),
        "confirmed": True,
    }


def _confirmed_import(application: Application, source: CandidateSource) -> ImportTask | None:
    task_id = (source.raw_payload or {}).get("import_task_id")
    task = object_session(application).get(ImportTask, task_id) if source.platform == "file" and task_id else None
    if (task and task.owner_user_id == application.owner_user_id and task.status == ImportTaskStatus.CONFIRMED
            and task.confirmed_application_id == application.id):
        return task
    return None


RESUME_FIELDS = {"skills": "skills", "experience": "project_experience"}


def _resume_edits(edit: AuditLog) -> dict:
    before = (edit.before_data or {}).get("candidate") or {}
    after = (edit.after_data or {}).get("candidate") or {}
    # 旧主档为空时，旧版会从所有原件重建数据，只取明确人工修改的字段。
    manual = (edit.after_data or {}).get("manual_fields") or []
    return {k: after[k] for name, k in RESUME_FIELDS.items()
            if k in after and before.get(k) != after[k] and (before or name in manual)}


def _apply_resume_edits(facts: dict, edit: AuditLog, fields: dict) -> None:
    # 旧表单预填共用主档。保留了预填项时只应用增删，整栏替换和清空仍以人工修改为准。
    before = (edit.before_data or {}).get("candidate") or {}
    for key, values in fields.items():
        previous, current = before.get(key) or [], facts.get(key) or []
        if key == "project_experience" and current != previous:
            # 分项编辑只改描述，旧名称和证据可能来自另一岗。只带入 HR 实际填写的内容。
            values = [v if v in previous or v in current else _manual_project(experience_text(v)) for v in values]
        if current != previous and any(v in values for v in previous):
            kept = [v for v in current if v not in previous or v in values]
            values = kept + [v for v in values if v not in previous and v not in kept]
        facts[key] = values


def resume_snapshot(application: Application | None, *, exclude_source_id: int | None = None) -> dict | None:
    """按投递读取独立简历，旧库只读恢复。返回 None 表示仍取候选人主档。"""
    if application is None:
        return None
    return ((application.extra_data or {}).get("confirmed_resume")
            or _source_resume(application, exclude_source_id=exclude_source_id))


def _source_resume(application: Application, *, exclude_source_id: int | None = None,
                   include_first: bool = False) -> dict | None:
    from app.services.imports import build_rule_parse

    # 旧库只在首次建档时写入主档。来源在确认时创建，上传任务编号不代表确认顺序。
    sources = (s for s in application_sources(application) if s.id != exclude_source_id)
    source = max(sources, key=lambda s: s.id, default=None)
    if not source:
        return None
    session = object_session(application)
    task = _confirmed_import(application, source)
    if task and (task.preview_json or {}).get("candidate"):
        if (not include_first and source.id == application.source_id
                and not (task.duplicate_json or {}).get("candidate_id")):
            return None
        resume = build_resume_snapshot(task.preview_json, source.id)
    else:
        # 首次来源建主档。后续投递缺预览时，按本岗原件恢复，不能用截断的摘要辨认原件。
        if not source.raw_resume or (not include_first and not session.scalar(select(CandidateSource.id).where(
            CandidateSource.candidate_id == application.candidate_id, CandidateSource.id < source.id,
        ))):
            return None
        parsed = build_rule_parse(source.raw_resume, job_title=application.job.title, jd_text=application.job_version.jd_raw)
        resume = {**build_resume_snapshot(parsed, source.id), "confirmed": False}
    if source.id != application.source_id:
        # 旧版人工修改只记主档。仅保留补投之后、当时只有这一份投递的明确修改（含清空）。
        other = select(Application.id).where(
            Application.candidate_id == application.candidate_id, Application.id != application.id,
            sqlite_timestamp(Application.created_at) <= sqlite_timestamp(AuditLog.created_at))
        edits = select(AuditLog).filter_by(owner_user_id=application.owner_user_id, entity_type="candidate",
            entity_id=application.candidate_id, action="candidate.supplemented", purged_at=None).where(
            sqlite_timestamp(AuditLog.created_at) >= sqlite_timestamp(source.created_at), ~other.exists())
        for edit in session.scalars(edits.order_by(AuditLog.id)):
            _apply_resume_edits(resume["candidate"], edit, _resume_edits(edit))
    return resume


def application_resume(application: Application | None) -> dict | None:
    """投递快照只保存本次确认的简历内容，联系方式、备注和编辑版本始终取主档。"""
    from app.services.imports import build_human_summary

    if not (stored := resume_snapshot(application)):
        return None
    resume = deepcopy(stored)
    resume.pop("unassigned_edits", None)
    candidate = application.candidate
    profile = candidate.structured_data or {}
    note = (profile.get("candidate") or {}).get("note", (profile.get("human_summary") or {}).get("note", ""))
    resume["candidate"].update(name=candidate.name, phone=candidate.phone, email=candidate.email, note=note)
    resume["revision"] = profile.get("revision", 0)
    resume = with_current_missing_fields(resume)
    resume["human_summary"] = build_human_summary(resume)
    return resume


def application_sources(application: Application) -> list[CandidateSource]:
    sources = [link.source for link in application.source_links] or [application.source]
    return [s for s in sources if s and s.owner_user_id == application.owner_user_id
            and s.candidate_id == application.candidate_id]


def recover_shared_resume_edits(session: Session, candidate: Candidate, *, upgraded_v14: bool) -> None:
    """升级旧主档。只有同次修改留下的投递证据才能决定多岗修改的归属。"""
    apps = {a.id: a for a in candidate.applications if a.owner_user_id == candidate.owner_user_id and a.source_id}
    if len(apps) < 2:
        return
    first_source = min(a.source_id for a in apps.values())
    # 新版复投在确认时已独立。旧库也可能已经运行过 v14，需保留之后的逐岗编辑。
    audit = select(AuditLog).where(AuditLog.owner_user_id == candidate.owner_user_id,
        sqlite_timestamp(AuditLog.created_at) >= sqlite_timestamp(candidate.created_at), AuditLog.purged_at.is_(None))
    events = audit.filter_by(entity_type="application").where(AuditLog.entity_id.in_(apps),
        AuditLog.action.in_(("application.chat_revised", "application.resume_revised")))
    by_revision, independent, revisions = defaultdict(set), {}, defaultdict(list)
    for event in session.scalars(events.order_by(AuditLog.id)):
        if event.action == "application.chat_revised":
            by_revision[event.actor, (event.after_data or {}).get("revision")].add(event.entity_id)
        else:
            independent.setdefault(event.entity_id, event.created_at)
            revisions[event.entity_id].append(event)
    for app in apps.values():
        if not (app.extra_data or {}).get("confirmed_resume"):
            continue
        sources = application_sources(app)
        task = _confirmed_import(app, app.source) if app.source in sources else None
        if task and "evaluation_requested" in (task.summary_json or {}):
            independent[app.id] = app.created_at
        elif not upgraded_v14:
            if len(sources) > 1:
                latest = max(s.created_at for s in sources)
                independent[app.id] = min(latest, independent.get(app.id, latest))
            independent.setdefault(app.id, app.created_at)
    changes = audit.filter_by(entity_type="candidate", entity_id=candidate.id, action="candidate.supplemented")
    recovered, old_fields = {}, defaultdict(dict)
    for edit in session.scalars(changes.order_by(AuditLog.id)):
        fields = _resume_edits(edit)
        active = {aid: a for aid, a in apps.items() if a.created_at <= edit.created_at
                  and (aid not in independent or edit.created_at < independent[aid])}
        if not fields or (len(active) < 2 and not recovered):
            continue
        # 同时修改聊天时，两条审计有相同的操作者和档案版本。
        revision = (edit.after_data or {}).get("revision")
        targets = (by_revision.get((edit.actor, revision)) if revision else None) or active
        target = (edit.details or {}).get("application_id") or (next(iter(targets)) if len(targets) == 1 else None)
        for app in active.values():
            # 首次升级只回填缺失的快照，已升过 v14 时只复核已有快照。
            if bool((app.extra_data or {}).get("confirmed_resume")) != upgraded_v14:
                continue
            if any(s.created_at > edit.created_at for s in application_sources(app)):
                continue
            if app.id not in recovered:
                # 主档只来自首次投递，其他岗缺失预览和原件时不能照搬。
                prior = app.source_id == first_source and (edit.before_data or {}).get("candidate")
                original = _source_resume(app, include_first=not prior)
                if not original and prior:
                    original = build_resume_snapshot(edit.before_data, app.source_id)
                recovered[app.id] = original or {"resume_source_id": app.source_id, "confirmed": False,
                                                 "candidate": {"skills": [], "project_experience": []}}
            resume = recovered[app.id]
            if app.id == target:
                old_fields[app.id].update(fields)
                _apply_resume_edits(resume["candidate"], edit, fields)
                for key in fields:
                    resume.get("unassigned_edits", {}).pop(key, None)
            elif not target:
                resume.setdefault("unassigned_edits", {}).update(dict.fromkeys(fields, edit.id))
    for aid, resume in recovered.items():
        app = apps[aid]
        if stored := (app.extra_data or {}).get("confirmed_resume"):
            # 只修复能逐项匹配 v14 错误快照的字段，再按顺序重放该岗后续的人工修改。
            edits = revisions[aid]
            initial = (edits[0].before_data if edits else stored) or {}
            fixes = {k: resume["candidate"][k] for k, v in old_fields[aid].items()
                     if (initial.get("candidate") or {}).get(k) == v and resume["candidate"][k] != v}
            if not fixes:
                continue
            for edit in edits:
                _apply_resume_edits(fixes, edit, {k: v for k, v in _resume_edits(edit).items() if k in fixes})
            resume = deepcopy(stored)
            resume["candidate"].update(fixes)
        app.extra_data = {**(app.extra_data or {}), "confirmed_resume": resume}
        app.updated_at = Application.updated_at


def application_chat_input(application: Application) -> dict:
    manual = (application.extra_data or {}).get("manual_chat")
    # 未编辑时可读本岗原始消息，明确清空后不再将旧消息作为评估证据。
    sources = [] if manual == "" else application_sources(application)
    chat = {"summary": manual or "", "messages": [m for s in sources for m in (s.raw_chat or [])]}
    if chat["summary"]:
        chat["summary_source"] = "hr_manual"
    return chat


def candidate_for_edit(candidate: Candidate, *, sources: list[CandidateSource] | None = None) -> tuple[dict, set[str]]:
    """编辑和保存共用回填值，旧摘要只补缺失字段，不能覆盖主动清空的列表。"""
    stored = candidate.structured_data or {}
    structured, migrated = candidate_facts(candidate, sources=sources)
    facts = structured["candidate"]
    summary = stored.get("human_summary") or {}
    if not stored.get("candidate") and not stored.get("manual_supplement"):
        for key in ("skills", "project_experience"):
            if key in stored:
                facts[key] = stored[key]
            elif not facts.get(key):
                facts.pop(key, None)
    facts.setdefault("skills", summary.get("skills") or [])
    if "project_experience" not in facts:
        facts["project_experience"] = [
            {**item, "name": item.get("name") or item.get("title")} for item in summary.get("projects") or [] if isinstance(item, dict)]
    facts.setdefault("note", summary.get("note", stored.get("note", "")))
    return structured, migrated


def application_chat(application: Application) -> str:
    manual = (application.extra_data or {}).get("manual_chat")
    if manual is not None:
        return manual
    return "\n".join(str(m.get("content", "")) for source in application_sources(application) for m in (source.raw_chat or []))


def experience_text(item: dict) -> str:
    return item.get("description") or item.get("evidence") or "待补充描述"


def separate_experiences(descriptions: list[str]) -> bool:
    return (any(len(text.splitlines()) != 1 for text in descriptions)
            or len({text.strip() for text in descriptions}) != len(descriptions))


def _manual_project(text: str) -> dict:
    return {"name": "人工确认经历", "description": text, "evidence": text}


def _edited_projects(projects: list[dict], text: str, items: list[str] | None) -> list[dict]:
    descriptions = [experience_text(project) for project in projects]
    result = []
    saved = {}
    if items is not None:
        # 版本已核对。每项与原项目位置对应，空项只删除该项目。
        if len(items) != len(projects):
            raise ValueError("经历条数不符，请刷新后重新核对")
        for project, original, value in zip(projects, descriptions, items):
            if value.splitlines() == original.splitlines():
                result.append(project)
            elif value.strip():
                result.append({**project, "description": value.strip().replace("\r\n", "\n")})
    elif text.splitlines() == "\n".join(descriptions).splitlines():
        return projects
    elif separate_experiences(descriptions):
        raise ValueError("存在多行或重复描述的经历，请刷新后分项编辑")
    else:
        saved = {desc.strip(): project for desc, project in zip(descriptions, projects)}
    for line in text.splitlines():
        line = line.strip()
        if line:
            result.append(saved.pop(line, None) or _manual_project(line))
    return result


def _edit_resume_fields(facts: dict, changes: dict) -> set[str]:
    changed = set()
    old_skills = facts.get("skills") or []
    if isinstance(old_skills, str):
        old_skills = [old_skills]
    if "skills" in changes and changes["skills"] != "；".join(old_skills):
        skills = [x.strip() for x in re.split(r"[\n,，;；]", changes["skills"] or "") if x.strip()]
        if skills != old_skills:
            facts["skills"] = skills
            changed.add("skills")
    if "experience" in changes or "experience_items" in changes:
        original = [item for item in facts.get("project_experience") or [] if isinstance(item, dict)]
        projects = _edited_projects(original, changes.get("experience") or "", changes.get("experience_items"))
        if projects != original:
            facts["project_experience"] = projects
            changed.add("experience")
    return changed


def invalidate_evaluations(candidate: Candidate, changed: set[str], edited: Application | None = None) -> None:
    for record in candidate.applications:
        if record is edited or (changed & {"skills", "experience"} and not resume_snapshot(record)):
            for evaluation in record.evaluations:
                evaluation.is_stale = True


def revise_candidate(session: Session, candidate: Candidate, changes: dict[str, Any], *, version: int, application_id: int | None = None) -> set[str]:
    from app.services.workflow import write_audit_log
    from app.services.imports import build_human_summary
    from app.services.onboarding import check_candidate_hires

    from sqlalchemy import update
    session.execute(update(Candidate).where(Candidate.id == candidate.id).values(id=Candidate.id))
    session.refresh(candidate)
    before = deepcopy(candidate.structured_data or {})
    revision = int(before.get("revision", 0))
    if version != revision:
        raise ValueError("资料已更新，请刷新后再保存")
    identity = {key: changes.get(key, getattr(candidate, key)) for key in ("name", "phone", "email")}
    validate_identity(identity)
    duplicate = find_duplicate_candidate(session, name=identity["name"], phone=identity["phone"])
    if duplicate and duplicate.id != candidate.id:
        raise ValueError("姓名与手机号已属于其他候选人，请人工核对，未自动合并")
    applications = [a for a in candidate.applications if application_id is None or a.id == application_id]
    application = applications[0] if len(applications) == 1 else None
    if application_id is not None and application is None:
        raise ValueError("投递与候选人不匹配，请刷新后核对")
    if len(applications) > 1 and {"skills", "experience", "experience_items", "keep_current_resume"} & changes.keys():
        raise ValueError("请指定本次投递，避免修改其他岗位的简历")
    resume = resume_snapshot(application)
    if not resume and application and any(a != application and a.source_id and not (a.extra_data or {}).get("confirmed_resume")
                                          for a in candidate.applications):
        # 缺少可恢复的独立快照时，也只把编辑结果保存到本次投递。
        editable, _ = candidate_for_edit(candidate, sources=application_sources(application))
        resume = build_resume_snapshot(editable, application.source_id)
    if resume:
        # 修改独立简历时只同步主档的身份和备注，勿用本次投递原文补写旧档案。
        structured, migrated = deepcopy(before), set()
        structured["candidate"] = structured.get("candidate") or {}
        structured["candidate"].setdefault("note", (before.get("human_summary") or {}).get("note", ""))
    else:
        structured, migrated = candidate_for_edit(candidate, sources=application_sources(application) if application else None)
    facts = structured["candidate"]
    changed = migrated | {key for key, value in identity.items() if value != getattr(candidate, key)}
    facts.update(identity)
    edited = None
    updated = deepcopy(resume) if resume else structured
    edits = _edit_resume_fields(updated["candidate"], changes)
    if resume and edits:
        updated = with_current_missing_fields(updated, identity=identity)
        updated["confirmed"] = True
        updated["manual_fields"] = sorted(set(updated.get("manual_fields", [])) | edits)
        for key in edits:
            updated.get("unassigned_edits", {}).pop(RESUME_FIELDS[key], None)
        edited = application
    else:
        changed |= edits
    if resume and changes.get("keep_current_resume"):
        updated.pop("unassigned_edits", None)
    if resume and updated != resume:
        application.extra_data = {**(application.extra_data or {}), "confirmed_resume": updated}
        write_audit_log(session, actor="HR", action="application.resume_revised", entity_type="application",
                        entity_id=application.id, before_data=resume, after_data=updated, details={"revision": revision + 1})
    if "chat_summary" in changes:
        if application is None:
            raise ValueError("沟通记录需要指定本次投递，避免混入其他岗位")
        if changes["chat_summary"].splitlines() != application_chat(application).splitlines():
            application.extra_data = {**(application.extra_data or {}), "manual_chat": changes["chat_summary"]}
            write_audit_log(session, actor="HR", action="application.chat_revised", entity_type="application", entity_id=application.id,
                            after_data={"manual_chat": changes["chat_summary"], "revision": revision + 1})
            changed.add("chat_summary")
            edited = application
    if "note" in changes and changes["note"] != facts.get("note", ""):
        facts["note"] = changes["note"]
        changed.add("note")
    original_facts = before.get("candidate") or {}
    if resume or (not {"skills", "project_experience"}.issubset(original_facts)
                  and not migrated and not changed & {"skills", "experience"}):
        # 未确认的原文解析结果不能因改备注、联系方式而写成所有投递的共同事实。
        structured = {**before, "human_summary": dict(before.get("human_summary") or build_human_summary(structured))}
        if original_facts:
            structured["candidate"] = {**original_facts, **identity, "note": facts["note"]}
        if resume and "contact" in structured["human_summary"]:
            structured["human_summary"]["contact"] = {"phone": identity["phone"], "email": identity["email"]}
    else:
        structured["human_summary"] = build_human_summary(structured)
    structured["human_summary"]["note"] = facts.get("note", "")
    structured["revision"] = revision + 1
    structured["manual_fields"] = sorted(set(structured.get("manual_fields", [])) | changed)
    recheck = _can_recheck_match(candidate)
    for key, value in identity.items():
        setattr(candidate, key, value)
    candidate.normalized_name = normalize_name(candidate.name)
    candidate.normalized_phone = normalize_phone(candidate.phone)
    if recheck and (changed & {"name", "phone"} or candidate.dedup_status == DedupStatus.NEEDS_REVIEW):
        key = candidate.normalized_name, candidate.normalized_phone
        candidate.dedup_status, weak = _recheck_match(session, key, exclude_id=candidate.id)
        _set_match_warning(structured, weak)
    structured = with_current_missing_fields(structured, identity=identity)
    candidate.structured_data = structured
    invalidate_evaluations(candidate, changed, edited)
    write_audit_log(session, actor="HR", action="candidate.supplemented", entity_type="candidate", entity_id=candidate.id,
                    before_data=before, after_data=structured,
                    details={"revision": revision + 1, "application_id": application_id})
    session.flush()
    if changed & {"name", "phone"}:
        check_candidate_hires(session, candidate)
    return changed | edits
