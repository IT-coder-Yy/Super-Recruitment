"""已办记录不应挤掉在办事项。接口保持数组格式，分页数量写入响应头。"""
from datetime import datetime, timedelta, timezone
from html import unescape
import re

from app.models import ApplicationStatus, AuditLog, Offer, OfferStatus, OnboardingStatus, OnboardingTask, User, utc_now
from app.ownership import account_scope
from app.services.offers import beijing_time
from tests.test_account_isolation import secure_env
from tests.test_demo_contracts import env, post
from tests.test_workbench import make_application


def test_onboarding_from_page_with_200_earlier_done_tasks(env):
    client, headers, factory = env
    now = utc_now()
    today = beijing_time(now).date().isoformat()
    with factory.begin() as db:
        for number in range(51):
            new = number == 50
            record = make_application(db, ApplicationStatus.ONBOARDING if new else ApplicationStatus.JOINED, number)
            offer = Offer(application=record, candidate_name=record.candidate.name, job_title=record.job.title,
                          status=OfferStatus.ACCEPTED, content="录用通知", report_time=today)
            db.add(offer)
            for title in ("报到", "材料", "账号", "工位"):
                db.add(OnboardingTask(offer=offer, application_id=record.id, title=title,
                    status=OnboardingStatus.OPEN if new else OnboardingStatus.DONE,
                    due_at=now + timedelta(days=1 if new else -1)))
    first = client.get("/api/onboarding")
    assert first.headers["X-Total-Count"] == "204"
    assert [r["application_id"] for r in first.json()[:4]] == [record.id] * 4
    last = client.get("/api/onboarding?page=2").json()
    assert len(last) == 4 and len({r["id"] for r in first.json() + last}) == 204
    assert client.get("/api/onboarding?status=done&q=工位").headers["X-Total-Count"] == "50"
    page = client.get("/onboarding", params={"q": "候选人 50"})
    assert f"application_id={record.id}" in page.text
    path = f"/onboarding?application_id={record.id}"
    tasks = re.findall(r'action="(/api/onboarding/\d+/complete)"', client.get(path).text)
    assert len(tasks) == 4
    for task in tasks:
        post(client, headers, task)
    form = f"/api/applications/{record.id}/onboarding"
    assert form in client.get(path).text
    assert form not in client.get("/onboarding").text
    post(client, headers, form, action="update", expected_date=today, location="报到处", version=0)
    assert post(client, headers, form, action="join", actual_date=today, note="现场核实", version=1)["status"] == "joined"


