"""清除与旧页面、并发写入及遗留副本之间的边界。"""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Event

import pytest
from sqlalchemy import event, select

from app import accounts, config, main
from app.db import init_db
from app.models import (AuditLog, Candidate, ImportTask, ImportTaskStatus, Notification, NotificationStatus,
                        ResumeParseRun, User)
from app.ownership import account_scope
from app.services import imports, offers, privacy
from tests.test_account_isolation import csrf, secure_env, upload
from tests.test_demo_contracts import post
from tests.test_privacy_review import legacy_delete


def preview(client, headers, name="虚构新候选人", phone="13900009991", *, parse=True):
    content = f"姓名：{name}\n手机号：{phone}\n邮箱：test@example.test"
    response = client.post("/api/import/files", headers=headers,
        data={"job_title": "测试岗位", "jd_text": "Python", "recruitment_type": "autumn"},
        files={"files": ("resume.txt", content.encode(), "text/plain")})
    task = response.json()["task"]
    return client.post(f"/api/import/tasks/{task['id']}/parse", headers=headers).json()["task"] if parse else task


def remove(client, headers, path):
    return client.post("/api/" + path, headers=headers, data={"confirm": "DELETE"})


def test_old_copy_and_cross_account_hint_only_use_name_and_phone(secure_env):
    a, b, ha, hb, _, _ = secure_env
    old = preview(a, ha, phone="+86 13900009991")
    assert a.post(f"/api/import/tasks/{old['id']}/reject", headers=ha).status_code == 200
    current = preview(a, ha)
    parallel = preview(b, hb)
    edited = f"/api/import/tasks/{preview(b, hb)['id']}/supplement"
    assert parallel["duplicate"]["status"] == "none"
    record = a.post(f"/api/import/tasks/{current['id']}/confirm", headers=ha, data={"version": 1}).json()
    assert a.get(record["candidate_url"]).context["rejected_tasks"] == [old["id"]]
    assert preview(b, hb, phone="13900009992")["duplicate"]["status"] == "none"
    other = preview(b, hb)
    assert set(other["duplicate"]) == {"status", "label"} and "已有其他经办人" in other["duplicate"]["label"]
    # 只出现其他经办人时可以继续。同账号新建了匹配档案则必须停下来核对。
    assert not post(b, hb, edited, version=1, skills="Excel")["review_required"]
    path = f"/api/import/tasks/{parallel['id']}"
    separate = b.post(path + "/confirm", headers=hb, data={"version": 1}).json()
    assert "已有其他经办人" in separate["message"] and b.get(path).json()["duplicate"] == other["duplicate"]
    assert separate["candidate_id"] != record["candidate_id"]
    assert post(b, hb, edited, version=2, skills="Word")["review_required"]
    assert b.get(separate["candidate_url"]).context["rejected_tasks"] == []
    pending = f"/api/import/tasks/{preview(a, ha)['id']}"
    assert remove(a, ha, f"candidates/{record['candidate_id']}/delete").status_code == 200
    assert a.post(pending + "/confirm", headers=ha, data={"version": 1}).status_code == 422
    assert post(a, ha, pending + "/supplement", version=1, skills="Excel")["review_required"]
    assert a.get(f"/api/import/tasks/{old['id']}").status_code == 200


def test_other_owner_notice_survives_local_match_and_contact_correction(secure_env):
    a, b, ha, hb, _, _ = secure_env

    def confirm(client, headers, item):
        return post(client, headers, f"/api/import/tasks/{item['id']}/confirm", version=1)

    first = confirm(a, ha, preview(a, ha))
    other = confirm(b, hb, preview(b, hb, phone="13900009992"))
    path = f"/api/candidates/{other['candidate_id']}"
    version = b.get(path).json()["structured_data"]["revision"]
    change = post(b, hb, path + "/profile", version=version, phone="13900009991")
    assert "其他经办" in change["message"] and "owner-a" not in change["message"]
    again = preview(a, ha)
    assert again["duplicate"]["candidate_id"] == first["candidate_id"]
    assert "其他经办" in again["duplicate"]["label"] and "owner-b" not in str(again["duplicate"])
    linked = confirm(a, ha, again)
    assert "其他经办" in linked["message"] and linked["candidate_id"] == first["candidate_id"]
    assert linked["application_id"] != first["application_id"]
    html = a.get(linked["candidate_url"]).text
    assert "其他经办" in html and "查重已确认" not in html


