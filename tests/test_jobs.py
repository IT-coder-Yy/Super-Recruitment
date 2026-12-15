"""在空库建岗、沿用 JD 和更新历史，不回退已有投递。"""
from concurrent.futures import ThreadPoolExecutor
import re

from sqlalchemy import func, select

from app.models import Application, ApplicationStatus, AuditLog, Evaluation, Job, JobVersion
from app.services.workflow import get_or_create_job_version
from tests.test_account_isolation import secure_env
from tests.test_demo_contracts import application, env, post


FIELDS = {"title": "后端开发实习生", "recruitment_type": "internship", "owner": "李老师",
          "department": "研发部", "jd_raw": "熟悉 Python\n参与接口联调"}


def revision(client, job_id):
    page = client.get(f"/jobs?job_id={job_id}")
    assert page.status_code == 200
    return re.search(r'name="revision" value="([^"]+)"', page.text)[1]


def test_batch_detects_job_changes_after_first_confirmation(env):
    client, headers, factory = env
    files = [("files", (f"{i}.txt", f"姓名：虚构{i}\n手机：1381111000{i}\n邮箱：cv{i}@example.test".encode()))
             for i in range(2)]
    result = client.post("/api/import/files", headers=headers, files=files,
                         data=dict(job_title="研发实习生", recruitment_type="internship", jd_text="熟悉 SQL"))
    paths = [f"/api/import/tasks/{task['id']}" for task in result.json()["tasks"]]
    for path in paths:
        post(client, headers, path + "/parse")
    post(client, headers, paths[0] + "/confirm", version=1)
    with factory() as session:
        job_id = session.scalar(select(Job.id))
    post(client, headers, f"/api/jobs/{job_id}", **FIELDS, revision=revision(client, job_id))
    assert client.post(paths[1] + "/confirm", headers=headers, data={"version": 1}).status_code == 422
    updated = post(client, headers, paths[1] + "/parse")["task"]
    assert updated["job_title"] == FIELDS["title"] and updated["preview"]["job"]["raw_jd"] == FIELDS["jd_raw"]
    post(client, headers, paths[1] + "/confirm", version=2)
    with factory() as session:
        assert list(session.scalars(select(Application.job_id))) == [job_id, job_id]


def test_empty_account_can_create_job_without_duplicate_or_cross_account_access(secure_env):
    admin, hr, admin_headers, headers, factory, (_, owner_id) = secure_env
    page = hr.get("/jobs")
    assert "新建岗位" in page.text
    key = re.search(r'name="request_key" value="([^"]+)"', page.text)[1]
    fields = {**FIELDS, "request_key": key}
    assert hr.post("/api/jobs", data=fields).status_code == 403
    for invalid in ({"title": " "}, {"jd_raw": " "}, {"recruitment_type": "all"}):
        assert hr.post("/api/jobs", data={**fields, **invalid}, headers=headers).status_code == 422
    with ThreadPoolExecutor(2) as pool:
        created, repeated = pool.map(lambda _: post(hr, headers, "/api/jobs", **fields), range(2))
    job_id = created["job_id"]
    assert repeated["job_id"] == job_id
    assert hr.post("/api/jobs", headers=headers, data={**fields, "title": "重放"}).status_code == 409
    page = hr.get(created["redirect"]).text
    assert FIELDS["jd_raw"] in page and FIELDS["department"] in page
    assert f"/import?job_id={job_id}&amp;recruitment_type=internship" in page
    assert "暂无投递" in page
    assert FIELDS["title"] not in admin.get("/jobs").text
    assert admin.get(f"/jobs?job_id={job_id}").status_code == 403
    assert admin.post(f"/api/jobs/{job_id}", data=fields, headers=admin_headers).status_code == 403
    assert FIELDS["title"] not in hr.get("/jobs?recruitment_type=autumn").text
    assert FIELDS["title"] in hr.get("/jobs?recruitment_type=internship").text
    with factory() as session:
        assert session.scalar(select(func.count(Job.id))) == session.scalar(select(func.count(JobVersion.id))) == 1
        assert session.get(Job, job_id).owner_user_id == owner_id
        assert session.scalar(select(AuditLog.actor).where(AuditLog.action == "job.created")) == f"{owner_id}:owner-b"


