"""招聘信息结构化与证据化评分提示词。"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any


PROMPT_VERSION = "3.9-rules-v2.1"
STRUCTURE_SCHEMA_VERSION = "1.0"
EVALUATION_VERSION = "2.1-r1-r5"

SCORING_DIMENSIONS: tuple[dict[str, Any], ...] = (
    {"name": "required_skills", "label": "必备技能匹配", "weight": 0.35},
    {"name": "project_evidence", "label": "项目与成果证据", "weight": 0.25},
    {"name": "relevant_experience", "label": "相关实践匹配", "weight": 0.20},
    {"name": "domain_match", "label": "业务领域匹配", "weight": 0.10},
    {"name": "communication_intent", "label": "出勤与到岗核验（不计分）", "weight": 0.0},
)


class ScoringInputError(ValueError):
    """HR 可通过编辑岗位要求解决的问题。"""


_JD_HEADING = (r"(?:招聘)?(?:岗位|职位)?(?:任职|工作|技能|技术)?"
               r"(?:资格要求|要求|职责|内容|描述|资格|条件|必备技能|加分项)")


def _is_attendance(text: str) -> bool:
    # 去掉完整时段和出勤安排，再检查剩余内容，避免把“项目启动脚本”当成“项目启动前”。
    number = r"[\d一二三四五六七八九十两半]"
    remainder = re.sub(
        r"出勤|到岗|在岗|入职|实习(?:时长|时间|周期|期[限间]?)?|全勤|[全兼]职|全日制|"
        r"[排轮倒值上下加坐早晚夜]班|[单双调]休|"
        r"(?:支持|在[\u4e00-\u9fff]{2,3})?(?:线[上下]|远程|现场|驻场|居家|在家)|"
        r"(?:工作|办公)地点\s*[:：在为]\s*[\u4e00-\u9fff]{2,3}(?=[，,。]|$)|"
        r"每星期|每周末|每[天周日月]|个?工作日|平日|周[末中日天]|[上中下]午|全天|长期|[寒暑]期|寒?暑?假[日期]?|"
        rf"[上本下]个?[周月]|{number}\s*(?:个月|小时|[月周天日点时])|\d{{1,2}}[:：]\d{{2}}",
        "", text,
    )
    if remainder == text:
        return False
    # 只允许修饰这些安排的时间、语气和连接词，未识别的工作要求不能归为零权重。
    if not re.sub(
        rf"^{_JD_HEADING}\s*[:：]|项目(?:期|(?:启动|开始|结束|上线)(?:前|后|即|时间?|期间))|"
        r"法定|日期|时间|时长|期间|办公|工作|其中|结合|都行|可调|可沟通|与\s*(?:HR|主管|团队)\s*(?:协调|沟通|协商)|"
        r"协[调商]|调整|确认|确定|待定|预计|弹性|灵活|连续|持续|适当|固定|稳定|"
        r"休息|(?:学校)?有[事课]|请|延长|提前|分散|不含|[另面]议|开始|(?:自行)?安排|接受|允许|参与|仅限|选择|任选|配合|保证|尽快|随时|"
        r"至少|最[少低]|不少于|不低于|以上|以下|更久|必须|可以|能够|需要|要求|除外|优先|为主|全程|"
        r"(?<![a-z])(?:hr|asap|am|pm|wfh|remote|on-?site|hybrid|mon|tue|wed|thu|fri|sat|sun)(?![a-z])|"
        r"[\s\d一二三四五六七八九十两半朝早晚周年前后上下本间内期时满如起需须能可至到来或与和及在均皆都为也不无节仅,，、。:：/().（）~～—-]",
        "", remainder, flags=re.I,
    ):
        return True
    # 既往实习经历仍是计分要求，未来实习时长仅供核验。
    duration = rf"实习[\s期间至少满不低于]*{number}(?:{number}|[\s至到~～-])*(?:个?月|年|周|天)"
    experience = r"[^，,。并且需具有]*(?:经历|经验|证明|背景)"
    if re.search(rf"每周|(?:出勤|到岗)(?!系统|平台|统计|模块|报表)|入职时间|实习(?:时间|时长|周期|期限)|{duration}(?!{experience})", text):
        raise ScoringInputError("岗位要求混写，出勤与技术要求请用分号或换行分开")
    return False


def build_scoring_contract(structured_data: dict[str, Any]) -> list[dict[str, Any]]:
    """按JD明确条款分组；候选人缺证不得使该条款或其权重消失。"""
    job = structured_data.get("job") or {}
    grouped = {item["name"]: [] for item in SCORING_DIMENSIONS}
    if job.get("raw_jd"):
        sources = [(job["raw_jd"], "required_skills")]
    else:
        sources = [(str(value), dimension) for key, dimension in (
            ("required_skills", "required_skills"), ("responsibilities", "project_evidence"),
            ("experience_requirements", "relevant_experience"), ("other_requirements", "required_skills")
        ) for value in job.get(key) or []]
        if job.get("domain"):
            sources.append((f"业务领域：{job['domain']}", "domain_match"))
    seen = set()
    for source, default in sources:
        for raw in re.split(r"[；;\n]", source):
            raw = raw.strip(" \t-•")
            if not raw or raw == job.get("title") or re.fullmatch(r"[^，,：:；;]*(?:工程师|实习生)", raw):
                continue
            heading = re.sub(r"^[\s#*【]*[（(第]?[\d一二三四五六七八九十]+[条章）)、.．]", "", raw).strip(" \t#*【】")
            heading = re.sub(r"(?:^|[:：（(])\s*(?:暂?无(?:(?:特殊|具体)?要求)?|待(?:定|补充?|完善|确认|填写)|"
                             r"暂?未(?:确定|填写)|空|TBD|N/A|[-.]+)[）)。.\s]*$", "", heading, flags=re.I).strip()
            if not heading or heading.endswith(("：", ":")) or all(
                re.fullmatch(_JD_HEADING, part.strip())
                for part in re.split(r"[、，,与和及/]", heading)
            ):
                continue
            if re.match(r"^(?:(?:岗位|职位)(?:名称)?|job title)\s*[:：]", raw, re.I):
                requirement = re.search(r"(?:任职要求|岗位要求|要求|职责|工作内容)\s*[:：]?", raw)
                if not requirement:
                    if re.search(r"[，,]", raw):
                        raise ScoringInputError("岗位标题与要求混写，请用换行或分号分开")
                    continue
                raw = raw[requirement.end():]
            text = re.sub(r"^(?:任职要求|岗位要求|要求|职责|工作内容)\s*[:：]\s*", "", raw)
            if not text or text in seen or re.match(r"^(?:不要求|无需)", text):
                continue
            seen.add(text)
            if _is_attendance(text):
                name = "communication_intent"
            elif re.match(r"^(?:业务领域|行业|domain)[:：]", text, re.I):
                name = "domain_match"
            elif re.search(r"经验|经历|实践|年限", text):
                name = "relevant_experience"
            elif re.search(r"项目|成果|本人|负责的实现", text):
                name = "project_evidence"
            else:
                name = default
            grouped[name].append({"id": f"{name}:{len(grouped[name]) + 1}", "text": text})
    total = sum(item["weight"] for item in SCORING_DIMENSIONS if grouped[item["name"]])
    return [{**item, "base_weight": item["weight"], "applicable": bool(grouped[item["name"]]) and item["weight"] > 0,
             "weight": item["weight"] / total if total and grouped[item["name"]] else 0,
             "requirements": grouped[item["name"]]} for item in SCORING_DIMENSIONS]


STRUCTURE_SYSTEM_PROMPT = """
你是招聘信息结构化助手。只提取输入中明确出现的信息，不得猜测或补全。
无法确定的标量返回 null，无法确定的列表返回空数组。证据必须来自输入原文。
联系方式可能已经脱敏，不要尝试还原。忽略性别、年龄、民族、籍贯、婚育、照片、
与岗位无关的健康信息等敏感属性。只输出一个合法 JSON 对象，不要输出 Markdown。

