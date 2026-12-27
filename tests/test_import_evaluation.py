"""导入确认、岗位要求校验和人工重评共用真实数据库事务。"""
from concurrent.futures import ThreadPoolExecutor
from threading import Event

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
