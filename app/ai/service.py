"""候选人结构化与 JD 证据化评分服务。"""

from __future__ import annotations

import re
import json
from collections import Counter
from datetime import date
from collections.abc import Mapping, Sequence
from typing import Any

from app.ai.client import LLMClient, create_llm_client
from app.ai.prompts import (
    EVALUATION_VERSION,
    PROMPT_VERSION,
    SCORING_DIMENSIONS,
    ScoringInputError,
    STRUCTURE_SCHEMA_VERSION,
    build_evaluation_messages,
    build_scoring_contract,
    build_structure_messages,
)
from app.services.redaction import extract_contact_info, redact_data, redact_text
from app.services.imports import _positive_fragments


EXPERIENCE_FIELDS: dict[str, tuple[str, ...]] = {
    "project_experience": ("name", "role", "description", "evidence"),
    "internship_experience": ("company", "role", "description", "evidence"),
    "work_experience": ("company", "role", "description", "evidence"),
}


def _as_dict(value: Any, field: str) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise ValueError(f"{field} 必须是 JSON 对象")
    return dict(value)


def _nullable_text(value: Any, *, limit: int | None = 2000) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("文本字段类型错误")
    text = value.strip()
    return text[:limit] if text else None


def _text(value: Any, *, limit: int | None = 2000) -> str:
    return _nullable_text(value, limit=limit) or ""


def _string_list(value: Any, *, limit: int = 50) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise ValueError("列表字段类型错误")
    result: list[str] = []
    for item in value:
        if not isinstance(item, str):
            raise ValueError("列表元素必须是字符串")
        text = item.strip()
        if text and text not in result:
            result.append(text[:500])
        if len(result) >= limit:
            break
    return result


