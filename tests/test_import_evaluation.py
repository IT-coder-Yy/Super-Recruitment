"""导入确认、岗位要求校验和人工重评共用真实数据库事务。"""
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from unittest.mock import Mock

import httpx
import pytest
from sqlalchemy import select

from app.models import Application, Evaluation, EvaluationAttempt
from tests.test_demo_contracts import env, post
from tests.test_hr_flow import upload
from tests.test_jobs import revision


def _preview(client, headers, jd="Python"):
    path = upload(client, headers, recruitment_type="internship", job_title="数据处理实习生", jd_text=jd)
    result = post(client, headers, path + "/parse")
    return path, {"version": result["task"]["preview"]["revision"], "start_evaluation": True}


def _set_jd(client, headers, job_id, jd):
    post(client, headers, f"/api/jobs/{job_id}", revision=revision(client, job_id),
         title="数据处理实习生", recruitment_type="internship", owner="HR", jd_raw=jd)


def test_two_tabs_share_one_attempt_and_manual_retry_keeps_history(env, monkeypatch):
    client, headers, factory = env
    path, fields = _preview(client, headers)
    arrived, release = Event(), Event()
    calls = []
    send = httpx.post

    def delayed(*args, **kwargs):
        calls.append(1)
        arrived.set()
        assert release.wait(15)
        return send(*args, **kwargs)

    monkeypatch.setattr(httpx, "post", delayed)
    with ThreadPoolExecutor(1) as pool:
        first = pool.submit(post, client, headers, path + "/confirm", **fields)
        try:
            assert arrived.wait(10)
            second = post(client, headers, path + "/confirm", **fields)
            aid = second["application_id"]
            attempt = second["evaluation_attempt"]
            assert attempt["status"] == "running" and "正在进行 AI 评估" in second["message"]
            assert client.get(path).json()["evaluation_attempt"] == attempt
            detail = client.get(second["candidate_url"]).text
            assert "已入库，正在进行 AI 评估" in detail and "运行 AI 评估" not in detail
            review = client.get(f"/evaluations?application_id={aid}").text
            assert "正在进行 AI 评估" in review and "直接人工初筛" not in review and "运行/重新评估" not in review
            assert "AI 评估中" in client.get("/candidates").text
            assert "正在进行 AI 评估" in client.get("/").text
            assert client.post(f"/api/applications/{aid}/evaluate", headers=headers).status_code == 409
            assert len(calls) == 1
        finally:
            release.set()
        result = first.result()["evaluation"]
    assert result["attempt_id"] == attempt["id"]
    repeated = post(client, headers, path + "/confirm", **fields)
    assert repeated["evaluation"] == result and len(calls) == 1
    with factory() as db:
        assert db.scalars(select(Application.id)).one() == aid
        assert db.scalars(select(EvaluationAttempt.id)).one() == attempt["id"]
    manual = post(client, headers, f"/api/applications/{aid}/evaluate")
    assert manual["attempt_id"] != attempt["id"] and len(calls) == 2
    assert post(client, headers, path + "/confirm", **fields)["evaluation_attempt"]["id"] == attempt["id"]
    with factory() as db:
        assert db.scalars(select(Evaluation.id).order_by(Evaluation.id)).all() == [
            result["evaluation_id"], manual["evaluation_id"]]


def test_plain_import_replay_does_not_start_a_new_evaluation(env):
    client, headers, factory = env
    path, fields = _preview(client, headers)
    first = post(client, headers, path + "/confirm", version=fields["version"])
    replay = post(client, headers, path + "/confirm", **fields)
    assert replay["application_id"] == first["application_id"] and replay["evaluation"] is None
    with factory() as db:
        assert db.scalar(select(EvaluationAttempt.id)) is None


