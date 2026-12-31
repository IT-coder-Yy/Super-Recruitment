"""同人复投只共用身份，匹配事实、证据和历史结果属于各次投递。"""
from copy import deepcopy
from pathlib import Path

import pytest
from sqlalchemy import select

from app.db import init_db
from app.models import (Application, ApplicationSource, AuditLog, Candidate, CandidateSource, Evaluation,
                        EvaluationAttempt, ImportFile, ImportTask, ResumeParseRun)
from app.services.evaluations import evaluate_application_record, matching_input
from app.services.workflow import get_or_create_job_version
from tests.test_acceptance_remaining import upload
from tests.test_candidate_form import save_form
from tests.test_demo_contracts import application, env, post
from tests.test_hr_flow import upload as upload_resume
from tests.test_legacy_candidate_regressions import legacy_record


PROJECT = "本人用 Spring Boot 独立实现库存对账模块，每日核对商品差异。"


@pytest.mark.parametrize("mode,legacy", [("first", False), ("another_job", False), ("same_job", False),
                                         ("another_job", True), ("same_job", True)])
def test_confirmed_resume_is_used_in_detail_matching_and_evidence(env, mode, legacy):
    client, headers, factory = env
    identity = "姓名：程果\n手机号：13900009991\n邮箱：fruit@example.test"
    with factory.begin() as db:
        job, _, _ = get_or_create_job_version(db, {
            "platform": "test", "source_job_id": "inventory", "title": "库存系统", "jd_raw": "Spring Boot",
        })
    if mode != "first":
        with factory() as db:
            original = application(db)
            identity = "\n".join(original.source.raw_resume.splitlines()[:3])
            previous = evaluate_application_record(db, original)
            old_snapshot = deepcopy(db.get(Evaluation, previous["evaluation_id"]).input_snapshot)

    job_id = original.job_id if mode == "same_job" else job.id
    task, version = upload(client, headers, identity + "\n技能：Java\n项目：维护仓储表单", job_id)
    path = f"/api/import/tasks/{task}"
    preview = post(client, headers, path + "/supplement", version=version, skills="Java；Spring Boot",
                   experience=f"维护仓储表单\n{PROJECT}")["task"]["preview"]
    result = post(client, headers, path + "/confirm", version=preview["revision"], start_evaluation=True)
    aid, cid = result["application_id"], result["candidate_id"]
    if legacy:
        # 旧库仍有已确认任务和来源关联，投递上还没有单独的简历快照。
        with factory.begin() as db:
            record = db.get(Application, aid)
            record.extra_data = {k: v for k, v in record.extra_data.items() if k != "confirmed_resume"}
    page = client.get(result["candidate_url"])
    assert PROJECT in page.text and page.context["profile"]["skills"] == ["Java", "Spring Boot"]
    assert PROJECT in [item["description"] for item in page.context["profile"]["projects"]]
    parsed = post(client, headers, f"/api/applications/{aid}/parse")["structured"]
    current = client.get(f"/api/candidates/{cid}?application_id={aid}").json()["structured_data"]
    with factory() as db:
        record = db.get(Application, aid)
        latest = db.get(Evaluation, result["evaluation"]["evaluation_id"])
        snapshot = latest.input_snapshot
        for data in (snapshot, parsed, current, matching_input(record)):
            for field in ("skills", "project_experience"):
                assert data["candidate"][field] == preview["candidate"][field]
        assert any(PROJECT in text for key, text in snapshot["evidence_catalog"].items() if key.startswith("facts:"))
        assert "FastAPI" not in str(snapshot["evidence_catalog"])
        assert not latest.is_stale
        if mode != "first":
            assert cid == original.candidate_id and (aid == original.id) == (mode == "same_job")
            old = db.get(Evaluation, previous["evaluation_id"])
            assert old.input_snapshot == old_snapshot and old.is_stale == (mode == "same_job")
            assert "FastAPI" in old.application.source.raw_resume
        if mode == "same_job":
            assert len(record.source_links) == 2 and "历史简历原文" in page.text
            stale_form = client.post(f"/api/candidates/{cid}/profile", headers=headers,
                                     data={"application_id": aid, "version": 1, "skills": "旧页改动"})
            assert stale_form.status_code == 409
        elif mode == "another_job":
            assert [source.id for source in page.context["profile"]["sources"]] == [record.source_id]
            assert PROJECT not in client.get(f"/candidates/{cid}?application_id={original.id}").text
            padded = client.get(f"/candidates/{cid}?application_id=0{aid}")
            assert padded.context["current"]["id"] == aid and padded.context["profile"]["skills"] == ["Java", "Spring Boot"]
            assert matching_input(old.application) == old_snapshot

    if mode == "another_job":
        save_form(env, record, note="核对完成", email="new@example.test")
        with factory() as db:
            assert not db.get(Evaluation, latest.id).is_stale
            assert "核对完成" not in str(matching_input(db.get(Application, aid)))
        save_form(env, record, skills="Java", experience="", chat_summary="本周可面试")
        with factory() as db:
            assert db.get(Evaluation, latest.id).is_stale
            assert not db.get(Evaluation, previous["evaluation_id"]).is_stale
            updated = matching_input(db.get(Application, aid))
            assert updated["candidate"]["skills"] == ["Java"] and not updated["candidate"]["project_experience"]
            assert updated["chat"]["summary"] == "本周可面试"
            other = matching_input(db.get(Application, original.id))
            assert other["candidate"]["skills"] == old_snapshot["candidate"]["skills"]
            assert other["candidate"]["email"] == "new@example.test" and not other["chat"]["summary"]


