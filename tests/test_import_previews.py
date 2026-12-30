"""导入预览、入库和资料修订必须对同一份简历给出一致的结果。"""
from copy import deepcopy

import pytest
from sqlalchemy import select

from app.models import Application, Candidate, ImportTask
from tests.test_demo_contracts import env, post


def preview(env, *, name="郑理", phone="13900000123", email="zheng@example.test", job_id=None):
    client, headers, _ = env
    data = {"job_id": job_id} if job_id else {"job_title": "运营实习生", "recruitment_type": "internship"}
    text = f"姓名：{name}\n手机：{phone}\n邮箱：{email}\n项目：负责整理活动报名资料"
    response = client.post("/api/import/files", headers=headers, data=data, files={"files": ("resume.txt", text.encode())})
    url = f"/api/import/tasks/{response.json()['task']['id']}"
    return url, post(client, headers, url + "/parse")["task"]


@pytest.mark.parametrize("suffix", ["；", "，", ";", ",", "."])
def test_invalid_email_cannot_pass_supplement_confirm_or_profile(env, suffix):
    client, headers, factory = env
    url, task = preview(env, email="")
    valid = "zheng+cv@jobs.example.test"
    invalid = valid + suffix
    response = client.post(url + "/supplement", headers=headers, data={"version": 1, "email": invalid, "skills": "Excel"})
    assert response.status_code in (409, 422) and "邮箱" in response.text
    assert client.get(url).json()["preview"] == task["preview"]
    # 旧版已保存的不合规邮箱也不能绕过确认接口。
    with factory.begin() as db:
        stored = db.get(ImportTask, task["id"])
        stale = deepcopy(stored.preview_json)
        stale["candidate"]["email"] = invalid
        stored.preview_json = stale
    rejected = client.post(url + "/confirm", headers=headers, data={"version": 1})
    assert rejected.status_code == 422 and "邮箱" in rejected.text
    with factory() as db:
        assert db.scalar(select(Candidate.id)) is None
    post(client, headers, url + "/supplement", version=1, email=valid, skills="Excel")
    result = post(client, headers, url + "/confirm", version=2)
    candidate = f"/api/candidates/{result['candidate_id']}"
    response = client.post(candidate + "/supplement", headers=headers, data={"version": 2, "email": invalid})
    assert response.status_code in (409, 422) and "邮箱" in response.text
    post(client, headers, candidate + "/supplement", version=2, note="记录电话回访")
    assert client.get(candidate).json()["email"] == valid


@pytest.mark.parametrize("version,source,old_email", [
    ("local-rule-2.6", "alice|cv@example.test", "cv@example.test"),
    ("local-rule-2.7", "alice| cv@example.test", "cv@example.test"),
    ("local-rule-2.7", "无\n项目维护人邮箱：\nother@example.test", "other@example.test"),
    ("local-rule-2.8", "无\n联系人（非本人）：maintainer@example.test", "maintainer@example.test"),
])
def test_old_automatic_email_must_be_checked_before_confirmation(env, version, source, old_email):
    client, headers, factory = env
    url, task = preview(env, email=source)
    with factory.begin() as db:
        row = db.get(ImportTask, task["id"])
        old = deepcopy(row.preview_json)
        old["parser_version"] = version
        old["candidate"]["email"] = old_email
        row.preview_json = old
    saved = post(client, headers, url + "/supplement", version=1, skills="Excel")["task"]
    assert any("邮箱" in warning and "重新解析" in warning for warning in saved["warnings"])
    blocked = client.post(url + "/confirm", headers=headers, data={"version": 2})
    assert blocked.status_code == 422 and "邮箱" in blocked.text
    with factory() as db:
        assert db.scalar(select(Candidate.id)) is None and db.scalar(select(Application.id)) is None
    post(client, headers, url + "/supplement", version=2, email="alice|cv@example.test")
    result = post(client, headers, url + "/confirm", version=3)
    with factory() as db:
        assert db.get(Candidate, result["candidate_id"]).email == "alice|cv@example.test"
        assert db.get(ImportTask, task["id"]).preview_json["candidate"]["skills"] == ["Excel"]


@pytest.mark.parametrize("version", ["local-rule-2.6", "local-rule-2.7", "local-rule-2.8"])
def test_unchanged_automatic_email_does_not_require_reparsing(env, version):
    client, headers, factory = env
    url, task = preview(env)
    with factory.begin() as db:
        row = db.get(ImportTask, task["id"])
        row.preview_json = {**row.preview_json, "parser_version": version}
    post(client, headers, url + "/confirm", version=1)


