from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
import json
import os
import sqlite3

import pytest
from sqlalchemy import select

from app import migrations
from app.db import create_db_engine, init_db
from app.models import (Application, ApplicationStatus, AuditLog, Candidate, ExamResource, ImportTask, ImportTaskStatus,
                        Offer, OnboardingTask, PendingUploadRemoval, User)
from app.ownership import account_scope
from app.services.offers import confirm_onboarding_task
from app.services.privacy import expire_purged_audits, finish_file_removals
from tests.test_account_isolation import secure_env, upload
from tests.test_privacy_review import legacy_delete


def purge(client, headers, entity):
    return client.post("/api/" + entity, headers=headers, data={"confirm": "DELETE"})


@pytest.mark.parametrize(("status", "same_time"), [(ImportTaskStatus.UPLOADED, False),
                         (ImportTaskStatus.CONFIRMED, False), (ImportTaskStatus.CONFIRMED, True)])
def test_reused_import_id_keeps_new_task(secure_env, status, same_time):
    client, _, headers, _, factory, (owner, _) = secure_env
    record = upload(client, headers)
    with account_scope(owner), factory.begin() as db:
        db.delete(db.get(ImportTask, record["task_id"]))
    with account_scope(owner), factory.begin() as db:
        new = ImportTask(id=record["task_id"], status=status, job_title="另一笔导入")
        if same_time:
            new.created_at = db.get(Candidate, record["candidate_id"]).sources[0].created_at
        db.add(new)
        db.flush()
        assert new.id == record["task_id"]
        if same_time:
            db.add(AuditLog(actor="HR", action="import_task.confirmed", entity_type="import_task", entity_id=new.id,
                            after_data={"candidate_id": record["candidate_id"] + 1, "application_id": 90}))
    assert purge(client, headers, f"candidates/{record['candidate_id']}/delete").status_code == 200
    with factory() as db:
        assert db.get(ImportTask, new.id).job_title == "另一笔导入"


@pytest.mark.parametrize("has_link", [True, False])
def test_legacy_import_with_tied_time_requires_confirmation(secure_env, has_link):
    client, _, headers, _, factory, (owner, _) = secure_env
    record = upload(client, headers)
    with account_scope(owner), factory.begin() as db:
        task = db.get(ImportTask, record["task_id"])
        task.created_at = db.get(Candidate, record["candidate_id"]).sources[0].created_at
        task.confirmed_application_id = None
        if not has_link:
            db.scalar(select(AuditLog).where(AuditLog.action == "import_task.confirmed")).after_data = None
    response = purge(client, headers, f"candidates/{record['candidate_id']}/delete")
    assert response.status_code == (200 if has_link else 409)
    with factory() as db:
        assert (db.get(ImportTask, task.id) is None) == has_link
        assert (db.get(Candidate, record["candidate_id"]) is None) == has_link


def test_unattributed_application_birth_cannot_widen_purge(secure_env):
    client, _, headers, _, factory, (owner, _) = secure_env
    record = upload(client, headers)
    with account_scope(owner), factory.begin() as db:
        app_birth = db.scalar(select(AuditLog).where(AuditLog.action == "application.created"))
        confirmed = db.scalar(select(AuditLog).where(AuditLog.action == "import_task.confirmed"))
        app_birth.after_data = {}
        # 构造旧库中只有秒级时间、前一代投递备注紧邻本次确认的情况。
        confirmed.action = "application.note"
        confirmed.entity_type, confirmed.entity_id = "application", record["application_id"]
        confirmed.after_data = {"note": "上一笔投递"}
        db.add(AuditLog(actor="HR", action="import_task.confirmed", entity_type="import_task",
                        entity_id=record["task_id"], created_at=confirmed.created_at,
                        after_data={"application_id": record["application_id"], "candidate_id": record["candidate_id"]}))
        db.flush()
        legacy_delete(db, record["candidate_id"])
    assert purge(client, headers, f"import/tasks/{record['task_id']}/purge").status_code == 200
    with factory() as db:
        assert db.get(AuditLog, confirmed.id).after_data == {"note": "上一笔投递"}
        assert db.get(AuditLog, confirmed.id).purged_at is None