def import_two_resumes(client, headers):
    results = []
    for title in ("数据采集", "库存核对"):
        path = upload_resume(client, headers, recruitment_type="internship", job_title=title, jd_text="Python")
        preview = post(client, headers, path + "/parse")["task"]["preview"]
        if results:
            preview = post(client, headers, path + "/supplement", version=preview["revision"],
                           skills="Spring Boot", experience=PROJECT)["task"]["preview"]
        fields = dict(version=preview["revision"], start_evaluation=True)
        results.append(post(client, headers, path + "/confirm", **fields))
    return results, path + "/confirm", fields


def test_edit_original_resume_share_contact_and_purge_application_snapshots(env):
    client, headers, factory = env
    results, _, _ = import_two_resumes(client, headers)
    with factory() as db:
        first, second = [db.get(Application, result["application_id"]) for result in results]
        assert first.candidate_id == second.candidate_id
        files = [Path(path) for path in db.scalars(select(ImportFile.file_path))]
        assert len(files) == 2 and all(path.exists() for path in files)
    url = f"/api/candidates/{first.candidate_id}"
    version = client.get(url).json()["structured_data"]["revision"]
    for fields in ({}, {"application_id": second.id + 1}):
        response = client.post(url + "/profile", headers=headers, data={**fields, "version": version, "skills": "误改"})
        assert response.status_code == 409
    save_form(env, first, skills="Python；SQL", experience="原岗维护数据校验脚本")
    save_form(env, second, name="林小宇", note="内部备注禁止送评", phone="13900001888")
    for result, skills in zip(results, (["Python", "SQL"], ["Spring Boot"])):
        page = client.get(result["candidate_url"])
        assert "林小宇" in page.text and "13900001888" in page.text
        assert page.context["profile"]["structured"]["human_summary"]["contact"]["phone"] == "13900001888"
        assert page.context["profile"]["note"] == "内部备注禁止送评"
        assert page.context["profile"]["skills"] == skills
    with factory() as db:
        old, new = [db.get(Evaluation, result["evaluation"]["evaluation_id"]) for result in results]
        assert old.is_stale and not new.is_stale
        for record in (old.application, new.application):
            data = matching_input(record)
            assert data["candidate"]["name"] == "林小宇"
            assert "内部备注禁止送评" not in str(data)
        assert "原岗维护数据校验脚本" not in str(matching_input(new.application))
    save_form(env, second, experience="复核后更正的库存项目")
    post(client, headers, f"/api/applications/{second.id}/evaluate")
    post(client, headers, url + "/delete", confirm="DELETE")
    assert not any(path.exists() for path in files)
    with factory() as db:
        for model in (Candidate, Application, ApplicationSource, CandidateSource, Evaluation, EvaluationAttempt,
                      ImportTask, ImportFile, ResumeParseRun):
            assert db.scalar(select(model)) is None
        audit = db.scalars(select(AuditLog).filter_by(action="application.resume_revised")).one()
        assert audit.purged_at and not (audit.before_data or audit.after_data or audit.details)
        events = str(db.execute(select(AuditLog.before_data, AuditLog.after_data, AuditLog.details)).all())
        for value in (PROJECT, "林小宇", "13900001888", "内部备注禁止送评", "复核后更正的库存项目"):
            assert value not in events


