from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from sqlalchemy import delete, func, select, update

from app import config
from app.db import init_db
from app.models import (Application, AuditLog, Candidate, CandidateSource, FollowUpTask,
                        ImportTask, Notification, PendingUploadRemoval)
from app.ownership import account_scope
from app.services import privacy
from tests.test_account_isolation import secure_env, upload
from tests.test_privacy_review import legacy_delete, notice


@pytest.mark.parametrize("current_confirmed", [False, True])
def test_orphan_confirmation_and_history_start_at_current_creation(secure_env, current_confirmed):
    client, _, headers, _, factory, (owner, _) = secure_env
    record = upload(client, headers)
    tid = record["task_id"]
    with account_scope(owner), factory.begin() as db:
        task = db.get(ImportTask, tid)
        file = Path(task.files[0].file_path)
        stamp = task.created_at.replace(microsecond=0)
        task.created_at = stamp
        audit = select(AuditLog).where(AuditLog.entity_type == "import_task", AuditLog.entity_id == tid)
        past = db.scalar(audit.where(AuditLog.action == "import_task.confirmed"))
        past.created_at = stamp
        prior = dict(past.after_data)
        created = AuditLog(actor="HR", entity_type="import_task", entity_id=tid,
                           action="import_task.created", created_at=stamp, after_data={"file_count": 1})
        db.add(created)
        db.flush()
        if current_confirmed:
            db.add(AuditLog(actor="HR", entity_type="import_task", entity_id=tid,
                            action="import_task.confirmed", created_at=stamp, after_data=prior))
            db.flush()
        legacy_delete(db, record["candidate_id"])
    response = client.post(f"/api/import/tasks/{tid}/purge", headers=headers, data={"confirm": "DELETE"})
    with factory() as db:
        assert response.status_code == (200 if current_confirmed else 409)
        assert (db.get(ImportTask, tid) is None) == current_confirmed
        assert file.exists() != current_confirmed
        assert db.get(AuditLog, past.id).after_data == prior
        assert db.get(AuditLog, past.id).purged_at is None
        assert (db.get(AuditLog, created.id).after_data is None) == current_confirmed


@pytest.mark.parametrize("missing_creation", [True, False])
def test_import_supplement_is_cleared_or_reported(secure_env, missing_creation):
    client, _, headers, _, factory, (owner, _) = secure_env
    email = "manual-review@example.test"
    response = client.post("/api/import/files", headers=headers,
        data={"job_title": "虚构岗位", "jd_text": "Python", "recruitment_type": "autumn"},
        files={"files": ("test.txt", "姓名：虚构人员\n手机号：13900003333".encode(), "text/plain")})
    tid = response.json()["task"]["id"]
    url = f"/api/import/tasks/{tid}"
    preview = client.post(url + "/parse", headers=headers).json()["task"]["preview"]
    saved = client.post(url + "/supplement", headers=headers, data={"version": preview["revision"], "email": email})
    assert saved.status_code == 200
    cid = client.post(url + "/confirm", headers=headers).json()["candidate_id"]
    with account_scope(owner), factory.begin() as db:
        path = Path(db.get(ImportTask, tid).files[0].file_path)
        if missing_creation:
            db.execute(delete(AuditLog).where(AuditLog.action == "import_task.created", AuditLog.entity_id == tid))
        note = db.scalar(select(AuditLog).where(AuditLog.action == "import_task.supplemented"))
        first_id = db.scalar(select(AuditLog.id).where(AuditLog.entity_type == "import_task").order_by(AuditLog.id))
    assert email in client.get("/audit").text
    response = client.post(f"/api/candidates/{cid}/delete", headers=headers, data={"confirm": "DELETE"})
    assert (email in client.get("/audit").text) == missing_creation
    with factory() as db:
        assert response.status_code == (409 if missing_creation else 200)
        if missing_creation:
            assert f"审计 #{first_id}" in response.json()["detail"] and email not in response.text
        assert bool(db.get(Candidate, cid)) == bool(db.get(ImportTask, tid)) == path.exists() == missing_creation
        assert db.get(AuditLog, note.id).after_data == (note.after_data if missing_creation else None)
        assert (db.get(AuditLog, note.id).purged_at is None) == missing_creation


