"""待复核的数量、工作台链接、默认选中项和历史入口保持一致。"""
from app.models import ApplicationStatus
from app.services.evaluations import evaluate_application_record
from tests.test_demo_contracts import application, env, post
from tests.test_internship import paired_applications


def test_review_queue_excludes_history_and_shares_badge_scope(env):
    client, headers, factory = env
    with factory() as db:
        autumn, intern = paired_applications(db)
        needs_review = application(db, ApplicationStatus.NEEDS_REVIEW)
        captured = application(db, ApplicationStatus.CAPTURED)
        archived = application(db)
        archived.candidate.archived = True
        held = application(db, ApplicationStatus.ON_HOLD)
        joined = application(db, ApplicationStatus.JOINED)
        evaluate_application_record(db, joined)
    for kind, expected in (("all", {autumn.id, intern.id, needs_review.id, captured.id}),
                           ("autumn", {autumn.id, needs_review.id, captured.id}), ("internship", {intern.id})):
        board = client.get(f"/?recruitment_type={kind}")
        reminder = next(item for item in board.context["workbench"]["reminders"] if item["label"] == "待复核")
        assert reminder["href"] == f"/evaluations?recruitment_type={kind}"
        page = client.get(reminder["href"])
        assert page.context["pending_evaluations"] == reminder["count"] == len(expected)
        assert {row["id"] for row in page.context["rows"]} == expected
        assert page.context["selected"]["id"] in {autumn.id, intern.id} & expected
        assert joined.candidate.name not in page.text
    # 旧详情链接没有招聘类型，当前会话仍停留在实习。
    legacy = client.get(f"/evaluations?application_id={joined.id}")
    assert legacy.context["selected"]["id"] == joined.id
    assert legacy.context["history"] and "逐项得分与待核实内容" in legacy.text
    history = client.get("/evaluations?history=true&recruitment_type=all")
    assert {row["id"] for row in history.context["rows"]} == {held.id, joined.id}
    assert 'name="history" value="true"' in history.text
    post(client, headers, f"/api/applications/{intern.id}/decision", status="on_hold")
    empty = client.get("/evaluations?recruitment_type=internship")
    assert empty.context["pending_evaluations"] == 0 and not empty.context["rows"]
    assert "审核队列为空" in empty.text and "历史评估" in empty.text
    assert client.get("/evaluations?history=true").context["selected"]["id"] == intern.id
    workbench = client.get("/").context["workbench"]
    assert next(item["count"] for item in workbench["reminders"] if item["label"] == "待复核") == 0
    assert next(item["label"] for item in workbench["columns"] if item["key"] == "review") == "初筛与复核"


def test_legacy_pending_record_links_to_verification_without_bypassing_import(env, monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "disabled")
    client, headers, factory = env
    with factory() as db:
        record = application(db, ApplicationStatus.NEEDS_REVIEW)
    page = client.get("/evaluations")
    assert page.context["selected"]["id"] == record.id
    assert f'/candidates/{record.candidate_id}?application_id={record.id}#supplement-name' in page.text
    assert "核对并补充资料" in page.text and "直接人工初筛" not in page.text
    denied = client.post(f"/api/applications/{record.id}/decision", headers=headers,
                         data={"manual": True, "status": "on_hold", "reason": "缺少原始简历"})
    assert denied.status_code == 409


def test_finishing_last_review_leaves_only_the_historical_score(env):
    client, headers, factory = env
    with factory() as db:
        record = application(db)
        evaluate_application_record(db, record)
    assert client.get("/evaluations").context["pending_evaluations"] == 1
    post(client, headers, f"/api/applications/{record.id}/decision", status="assessment_pending")
    page = client.get("/evaluations")
    assert page.context["pending_evaluations"] == 0 and page.context["selected"] is None
    assert "审核队列为空" in page.text and "逐项得分与待核实内容" not in page.text
    assert "逐项得分与待核实内容" in client.get("/evaluations?history=true").text