def test_replaying_an_import_skipped_during_another_evaluation_never_starts_it_later(env, monkeypatch):
    client, headers, factory = env
    path, fields = _preview(client, headers)
    first = post(client, headers, path + "/confirm", version=fields["version"])
    aid = first["application_id"]
    with factory.begin() as db:
        job_id = db.get(Application, aid).job_id
        db.add(EvaluationAttempt(application_id=aid, input_snapshot={}, status="running"))
    another = upload(client, headers, job_id=job_id)
    task = post(client, headers, another + "/parse")["task"]
    fields["version"] = task["preview"]["revision"]
    monkeypatch.setattr(httpx, "post", lambda *a, **k: pytest.fail("重复确认不应该调用模型"))
    skipped = post(client, headers, another + "/confirm", **fields)
    assert skipped["application_id"] == aid and "手动重评" in skipped["evaluation_error"]
    with factory.begin() as db:
        db.scalars(select(EvaluationAttempt)).one().status = "failed"
    replay = post(client, headers, another + "/confirm", **fields)
    assert replay["evaluation_error"] == skipped["evaluation_error"] and replay["evaluation"] is None


@pytest.mark.parametrize(("jd", "hint"), [
    ("", "补充 JD"),
    ("岗位职责：\n任职要求：\n必备技能：", "补充 JD"),
    ("岗位要求\n工作内容", "补充 JD"),
    ("任职条件\n岗位描述", "补充 JD"),
    ("招聘要求、岗位描述", "补充 JD"),
    ("一、任职条件\n二、岗位描述", "补充 JD"),
    ("任职条件：无\n岗位描述：暂无", "补充 JD"),
    ("岗位职责\n任职资格要求", "补充 JD"),
    ("岗位要求：待定", "补充 JD"),
    ("每周实习 4 天", "补充 JD"),
    ("每周4天；需实习3个月", "补充 JD"),
    ("实习期不少于半年", "补充 JD"),
    ("熟悉 Python，每周实习 4 天", "出勤与技术要求请用分号或换行分开"),
    ("SQL；Python 每周实习 4 天", "出勤与技术要求请用分号或换行分开"),
    ("SQL；Go 每周实习 4 天", "出勤与技术要求请用分号或换行分开"),
    ("SQL；每周实习 4 天，使用 Rust", "出勤与技术要求请用分号或换行分开"),
    ("SQL；每周出勤 4 天，Python", "出勤与技术要求请用分号或换行分开"),
    ("SQL；Kotlin，每周4天", "出勤与技术要求请用分号或换行分开"),
    ("SQL；每周4天写 Shell 脚本", "出勤与技术要求请用分号或换行分开"),
    ("SQL；每周4天，能写项目启动脚本", "出勤与技术要求请用分号或换行分开"),
    ("SQL；每周4天，项目上线前需完成自动化脚本", "出勤与技术要求请用分号或换行分开"),
    ("SQL；每周4天，需使用办公软件", "出勤与技术要求请用分号或换行分开"),
    ("SQL；需实习3个月，有脚本开发经验", "出勤与技术要求请用分号或换行分开"),
    ("SQL；每周4天，需求分析", "出勤与技术要求请用分号或换行分开"),
    ("Python；每周4天，能独立完成日志分析", "出勤与技术要求请用分号或换行分开"),
    ("Python；每周4天负责需求分析", "出勤与技术要求请用分号或换行分开"),
    ("岗位：数据处理实习生，Python", "岗位标题与要求混写"),
])
def test_invalid_jd_does_not_call_model_and_can_be_corrected(env, monkeypatch, jd, hint):
    client, headers, factory = env
    path, fields = _preview(client, headers, jd)
    send = Mock(wraps=httpx.post)
    monkeypatch.setattr(httpx, "post", send)
    result = post(client, headers, path + "/confirm", **fields)
    send.assert_not_called()
    error = result["evaluation_error"]
    assert result["evaluation"] is None and hint in error and "数据处理实习生" in error
    assert "模型配置" not in error and hint in client.get(result["candidate_url"]).text
    aid = result["application_id"]
    url = f"/api/applications/{aid}/evaluate"
    response = client.post(url, headers=headers)
    send.assert_not_called()
    assert response.status_code == 422 and hint in response.json()["detail"]
    with factory() as db:
        assert db.scalar(select(Evaluation.id)) is None
        job_id = db.get(Application, aid).job_id
    _set_jd(client, headers, job_id, "熟悉 Python；每周实习 4 天")
    assert post(client, headers, url)["is_stale"] is False
    send.assert_called_once()


