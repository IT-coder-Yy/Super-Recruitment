from datetime import datetime, timedelta, timezone
from pathlib import Path
import os
import sqlite3

import pytest
from sqlalchemy import select, update

from app.db import create_db_engine, init_db
from app.migrations import expire_backups
from app.models import Application, ApplicationStatus, AuditLog, Candidate, ExamResource, FollowUpStatus, FollowUpTask, ImportTask, Notification, NotificationStatus
from app.ownership import account_scope
from app.services.followups import scan_followups
from app.services.periodic import run_account_followups
from app.services.privacy import expire_purged_audits
from app.services.workflow import get_or_create_follow_up, resolve_follow_up
from tests.test_account_isolation import secure_env, upload


def notice(kind, key, label, status=NotificationStatus.SENT):
    return Notification(target_type=kind, target_id=key, recipient=label+"@example.test", content=label,
                        channel="email", status=status)


def legacy_delete(db, cid):
    db.add(AuditLog(actor="HR", action="candidate.deleted", entity_type="candidate", entity_id=cid))
    db.flush()
    db.delete(db.get(Candidate, cid))
    # 模拟旧库允许复用已删除编号，继续覆盖历史同号记录的归属判断。
    db.connection().exec_driver_sql("DELETE FROM sqlite_sequence WHERE name IN ('candidates', 'applications')")


def test_legacy_purge_removes_confirmed_reminders_and_delivery_copies(secure_env):
    client, _, headers, _, factory, (owner, _) = secure_env
    record = upload(client, headers)
    cid, aid, tid = (record[key] for key in ("candidate_id", "application_id", "task_id"))
    with account_scope(owner), factory.begin() as db:
        follow = FollowUpTask(target_type="application", target_id=aid, rule_code="demo", window_key="day", reminder_draft="old-copy")
        db.add(follow)
        db.flush()
        db.add_all([notice("application", aid, "old-copy"), notice("follow_up", follow.id, "old-copy"),
                    AuditLog(actor="HR", action="offer.created", entity_type="offer", entity_id=17, after_data={"application_id":aid})])
        db.flush()
        db.add(notice("offer", 17, "old-copy"))
        db.flush()
        legacy_delete(db, cid)
    with account_scope(owner), factory.begin() as db:
        later = notice("application", aid, "later")
        db.add_all([later, notice("follow_up", follow.id, "later-reminder-for-old-copy")])
    assert client.post(f"/api/import/tasks/{tid}/purge", headers=headers, data={"confirm":"DELETE"}).status_code == 200
    with account_scope(owner), factory() as db:
        assert db.scalars(select(Notification.content)).all() == ["later"]
        assert db.get(FollowUpTask, follow.id) is None
    assert "old-copy" not in client.get("/notifications").text


@pytest.mark.parametrize("same_second", [False, True])
def test_old_followup_cannot_target_a_reused_application(secure_env, same_second):
    client, _, headers, _, factory, (owner, _) = secure_env
    first = upload(client, headers)
    aid = first["application_id"]
    with account_scope(owner), factory.begin() as db:
        task, _ = get_or_create_follow_up(db, dict(target_type="application", target_id=aid,
                                                   rule_code="new_resume_pending", window_key="old"))
        failed = Notification(target_type="follow_up", target_id=task.id, channel="wecom",
                              status=NotificationStatus.FAILED, content="原提醒")
        db.add(failed)
        legacy_delete(db, first["candidate_id"])
    second = upload(client, headers, name="后来的人", phone="13900002222")
    assert aid == second["application_id"]
    if same_second:
        with factory.begin() as db:
            created = db.get(FollowUpTask, task.id).created_at = db.get(Application, aid).created_at
            db.execute(update(AuditLog).where(AuditLog.action.in_(["application.created", "follow_up.created"]))
                       .values(created_at=created))
    table = client.get("/follow-ups").text.split("<tbody>")[1].split("</tbody>")[0]
    assert "关联档案不可用" in table and "后来的人" not in table and "href=" not in table
    assert not client.get("/api/follow-ups?recruitment_type=autumn").json()
    assert client.post(f"/api/notifications/{failed.id}/retry", headers=headers).status_code == 409
    assert client.post(f"/api/candidates/{second['candidate_id']}/archive", headers=headers, data={"archived": True}).is_success
    with factory() as db:
        assert db.get(FollowUpTask, task.id).status == FollowUpStatus.OPEN


