"""岗位匹配只读分析；尝试、输入版本和成功结果独立保存。"""
import json

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.ai.client import LLMConfigurationError, LLMRequestError
from app.ai.prompts import ScoringInputError
from app.ai.service import AIService
from app.models import Application, ApplicationStatus, Candidate, Evaluation, EvaluationAttempt, ImportTask, JobVersion
from app.services.candidates import application_resume, application_sources, candidate_facts
from app.services.imports import build_rule_parse
from app.services.workflow import create_evaluation, lock_record, transition_application, write_audit_log


def _scoring_facts(snapshot: dict) -> dict:
    return {key: value for key, value in snapshot["candidate"].items() if key not in {"name", "phone", "email"}}


def _application_facts(application: Application):
    # 有独立简历时，不能用这份原文触发另一岗位的旧档案迁移。
    if resume := application_resume(application):
        return resume, set()
    return candidate_facts(application.candidate, sources=application_sources(application))


def matching_input(application: Application) -> dict:
    sources = application_sources(application)
    structured, _ = _application_facts(application)
    structured["candidate"].update(name=application.candidate.name, phone=application.candidate.phone, email=application.candidate.email)
    structured["job"] = build_rule_parse("", job_title=application.job.title, jd_text=application.job_version.jd_raw)["job"]
    structured["job"]["raw_jd"] = application.job_version.jd_raw
    # 沟通属于投递，不能沿用候选人全局的其他岗位聊天。
    structured["chat"] = {"summary": (application.extra_data or {}).get("manual_chat", ""),
                          "messages": [m for s in sources for m in (s.raw_chat or [])]}
    if structured["chat"]["summary"]:
        structured["chat"]["summary_source"] = "hr_manual"
    # 同一岗位的历史沟通仍有效，旧版简历原文不再混入本次引用证据。
    if source_id := structured.get("resume_source_id"):
        sources = [source for source in sources if source.id == source_id]
    structured["source_documents"] = [{"source_id": s.id, "text": s.raw_resume or ""} for s in sources]
    structured.pop("human_summary", None)
    structured["candidate"].pop("note", None)
    structured["evidence_catalog"] = {
        f"source:{s.id}:line:{n}": line for s in sources
        for n, line in enumerate((s.raw_resume or "").splitlines(), 1) if line.strip()
    }
    for key, value in _scoring_facts(structured).items():
        if value:
            structured["evidence_catalog"][f"facts:{structured.get('revision', 0)}:{key}"] = json.dumps(value, ensure_ascii=False)
    if structured["chat"]["summary"] or structured["chat"]["messages"]:
        structured["evidence_catalog"][f"application:{application.id}:chat"] = json.dumps(structured["chat"], ensure_ascii=False)
    structured["input_version"] = {"candidate_revision": structured.get("revision", 0),
                                   "job_version_id": application.job_version_id,
                                   "jd_hash": application.job_version.version_hash,
                                   "application_id": application.id}
    return structured


class EvaluationInProgress(ValueError):
    """同一投递已有评估尚未完成。"""


def import_evaluation_attempt(session: Session, task: ImportTask) -> EvaluationAttempt | None:
    attempt_id = (task.summary_json or {}).get("evaluation_attempt_id")
    if not attempt_id:
        return None
    return session.scalar(select(EvaluationAttempt).where(
        EvaluationAttempt.id == attempt_id,
        EvaluationAttempt.application_id == task.confirmed_application_id,
    ))


def evaluation_summary(evaluation: Evaluation, attempt: EvaluationAttempt, provider: str) -> dict:
    return {"evaluation_id": evaluation.id, "attempt_id": attempt.id, "total_score": evaluation.total_score,
            "reason": evaluation.reason, "provider": provider, "fallback": False, "is_stale": evaluation.is_stale}