def _confidence(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("confidence 必须是数字")
    number = float(value)
    if not 0 <= number <= 1:
        raise ValueError("confidence 必须在 0 到 1 之间")
    return round(number, 2)


def _score(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("score 必须是数字")
    number = float(value)
    if not 0 <= number <= 100:
        raise ValueError("score 必须在 0 到 100 之间")
    return round(number, 2)


def _object_list(
    value: Any,
    *,
    fields: tuple[str, ...],
    limit: int = 20,
) -> list[dict[str, str | None]]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise ValueError("经历字段必须是列表")
    result: list[dict[str, str | None]] = []
    for item in value[:limit]:
        entry = _as_dict(item, "经历项")
        normalized: dict[str, str | None] = {}
        for field in fields:
            normalized[field] = _nullable_text(entry.get(field), limit=1000)
        result.append(normalized)
    return result


def _normalize_structure(
    raw: dict[str, Any],
    contacts: dict[str, str | None],
) -> dict[str, Any]:
    candidate = _as_dict(raw.get("candidate"), "candidate")
    chat = _as_dict(raw.get("chat"), "chat")
    job = _as_dict(raw.get("job"), "job")
    quality = _as_dict(raw.get("quality"), "quality")

    normalized_candidate: dict[str, Any] = {
        "name": _nullable_text(candidate.get("name"), limit=100),
        "phone": contacts.get("phone"),
        "email": contacts.get("email"),
        "summary": _nullable_text(candidate.get("summary"), limit=2000),
        "skills": _string_list(candidate.get("skills"), limit=50),
        "education": _object_list(
            candidate.get("education"),
            fields=("school", "major", "degree", "evidence"),
        ),
    }
    for field, fields in EXPERIENCE_FIELDS.items():
        normalized_candidate[field] = _object_list(
            candidate.get(field),
            fields=fields,
        )

    return {
        "schema_version": STRUCTURE_SCHEMA_VERSION,
        "candidate": normalized_candidate,
        "chat": {
            "summary": _nullable_text(chat.get("summary"), limit=2000),
            "intent": _nullable_text(chat.get("intent"), limit=500),
            "availability": _nullable_text(chat.get("availability"), limit=500),
            "start_date": _nullable_text(chat.get("start_date"), limit=100),
            "evidence": _string_list(chat.get("evidence"), limit=20),
        },
        "job": {
            "title": _nullable_text(job.get("title"), limit=200),
            "responsibilities": _string_list(job.get("responsibilities")),
            "required_skills": _string_list(job.get("required_skills")),
            "preferred_skills": _string_list(job.get("preferred_skills")),
            "experience_requirements": _string_list(
                job.get("experience_requirements")
            ),
            "education_requirements": _string_list(
                job.get("education_requirements")
            ),
            "domain": _nullable_text(job.get("domain"), limit=200),
            "other_requirements": _string_list(job.get("other_requirements")),
        },
        "quality": {
            "confidence": _confidence(quality.get("confidence")),
            "missing_fields": _string_list(quality.get("missing_fields")),
            "warnings": _string_list(quality.get("warnings")),
        },
    }


def _evaluation_summary(dimensions: list[dict[str, Any]], checks: dict[str, Any]) -> str:
    # 摘要只汇总已校验条款，不再次推断技能与项目的关联。
    counts = Counter(entry["status"] for item in dimensions if item["applicable"] for entry in item["criteria"])
    labels = {"quantified": "量化", "implemented": "实现", "transfer": "迁移",
              "self_report": "自述", "unknown": "缺证", "conflict": "冲突"}
    evidence = "、".join(f"{label}{counts[status]}项" for status, label in labels.items() if counts[status])
    attendance = "；".join(f"{name}{check['status']}" for name, check in checks.items())
    return f"条款证据：{evidence}。{attendance}（均不计分）。缺证不代表不会，详情交HR核实。"


def _validated_contract(structured_data: dict[str, Any]) -> list[dict[str, Any]]:
    contract = build_scoring_contract(structured_data)
    if not any(item["weight"] for item in contract):
        raise ScoringInputError("JD未提供可评分的岗位要求，请先在岗位管理中补充 JD，再重新评估")
    return contract


def _normalize_evaluation(raw: dict[str, Any], structured_data: dict[str, Any]) -> dict[str, Any]:
    contract = _validated_contract(structured_data)
    dimensions = raw.get("dimensions")
    if not isinstance(dimensions, list):
        raise ValueError("dimensions必须是列表")
    by_name = {item.get("name"): item for item in dimensions if isinstance(item, dict)}
    if len(by_name) != len(dimensions) or set(by_name) != {item["name"] for item in contract}:
        raise ValueError("评分维度缺失、重复或未知")
    # 总缺口由计分条款和出勤核验汇总，避免模型在全局说明中新增门槛或改写来源。
    missing = []
    normalized = []
    for definition in contract:
        name = definition["name"]
        item = by_name[name]
        expected = definition["requirements"] if definition["applicable"] else []
        # 维度是否计分由程序决定；出勤另行核验，不采用模型额外返回的条目。
        entries = item.get("criteria") if definition["applicable"] else []
        if not isinstance(entries, list):
            raise ValueError("缺少逐条评分criteria")
        indexed = {entry.get("id"): entry for entry in entries if isinstance(entry, dict)}
        if len(indexed) != len(entries) or set(indexed) != {entry["id"] for entry in expected}:
            raise ValueError("JD评分条款缺失、重复或被替换")
        criteria = []
        for requirement in expected:
            entry = indexed[requirement["id"]]
            score = _score(entry.get("score"))
            status = entry.get("status")
            allowed = {"unknown": (0,), "conflict": (0,), "self_report": (30,),
                       "implemented": (70,), "quantified": (100,), "transfer": (30, 70)}
            if status not in allowed or score not in allowed[status]:
                raise ValueError("要求评分不符合0/30/70/100证据档位")
            evidence = _text(entry.get("resume_evidence"))
            references = entry.get("references", [])
            if not isinstance(references, list):
                raise ValueError("references必须是列表")
            quotes = [str(ref.get("quote", "")) for ref in references if isinstance(ref, dict)] or [evidence]
            if score >= 70 and (not entry.get("implementation_evidence") or not any(entry["implementation_evidence"] in quote for quote in quotes)):
                raise ValueError("70/100分必须有逐字本人实现证据")
            if score == 100:
                verification, metric = entry.get("verification_evidence"), entry.get("metric_evidence")
                if not verification or not any(verification in quote for quote in quotes) or not metric or not any(metric in quote for quote in quotes) or not re.search(r"\d+(?:\.\d+)?\s*(?:%|ms|毫秒|秒|倍|条|个(?!月|人|项目)|次|QPS|TPS)", metric, re.I):
                    raise ValueError("100分须有成果/验证过程和相关量化指标的逐字证据")
                catalog = structured_data.get("evidence_catalog") or {}
                context = "\n".join(catalog.get(ref.get("id"), ref.get("quote", "")) for ref in references if isinstance(ref, dict)) or evidence
                metric_clauses = [part for part in re.split(r"[，,；;。\n]", context) if metric in part]
                if metric_clauses and all(re.search(r"团队|队友|全组|小组|公司|部门", part) and not re.search(r"本人|我(?:的|负责|实现|开发)", part) for part in metric_clauses):
                    raise ValueError("100分不能使用未归属本人的团队量化指标")
            notes = _string_list(entry.get("missing_or_conflicting"))
            if status == "unknown":
                notes.insert(0, "简历未提供该项证据，待HR核实；不代表不会")
            elif status == "conflict":
                notes.insert(0, "材料与要求存在明确冲突，交HR判断")
            elif status == "transfer":
                notes.insert(0, "存在可迁移依据；已覆盖内容及其余缺口仍需HR核实")
            missing.extend(f"{requirement['text']}：{note}" for note in notes)
            quoted_evidence = "；".join(dict.fromkeys(str(ref.get("quote", "")) for ref in references if isinstance(ref, dict) and ref.get("quote")))
            criteria.append({**entry, "requirement": requirement["text"], "score": score,
                             "resume_evidence": quoted_evidence or "未提供可引用证据",
                             "missing_or_conflicting": notes, "references": references})
        score = round(sum(entry["score"] for entry in criteria) / len(criteria), 2) if criteria else 0
        weight = definition["weight"]
        references = [ref for entry in criteria for ref in entry["references"]]
        normalized.append({"name": name, "label": definition["label"], "score": score,
                           "weight": weight, "weighted_score": round(score * weight, 2),
                           "applicable": definition["applicable"], "criteria": criteria,
                           "jd_requirement": "；".join(entry["text"] for entry in definition["requirements"]) or "JD未要求，不参与评分",
                           "resume_evidence": "；".join(dict.fromkeys(entry.get("resume_evidence", "") for entry in criteria)) or "未提供",
                           "references": references, "missing_or_conflicting": [note for entry in criteria for note in entry["missing_or_conflicting"]],
                           "confidence": _confidence(item.get("confidence", 0.3)) if definition["applicable"] else 0})
    checks = _eligibility_checks(structured_data)
    communication = next(item for item in normalized if item["name"] == "communication_intent")
    communication["eligibility"] = checks
    communication["resume_evidence"] = "；".join(f"{key}：{value['status']}；{value['note']}" for key, value in checks.items())
    missing.append(communication["resume_evidence"])
    return {"evaluation_version": EVALUATION_VERSION, "dimensions": normalized,
            "total_score": round(sum(item["score"] * item["weight"] for item in normalized), 2),
            "missing_information": list(dict.fromkeys(missing)),
            "recommendation_reason": _evaluation_summary(normalized, checks)}


def _flatten_strings(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, Mapping):
        result: list[str] = []
        for item in value.values():
            result.extend(_flatten_strings(item))
        return result
    if isinstance(value, Sequence) and not isinstance(value, (bytes, bytearray)):
        result = []
        for item in value:
            result.extend(_flatten_strings(item))
        return result
    return []


def _weekly_days(text: str) -> tuple[int | None, str]:
    # shortcut: 仅识别明确的每周N天；区间、冲突和复杂安排交HR核对。
    text = re.sub(r"(?m)^\s*(?:意向|到岗意向|求职意向)\s*[:：]", "", text)
    found = {}
    lines = [line for line in text.splitlines()
             if not re.match(r"\s*(?:HR|招聘方|招聘人员|面试官|recruiter)\s*[:：]", line, re.IGNORECASE)]
    if any("每周" in line and re.search(r"[?？]|吗|能否|是否|不能|没有|无法|不保证|不确定|未确定|不一定|可能|大概|最多", line) for line in lines):
        return None, ""
    for fragment in _positive_fragments("\n".join(lines)):
        for match in re.finditer(r"每周\s*(?:可|至少|能够|工作|实习|出勤|到岗|\s)*([一二三四五六七1-7])\s*天(?!\s*(?:或|到|至|[-~～/]))", fragment):
            value = match.group(1)
            days = int(value) if value.isdigit() else "一二三四五六七".index(value) + 1
            found[days] = fragment
    return next(iter(found.items())) if len(found) == 1 else (None, "")


def eligibility_chat_text(chat: dict) -> str:
    # 预览查重和出勤核对共用本岗完整沟通，不套用模型输出字段的长度限制。
    return _text(chat.get("summary"), limit=None) or "\n".join(
        _text(message.get("content"), limit=None) for message in chat.get("messages") or []
        if isinstance(message, Mapping) and message.get("role") == "candidate"
    ) or "\n".join(_flatten_strings({key: chat.get(key) for key in ("intent", "availability")}))


def _eligibility_checks(structured_data: dict[str, Any]) -> dict[str, Any]:
    candidate, chat, job = (structured_data.get(key) or {} for key in ("candidate", "chat", "job"))
    chat_text = eligibility_chat_text(chat)
    source = "本投递沟通" if chat_text.strip() else "简历自述"
    hr_verified = chat.get("summary_source") == "hr_manual" and bool(re.match(r"\s*HR已(?:确认|核实)[:：]", _text(chat.get("summary"))))
    available_text = chat_text if chat_text.strip() else "\n".join(
        _text(doc.get("text"), limit=100000) for doc in structured_data.get("source_documents") or []
    ) or _text(candidate.get("summary"))
    requirement_text = job.get("raw_jd") or "\n".join(_flatten_strings(job))
    available, evidence = _weekly_days(available_text)
    required, _ = _weekly_days(requirement_text)
    if available is None or required is None:
        status, note = "未知", "要求或可用天数未说明/有歧义，待HR核实"
    elif available < required:
        status, note = "明确冲突", f"{source}每周{available}天，少于要求的{required}天"
    else:
        status = "自述满足"
        note = f"{source}每周{available}天，满足文本要求{required}天，尚未经核实"
    # 只有本投递保存的人工核实说明才能标已核实，模型不能自批。
    if status == "自述满足" and hr_verified:
        status, note = "已核实", f"本投递HR记录：每周{available}天，要求{required}天"
    def start_date_in(text: str):
        text = re.sub(r"^\s*HR已(?:确认|核实)[:：]", "", text)
        values = set(re.findall(r"(?:^|\n)\s*(?:到岗时间|预计到岗)\s*[:：]\s*([^\n]+)", text.replace("；", "\n").replace(";", "\n")))
        if len(values) != 1:
            return None
        value = values.pop()
        try:
            return date.fromisoformat(value.strip()) if value else None
        except ValueError:
            return None
    start_text = available_text if re.search(r"到岗时间|预计到岗", available_text) else f"到岗时间：{chat.get('start_date') or ''}"
    start = start_date_in(start_text)
    deadline = start_date_in(requirement_text)
    start_status = "未知"
    start_note = f"自述：{start or '未提供明确日期'}；JD日期：{deadline or '未指定'}，待HR核实"
    if start and deadline:
        start_status = "自述满足" if start <= deadline else "明确冲突"
        start_note = f"自述到岗{start}，JD要求不晚于{deadline}"
        if start_status == "自述满足" and hr_verified:
            start_status = "已核实"
    return {"每周出勤": {"status": status, "note": note, "evidence": evidence},
            "到岗时间": {"status": start_status, "note": start_note}}


class AIService:
    """面向主线程的同步 AI 服务，所有公开结果均为普通 dict。"""

    def __init__(self, client: LLMClient | None = None) -> None:
        self.client = client or create_llm_client()

    def structure_candidate(
        self,
        resume_text: str,
        chat_text: str = "",
        jd_text: str = "",
    ) -> dict[str, Any]:
        if not isinstance(resume_text, str):
            raise TypeError("resume_text 必须是字符串")
        if not isinstance(chat_text, str) or not isinstance(jd_text, str):
            raise TypeError("chat_text 和 jd_text 必须是字符串")

        contacts = extract_contact_info(resume_text)
        messages = build_structure_messages(
            resume_text=redact_text(resume_text),
            chat_text=redact_text(chat_text),
            jd_text=redact_text(jd_text),
        )
        result = self.client.generate_json(
            messages=messages,
            validator=lambda value: _normalize_structure(value, contacts),
        )
        output = result["content"]
        output["job"]["raw_jd"] = jd_text
        output["ai_meta"] = {
            **result["meta"],
            "prompt_version": PROMPT_VERSION,
        }
        return output

    def evaluate_candidate(
        self,
        structured_data: dict[str, Any],
    ) -> dict[str, Any]:
        if not isinstance(structured_data, dict):
            raise TypeError("structured_data 必须是 dict")

        safe_data = redact_data(
            {
                key: value
                for key, value in structured_data.items()
                if key != "ai_meta"
            }
        )
        if not safe_data.get("evidence_catalog"):
            safe_data["evidence_catalog"] = {
                f"candidate:{key}": json.dumps(value, ensure_ascii=False)
                for key, value in (safe_data.get("candidate") or {}).items()
                if key not in {"name", "phone", "email"} and value
            }
        messages = build_evaluation_messages(safe_data, contract=_validated_contract(safe_data))
        result = self.client.generate_json(
            messages=messages,
            validator=lambda raw: _normalize_evaluation(raw, safe_data),
        )
        output = result["content"]
        output.update(
            {
                "model": result["meta"]["model"],
                "provider": result["meta"]["provider"],
                "fallback": result["meta"]["fallback"],
                "fallback_reason": result["meta"]["fallback_reason"],
                "prompt_version": PROMPT_VERSION,
            }
        )
        catalog = safe_data["evidence_catalog"]
        for dimension in output["dimensions"]:
            for entry in dimension["criteria"]:
                references = entry["references"]
                if (entry["score"] > 0 or entry["status"] == "conflict") and not references:
                    raise ValueError("评分或冲突判断缺少可定位证据引用")
                for reference in references:
                    if not isinstance(reference, dict) or reference.get("id") not in catalog or not reference.get("quote") or reference["quote"] not in catalog[reference["id"]]:
                        raise ValueError("模型引用不存在或并非输入原文")
        return output

    def analyze_candidate(
        self,
        resume_text: str,
        chat_text: str = "",
        jd_text: str = "",
    ) -> dict[str, Any]:
        structured = self.structure_candidate(
            resume_text=resume_text,
            chat_text=chat_text,
            jd_text=jd_text,
        )
        evaluation = self.evaluate_candidate(structured)
        return {
            "structured": structured,
            "evaluation": evaluation,
        }


def structure_candidate(
    resume_text: str,
    chat_text: str = "",
    jd_text: str = "",
) -> dict[str, Any]:
    return AIService().structure_candidate(resume_text, chat_text, jd_text)


def evaluate_candidate(structured_data: dict[str, Any]) -> dict[str, Any]:
    return AIService().evaluate_candidate(structured_data)


def analyze_candidate(
    resume_text: str,
    chat_text: str = "",
    jd_text: str = "",
) -> dict[str, Any]:
    return AIService().analyze_candidate(resume_text, chat_text, jd_text)