@pytest.mark.parametrize("scenario", ["same_hr", "other_hr", "resolved_only"])
def test_reused_application_gets_its_own_onboarding_reminder(secure_env, monkeypatch, scenario):
    a, b, ha, hb, factory, (owner, other) = secure_env
    now = datetime.now(timezone.utc)
    day = (now + timedelta(days=2)).date().isoformat()
    first = upload(a, ha)
    aid = first["application_id"]
    reminder, = scan_followups([{"id": aid, "status": "onboarding", "onboarding_date": day}], now=now)
    with account_scope(owner), factory.begin() as db:
        fields = dict(target_type="application", target_id=aid, rule_code=reminder["rule_code"],
                      window_key=reminder["window_key"])
        if scenario == "resolved_only":
            old = FollowUpTask(**fields)  # 旧库只留下办结审计
            db.add(old)
            db.flush()
            resolve_follow_up(db, old.id, actor="HR")
        else:
            old, _ = get_or_create_follow_up(db, fields)
        legacy_delete(db, first["candidate_id"])
    client, headers, user = (b, hb, other) if scenario == "other_hr" else (a, ha, owner)
    assert upload(client, headers, name="后来的人", phone="13900002222")["application_id"] == aid
    with account_scope(user), factory.begin() as db:
        current = db.get(Application, aid)
        if scenario == "resolved_only":
            stamp = now.replace(microsecond=0)
            current.created_at = db.get(FollowUpTask, old.id).created_at = stamp
            db.execute(update(AuditLog).where(AuditLog.action.in_(["application.created", "follow_up.resolved"]))
                       .values(created_at=stamp))
        current.status = ApplicationStatus.ONBOARDING
        current.extra_data = {"onboarding": {"expected_date": day}}
    sent = []
    monkeypatch.setattr("app.services.offers.send_wecom_notification", lambda text: sent.append(text) or {"ok": True})
    assert run_account_followups(factory, now=now) == 1
    assert run_account_followups(factory, now=now) == 0
    assert len(sent) == 1 and "后来的人" in sent[0]
    with factory() as db:
        assert db.get(FollowUpTask, old.id).status == FollowUpStatus.RESOLVED
        task = db.scalars(select(FollowUpTask).filter_by(status=FollowUpStatus.OPEN)).one()
        assert (task.owner_user_id, task.target_id) == (user, aid)


def test_simultaneous_followups_require_audit_order(secure_env):
    client, _, headers, _, factory, (owner, _) = secure_env
    aid = upload(client, headers)["application_id"]
    with account_scope(owner), factory.begin() as db:
        target = dict(target_type="application", target_id=aid, rule_code="new_resume_pending",
                      created_at=db.get(Application, aid).created_at)
        get_or_create_follow_up(db, dict(target, window_key="known"))
        db.add(FollowUpTask(**target, window_key="unknown"))
        later = FollowUpTask(**target, window_key="resolved_after")
        db.add(later)
        db.flush()
        resolve_follow_up(db, later.id, actor="HR")
    rows = client.get("/follow-ups").context["tasks"]
    assert {row.FollowUpTask.window_key: row.application_id for row in rows} == {
        "known": aid, "unknown": None, "resolved_after": None,
    }


def test_purge_current_reused_ids_preserves_earlier_lifetime(secure_env):
    client, _, headers, _, factory, (owner, _) = secure_env
    first = upload(client, headers)
    with account_scope(owner), factory.begin() as db:
        logs = db.scalars(select(AuditLog).where(AuditLog.action.in_(["candidate.created","application.created"]))).all()
        earlier = notice("application", first["application_id"], "first")
        db.add(earlier)
        db.flush()
        legacy_delete(db, first["candidate_id"])
    second = upload(client, headers, name="后来的人", phone="13900002222")
    assert (first["candidate_id"], first["application_id"]) == (second["candidate_id"], second["application_id"])
    assert client.post(f"/api/candidates/{second['candidate_id']}/delete", headers=headers, data={"confirm":"DELETE"}).status_code == 200
    with account_scope(owner), factory() as db:
        assert all(db.get(AuditLog, row.id).after_data for row in logs)
        assert db.get(Notification, earlier.id)