def test_new_resume_cannot_migrate_legacy_facts_from_another_job(env):
    client, headers, factory = env
    with factory() as db:
        old, _ = legacy_record(db, missing_facts=True)
        original = deepcopy(old.candidate.structured_data)
        identity = "\n".join(old.source.raw_resume.splitlines()[:3])
    with factory.begin() as db:
        job, _, _ = get_or_create_job_version(db, {
            "platform": "test", "source_job_id": "stock", "title": "库存研发", "jd_raw": "Java",
        })
    task, version = upload(client, headers, identity + "\n技能：Java\n项目：仅用于库存岗", job.id)
    result = post(client, headers, f"/api/import/tasks/{task}/confirm", version=version, start_evaluation=True)
    with factory() as db:
        new = db.get(Application, result["application_id"])
        assert new.candidate.structured_data == original
        assert new.evaluations[-1].input_snapshot["candidate"]["skills"] == ["Java"]
    save_form(env, new, skills="Java；SQL", note="只更正本次技能")
    with factory() as db:
        profile = matching_input(db.get(Application, old.id))
        assert "仅用于库存岗" not in str(profile) and profile["candidate"]["skills"] == ["Rust"]


@pytest.mark.parametrize("edit_first", [True, False])
def test_edit_legacy_application_without_preview_keeps_other_job(env, edit_first):
    client, headers, factory = env
    # 两份原件的前 500 字完全相同，摘要不能代替来源关联。
    shared = "姓名：程果\n手机号：13900009991\n邮箱：fruit@example.test\n" + "相同的教育背景。" * 70
    with factory.begin() as db:
        job, _, _ = get_or_create_job_version(db, {
            "platform": "test", "source_job_id": "first", "title": "数据处理", "jd_raw": "Python",
        })
    task, version = upload(client, headers, shared + "\n技能：Python", job.id)
    original = post(client, headers, f"/api/import/tasks/{task}/confirm", version=version, start_evaluation=True)
    with factory() as db:
        first = db.get(Application, original["application_id"])
    task, version = upload(client, headers, shared + "\n技能：Java")
    result = post(client, headers, f"/api/import/tasks/{task}/confirm", version=version)
    with factory.begin() as db:
        other = db.get(Application, result["application_id"])
        other.extra_data = None
        db.get(ImportTask, task).preview_json = None
    save_form(env, first if edit_first else other, skills="SQL", experience=PROJECT)
    with factory() as db:
        previous = db.get(Evaluation, original["evaluation"]["evaluation_id"])
        assert previous.is_stale == edit_first
        a, b = [matching_input(db.get(Application, record.id))["candidate"] for record in (first, other)]
        assert a["skills"] == (["SQL"] if edit_first else ["Python"])
        assert b["skills"] == (["Java"] if edit_first else ["SQL"])
        assert PROJECT not in str(b if edit_first else a)


def test_legacy_same_job_keeps_manual_clear_after_last_import(env):
    client, headers, factory = env
    with factory() as db:
        first = application(db)
        identity = "\n".join(first.source.raw_resume.splitlines()[:3])
    task, version = upload(client, headers, identity + "\n技能：Java\n项目：最新项目", first.job_id)
    post(client, headers, f"/api/import/tasks/{task}/confirm", version=version)
    with factory.begin() as db:
        # 还原旧版仅写主档和审计的人工清空操作。
        record = db.get(Application, first.id)
        record.extra_data = None
        before = record.candidate.structured_data
        after = {**before, "candidate": {**before["candidate"], "skills": []}, "manual_fields": ["skills"]}
        record.candidate.structured_data = after
        db.add(AuditLog(entity_type="candidate", entity_id=first.candidate_id, actor="HR",
                        action="candidate.supplemented", before_data=before, after_data=after))
    with factory() as db:
        facts = matching_input(db.get(Application, first.id))["candidate"]
        assert facts["skills"] == [] and "最新项目" in str(facts["project_experience"])