def test_concurrent_rename_keeps_one_jd_and_flags_scores_for_review(env):
    client, headers, factory = env
    with factory() as session:
        record = application(session)
        job_id = record.job_id
        fields = {"jd_raw": record.job_version.jd_raw, "recruitment_type": "autumn"}
    evaluation = post(client, headers, f"/api/applications/{record.id}/evaluate")["evaluation_id"]
    fields["revision"] = revision(client, job_id)

    def rename(title):
        return client.post(f"/api/jobs/{job_id}", headers=headers, data={**fields, "title": title}).status_code

    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(rename, ["研发工程师", "软件工程师"])) == [200, 409]
    with factory() as session:
        assert len(session.get(Job, job_id).versions) == 1
        assert session.get(Evaluation, evaluation).is_stale


def test_update_and_restore_jd_keep_evidence_stage_and_current_version(env):
    client, headers, factory = env
    with factory() as session:
        record = application(session, ApplicationStatus.INTERVIEW_PENDING)
        job_id, old_id = record.job_id, record.job_version_id
        fields = {"title": record.job.title, "jd_raw": record.job_version.jd_raw, "recruitment_type": "autumn"}
    path = f"/api/jobs/{job_id}"
    evaluate = f"/api/applications/{record.id}/evaluate"
    first = post(client, headers, evaluate)["evaluation_id"]
    original = revision(client, job_id)
    assert client.post(path, data={**FIELDS, "revision": original}, headers=headers).status_code == 409
    fields["owner"] = "新负责人"
    post(client, headers, path, revision=original, **fields)
    assert client.post(path, data={**fields, "revision": original}, headers=headers).status_code == 409
    with factory() as session:
        assert not session.get(Evaluation, first).is_stale
    new = post(client, headers, path, revision=revision(client, job_id), **{**fields, "jd_raw": "熟悉 Go 和 SQL"})
    second = post(client, headers, evaluate)["evaluation_id"]
    page = client.get(new["redirect"]).text
    assert "历史 JD" in page and fields["jd_raw"] in page and "查看投递（1）" in page
    assert f"/candidates?job_id={job_id}&amp;recruitment_type=autumn" in page
    assert post(client, headers, path, revision=revision(client, job_id), **fields)["job_version_id"] == old_id
    with factory() as session:
        versions = session.get(Job, job_id).versions
        assert [(v.id, v.is_current) for v in versions] == [(old_id, True), (new["job_version_id"], False)]
        assert session.get(Application, record.id).status == ApplicationStatus.INTERVIEW_PENDING
        for evaluation_id, version_id in ((first, old_id), (second, new["job_version_id"])):
            result = session.get(Evaluation, evaluation_id)
            assert result.is_stale and result.job_version_id == version_id
            assert result.input_snapshot["input_version"]["job_version_id"] == version_id
        latest = session.scalar(select(AuditLog).where(AuditLog.action == "job.updated").order_by(AuditLog.id.desc()))
        assert latest.before_data["job_version_id"] == new["job_version_id"]
        assert latest.after_data["job_version_id"] == old_id
        session.get(Application, record.id).candidate.archived = True
        session.commit()
    page = client.get(new["redirect"]).text
    assert "查看已归档投递（1）" in page and "招聘类型已锁定" in page


def test_job_service_invalidates_scores_on_rename_but_does_not_restore_jd_on_import(env):
    client, headers, factory = env
    with factory() as session:
        record = application(session)
        fields = {"platform": record.job.platform, "source_job_id": record.job.source_job_id,
                  "title": "新岗位名", "jd_raw": record.job_version.jd_raw}
    eid = post(client, headers, f"/api/applications/{record.id}/evaluate")["evaluation_id"]
    with factory() as session:
        _, old, _ = get_or_create_job_version(session, fields)
        assert session.get(Evaluation, eid).is_stale
        _, current, _ = get_or_create_job_version(session, {**fields, "jd_raw": "新职责"})
        get_or_create_job_version(session, fields)
        assert current.is_current and not old.is_current