@pytest.mark.parametrize("hardlink", [False, True], ids=["dot-path", "hardlink"])
def test_purge_keeps_attachment_referenced_through_equivalent_path(secure_env, hardlink):
    client, _, headers, _, factory, (owner, other) = secure_env
    record = upload(client, headers)
    with account_scope(owner), factory() as db:
        file = Path(db.get(ImportTask, record["task_id"]).files[0].file_path)
    if hardlink:
        alias = file.with_name("exam-copy.txt")
        os.link(file, alias)
        reference = str(alias)
    else:
        reference = file.parent.as_posix() + "/./" + file.name
    with account_scope(other), factory.begin() as db:
        db.add(ExamResource(kind="assessment", title="共用资料", url="", file_path=reference))
    assert client.post(f"/api/candidates/{record['candidate_id']}/delete", headers=headers, data={"confirm":"DELETE"}).status_code == 202
    assert file.is_file()


def test_import_page_reaches_old_orphans(secure_env):
    client, _, _, _, factory, (owner, _) = secure_env
    with account_scope(owner), factory.begin() as db:
        old = ImportTask(status="confirmed")
        db.add(old)
        db.flush()
        db.add_all([ImportTask() for _ in range(50)])
    first, second = client.get("/import").text, client.get("/import?page=2").text
    assert 'rel="next"' in first and f'data-import-row="{old.id}"' not in first
    assert f'/api/import/tasks/{old.id}/purge' in second and 'rel="prev"' in second
    assert [row["id"] for row in client.get("/api/import/tasks?page=2").json()] == [old.id]


def test_unmanifested_legacy_backup_requires_proof_of_origin(tmp_path, monkeypatch):
    database = tmp_path/"recruitment.db"
    engine = create_db_engine("sqlite:///"+database.as_posix())
    folder = tmp_path/"backups"
    folder.mkdir()
    def make(days, name):
        stamp = (datetime.now(timezone.utc)-timedelta(days=days)).strftime("%Y%m%dT%H%M%SZ")
        backup = folder/f"{name}-{stamp}-12345678.db"
        with sqlite3.connect(backup) as conn:
            conn.execute("CREATE TABLE candidates(id INTEGER PRIMARY KEY)")
        conn.close()
        backup.with_suffix(".files").mkdir()
        (backup.with_suffix(".files")/"sample.txt").write_text("fixture",encoding="utf8")
        return backup
    old, recent, foreign = make(8,"recruitment"), make(1,"recruitment"), make(8,"foreign")
    monkeypatch.setenv("BACKUP_RETENTION_DAYS","7")
    with pytest.warns(UserWarning, match="缺少来源凭证"):
        expire_backups(engine)
    assert old.exists() and old.with_suffix(".files").is_dir()
    assert recent.exists() and foreign.exists()
    ambiguous = make(9, "recruitment")
    (tmp_path / "recruitment.sqlite").touch()
    with pytest.warns(UserWarning, match="缺少来源凭证"):
        expire_backups(engine)
    assert ambiguous.exists() and ambiguous.with_suffix(".files").is_dir()
    engine.dispose()


def test_minimal_audit_expires_from_purge_independently_of_backup(secure_env, monkeypatch):
    client, _, headers, _, factory, (owner, _) = secure_env
    record = upload(client, headers)
    assert client.post(f"/api/candidates/{record['candidate_id']}/delete", headers=headers,
                       data={"confirm":"DELETE"}).status_code == 200
    now = datetime.now(timezone.utc)
    with account_scope(owner), factory.begin() as db:
        cleared = db.scalars(select(AuditLog).where(AuditLog.purged_at.is_not(None))).all()
        assert {row.action for row in cleared} >= {"candidate.created","candidate.deleted","import_task.confirmed"}
        assert all(row.before_data is row.after_data is row.details is None for row in cleared)
        old, recent = cleared[:2]
        old.purged_at, recent.purged_at = now-timedelta(days=8), now-timedelta(days=6)
        untouched = AuditLog(actor="HR", action="account.created", entity_type="user", entity_id=owner,
                             after_data={"current":True}, created_at=now-timedelta(days=20))
        db.add(untouched)
    monkeypatch.setenv("BACKUP_RETENTION_DAYS","1")
    with factory() as db:
        monkeypatch.setenv("AUDIT_RETENTION_DAYS","14")
        expire_purged_audits(db)
        assert db.get(AuditLog, old.id)
        monkeypatch.delenv("AUDIT_RETENTION_DAYS")
        expire_purged_audits(db)
        assert db.get(AuditLog, old.id) is None
        assert db.get(AuditLog, recent.id) and db.get(AuditLog, untouched.id).after_data == {"current":True}