@pytest.mark.parametrize("identity, correction, repeat", [
    ({"phone": "13900000124"}, {"name": "郑安"}, {"name": "郑理"}),
    ({"name": "郑安"}, {"phone": "13900000124"}, {"phone": "13900000123"}),
])
def test_weak_match_is_visible_and_rechecked_on_correction(env, identity, correction, repeat, monkeypatch):
    client, headers, _ = env
    first, _ = preview(env)
    original = post(client, headers, first + "/confirm", version=1)
    url, task = preview(env, **identity, email="second@example.test")
    assert "核对身份" in task["duplicate"]["label"] and "candidate_id" not in task["duplicate"]
    assert client.get("/api/import/tasks").json()[0]["duplicate"] == task["duplicate"]
    second = post(client, headers, url + "/confirm", version=1)
    assert second["candidate_id"] != original["candidate_id"]
    path = f"/api/candidates/{second['candidate_id']}"
    assert client.get(path).json()["dedup_status"] == "needs_review"
    conflict = client.post(path + "/profile", headers=headers, data={"version": 1, "name": "郑理", "phone": "13900000123"})
    assert conflict.status_code == 409
    post(client, headers, path + "/profile", version=1, **correction)
    corrected = client.get(path).json()
    assert corrected["dedup_status"] == "confirmed"
    for key in ("quality", "human_summary"):
        warnings = corrected["structured_data"][key]["warnings"]
        assert warnings and "核对身份" not in str(warnings)
    assert "待确认重复信息" not in client.get(second["candidate_url"]).text
    monkeypatch.setattr("app.services.candidates.WEAK_MATCH_WARNING", "请核对身份（旧提示）")
    post(client, headers, path + "/profile", version=2, **repeat)
    for person in (original, second):
        data = client.get(f"/api/candidates/{person['candidate_id']}").json()
        assert data["dedup_status"] == "needs_review" and data["structured_data"]["dedup_reason"] == "weak"
        assert "请核对身份（旧提示）" in client.get(person["candidate_url"]).text
    # 更正另一份档案后，即使提示文案已变化，也须清除旧的核对标记。
    monkeypatch.setattr("app.services.candidates.WEAK_MATCH_WARNING", "请核实当前身份")
    post(client, headers, f"/api/candidates/{original['candidate_id']}/profile", version=1, **correction)
    assert client.get(path).json()["dedup_status"] == "confirmed"
    assert "核对身份" not in client.get(second["candidate_url"]).text


def test_weak_match_does_not_replace_unparsed_resume(env):
    client, headers, factory = env
    first, _ = preview(env)
    record = post(client, headers, first + "/confirm", version=1)
    with factory.begin() as db:
        db.get(Candidate, record["candidate_id"]).structured_data = {}
    other, _ = preview(env, phone="13900000124")
    post(client, headers, other + "/confirm", version=1)
    parsed = post(client, headers, f"/api/applications/{record['application_id']}/parse")
    assert parsed["structured"]["candidate"]["name"] == "郑理"


@pytest.mark.parametrize("without_summary", [False, True])
def test_legacy_preview_recovers_missing_skills_on_confirmation(env, without_summary):
    client, headers, factory = env
    url, task = preview(env)
    saved = post(client, headers, url + "/supplement", version=1, email="new@example.test")["task"]
    # 模拟旧版只改邮箱就把缺失列表清空的存量预览。
    data, summary = saved["preview"], saved["summary"]
    for part in (data["quality"], data["human_summary"], summary, summary["human_summary"]):
        part["missing_fields"] = []
    if without_summary:
        data.pop("human_summary")
    with factory.begin() as db:
        row = db.get(ImportTask, task["id"])
        row.preview_json, row.summary_json = data, summary
    post(client, headers, url + "/confirm", version=2)
    after = client.get(url).json()
    assert after["missing_fields"] == after["summary"]["human_summary"]["missing_fields"] == ["candidate.skills"]
    with factory() as db:
        row = db.get(ImportTask, task["id"])
        assert row.preview_json["quality"]["missing_fields"] == row.summary_json["missing_fields"] == after["missing_fields"]


def test_missing_skills_follow_current_preview_and_resume_only(env):
    client, headers, _ = env
    url, task = preview(env)
    missing = ["candidate.skills"]
    assert task["missing_fields"] == missing
    for version, edits, expected in [(1, {"email": "zheng+cv@example.test"}, missing),
                                     (2, {"skills": "Excel；Word"}, []), (3, {"skills": ""}, missing)]:
        saved = post(client, headers, url + "/supplement", version=version, **edits)["task"]
        for item in (saved, client.get(url).json()):
            assert item["missing_fields"] == item["preview"]["quality"]["missing_fields"] == expected
            assert item["summary"]["human_summary"]["missing_fields"] == expected
    assert post(client, headers, url + "/parse")["task"]["missing_fields"] == missing
    first = post(client, headers, url + "/confirm", version=5)
    another, _ = preview(env, email="zheng+cv@example.test")
    second = post(client, headers, another + "/confirm", version=1)
    path = f"/api/candidates/{first['candidate_id']}"
    version = 5
    for record, other in [(first, second), (second, first)]:
        for edits, expected in [({"note": "已联系"}, missing), ({"skills": "Excel；Word"}, []), ({"skills": ""}, missing)]:
            aid = record["application_id"]
            version = post(client, headers, path + "/supplement", application_id=aid, version=version, **edits)["revision"]
            data = client.get(path, params={"application_id": aid}).json()["structured_data"]
            assert data["quality"]["missing_fields"] == data["human_summary"]["missing_fields"] == expected
            assert client.get(record["candidate_url"]).context["profile"]["missing_fields"] == (["技能"] if expected else [])
            assert client.get(other["candidate_url"]).context["profile"]["missing_fields"] == ["技能"]