def test_pending_preview_rechecks_identity_after_handover(secure_env):
    a, b, ha, hb, factory, (aid, bid) = secure_env
    first = preview(a, ha)
    person = post(a, ha, f"/api/import/tasks/{first['id']}/confirm", version=1)
    old, incoming = preview(a, ha), preview(b, hb)
    assert old["duplicate"]["candidate_id"] == person["candidate_id"]
    with factory.begin() as db:
        accounts.assign_data(db, db.get(User, bid), source=db.get(User, aid), skip_conflicts=True)
    url = f"/api/import/tasks/{old['id']}"
    fresh = a.get(url).json()
    assert fresh["duplicate_changed"]
    current = fresh["duplicate"]
    assert current["status"] == "other_owner" and "candidate_id" not in current
    assert a.get("/api/import/tasks").json()[0]["duplicate"] == current
    assert current["label"] in a.get("/import").text
    assert b.get(f"/api/import/tasks/{incoming['id']}").json()["duplicate"]["candidate_id"] == person["candidate_id"]
    assert a.post(url + "/confirm", headers=ha, data={"version": 1}).status_code == 422
    parsed = post(a, ha, url + "/parse")["task"]
    assert parsed["duplicate"] == current and not parsed["duplicate_changed"]


def test_ambiguous_legacy_phone_blocks_only_its_own_import(secure_env):
    a, _, ha, _, factory, (aid, _) = secure_env
    pending = preview(a, ha)
    with factory.begin() as db:
        for phone in ("13900009991", "1390000999١"):
            db.add(Candidate(owner_user_id=aid, normalized_name="虚构新候选人", normalized_phone=phone))
    unrelated = preview(a, ha, phone="13900009992")
    url = f"/api/import/tasks/{pending['id']}"
    assert "人工核对" in a.get("/import").text
    assert a.get(url).json()["duplicate"]["status"] == "ambiguous"
    assert a.post(url + "/confirm", headers=ha, data={"version": 1}).status_code == 422
    post(a, ha, f"/api/import/tasks/{unrelated['id']}/confirm", version=1)


def test_rejected_copy_requires_separate_confirmation(secure_env):
    a, b, ha, hb, factory, _ = secure_env
    first = preview(a, ha)
    record = a.post(f"/api/import/tasks/{first['id']}/confirm", headers=ha,
                    data={"version": first["preview"]["revision"]}).json()
    other, unrelated = preview(a, ha), preview(a, ha, phone="13900009992")
    path = f"import/tasks/{other['id']}"
    assert remove(a, ha, path + "/purge").status_code == 409
    unparsed = preview(a, ha, parse=False)
    for item in (other, unrelated, unparsed):
        assert a.post(f"/api/import/tasks/{item['id']}/reject", headers=ha).status_code == 200
    cid = record["candidate_id"]
    assert a.get(f"/candidates/{cid}").context["rejected_tasks"] == [other["id"], unparsed["id"]]
    assert f"/api/{path}/purge" in a.get(f"/import?rejected_id={other['id']}").text
    assert len(a.get(f"/import?task_id={first['id']}").context["import_tasks"]) == 4
    assert remove(a, ha, f"candidates/{cid}/delete").status_code == 200
    with factory() as db:
        file = Path(db.get(ImportTask, other["id"]).files[0].file_path)
        assert file.is_file()
    assert remove(b, hb, path + "/purge").status_code == 403
    assert a.post(f"/api/{path}/purge", headers=ha).status_code == 422
    assert remove(a, ha, path + "/purge").status_code == 200
    assert not file.exists() and a.get(f"/api/{path}").status_code == 404
    assert a.get(f"/api/import/tasks/{unrelated['id']}").status_code == 200
    assert remove(a, ha, f"import/tasks/{unparsed['id']}/purge").status_code == 200
    with factory() as db:
        events = db.scalars(select(AuditLog).filter_by(entity_type="import_task", entity_id=other["id"])).all()
        assert events and all(e.purged_at and not e.after_data and not e.before_data for e in events)


def test_pre_upgrade_forms_require_refresh_without_logging_out(request, monkeypatch):
    with monkeypatch.context() as old:
        old.setattr(main, "CSRF_SESSION_KEY", "csrf_token", raising=False)
        client, _, headers, _, _, _ = request.getfixturevalue("secure_env")
        record = upload(client, headers)
        pending = preview(client, headers)
    path = f"candidates/{record['candidate_id']}/delete"
    url = f"/api/import/tasks/{pending['id']}/supplement"
    form = {"version": pending["preview"]["revision"], "name": "核对资料"}
    assert remove(client, headers, path).status_code == 403
    refreshed = {"X-CSRF-Token": csrf(client, "/import")}
    assert client.post(url, headers=headers, data=form).status_code == 403
    assert client.post(url, headers=refreshed, data=form).status_code == 200
    assert remove(client, refreshed, path).status_code == 200