def evaluate_application_record(session: Session, application: Application, *, import_task: ImportTask | None = None) -> dict:
    # 确认入库持有任务写锁。手动重评也在投递锁内核对，避免旧页面重复发起请求。
    application = lock_record(session, Application, application.id)
    if session.scalar(select(EvaluationAttempt.id).where(
        EvaluationAttempt.application_id == application.id, EvaluationAttempt.status == "running",
    )):
        raise EvaluationInProgress("该投递正在进行 AI 评估，请稍后刷新查看结果")
    structured, migrated = _application_facts(application)
    if migrated:
        lock_record(session, Candidate, application.candidate_id)
        structured, migrated = _application_facts(application)
    if migrated:
        structured["revision"] = int(structured.get("revision", 0)) + 1
        before = application.candidate.structured_data
        application.candidate.structured_data = structured
        if migrated & {"skills", "experience"}:
            for record in application.candidate.applications:
                if (record.extra_data or {}).get("confirmed_resume"):
                    continue
                for evaluation in record.evaluations:
                    evaluation.is_stale = True
        write_audit_log(session, actor="system", action="candidate.legacy_supplement_migrated", entity_type="candidate",
                        entity_id=application.candidate_id, before_data=before, after_data=structured,
                        details={"fields": sorted(migrated)})
    # 重评使用岗位当前 JD，历史评估保留自己的 JD 和输入快照。
    current = session.scalar(select(JobVersion).where(JobVersion.job_id == application.job_id, JobVersion.is_current.is_(True)))
    if current:
        application.job_version = current
    session.flush()
    snapshot = matching_input(application)
    attempt = EvaluationAttempt(application_id=application.id, input_snapshot=snapshot, status="running")
    session.add(attempt)
    if import_task is not None:
        # 投递、首次尝试及其关联一起提交，模型请求期间不持有数据库写锁。
        session.flush()
        import_task.summary_json = {**import_task.summary_json, "evaluation_attempt_id": attempt.id}
    session.commit()
    try:
        result = AIService().evaluate_candidate(snapshot)
        evaluation = create_evaluation(session, application.id, {
            "model": result["model"], "prompt_version": result["prompt_version"],
            "evaluation_version": result.get("evaluation_version", "1.0"),
            "dimensions": result["dimensions"], "reason": result["recommendation_reason"],
            "missing_information": result.get("missing_information", []),
        })
        evaluation.input_snapshot = snapshot
        # 备注也会改变档案版本和证据编号，评分只比较实际内容和 JD 版本。
        session.refresh(application.candidate)
        session.refresh(application)
        latest_jd = session.scalar(select(JobVersion).where(JobVersion.job_id == application.job_id, JobVersion.is_current.is_(True)))
        latest = matching_input(application)
        changed = _scoring_facts(latest) != _scoring_facts(snapshot) or any(
            latest[key] != snapshot[key] for key in ("job", "chat", "source_documents"))
        evaluation.is_stale = changed or bool(latest_jd and latest_jd.id != snapshot["input_version"]["job_version_id"])
        attempt.status, attempt.evaluation_id = "succeeded", evaluation.id
        if import_task is not None:
            import_task.summary_json = {**import_task.summary_json, "evaluation_provider": result["provider"]}
        sequence = [ApplicationStatus.CAPTURED, ApplicationStatus.PARSING, ApplicationStatus.NEEDS_REVIEW,
                    ApplicationStatus.PARSED, ApplicationStatus.DEDUPLICATED, ApplicationStatus.EVALUATING, ApplicationStatus.EVALUATION_REVIEW]
        if application.status in sequence[:-1]:
            remaining = sequence[sequence.index(application.status) + 1:]
            for target in remaining:
                if target == ApplicationStatus.NEEDS_REVIEW:
                    continue
                transition_application(session, application.id, target, actor="岗位匹配工作流", is_human_action=True)
        write_audit_log(session, actor="岗位匹配Agent", action="evaluation.succeeded", entity_type="application", entity_id=application.id,
                        details={"attempt_id": attempt.id, "evaluation_id": evaluation.id, "input_version": snapshot["input_version"]})
        session.commit()
        return evaluation_summary(evaluation, attempt, result["provider"])
    except Exception as exc:
        session.rollback()
        attempt.status = "failed"
        if isinstance(exc, ScoringInputError):
            attempt.error = f"岗位「{application.job.title}」的{exc}"
        elif isinstance(exc, (LLMConfigurationError, LLMRequestError)):
            attempt.error = f"岗位匹配失败：{exc}"
        else:
            attempt.error = f"岗位匹配失败（{type(exc).__name__}），检查模型配置后可重试"
        write_audit_log(session, actor="岗位匹配Agent", action="evaluation.failed", entity_type="application", entity_id=application.id,
                        details={"attempt_id": attempt.id, "error": attempt.error})
        session.commit()
        if isinstance(exc, ScoringInputError):
            raise ScoringInputError(attempt.error) from exc
        raise ValueError(attempt.error) from exc
