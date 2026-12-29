"""旧分数留在历史里，当前评分可以是真实的零分。"""
import csv
from io import BytesIO, StringIO

import pytest
from openpyxl import load_workbook
from sqlalchemy import select

from app.db import init_db
from app.models import Application, Evaluation
from tests.test_demo_contracts import env, post
from tests.test_import_evaluation import _preview, _set_jd
from tests.test_import_resume_facts import import_two_resumes


def _exported_scores(client, suffix=""):
    data = client.get("/api/exports/recruitment.csv" + suffix).content.decode("utf-8-sig")
    csv_row, = csv.DictReader(StringIO(data))
    data = client.get("/api/exports/recruitment.xlsx" + suffix).content
    book = load_workbook(BytesIO(data), read_only=True)
    header, values = book.active.values
    xlsx_row = dict(zip(header, values, strict=True))
    book.close()
    assert csv_row["评分状态"] == xlsx_row["评分状态"]
    return csv_row["评分"], xlsx_row["评分"], csv_row["评分状态"]


def test_stale_jd_and_rules_are_not_current_scores_in_list_or_exports(env):
    client, headers, factory = env
    path, fields = _preview(client, headers)
    imported = post(client, headers, path + "/confirm", **fields)
    aid = imported["application_id"]
    original = imported["evaluation"]
    score = original["total_score"]
    assert score > 0
    assert _exported_scores(client) == (str(score), score, "有效")
    with factory() as db:
        job_id = db.get(Application, aid).job_id
    _set_jd(client, headers, job_id, "Go；每周实习 4 天")
    assert "已过期，待重评" in client.get("/candidates").text
    assert _exported_scores(client) == ("", None, "已过期，待重评")

    # 受控响应对没有证据的条款返回零分。
    current = post(client, headers, f"/api/applications/{aid}/evaluate")
    assert current["total_score"] == 0
    assert _exported_scores(client) == ("0.0", 0, "有效")
    page = client.get("/candidates").text
    assert ">0.0</span>" in page and "已过期，待重评" not in page
    detail = client.get(imported["candidate_url"]).text
    assert all(f"评估 #{e['evaluation_id']}" in detail for e in (original, current))
    with factory.begin() as db:
        old, new = db.scalars(select(Evaluation).order_by(Evaluation.id)).all()
        assert old.total_score == score and old.is_stale and not new.is_stale
        new.evaluation_version = "legacy"
    assert "已过期，待重评" in client.get("/candidates").text
    assert _exported_scores(client) == ("", None, "已过期，待重评")


def test_repeated_confirmation_and_list_agree_on_old_scoring_rules(env):
    client, headers, factory = env
    path, fields = _preview(client, headers)
    first = post(client, headers, path + "/confirm", **fields)
    with factory.begin() as db:
        evaluation = db.get(Evaluation, first["evaluation"]["evaluation_id"])
        assert not evaluation.is_stale
        evaluation.evaluation_version = "legacy"
    replay = post(client, headers, path + "/confirm", **fields)["evaluation"]
    row, = client.get("/api/candidates").json()
    assert row["evaluation_id"] == replay["evaluation_id"] == first["evaluation"]["evaluation_id"]
    assert row["evaluation_stale"] is replay["is_stale"] is True
    assert f"规则 legacy · {replay['total_score']} 分 · 已过期" in client.get(first["candidate_url"]).text


def test_unassessed_application_has_no_numeric_score(env):
    client, headers, _ = env
    path, fields = _preview(client, headers)
    post(client, headers, path + "/confirm", version=fields["version"])
    assert _exported_scores(client) == ("", None, "未评估")


@pytest.mark.parametrize("jd,stale", [
    ("任职条件", True), ("会 Python 且每周实习 4 天；SQL", True),
    ("Go；需实习3个月", True), ("Go；每周4天，上午或下午均可", False),
])
def test_upgrade_reviews_only_changed_scoring_requirements(env, jd, stale):
    client, headers, factory = env
    path, fields = _preview(client, headers, "Go")
    imported = post(client, headers, path + "/confirm", **fields)
    with factory.begin() as db:
        score = db.get(Evaluation, imported["evaluation"]["evaluation_id"])
        assert score.total_score == 0
        old = {**score.input_snapshot, "job": {"raw_jd": jd}}
        score.input_snapshot = old
        if jd == "Go；需实习3个月":
            # 旧规则还把时长作为第二项技术要求计分。
            first, *rest = score.scores
            duration = {**first["criteria"][0], "id": "required_skills:2", "requirement": "需实习3个月"}
            score.scores = [{**first, "jd_requirement": jd, "criteria": [*first["criteria"], duration]}, *rest]
        db.connection().exec_driver_sql("DELETE FROM app_schema_versions WHERE version=15")
        engine = db.get_bind()
    init_db(engine)
    row, = client.get("/api/candidates").json()
    assert row["evaluation_stale"] == post(client, headers, path + "/confirm", **fields)["evaluation"]["is_stale"] == stale
    assert _exported_scores(client) == (("", None, "已过期，待重评") if stale else ("0.0", 0, "有效"))
    with factory() as db:
        assert db.get(Evaluation, score.id).input_snapshot == old


def test_upgrade_marks_only_inconsistent_resume_scores_stale(env):
    client, headers, factory = env
    results, confirm, fields = import_two_resumes(client, headers)
    with factory.begin() as db:
        # 模拟旧库在乙岗用甲岗的技能评估。两份原件、任务和评分规则版本都有效。
        a, b = [db.get(Evaluation, r["evaluation"]["evaluation_id"]) for r in results]
        suffix = f"?job_id={b.application.job_id}"
        b.application.extra_data = {}
        wrong = {**b.input_snapshot, "candidate": a.input_snapshot["candidate"]}
        wrong.pop("resume_source_id")
        b.input_snapshot, b.total_score = wrong, a.total_score
        assert b.total_score > 0
        db.flush()
        db.refresh(b)
        updated_at = b.updated_at
        db.connection().exec_driver_sql("DELETE FROM app_schema_versions WHERE version=14")
        engine = db.get_bind()
    init_db(engine)
    init_db(engine)
    rows = {r["evaluation_id"]: r for r in client.get("/api/candidates").json()}
    assert rows[b.id]["evaluation_stale"] and not rows[a.id]["evaluation_stale"]
    assert post(client, headers, confirm, **fields)["evaluation"]["is_stale"]
    assert _exported_scores(client, suffix) == ("", None, "已过期，待重评")
    post(client, headers, f"/api/applications/{b.application_id}/evaluate")
    assert _exported_scores(client, suffix) == ("0.0", 0, "有效")
    with factory() as db:
        old = db.get(Evaluation, b.id)
        assert old.input_snapshot == wrong and old.total_score == b.total_score and old.is_stale
        assert old.updated_at == updated_at