def test_stale_candidate_form_cannot_delete_next_resume(secure_env):
    client, _, headers, _, factory, _ = secure_env
    old = upload(client, headers)
    path = f"candidates/{old['candidate_id']}/delete"
    assert "/api/" + path in client.get(f"/candidates/{old['candidate_id']}").text
    assert remove(client, headers, path).status_code == 200
    new = upload(client, headers, name="后来的人", phone="13900009992")
    stale = remove(client, headers, path)
    with factory() as db:
        task = db.get(ImportTask, new["task_id"])
        assert stale.status_code in (404, 409) and task and Path(task.files[0].file_path).is_file()
        assert db.get(Candidate, new["candidate_id"]).name == "后来的人"
        assert new["application_id"] != old["application_id"]


def test_stale_preview_cannot_edit_or_confirm_another_import(secure_env):
    client, _, headers, _, _, _ = secure_env
    old = upload(client, headers)
    url = f"/api/import/tasks/{old['task_id']}"
    revision = client.get(url).json()["preview"]["revision"]
    assert remove(client, headers, f"candidates/{old['candidate_id']}/delete").status_code == 200
    new = preview(client, headers)
    for action in ("supplement", "confirm", "reject", "parse"):
        response = client.post(f"{url}/{action}", headers=headers, data={"version": revision, "name": "旧页面资料"})
        assert response.status_code in (404, 409, 422), action
    current = client.get(f"/api/import/tasks/{new['id']}").json()
    assert current["preview"] == new["preview"] and current["status"] == "needs_review"


def assert_import_removed(factory, tid, path):
    with factory() as db:
        assert not path.exists() and db.get(ImportTask, tid) is None
        assert not db.scalar(select(ResumeParseRun).where(ResumeParseRun.task_id == tid))


@pytest.mark.parametrize("first, delayed", [("confirm", "reject"), ("reject", "confirm")])
def test_confirm_and_reject_cannot_both_succeed(secure_env, first, delayed):
    client, _, headers, _, factory, _ = secure_env
    parsed = preview(client, headers)
    tid = parsed["id"]
    data = {"version": parsed["preview"]["revision"]}
    engine = factory.kw["bind"]
    paused, release = Event(), Event()
    def pause_first_write(conn, cursor, statement, parameters, context, executemany):
        if not paused.is_set() and statement.startswith(("UPDATE ", "INSERT ")):
            paused.set()
            assert release.wait(10)
    event.listen(engine, "before_cursor_execute", pause_first_write)
    try:
        with ThreadPoolExecutor(1) as worker:
            other = worker.submit(client.post, f"/api/import/tasks/{tid}/{delayed}", headers=headers, data=data)
            try:
                assert paused.wait(5)
                result = client.post(f"/api/import/tasks/{tid}/{first}", headers=headers, data=data)
                assert result.status_code == 200
            finally:
                release.set()
            assert other.result(timeout=10).status_code in (409, 422)
    finally:
        event.remove(engine, "before_cursor_execute", pause_first_write)
    with factory() as db:
        task = db.get(ImportTask, tid)
        if first == "reject":
            assert task.status == ImportTaskStatus.REJECTED and not db.scalar(select(Candidate.id))
            return
        assert task.status == ImportTaskStatus.CONFIRMED
        path = Path(task.files[0].file_path)
    assert remove(client, headers, f"candidates/{result.json()['candidate_id']}/delete").status_code == 200
    assert_import_removed(factory, tid, path)


@pytest.mark.parametrize("orphan", [False, True])
def test_confirmed_link_survives_a_legacy_reject_race(secure_env, monkeypatch, orphan):
    client, _, headers, _, factory, (owner, _) = secure_env
    record = upload(client, headers)
    tid = record["task_id"]
    with account_scope(owner), factory.begin() as db:
        task = db.get(ImportTask, tid)
        path = Path(task.files[0].file_path)
        task.status = ImportTaskStatus.REJECTED
        if orphan:
            legacy_delete(db, record["candidate_id"])
            # 旧版漏掉已误标为废弃的导入，却已经给候选人凭证计时。
            for log in db.scalars(select(AuditLog).where(AuditLog.entity_type == "candidate")):
                log.after_data = None
                log.purged_at = datetime.now(timezone.utc)
            db.connection().exec_driver_sql("DELETE FROM app_schema_versions WHERE version=11")
    if orphan:
        other = preview(client, headers)
        assert client.post(f"/api/import/tasks/{other['id']}/reject", headers=headers).status_code == 200
        monkeypatch.setattr(config, "UPLOAD_DIR", imports.UPLOAD_DIR)
        init_db(factory.kw["bind"])
        day = datetime.now(timezone.utc) + timedelta(days=8)
        monkeypatch.setattr(privacy, "utc_now", lambda: day)
        with factory() as db:
            privacy.expire_purged_audits(db)
            assert len(db.scalars(select(AuditLog).where(AuditLog.entity_type == "candidate")).all()) == 2
        assert f"/api/import/tasks/{tid}/purge" in client.get("/import").text
        assert client.get(f"/api/import/tasks/{other['id']}").json()["status"] == "rejected"
        assert remove(client, headers, f"import/tasks/{tid}/purge").status_code == 200
        with factory() as db:
            logs = db.scalars(select(AuditLog).where(AuditLog.entity_type == "candidate")).all()
            assert len(logs) == 2 and all(log.purged_at == day.replace(tzinfo=None) for log in logs)
    else:
        assert remove(client, headers, f"candidates/{record['candidate_id']}/delete").status_code == 200
    assert_import_removed(factory, tid, path)


