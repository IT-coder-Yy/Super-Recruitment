from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from sqlalchemy import select

from app import config
from app.db import init_db
from app.models import AuditLog, ImportTask, PendingUploadRemoval
from app.ownership import account_scope
from app.services import privacy
from tests.test_account_isolation import secure_env, upload
from tests.test_privacy_review import legacy_delete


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