def test_offer_search_pagination_and_team_scope(secure_env):
    manager, hr, _, _, factory, (manager_id, hr_id) = secure_env
    now = utc_now()
    day = now.replace(hour=17, minute=10) - timedelta(days=2)
    with account_scope(hr_id), factory.begin() as db:
        db.get(User, hr_id).offer_approver_id = manager_id
        record = make_application(db, ApplicationStatus.OFFER_PENDING)
        def offer(name, status, created_at, expires_at):
            return Offer(application_id=record.id, candidate_name=name, job_title="研发", content="审批材料",
                         status=status, terms={"revision": 1}, created_at=created_at, expires_at=expires_at)
        pending = offer("待审人", OfferStatus.PENDING_APPROVAL, day, now + timedelta(days=1))
        db.add_all([pending, offer("过期单", OfferStatus.PENDING_APPROVAL, day, now - timedelta(hours=1))])
        db.add_all(offer(f"历史{i}", OfferStatus.DECLINED, now, day) for i in range(200))
    first = hr.get("/api/offers")
    assert first.headers["X-Pending-Count"] == "1" and first.headers["X-Total-Count"] == "202"
    assert first.json()[0]["id"] == pending.id
    second = hr.get("/api/offers?page=2").json()
    assert len(second) == 2 and len({r["id"] for r in first.json() + second}) == 202
    assert hr.get("/api/offers?status=expired").json()[0]["candidate_name"] == "过期单"
    params = dict(status="pending_approval", q="待审人", owner="owner-b", created_on=beijing_time(day).date())
    assert [r["id"] for r in hr.get("/api/offers", params=params).json()] == [pending.id]
    assert hr.get("/api/offers?status=declined").headers["X-Total-Count"] == "200"
    assert manager.get("/api/offers").headers["X-Total-Count"] == "0"
    assert [r.id for r in manager.get("/offers", params=params).context["team_offers"]] == [pending.id]
    assert not manager.get("/offers?owner=owner-a").context["team_offers"]
    html = hr.get("/offers?limit=10&q=历史&status=declined").text
    url = unescape(re.search('rel="next" href="([^"]+)"', html)[1])
    assert "page=2" in url and "status=declined" in url and hr.get(url).context["pager"]["total"] == 200
    for endpoint in ("/api/offers", "/api/onboarding"):
        assert hr.get(endpoint + "?page=0").status_code == 422
        assert hr.get(endpoint + "?limit=201").status_code == 422

    with account_scope(hr_id), factory.begin() as db:
        db.add_all(offer(f"团队{i}", OfferStatus.PENDING_APPROVAL, now, now + timedelta(days=1)) for i in range(200))
    team = manager.get("/offers?limit=200&owner=owner-b")
    assert team.context["team"]["total"] == 201
    link = unescape(re.search('rel="next" href="([^"]+)"', team.text)[1])
    assert "team_page=2" in link and "owner=owner-b" in link
    last = manager.get(link).context["team_offers"]
    assert len(last) == 1 and len({r.id for r in team.context["team_offers"] + last}) == 201


def test_audit_history_filters_and_account_scope(secure_env):
    manager, hr, _, _, factory, (manager_id, hr_id) = secure_env
    start = datetime(2026, 12, 1, 16, tzinfo=timezone.utc)  # 北京时间 12 月 2 日零点
    end = start + timedelta(days=1)
    with account_scope(hr_id), factory.begin() as db:
        db.get(User, hr_id).offer_approver_id = manager_id
        logs = [AuditLog(actor=f"{manager_id}:owner-a", action="offer.approved", entity_type="offer", entity_id=42, created_at=t)
                for t in (start - timedelta(microseconds=1), start, end - timedelta(microseconds=1), end)]
        db.add_all(logs)
        db.flush()
        # 旧库整秒没有微秒后缀，不能漏掉起始日零点的审批。
        db.connection().exec_driver_sql("UPDATE audit_logs SET created_at = datetime(created_at) WHERE id = ?", (logs[1].id,))
        db.add_all(AuditLog(actor=f"{hr_id}:owner-b", action="import_task.created", entity_type="import_task",
                            entity_id=i, created_at=end) for i in range(1, 201))
    first = hr.get("/api/audit?actor=owner-")
    last = hr.get("/api/audit?actor=owner-&page=2").json()
    assert first.headers["X-Total-Count"] == "204"
    assert len(last) == 4 and len({r["id"] for r in first.json() + last}) == 204
    filters = dict(actor="owner-a", action="offer.approved", entity_id=42, date_from="2026-12-02", date_to="2026-12-02")
    assert [r["id"] for r in hr.get("/api/audit", params=filters).json()] == [logs[2].id, logs[1].id]
    for key, value in (("entity_id", 43), ("actor", "owner-b"), ("action", "offer.returned")):
        assert hr.get("/api/audit", params={**filters, key: value}).json() == []
    page = hr.get("/audit", params={**filters, "limit": 1})
    link = unescape(re.search('rel="next" href="([^"]+)"', page.text)[1])
    assert hr.get(link).context["logs"][0].id == logs[1].id
    assert hr.get("/api/audit?date_from=2026-12-03&date_to=2026-12-02").status_code == 422
    assert hr.get("/api/audit?entity_id=&q=import").headers["X-Total-Count"] == "200"
    other = manager.get("/api/audit", params=filters)
    assert other.json() == [] and other.headers["X-Total-Count"] == "0"
    html = manager.get("/audit").text
    assert "offer.approved" not in html and "owner-b" not in html