@pytest.mark.parametrize("manual", [True, False])
@pytest.mark.parametrize("prefix", ["", "前期沟通。" * 400], ids=["short", "long"])
def test_preview_discloses_same_job_chat_used_for_attendance(env, manual, prefix):
    client, headers, factory = env
    path = upload_resume(client, headers, recruitment_type="internship", job_title="研发", jd_text="Python；每周至少4天")
    post(client, headers, path + "/parse")
    result = post(client, headers, path + "/confirm", version=1)
    with factory.begin() as db:
        first = db.get(Application, result["application_id"])
        first.source.raw_chat = [{"role": "candidate", "content": prefix + "每周2天"}]
        identity = "\n".join(first.source.raw_resume.splitlines()[:3])
    if manual:
        save_form(env, first, chat_summary=prefix + "HR已核实：每周3天")
    raw = identity + "\n技能：Python\n意向：每周5天"
    other, _ = upload(client, headers, raw)
    assert not client.get(f"/api/import/tasks/{other}").json().get("prior_chat")
    task, version = upload(client, headers, raw, first.job_id)
    path = f"/api/import/tasks/{task}"
    chat = "HR已核实：每周3天" if manual else "每周2天"
    assert client.get(path).json()["prior_chat"] == prefix + chat
    result = post(client, headers, path + "/confirm", version=version, start_evaluation=True)
    with factory() as db:
        latest = db.get(Evaluation, result["evaluation"]["evaluation_id"])
        assert latest.scores[-1]["eligibility"]["每周出勤"]["evidence"] == chat
        assert "每周5天" in latest.input_snapshot["source_documents"][0]["text"]
    task, version = upload(client, headers, raw, first.job_id)
    path = f"/api/import/tasks/{task}"
    save_form(env, first, chat_summary=prefix + "改为每周4天")
    assert client.get(path).json()["duplicate_changed"]
    response = client.post(path + "/confirm", headers=headers, data={"version": version})
    assert response.status_code == 422 and "沟通" in response.text
    assert post(client, headers, path + "/supplement", version=version, skills="SQL")["review_required"]


def test_cleared_chat_is_absent_from_preview_and_scoring(env):
    client, headers, factory = env
    with factory() as db:
        record = application(db)
        record.source.raw_chat = [{"role": "candidate", "content": "每周只能到岗2天"}]
        raw = record.source.raw_resume
        db.commit()
    save_form(env, record, chat_summary="HR已核实：每周3天")
    save_form(env, record, chat_summary="")
    assert not client.get(f"/candidates/{record.candidate_id}").context["profile"]["chat_summary"]
    task, _ = upload(client, headers, raw, record.job_id)
    assert not client.get(f"/api/import/tasks/{task}").json().get("prior_chat")
    with factory() as db:
        app = db.get(Application, record.id)
        data = matching_input(app)
        assert not data["chat"]["messages"] and not data["chat"]["summary"]
        assert f"application:{app.id}:chat" not in data["evidence_catalog"]
        assert app.source.raw_chat[0]["content"] == "每周只能到岗2天"


@pytest.mark.parametrize("edits,paired", [
    (["SQL"], False), (["SQL"], True), (["SQL", "Rust"], True), (["SQL", ""], True),
])
def test_upgrade_recovers_only_edits_with_job_evidence(env, edits, paired):
    client, headers, factory = env
    results, _, _ = import_two_resumes(client, headers)
    with factory.begin() as db:
        first, second = [db.get(Application, r["application_id"]) for r in results]
        second.extra_data = {}
        # 旧版把技能存在共用主档。只有同次修改了沟通才另有投递级审计。
        for revision, value in enumerate(edits, 2):
            before = first.candidate.structured_data
            after = {**before, "revision": revision, "manual_fields": ["skills"],
                     "candidate": {**before["candidate"], "skills": [value] if value else []}}
            first.candidate.structured_data = after
            if paired:
                second.extra_data = {"manual_chat": f"第{revision}轮面试"}
                db.add(AuditLog(actor="HR", action="application.chat_revised", entity_type="application",
                                entity_id=second.id, after_data={**second.extra_data, "revision": revision}))
                db.add(AuditLog(actor="HR", action="application.parsed", entity_type="application", entity_id=first.id))
            db.add(AuditLog(actor="HR", action="candidate.supplemented", entity_type="candidate",
                            entity_id=first.candidate_id, before_data=before, after_data=after,
                            details={"revision": revision}))
        # 整秒旧库中，不能用微秒或相邻审计编号判断修改先后和归属。
        db.flush()
        for table in ("candidates", "applications", "candidate_sources", "audit_logs"):
            db.connection().exec_driver_sql(f"UPDATE {table} SET created_at='2026-01-01 00:00:00'")
        db.connection().exec_driver_sql("DELETE FROM app_schema_versions WHERE version=14")
        engine = db.get_bind()
    init_db(engine)
    init_db(engine)
    for record, expected in [(first, ["Python"]), (second, after["candidate"]["skills"] if paired else ["Spring Boot"])]:
        page = client.get(f"/candidates/{record.candidate_id}?application_id={record.id}")
        assert page.context["profile"]["skills"] == expected
        assert ("未记录所属岗位" in page.text) == (not paired)
        if not paired:
            assert page.context["profile"]["unassigned"] == {"skills": ["SQL"]}
        with factory() as db:
            data = matching_input(db.get(Application, record.id))
            assert data["candidate"]["skills"] == expected
            assert (PROJECT in str(data)) == (record is second)
            assert ("SQL" in str(data)) == ("SQL" in expected)
    if not paired:
        save_form(env, second, note="仅修改备注")
        assert 'name="keep_current_resume"' in client.get(results[1]["candidate_url"]).text
        evaluation = post(client, headers, f"/api/applications/{second.id}/evaluate")
        save_form(env, second, keep_current_resume="on")
        assert "未记录所属岗位" not in client.get(results[1]["candidate_url"]).text
        assert "未记录所属岗位" in client.get(results[0]["candidate_url"]).text
        with factory() as db:
            assert not db.get(Evaluation, evaluation["evaluation_id"]).is_stale
            assert matching_input(db.get(Application, second.id))["candidate"]["skills"] == ["Spring Boot"]
    save_form(env, second, skills="Java；SQL")
    assert "未记录所属岗位" not in client.get(results[1]["candidate_url"]).text
    with factory() as db:
        assert matching_input(db.get(Application, first.id))["candidate"]["skills"] == ["Python"]
        assert matching_input(db.get(Application, second.id))["candidate"]["skills"] == ["Java", "SQL"]


