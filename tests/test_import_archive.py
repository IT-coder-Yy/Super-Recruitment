"""恢复原档案需要明确确认，拒绝过期预览意外解除归档。"""
from sqlalchemy import select

from app.models import Application, AuditLog, Candidate, ImportTask, ImportTaskStatus
from tests.test_account_isolation import secure_env
from tests.test_demo_contracts import env, post
from tests.test_hr_flow import upload


def test_archived_match_requires_explicit_restore_and_rechecks_status(env):
    client, headers, factory = env
    first = upload(client, headers, recruitment_type="internship", job_title="实习统计助理")
    post(client, headers, first + "/parse")
    original = post(client, headers, first + "/confirm", version=1)
    cid = original["candidate_id"]
    archive = f"/api/candidates/{cid}/archive"
    path = upload(client, headers, recruitment_type="internship", job_title="门店运营助理")
    before = post(client, headers, path + "/parse")["task"]
    post(client, headers, archive, archived=True)
    live = client.get(path).json()
    assert live["duplicate_changed"] and "已归档" in live["duplicate"]["label"]
    stale = client.post(path + "/confirm", headers=headers, data={"version": 1, "restore_archived": True})
    assert stale.status_code == 422 and "查重结果已变化" in stale.text
    refreshed = post(client, headers, path + "/parse")["task"]
    assert refreshed["duplicate"]["archived"] and not refreshed["duplicate_changed"]
    version = refreshed["preview"]["revision"]
    denied = client.post(path + "/confirm", headers=headers, data={"version": version})
    assert denied.status_code == 422 and "恢复" in denied.text
    with factory() as db:
        assert db.get(Candidate, cid).archived
        assert list(db.scalars(select(Application.id))) == [original["application_id"]]
        assert db.get(ImportTask, before["id"]).status == ImportTaskStatus.NEEDS_REVIEW
    assert "取消归档后继续" in client.get(original["candidate_url"]).text

    restored = post(client, headers, path + "/confirm", version=version, restore_archived=True)
    assert restored["candidate_id"] == cid and restored["application_id"] != original["application_id"]
    filters = {"recruitment_type": "internship", "q": "门店运营助理"}
    for page in ("/", "/candidates"):
        rows = client.get(page, params=filters).context["pager"]["rows"]
        assert [row["id"] for row in rows] == [restored["application_id"]]
    with factory() as db:
        assert not db.get(Candidate, cid).archived
        assert db.get(Application, original["application_id"]).job.title == "实习统计助理"
        actions = list(db.scalars(select(AuditLog.action).filter_by(entity_type="candidate", entity_id=cid)
                                  .order_by(AuditLog.id)))
        assert actions[-2:] == ["candidate.archived", "candidate.restored"]

    post(client, headers, archive, archived=True)
    replay = post(client, headers, path + "/confirm", version=version, restore_archived=True)
    assert "取消归档" in replay["message"]
    assert client.get("/api/candidates", params=filters).json() == []


def test_restore_choice_does_not_reveal_or_restore_another_accounts_archive(secure_env):
    owner, other, owner_headers, other_headers, _, _ = secure_env
    path = upload(owner, owner_headers, recruitment_type="autumn", job_title="原岗位")
    post(owner, owner_headers, path + "/parse")
    cid = post(owner, owner_headers, path + "/confirm", version=1)["candidate_id"]
    post(owner, owner_headers, f"/api/candidates/{cid}/archive", archived=True)

    path = upload(other, other_headers, recruitment_type="autumn", job_title="新岗位")
    match = post(other, other_headers, path + "/parse")["task"]["duplicate"]
    assert match["status"] == "other_owner" and "archived" not in match and "归档" not in match["label"]
    result = post(other, other_headers, path + "/confirm", version=1, restore_archived=True)
    assert result["candidate_id"] != cid
    assert owner.get("/api/candidates").json() == []
    assert owner.get("/api/candidates?archived=true").json()[0]["candidate_id"] == cid