@pytest.mark.parametrize("new_first", [True, False])
def test_legacy_purge_follows_retries_after_deletion_only(secure_env, monkeypatch, new_first):
    client, _, headers, _, factory, (owner, _) = secure_env
    record = upload(client, headers)
    message = "旧通知姓名和预约链接"
    with account_scope(owner), factory.begin() as db:
        failed = Notification(channel="wecom", status=NotificationStatus.FAILED, content=message,
                              target_type="application", target_id=record["application_id"])
        db.add(failed)
        db.flush()
        legacy_delete(db, record["candidate_id"])
    new = upload(client, headers, name="后来的人", phone="13900009992")
    assert new["application_id"] == record["application_id"]
    monkeypatch.setattr(offers, "send_wecom_notification", lambda _: {"ok": False})
    nid = failed.id
    for _ in range(2):
        nid = client.post(f"/api/notifications/{nid}/retry", headers=headers).json()["notification_id"]
    with account_scope(owner), factory.begin() as db:
        later = Notification(channel="wecom", status=NotificationStatus.FAILED, content="另一笔通知",
                             target_type="application", target_id=failed.target_id)
        db.add(later)
    if new_first:
        assert remove(client, headers, f"candidates/{new['candidate_id']}/delete").status_code == 200
        with factory() as db:
            assert db.scalars(select(Notification.content)).all() == [message] * 3
    assert remove(client, headers, f"import/tasks/{record['task_id']}/purge").status_code == 200
    with factory() as db:
        assert db.scalars(select(Notification.id)).all() == ([] if new_first else [later.id])
        retries = db.scalars(select(AuditLog).where(AuditLog.action == "notification.retried")).all()
        assert len(retries) == 2 and all(r.purged_at and not r.details for r in retries)
    assert message not in client.get("/notifications").text
    assert client.post(f"/api/notifications/{nid}/retry", headers=headers).status_code == 409
    if not new_first:
        assert remove(client, headers, f"candidates/{new['candidate_id']}/delete").status_code == 200
    with account_scope(owner), factory.begin() as db:
        db.add(Notification(channel="wecom", status=NotificationStatus.FAILED, content="新提醒"))
    assert client.post(f"/api/notifications/{failed.id}/retry", headers=headers).status_code == 409


@pytest.mark.parametrize("case", ["pending", "later-status", "same-second"])
def test_legacy_purge_clears_duplicate_only_not_pending_resume(secure_env, case):
    client, _, headers, _, factory, (owner, _) = secure_env
    record = upload(client, headers)
    pending = preview(client, headers, "隔离测试人", "13900008881")
    assert pending["duplicate"]["candidate_id"] == record["candidate_id"]
    with account_scope(owner), factory.begin() as db:
        legacy_delete(db, record["candidate_id"])
    new = upload(client, headers, name="后来的人", phone="13900009992")
    newer = preview(client, headers, "后来的人", "13900009992")
    assert newer["duplicate"]["candidate_id"] == new["candidate_id"] == record["candidate_id"]
    if case == "later-status":
        assert client.post(f"/api/import/tasks/{pending['id']}/reject", headers=headers).status_code == 200
    elif case == "same-second":
        with account_scope(owner), factory.begin() as db:
            stamp = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(seconds=1)
            db.get(Candidate, new["candidate_id"]).created_at = stamp
            db.scalar(select(AuditLog).where(AuditLog.action == "candidate.deleted")).created_at = stamp
            for task in (pending, newer):
                db.get(ImportTask, task["id"]).updated_at = stamp
    assert remove(client, headers, f"import/tasks/{record['task_id']}/purge").status_code == 200
    kept = client.get(f"/api/import/tasks/{pending['id']}").json()
    assert kept["duplicate"]["status"] == "unchecked" and kept["preview"] == pending["preview"]
    rows = {task["id"]: task["duplicate"] for task in client.get("/api/import/tasks").json()}
    assert rows[pending["id"]] == kept["duplicate"] and rows[newer["id"]] == newer["duplicate"]
    assert client.get(f"/api/import/tasks/{newer['id']}").json()["duplicate"] == newer["duplicate"]