@pytest.mark.parametrize("version", [13, 14])
def test_upgrade_applies_only_additions_to_the_selected_resume(env, version):
    client, headers, factory = env
    results, _, _ = import_two_resumes(client, headers)
    with factory.begin() as db:
        a, b = [db.get(Application, r["application_id"]) for r in results]
        for app in (a, b):
            db.get(ImportTask, app.source.raw_payload["import_task_id"]).summary_json = {}
        # 旧版乙岗表单预填的是甲岗。HR 只追加 SQL 和对账经历，同时修改乙岗沟通。
        before = deepcopy(a.candidate.structured_data)
        before["candidate"]["project_experience"] = [{"description": "甲岗采集", "evidence": "甲岗采集"}] * 2
        after = deepcopy(before)
        after["revision"] += 1
        facts = after["candidate"]
        facts["skills"].append("SQL")
        # 旧分项编辑把甲岗证据留在了改写后的描述旁边。
        facts["project_experience"][0] = {"description": "乙岗核对", "evidence": "甲岗采集"}
        facts["project_experience"].append({"description": "乙岗追加对账"})
        a.candidate.structured_data = after
        db.add(AuditLog(actor="HR", action="candidate.supplemented", entity_type="candidate",
                        entity_id=a.candidate_id, before_data=before, after_data=after))
        db.add(AuditLog(actor="HR", action="application.chat_revised", entity_type="application",
                        entity_id=b.id, after_data={"revision": after["revision"]}))
        if version == 13:
            b.extra_data = {}
        else:
            # 已运行过 v14 的库保留错误快照，后来又在乙岗人工追加了一项。
            a.extra_data = {"confirmed_resume": before}
            stored = deepcopy(b.extra_data)
            for key in ("skills", "project_experience"):
                stored["confirmed_resume"]["candidate"][key] = facts[key]
            b.extra_data = stored
        db.connection().exec_driver_sql("DELETE FROM app_schema_versions WHERE version > ?", (version,))
        engine = db.get_bind()
    if version == 14:
        save_form(env, b, skills="Python；SQL；Git")
    init_db(engine)
    init_db(engine)
    result = post(client, headers, f"/api/applications/{b.id}/evaluate")
    with factory() as db:
        snapshot = db.get(Evaluation, result["evaluation_id"]).input_snapshot
        assert snapshot["candidate"]["skills"] == ["Spring Boot", "SQL"] + (["Git"] if version == 14 else [])
        projects = snapshot["candidate"]["project_experience"]
        assert [p["description"] for p in projects] == [PROJECT, "乙岗核对", "乙岗追加对账"]
        assert projects[1]["evidence"] == "乙岗核对"
        assert "甲岗采集" not in str(snapshot["evidence_catalog"])
        assert matching_input(db.get(Application, a.id))["candidate"]["skills"] == ["Python"]
