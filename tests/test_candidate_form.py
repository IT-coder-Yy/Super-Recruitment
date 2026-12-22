"""回填真实详情表单，覆盖摘要截断和投递间的评估隔离。"""
from copy import deepcopy
from html import unescape
import re

import pytest

import app.accounts  # 先加载账号配置，避免首次建测试账号时覆盖模型替身设置。
from app.ai.service import AIService
from app.models import Application, Candidate, Evaluation
from app.services.evaluations import evaluate_application_record, matching_input
from app.services.workflow import create_application, get_or_create_job_version
from tests.test_demo_contracts import application, env


def save_form(env, record, **edits):
    client, headers, _ = env
    page = client.get(f"/candidates/{record.candidate_id}?application_id={record.id}")
    path = f"/api/candidates/{record.candidate_id}/supplement"
    form = page.text.split(f'action="{path}"', 1)[1].split("</form>", 1)[0]
    fields = re.findall(r'<input [^>]*name="(\w+)"[^>]*value="([^"]*)"', form)
    fields += re.findall(r'<textarea [^>]*name="(\w+)"[^>]*>(.*?)</textarea>', form, re.S)
    values = {name: unescape(value) for name, value in fields if name != "experience_items"}
    # 浏览器解析 textarea 时忽略开头的第一个换行。
    items = [unescape(value).removeprefix("\n") for name, value in fields if name == "experience_items"]
    if items:
        values["experience_items"] = items
    assert {"skills", "experience", "chat_summary", "application_id"} <= values.keys()
    fields = [(key, (None, value.replace("\n", "\r\n"))) for key, raw in (values | edits).items()
              for value in (raw if isinstance(raw, list) else [raw])]
    response = client.post(path, headers=headers, files=fields)
    assert response.status_code == 200, response.text


@pytest.mark.parametrize("count", [6, 7, 8, 20])
def test_form_keeps_all_experience_until_explicit_deletion(env, count):
    with env[2]() as session:
        record = application(session)
    rows = [f"项目 {i} <开发> & 维护" for i in range(count)]
    save_form(env, record, experience="\n".join(rows))
    for edit, expected in [
        ({"note": "已核对"}, rows), ({"email": "updated@example.test"}, rows),
        ({"experience": "\n".join(rows[1:])}, rows[1:]), ({"experience": ""}, []),
    ]:
        save_form(env, record, **edit)
        with env[2]() as session:
            facts = session.get(Candidate, record.candidate_id).structured_data["candidate"]
            assert [item["description"] for item in facts["project_experience"]] == expected


def test_deleting_one_project_keeps_the_others_evidence(env):
    with env[2]() as session:
        record = application(session)
        data = deepcopy(record.candidate.structured_data)
        projects = [{"name": f"项目{i}", "role": "开发", "description": f"工作{i}", "evidence": f"材料{i}"}
                    for i in range(8)]
        data["candidate"]["project_experience"] = projects
        record.candidate.structured_data = data
        session.commit()
    save_form(env, record, experience="\n".join(item["description"] for item in projects[1:]))
    with env[2]() as session:
        stored = session.get(Candidate, record.candidate_id).structured_data
        assert stored["candidate"]["project_experience"] == projects[1:]


@pytest.mark.parametrize("descriptions", [["\n第一行\n第二行\n", "另一项"], ["相同工作", "相同工作"]])
@pytest.mark.parametrize("deleted", [0, 1])
def test_delete_by_project_keeps_multiline_and_duplicate_evidence(env, descriptions, deleted):
    client, headers, factory = env
    with factory() as session:
        record = application(session)
        data = deepcopy(record.candidate.structured_data)
        projects = [{"name": f"项目{i}", "role": f"角色{i}", "description": text, "evidence": f"材料{i}"}
                    for i, text in enumerate(descriptions)]
        data["candidate"]["project_experience"] = projects
        record.candidate.structured_data = data
        session.commit()
    save_form(env, record, note="已核对")
    path = f"/api/candidates/{record.candidate_id}/supplement"
    for fields in ({"experience": descriptions[1 - deleted]}, {"experience_items": ["仅一项"]}):
        assert client.post(path, headers=headers, data={"version": 2, **fields}).status_code == 409
    items = descriptions.copy()
    items[deleted] = ""
    save_form(env, record, experience_items=items)
    with factory() as session:
        facts = session.get(Candidate, record.candidate_id).structured_data["candidate"]
        assert facts["project_experience"] == [projects[1 - deleted]]