@pytest.mark.parametrize("legacy_seconds", [True, False])
def test_same_second_candidate_and_application_reuse_preserves_old_purge(secure_env, monkeypatch, legacy_seconds):
    client, _, headers, _, factory, (owner, _) = secure_env
    first = upload(client, headers)
    cid = first["candidate_id"]
    with account_scope(owner), factory.begin() as db:
        path = Path(db.get(ImportTask, first["task_id"]).files[0].file_path)
        births = select(AuditLog).where(AuditLog.action.in_(
            ["candidate.created", "candidate_source.created", "application.created"]))
        previous = db.scalars(births).all()
        legacy_delete(db, cid)
        receipt = db.scalar(select(AuditLog.id).where(AuditLog.action == "candidate.deleted"))
    second = upload(client, headers, name="后来候选人", phone="13900004444")
    assert second["candidate_id"] == cid and second["application_id"] == first["application_id"]
    day = datetime.now(timezone.utc).replace(microsecond=0)
    with account_scope(owner), factory.begin() as db:
        for model in (Candidate, CandidateSource, Application, ImportTask, AuditLog):
            db.execute(update(model).values(created_at=func.datetime(day) if legacy_seconds else day))
    assert client.post(f"/api/candidates/{cid}/delete", headers=headers, data={"confirm": "DELETE"}).status_code == 200
    with factory() as db:
        current = db.scalars(births.where(AuditLog.id > receipt)).all()
        assert len(current) == len(previous) == 3
        assert all(log.after_data is None and log.purged_at for log in current)
        assert all(db.get(AuditLog, log.id).after_data == log.after_data for log in previous)
        assert db.get(AuditLog, receipt).purged_at is None
        monkeypatch.setattr(privacy, "utc_now", lambda: day + timedelta(days=8))
        privacy.expire_purged_audits(db)
    result = client.post(f"/api/import/tasks/{first['task_id']}/purge", headers=headers, data={"confirm": "DELETE"})
    assert result.status_code == 200 and not path.exists()


@pytest.mark.parametrize("prior_days", [0, 3])
@pytest.mark.parametrize("kind", ["通知", "跟进提醒"])
def test_same_second_unattributed_copy_requires_review(secure_env, kind, prior_days):
    client, _, headers, _, factory, (owner, _) = secure_env
    old = upload(client, headers)
    aid = old["application_id"]
    with account_scope(owner), factory.begin() as db:
        copy = notice("application", aid, "old") if kind == "通知" else FollowUpTask(
            target_type="application", target_id=aid, rule_code="demo", window_key="day")
        db.add(copy)
        db.flush()
        if kind == "跟进提醒":
            db.add(notice("follow_up", copy.id, "old-child"))
        legacy_delete(db, old["candidate_id"])
        end = db.scalar(select(AuditLog.id).where(AuditLog.action == "candidate.deleted"))
    new = upload(client, headers, phone="13900004444")
    assert new["application_id"] == aid
    day = datetime.now(timezone.utc).replace(microsecond=0)
    with account_scope(owner), factory.begin() as db:
        for model in (Candidate, Application, ImportTask, AuditLog, FollowUpTask, Notification):
            db.execute(update(model).values(created_at=day))
        db.execute(update(AuditLog).where(AuditLog.id < end).values(created_at=day - timedelta(days=prior_days)))
        db.get(ImportTask, old["task_id"]).created_at = day - timedelta(days=prior_days)
    for url in (f"candidates/{new['candidate_id']}/delete", f"import/tasks/{old['task_id']}/purge"):
        result = client.post(f"/api/{url}", headers=headers, data={"confirm": "DELETE"})
        assert result.status_code == 409 and f"{kind} #{copy.id}" in result.json()["detail"]
    with factory() as db:
        assert db.get(type(copy), copy.id) and db.get(Candidate, new["candidate_id"]) and db.get(ImportTask, old["task_id"])
        assert db.scalar(select(Notification))


@pytest.mark.parametrize("both_busy", [False, True])
def test_busy_sibling_keeps_candidate_receipts_until_last_file(secure_env, monkeypatch, both_busy):
    client, _, headers, _, factory, (owner, _) = secure_env
    first, second = upload(client, headers), upload(client, headers)
    with account_scope(owner), factory.begin() as db:
        paths = [Path(db.get(ImportTask, row["task_id"]).files[0].file_path) for row in (first, second)]
        legacy_delete(db, first["candidate_id"])
        receipts = select(AuditLog).where(AuditLog.action.in_(["candidate.created", "candidate.deleted"]))
    day = datetime.now(timezone.utc)
    blocked = set(paths if both_busy else paths[:1])
    unlink = Path.unlink
    def busy(file, *args, **kwargs):
        if file in blocked:
            raise PermissionError("测试文件暂被占用")
        return unlink(file, *args, **kwargs)
    with monkeypatch.context() as lock:
        lock.setattr(Path, "unlink", busy)
        for record, status in ((first, 202), (second, 202 if both_busy else 200)):
            result = client.post(f"/api/import/tasks/{record['task_id']}/purge", headers=headers, data={"confirm": "DELETE"})
            assert result.status_code == status
        if both_busy:
            blocked.remove(paths[0])
        day += timedelta(days=8)
        monkeypatch.setattr(privacy, "utc_now", lambda: day)
        with factory() as db:
            assert privacy.finish_file_removals(db) == 1 and {p for p in paths if p.exists()} == blocked
            privacy.expire_purged_audits(db)
            logs = db.scalars(receipts).all()
            assert len(logs) == 2 and all(log.purged_at is None for log in logs)
    with factory() as db:
        assert privacy.finish_file_removals(db) == 0 and not any(p.exists() for p in paths)
        assert [log.purged_at for log in db.scalars(receipts)] == [day.replace(tzinfo=None)] * 2
        day += timedelta(days=7)
        privacy.expire_purged_audits(db)
        assert not db.scalars(receipts).all()


