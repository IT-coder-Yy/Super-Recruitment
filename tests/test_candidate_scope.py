"""候选人筛选、归档和账号交接使用相同的实际经办范围。"""
import csv
from html import unescape
from io import BytesIO, StringIO
import re

from openpyxl import load_workbook
from sqlalchemy import select

from app.models import (Application, AuditLog, Candidate, ExportRun, FollowUpStatus, FollowUpTask,
                        Job, JobVersion, OnboardingStatus, OnboardingTask, User, utc_now)
from app.ownership import account_scope
from tests.test_account_isolation import secure_env
from tests.test_demo_contracts import post, ready_offer


def test_exports_follow_all_filtered_pages_and_archive(secure_env):
    client, _, headers, _, factory, (owner, _) = secure_env
    with account_scope(owner), factory.begin() as db:
        def version(title):
            job = Job(title=title, platform="test", source_job_id=title)
            return JobVersion(job=job, version_number=1, version_hash=title, jd_raw="测试")
        first, other = version("研发"), version("财务")
        people = [Candidate(name=name) for name in ("甲+乙", "甲+丙", "甲+丁", "无关")]
        db.add_all(Application(job=first.job, job_version=first, candidate=person) for person in people)
        db.add(Application(job=first.job, job_version=first, candidate=Candidate(name="甲+戊"), status="rejected"))
        db.add(Application(job=other.job, job_version=other, candidate=people[0]))
    archive = f"/api/candidates/{people[2].id}/archive"
    post(client, headers, archive, archived=True)
    assert "甲+丁" not in client.get("/evaluations").text
    summary = client.get("/api/dashboard/summary").json()
    assert summary["pending_review"] == 4 and summary["funnel"]["applications"] == 6
    for archived, names in [(False, {"甲+乙", "甲+丙"}), (True, {"甲+丁"})]:
        page = client.get("/candidates", params=dict(job_id=first.job_id, status="captured", q="甲+",
                          limit=1, page=1 if archived else 2, archived=archived)).text
        links = re.findall(r'href="(/api/exports/recruitment\.[^"]+)"', page)
        assert len(links) == 2
        for link in links:
            response = client.get(unescape(link))
            assert response.status_code == 200 and "page=" not in link and "limit=" not in link
            if ".csv" in link:
                rows = list(csv.reader(StringIO(response.content.decode("utf-8-sig"))))
            else:
                rows = list(load_workbook(BytesIO(response.content)).active.values)
            assert sorted((row[0], row[1]) for row in rows[1:]) == sorted((name, "研发") for name in names)
    with factory() as db:
        assert list(db.scalars(select(ExportRun.row_count).order_by(ExportRun.id))) == [2, 2, 1, 1]
    post(client, headers, archive, archived=False)
    assert "甲+丁" in client.get("/evaluations").text
    assert client.get("/api/dashboard/summary").json()["pending_review"] == 5