@pytest.mark.parametrize(("exam_first", "busy_alias"), [(False, False), (True, False), (False, True)])
def test_hardlinks_cleaned_after_last_reference(secure_env, exam_first, busy_alias):
    client, other, headers, other_headers, factory, (owner, examiner) = secure_env
    record = upload(client, headers)
    with account_scope(owner), factory() as db:
        source = Path(db.get(ImportTask, record["task_id"]).files[0].file_path)
    alias = source.with_name("shared-paper.txt")
    os.link(source, alias)
    with account_scope(examiner), factory.begin() as db:
        resource = ExamResource(kind="assessment", title="试卷", url="", file_path=str(alias))
        db.add(resource)
        db.flush()
    candidate_url = f"candidates/{record['candidate_id']}/delete"
    exam_url = f"/api/exams/resources/{resource.id}/delete"
    if exam_first:
        assert other.post(exam_url, headers=other_headers).status_code in (200, 202)
        assert source.is_file()
        assert purge(client, headers, candidate_url).status_code == 200
    else:
        response = purge(client, headers, candidate_url)
        assert alias.is_file()
        with factory() as db:
            if source.exists():
                assert db.get(PendingUploadRemoval, source.name) is not None and response.status_code == 202
        if busy_alias:
            unlink = Path.unlink
            def busy(path, *args, **kwargs):
                if path == alias:
                    raise PermissionError("测试硬链接暂时被占用")
                return unlink(path, *args, **kwargs)
            with patch.object(Path, "unlink", busy):
                assert other.post(exam_url, headers=other_headers).status_code == 202
            with factory() as db:
                receipt = select(AuditLog).where(AuditLog.action == "candidate.deleted")
                assert db.scalar(receipt).purged_at is None
                assert finish_file_removals(db) == 0
                db.expire_all()
                assert db.scalar(receipt).purged_at is not None
        else:
            assert other.post(exam_url, headers=other_headers).status_code == 200
    assert not source.exists() and not alias.exists()
    with factory() as db:
        assert finish_file_removals(db) == 0


@pytest.mark.parametrize("linked", [True, False])
def test_legacy_onboarding_note_is_cleared_or_reported(secure_env, linked):
    client, _, headers, _, factory, (owner, _) = secure_env
    record = upload(client, headers)
    with account_scope(owner), factory.begin() as db:
        aid = record["application_id"]
        db.get(Application, aid).status = ApplicationStatus.ONBOARDING
        offer = Offer(application_id=aid, candidate_name="虚构人", job_title="虚构岗位", content="虚构")
        db.add(offer)
        db.flush()
        task = OnboardingTask(offer_id=offer.id, application_id=aid, title="虚构任务")
        db.add(task)
        db.flush()
        confirm_onboarding_task(db, task.id, note="虚构入职备注")
        log = db.scalar(select(AuditLog).where(AuditLog.action == "onboarding_task.completed"))
        data = {"note": "虚构入职备注"}
        if not linked:
            log.after_data = data
        other = AuditLog(actor="HR", action="onboarding_task.completed", entity_type="onboarding_task",
                         entity_id=92, after_data={"application_id": aid + 1, "note": "其他备注"})
        db.add(other)
        db.flush()
        legacy_delete(db, record["candidate_id"])
    response = purge(client, headers, f"import/tasks/{record['task_id']}/purge")
    with factory() as db:
        saved = db.get(AuditLog, log.id)
        assert db.get(AuditLog, other.id).after_data["note"] == "其他备注"
        if linked:
            assert response.status_code == 200 and saved.after_data is None and saved.purged_at is not None
        else:
            assert response.status_code == 409 and str(log.id) in response.json()["detail"]
            assert db.get(ImportTask, record["task_id"]) and saved.after_data == data and saved.purged_at is None


def test_foreign_unmanifested_backup_outlives_moved_source(tmp_path):
    current, moved = tmp_path / "staff.db", tmp_path / "staff.sqlite"
    for path in (current, moved):
        with sqlite3.connect(path) as db:
            db.execute("CREATE TABLE fixture(value TEXT)")
            db.execute("INSERT INTO fixture VALUES (?)", (path.name,))
        db.close()
    folder = tmp_path / "backups"
    folder.mkdir()
    backup = folder / "staff-20000101T000000Z-12345678.db"
    backup.write_bytes(moved.read_bytes())
    assets = backup.with_suffix(".files")
    assets.mkdir()
    moved.rename(tmp_path / "moved.sqlite")
    with pytest.warns(UserWarning, match="缺少来源凭证"):
        migrations.expire_backups(create_db_engine("sqlite:///" + current.as_posix()))
    assert backup.is_file() and assets.is_dir()