def test_busy_file_starts_audit_retention_only_after_cleanup(secure_env, monkeypatch):
    client, _, headers, _, factory, (owner, _) = secure_env
    first = upload(client, headers)
    with account_scope(owner), factory() as db:
        file = Path(db.get(ImportTask, first["task_id"]).files[0].file_path)
    day = datetime.now(timezone.utc)
    unlink = Path.unlink
    def busy(path, *args, **kwargs):
        if path == file:
            raise PermissionError("测试文件占用中")
        return unlink(path, *args, **kwargs)
    with monkeypatch.context() as busy_file:
        busy_file.setattr(Path, "unlink", busy)
        response = client.post(f"/api/candidates/{first['candidate_id']}/delete", headers=headers, data={"confirm": "DELETE"})
        assert response.status_code == 202
        with factory() as db:
            receipt_id = db.scalar(select(AuditLog.id).where(AuditLog.action == "candidate.deleted"))
            monkeypatch.setattr(privacy, "utc_now", lambda: day + timedelta(days=8))
            assert privacy.finish_file_removals(db) == 1 and file.exists()
            privacy.expire_purged_audits(db)
            receipt = db.get(AuditLog, receipt_id)
            assert receipt is not None and receipt.purged_at is None
    with factory() as db:
        assert privacy.finish_file_removals(db) == 0 and not file.exists()
        assert db.get(AuditLog, receipt_id).purged_at == (day + timedelta(days=8)).replace(tzinfo=None)
        monkeypatch.setattr(privacy, "utc_now", lambda: day + timedelta(days=14))
        privacy.expire_purged_audits(db)
        assert db.get(AuditLog, receipt_id)
        monkeypatch.setattr(privacy, "utc_now", lambda: day + timedelta(days=15))
        privacy.expire_purged_audits(db)
        assert db.get(AuditLog, receipt_id) is None


def test_one_attachment_request_leaves_unrelated_queue_to_worker(secure_env):
    client, _, headers, _, factory, _ = secure_env
    current = upload(client, headers)
    names = {f"pending-{index}.txt" for index in range(50)}
    with factory.begin() as db:
        for name in names:
            (privacy.imports.UPLOAD_DIR / name).write_text("fixture")
            db.add(PendingUploadRemoval(filename=name))
    response = client.post(f"/api/candidates/{current['candidate_id']}/delete", headers=headers, data={"confirm": "DELETE"})
    assert response.status_code == 200
    with factory() as db:
        assert set(db.scalars(select(PendingUploadRemoval.filename))) == names
        assert all((privacy.imports.UPLOAD_DIR / name).exists() for name in names)
        assert privacy.finish_file_removals(db) == 0
        assert all(not (privacy.imports.UPLOAD_DIR / name).exists() for name in names)


def test_upgrade_waits_for_all_preexisting_files_only(secure_env, monkeypatch):
    _, _, _, _, factory, (owner, _) = secure_env
    day = datetime.now(timezone.utc)
    past = day - timedelta(days=12)
    uploads = privacy.imports.UPLOAD_DIR
    uploads.mkdir(exist_ok=True)
    monkeypatch.setattr(config, "UPLOAD_DIR", uploads)
    names = ["old-one.txt", "old-two.txt"]
    with factory.begin() as db:
        for name in names:
            (uploads / name).write_text("fixture")
            db.add(PendingUploadRemoval(filename=name))
        old = AuditLog(owner_user_id=owner, actor="HR", action="candidate.deleted", entity_type="candidate",
                       entity_id=17, purged_at=past)
        db.add(old)
        engine = db.get_bind()
    with engine.begin() as conn:
        conn.exec_driver_sql("DELETE FROM app_schema_versions WHERE version=9")
        conn.exec_driver_sql("DROP TABLE pending_purge_files")
        conn.exec_driver_sql("DROP TABLE pending_purge_audits")
        conn.exec_driver_sql("DROP INDEX ix_pending_upload_removals_file_identity")
        conn.exec_driver_sql("ALTER TABLE pending_upload_removals DROP COLUMN file_identity")
    init_db(engine)
    init_db(engine)
    with factory.begin() as db:
        assert db.get(AuditLog, old.id).purged_at is None
        unrelated = AuditLog(owner_user_id=owner, actor="HR", action="candidate.deleted", entity_type="candidate",
                             entity_id=18, purged_at=past)
        db.add(unrelated)
    with factory() as db:
        monkeypatch.setattr(privacy, "utc_now", lambda: day)
        assert privacy.finish_file_removals(db, {names[0]}) == 0
        privacy.expire_purged_audits(db)
        assert db.get(AuditLog, unrelated.id) is None
        assert db.get(AuditLog, old.id).purged_at is None
        day += timedelta(days=10)
        assert privacy.finish_file_removals(db, {names[1]}) == 0
        assert db.get(AuditLog, old.id).purged_at == day.replace(tzinfo=None)
        day += timedelta(days=6)
        privacy.expire_purged_audits(db)
        assert db.get(AuditLog, old.id)
        day += timedelta(days=1)
        privacy.expire_purged_audits(db)
        assert db.get(AuditLog, old.id) is None