def test_legacy_sending_notification_keeps_purge_atomic(secure_env):
    client, _, headers, _, factory, (owner, _) = secure_env
    record = upload(client, headers)
    with account_scope(owner), factory.begin() as db:
        task = FollowUpTask(target_type="application", target_id=record["application_id"], rule_code="demo", window_key="day")
        db.add(task)
        db.flush()
        db.add(notice("follow_up", task.id, "sending", NotificationStatus.SENDING))
        db.flush()
        legacy_delete(db, record["candidate_id"])
    assert client.post(f"/api/import/tasks/{record['task_id']}/purge", headers=headers, data={"confirm":"DELETE"}).status_code == 409
    with factory() as db:
        assert db.get(ImportTask, record["task_id"]) and db.get(FollowUpTask, task.id)


def test_two_legacy_imports_remain_purgeable_across_retention(secure_env):
    client, _, headers, _, factory, (owner, _) = secure_env
    first, second = upload(client, headers), upload(client, headers)
    cid = first["candidate_id"]
    assert cid == second["candidate_id"]
    with account_scope(owner), factory.begin() as db:
        legacy_delete(db, cid)
    first_url = f"/api/import/tasks/{first['task_id']}/purge"
    second_url = f"/api/import/tasks/{second['task_id']}/purge"
    assert client.post(first_url, headers=headers, data={"confirm": "DELETE"}).status_code == 200
    with account_scope(owner), factory.begin() as db:
        db.execute(update(AuditLog).where(AuditLog.purged_at.is_not(None)).values(
            purged_at=datetime.now(timezone.utc) - timedelta(days=8)))
        expire_purged_audits(db)
    assert client.post(second_url, headers=headers, data={"confirm": "DELETE"}).status_code == 200
    with account_scope(owner), factory() as db:
        boundaries = db.scalars(select(AuditLog).where(AuditLog.entity_type == "candidate", AuditLog.entity_id == cid)).all()
        assert {log.action for log in boundaries} == {"candidate.created", "candidate.deleted"}
        assert all(log.purged_at is not None for log in boundaries)


def test_upgrade_dates_only_proven_old_purges(secure_env):
    _, _, _, _, factory, (owner, other) = secure_env
    old = datetime.now(timezone.utc) - timedelta(days=9)
    with factory.begin() as db:
        def event(action, account=owner, snapshot=None, key=41):
            row = AuditLog(actor="HR", action=action, entity_type=action.split(".")[0], entity_id=key,
                           owner_user_id=account, created_at=old, after_data=snapshot)
            db.add(row)
            db.flush()
            return row.id
        born, cleared = event("candidate.created"), event("candidate.deleted")
        active = event("candidate.created", snapshot={"name": "fixture"})
        other_born = event("candidate.created", account=other)
        older_delete = event("candidate.deleted", account=other, snapshot={"old": True})
        uncertain = event("candidate.deleted", account=other, key=42)
        event("import_task.purged", account=other)
        engine = db.get_bind()
    with engine.begin() as connection:
        connection.exec_driver_sql("DROP INDEX ix_audit_purged_at_owner")
        connection.exec_driver_sql("ALTER TABLE audit_logs DROP COLUMN purged_at")
    upgraded = datetime.now(timezone.utc).replace(tzinfo=None)
    init_db(engine)
    with factory() as db:
        assert db.get(AuditLog, cleared).purged_at == old.replace(tzinfo=None)
        expire_purged_audits(db)
        assert all(db.get(AuditLog, key) is None for key in (born, cleared))
        assert all(db.get(AuditLog, key).purged_at is None for key in (active, other_born, older_delete))
        assert db.get(AuditLog, uncertain).purged_at >= upgraded