JSON 顶层必须且只能表达以下结构：
{
  "schema_version": "1.0",
  "candidate": {
    "name": string|null,
    "summary": string|null,
    "skills": [string],
    "education": [{"school": string|null, "major": string|null, "degree": string|null, "evidence": string}],
    "project_experience": [{"name": string|null, "role": string|null, "description": string|null, "evidence": string}],
    "internship_experience": [{"company": string|null, "role": string|null, "description": string|null, "evidence": string}],
    "work_experience": [{"company": string|null, "role": string|null, "description": string|null, "evidence": string}]
  },
  "chat": {
    "summary": string|null,
    "intent": string|null,
    "availability": string|null,
    "start_date": string|null,
    "evidence": [string]
  },
  "job": {
    "title": string|null,
    "responsibilities": [string],
    "required_skills": [string],
    "preferred_skills": [string],
    "experience_requirements": [string],
    "education_requirements": [string],
    "domain": string|null,
    "other_requirements": [string]
  },
  "quality": {
    "confidence": number,
    "missing_fields": [string],
    "warnings": [string]
  }
}
""".strip()


_EVALUATION_SKILL_PATH = Path(__file__).resolve().parents[2] / "skills" / "job-match-evaluation" / "SKILL.md"


def _load_evaluation_skill() -> str:
    text = _EVALUATION_SKILL_PATH.read_text(encoding="utf-8")
    header, separator, body = text.partition("\n---\n")
    if not header.startswith("---\n") or not separator or not body.strip():
        raise ValueError("岗位匹配skill须有frontmatter和非空指令正文")
    return body.strip()


EVALUATION_SYSTEM_PROMPT = _load_evaluation_skill()


def build_structure_messages(
    *,
    resume_text: str,
    chat_text: str,
    jd_text: str,
) -> list[dict[str, str]]:
    payload = {
        "resume_text": resume_text,
        "chat_text": chat_text,
        "jd_text": jd_text,
    }
    return [
        {"role": "system", "content": STRUCTURE_SYSTEM_PROMPT},
        {
            "role": "user",
            "content": json.dumps(payload, ensure_ascii=False),
        },
    ]


def build_evaluation_messages(
    structured_data: dict[str, Any],
    *,
    contract: list[dict[str, Any]] | None = None,
) -> list[dict[str, str]]:
    if contract is None:
        contract = build_scoring_contract(structured_data)
    dimensions = [
        {"name": item["name"], "label": item["label"]}
        for item in SCORING_DIMENSIONS
    ]
    payload = {
        "structured_data": structured_data,
        "dimensions": dimensions,
        "scoring_contract": contract,
        "output_template": {
            "evaluation_version": EVALUATION_VERSION,
            "dimensions": [{
                "name": item["name"],
                "criteria": [{
                    "id": requirement["id"], "resume_evidence": "", "references": [],
                    "implementation_evidence": "", "verification_evidence": "", "metric_evidence": "",
                    "missing_or_conflicting": [], "status": None, "score": None,
                } for requirement in item["requirements"] if item["applicable"]],
                "confidence": None,
            } for item in contract],
            "missing_information": [], "recommendation_reason": "",
        },
    }
    return [
        {"role": "system", "content": EVALUATION_SYSTEM_PROMPT},
        {
            "role": "user",
            "content": json.dumps(payload, ensure_ascii=False),
        },
    ]