@pytest.mark.parametrize("legacy_edit", [False, True])
def test_missing_fields_read_current_contacts_and_legacy_skills_without_writing_back(env, legacy_edit):
    client, headers, factory = env
    url, _ = preview(env)
    result = post(client, headers, url + "/confirm", version=1)
    cid = result["candidate_id"]
    stored = {"candidate": {"skills": ["Rust"]}, "quality": {"missing_fields": ["candidate.skills", "job.title"]}}
    if legacy_edit:
        stored.update(candidate={"skills": []}, manual_supplement={"fields": ["skills"]},
                      human_summary={"skills": ["Rust"]})
    with factory.begin() as db:
        db.get(Candidate, cid).structured_data = stored
    profile = client.get(result["candidate_url"]).context["profile"]
    assert profile["skills"] == ["Rust"] and profile["missing_fields"] == ["岗位名称"]
    data = client.get(f"/api/candidates/{cid}").json()["structured_data"]
    assert data["candidate"]["skills"] == ["Rust"]
    assert data["quality"]["missing_fields"] == ["job.title"]
    with factory() as db:
        assert db.get(Candidate, cid).structured_data == stored


def test_duplicate_shows_original_application_and_never_reopens_it(env):
    client, headers, factory = env
    first, _ = preview(env)
    original = post(client, headers, first + "/confirm", version=1)
    assert "新建" in original["message"]
    aid = original["application_id"]
    with factory() as db:
        job = db.get(Application, aid).job_id
    again, initial = preview(env, job_id=job)
    assert initial["duplicate"]["application_id"] == aid
    post(client, headers, f"/api/applications/{aid}/decision", manual=True, status="rejected", reason="实习时间不合适")
    current = client.get(again).json()
    assert current["duplicate_changed"] and current["duplicate"]["application_status"] == "rejected"
    assert client.post(again + "/confirm", headers=headers, data={"version": 1}).status_code == 422
    checked = post(client, headers, again + "/parse")["task"]
    assert checked["duplicate"] == current["duplicate"]
    assert f"同岗投递 #{aid} · 已淘汰，只追加简历" in client.get("/import").text
    result = post(client, headers, again + "/confirm", version=2)
    assert "追加" in result["message"] and result["application_id"] == aid
    assert result["message"] in client.get(result["candidate_url"] + f"&import_task_id={checked['id']}").text
    assert post(client, headers, again + "/confirm", version=2)["message"] == result["message"]
    with factory() as db:
        record = db.get(Application, aid)
        assert record.status.value == "rejected" and "实习时间不合适" in record.decision_reason
        assert len(record.source_links) == 2
    other, different = preview(env)
    assert "application_id" not in different["duplicate"]
    created = post(client, headers, other + "/confirm", version=1)
    assert created["application_id"] != aid and created["candidate_id"] == original["candidate_id"]
    assert "新建投递" in created["message"] and "复用" in created["message"]
    assert result["message"] not in client.get(created["candidate_url"] + f"&import_task_id={checked['id']}").text


def test_second_import_in_one_batch_rechecks_new_application_for_existing_candidate(env):
    client, headers, _ = env
    first, _ = preview(env)
    post(client, headers, first + "/confirm", version=1)
    text = "姓名：郑理\n手机：13900000123\n邮箱：zheng@example.test"
    files = [("files", (name, text.encode())) for name in ("first.txt", "second.txt")]
    batch = client.post("/api/import/files", headers=headers, files=files,
                        data={"job_title": "新岗位", "recruitment_type": "autumn"}).json()
    one, two = [f"/api/import/tasks/{item['id']}" for item in batch["tasks"]]
    for path in (one, two):
        task = post(client, headers, path + "/parse")["task"]
        assert task["duplicate"]["candidate_id"] and "application_id" not in task["duplicate"]
    created = post(client, headers, one + "/confirm", version=1)
    current = client.get(two).json()
    assert current["duplicate_changed"] and current["duplicate"]["application_id"] == created["application_id"]
    assert client.post(two + "/confirm", headers=headers, data={"version": 1}).status_code == 422
    post(client, headers, two + "/parse")
    result = post(client, headers, two + "/confirm", version=2)
    assert "追加" in result["message"] and result["application_id"] == created["application_id"]