@pytest.mark.parametrize("manifest", [True, False])
def test_registered_backup_expires_after_directory_move(tmp_path, monkeypatch, manifest):
    old = tmp_path / "old"
    old.mkdir()
    database = old / "staff.db"
    with sqlite3.connect(database) as db:
        db.execute("CREATE TABLE fixture(value TEXT)")
    db.close()
    engine = create_db_engine("sqlite:///" + database.as_posix())
    class LastMonth(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.now(tz) - timedelta(days=30)
    with monkeypatch.context() as scoped:
        scoped.setattr(migrations, "datetime", LastMonth)
        scoped.setattr(migrations.config, "UPLOAD_DIR", old / "uploads")
        scoped.setattr(migrations.config, "DATA_DIR", old)
        scoped.setattr(migrations.config, "ENV_FILE", old / "runtime.env")
        scoped.setenv("BACKUP_RETENTION_DAYS", "90")
        backup = migrations.backup_database(engine)
    engine.dispose()
    if not manifest:
        backup.with_suffix(".json").unlink()
    other = create_db_engine("sqlite:///" + (old / "staff.sqlite").as_posix())
    init_db(other)
    migrations.expire_backups(other)
    assert backup.is_file()
    other.dispose()
    new = tmp_path / "new"
    old.rename(new)
    migrations.expire_backups(create_db_engine("sqlite:///" + (new / database.name).as_posix()))
    assert not any((new / "backups" / backup.name).with_suffix(ext).exists() for ext in (".db", ".files", ".json"))


def test_relocated_old_manifest_accepts_only_verified_original_path(tmp_path, monkeypatch):
    database = tmp_path / "staff.db"
    engine = create_db_engine("sqlite:///" + database.as_posix())
    init_db(engine)
    folder = tmp_path / "backups"
    folder.mkdir(exist_ok=True)
    backup = folder / "staff-20000101T000000Z-12345678.db"
    backup.touch()
    previous = str(tmp_path / "original" / database.name)
    backup.with_suffix(".json").write_text(json.dumps({"database": backup.name, "created_at": "20000101T000000Z",
                                                       "original_database": previous}), encoding="utf8")
    migrations.expire_backups(engine)
    assert backup.exists()
    monkeypatch.setenv("BACKUP_PREVIOUS_DATABASE_PATH", previous)
    migrations.expire_backups(engine)
    assert not backup.exists()
    engine.dispose()


def test_unreadable_backup_scan_keeps_startup_running(tmp_path, monkeypatch):
    import app.main as main
    from sqlalchemy.orm import sessionmaker
    engine = create_db_engine("sqlite:///" + (tmp_path / "staff.db").as_posix())
    init_db(engine)
    backups = tmp_path / "backups"
    backups.mkdir(exist_ok=True)
    monkeypatch.setattr(main, "SessionLocal", sessionmaker(engine))
    monkeypatch.setattr(main, "init_db", lambda: init_db(engine))
    original = Path.iterdir
    def deny(path):
        if path.is_dir() and path.samefile(backups):
            raise PermissionError("测试目录不可列举")
        return original(path)
    with patch.object(Path, "iterdir", deny), pytest.warns(UserWarning, match="备份"):
        main.startup()
    engine.dispose()


def test_ownerless_receipts_survive_upgrade_and_expiry(secure_env):
    from app.accounts import assign_data
    _, _, _, _, factory, (owner, _) = secure_env
    past = datetime.now(timezone.utc) - timedelta(days=20)
    with factory.begin() as db:
        row = AuditLog(actor="HR", action="candidate.deleted", entity_type="candidate", entity_id=65, created_at=past)
        db.add(row)
        db.flush()
        engine = db.get_bind()
    with engine.begin() as conn:
        conn.exec_driver_sql("DROP INDEX ix_audit_purged_at_owner")
        conn.exec_driver_sql("ALTER TABLE audit_logs DROP COLUMN purged_at")
    init_db(engine)
    with factory() as db:
        assert db.get(AuditLog, row.id).purged_at is None
        # 旧版本已错误登记过的到期时间也必须能纠正。
        db.get(AuditLog, row.id).purged_at = past
        db.commit()
        expire_purged_audits(db)
        assert db.get(AuditLog, row.id).purged_at is None
        db.get(AuditLog, row.id).purged_at = past
        db.flush()
        assign_data(db, db.get(User, owner))
        db.commit()
        expire_purged_audits(db)
        db.expire_all()
        assert db.get(AuditLog, row.id).owner_user_id == owner and db.get(AuditLog, row.id).purged_at is None
