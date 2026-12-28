"""旧分数留在历史里，当前评分可以是真实的零分。"""
import csv
from io import BytesIO, StringIO

from openpyxl import load_workbook
from sqlalchemy import select

from app.models import Application, Evaluation
from tests.test_demo_contracts import env, post
from tests.test_import_evaluation import _preview, _set_jd


def _exported_scores(client):
    data = client.get("/api/exports/recruitment.csv").content.decode("utf-8-sig")
    csv_row, = csv.DictReader(StringIO(data))
    data = client.get("/api/exports/recruitment.xlsx").content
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