@pytest.mark.parametrize("field, stale", [
    ("note", [False, False]), ("chat_summary", [True, False]),
    ("experience", [True, True]), ("skills", [True, True]),
])
def test_form_stales_only_affected_evaluations(env, field, stale):
    with env[2]() as session:
        record = application(session)
        data = deepcopy(record.candidate.structured_data)
        data["candidate"]["skills"] = ["C, C++", "Python"]
        record.candidate.structured_data = data
        record.source.raw_chat = [{"content": "下周到岗"}, {"content": "接受远程"}]
        job, jd, _ = get_or_create_job_version(session, {
            "platform": "test", "source_job_id": "second", "title": "岗位二", "jd_raw": "Rust",
        })
        other, _ = create_application(session, {
            "candidate_id": record.candidate_id, "job_id": job.id, "job_version_id": jd.id,
        })
        ids = [evaluate_application_record(session, item)["evaluation_id"] for item in (record, other)]
        assert not any(session.get(Evaluation, i).is_stale for i in ids)
        projects = record.candidate.structured_data["candidate"]["project_experience"]
    save_form(env, record, **{field: "修改后的内容"})
    with env[2]() as session:
        assert [session.get(Evaluation, i).is_stale for i in ids] == stale
        if field != "experience":
            assert session.get(Candidate, record.candidate_id).structured_data["candidate"]["project_experience"] == projects
        if field != "chat_summary":
            assert "manual_chat" not in (session.get(Application, record.id).extra_data or {})


def test_note_preserves_legacy_resume_without_structured_facts(env):
    with env[2]() as session:
        record = application(session)
        record.candidate.structured_data = {}
        job, jd, _ = get_or_create_job_version(session, {
            "platform": "test", "source_job_id": "other", "title": "无简历的岗位", "jd_raw": "Rust",
        })
        other, _ = create_application(session, {
            "candidate_id": record.candidate_id, "job_id": job.id, "job_version_id": jd.id,
        })
        session.commit()
        evaluations = [evaluate_application_record(session, app)["evaluation_id"] for app in (record, other)]
    save_form(env, record, note="已核对")
    with env[2]() as session:
        for ident, counts in zip(evaluations, [(1, 2), (0, 0)]):
            evaluation = session.get(Evaluation, ident)
            facts = matching_input(evaluation.application)["candidate"]
            assert facts == evaluation.input_snapshot["candidate"] and not evaluation.is_stale
            assert (len(facts["project_experience"]), len(facts["skills"])) == counts


@pytest.mark.parametrize("legacy", [{}, {"skills": "Rust"}, {"candidate": {"skills": ["Rust"]}}])
def test_note_preserves_legacy_summary_when_original_resume_is_missing(env, legacy):
    with env[2]() as session:
        record = application(session)
        record.source.raw_resume = ""
        summary = {"skills": ["Rust"], "projects": [
            {"title": name, "description": "开发工具", "evidence": name} for name in ("项目甲", "项目乙")]}
        record.candidate.structured_data = {**legacy, "human_summary": summary}
        session.commit()
    save_form(env, record, note="已核对")
    with env[2]() as session:
        data = session.get(Candidate, record.candidate_id).structured_data
        assert data["human_summary"] == {**summary, "note": "已核对"}
        assert data["manual_fields"] == ["note"]


@pytest.mark.parametrize("field, value, stale", [
    ("note", "已核对", False), ("experience", "新增项目", True), ("email", "new@example.test", False),
    ("phone", "13800130001", False), ("name", "更正姓名", False),
])
def test_edit_during_evaluation(env, monkeypatch, field, value, stale):
    evaluate = AIService.evaluate_candidate

    def edit(self, snapshot):
        save_form(env, record, **{field: value})
        return evaluate(self, snapshot)

    monkeypatch.setattr(AIService, "evaluate_candidate", edit)
    with env[2]() as session:
        record = application(session)
        assert evaluate_application_record(session, record)["is_stale"] == stale