@pytest.mark.parametrize(("skill", "attendance"), [
    ("Python", "每周实习 4 天，可连续实习 3 个月，与 HR 协调 ASAP 到岗"),
    ("Kotlin", "每周4天，项目期内可到岗"),
    ("Shell", "项目启动前到岗，每周4天，9:00-18:00"),
    ("SQL", "每周4天，上午或下午均可"),
    ("SQL", "每周4天，上下午皆可，到岗日期面议"),
    ("负责出勤系统开发", "每周4天，仅下午到岗"),
    ("工作3年", "每周4天，要求稳定实习3个月以上"),
    ("SQL", "每周4天，法定假日除外"),
    ("SQL", "每周4天，寒暑假可全勤，需线下"),
    ("SQL", "每周4天；需实习3个月"),
    ("SQL", "任职资格要求：每周4天，项目期内可到岗"),
    ("Python", "每周4天，早九晚六"),
    ("Python", "每周4天，需线下办公"),
    ("Python", "每周4天，项目上线前需坐班，节假日除外"),
])
def test_attendance_can_contain_commas_after_a_separate_skill(env, skill, attendance):
    client, headers, factory = env
    path, fields = _preview(client, headers, f"{skill}；{attendance}")
    result = post(client, headers, path + "/confirm", **fields)
    assert not result["evaluation_error"]
    with factory() as db:
        scores = db.scalars(select(Evaluation)).one().scores
        assert scores[0]["jd_requirement"] == skill and scores[0]["weight"] == 1
        assert scores[-1]["jd_requirement"] == attendance
        assert scores[-1]["weight"] == 0 and scores[-1]["criteria"] == []


def test_split_work_and_past_experience_still_count(env):
    client, headers, factory = env
    requirements = ["能用办公软件", "能写项目启动脚本", "有3个月实习经历"]
    path, fields = _preview(client, headers, "；".join([*requirements, "需实习3个月"]))
    post(client, headers, path + "/confirm", **fields)
    with factory() as db:
        scores = db.scalars(select(Evaluation)).one().scores
        assert [s["jd_requirement"] for s in scores if s["weight"]] == requirements
        assert scores[-1]["jd_requirement"] == "需实习3个月"


@pytest.mark.parametrize(("error", "hint"), [
    (httpx.ConnectError("unavailable"), "模型连接失败"),
    (httpx.ReadTimeout("unavailable"), "模型请求超时"),
    (httpx.HTTPStatusError("unavailable", request=httpx.Request("POST", "https://example.test"),
                           response=httpx.Response(503)), "模型服务返回 HTTP 503"),
])
def test_model_error_is_distinct_and_only_explicit_retry_calls_again(env, monkeypatch, error, hint):
    client, headers, _ = env
    path, fields = _preview(client, headers)
    send = httpx.post
    calls = []

    def offline(*args, **kwargs):
        calls.append(1)
        raise error

    monkeypatch.setattr(httpx, "post", offline)
    result = post(client, headers, path + "/confirm", **fields)
    assert hint in result["evaluation_error"] and "unavailable" not in result["evaluation_error"]
    assert post(client, headers, path + "/confirm", **fields)["evaluation_error"] == result["evaluation_error"]
    assert len(calls) == 1
    url = f"/api/applications/{result['application_id']}/evaluate"
    assert client.post(url, headers=headers).status_code == 502 and len(calls) == 2
    monkeypatch.setattr(httpx, "post", send)
    assert post(client, headers, url)["evaluation_id"]
