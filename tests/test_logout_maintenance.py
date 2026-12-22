import sys

from sqlalchemy import select

from app import accounts
from app.models import AuditLog, LoginSession
from tests.test_account_isolation import secure_env


def test_logout_all_does_not_need_writable_backup(secure_env, monkeypatch, capsys):
    _, other, _, _, factory, (owner, _) = secure_env
    # 模拟业务库尚未升级：强制退出只依赖审计的基础字段。
    with factory.kw["bind"].begin() as connection:
        connection.exec_driver_sql("ALTER TABLE audit_logs DROP COLUMN details")
        connection.exec_driver_sql("ALTER TABLE users RENAME COLUMN offer_approver_id TO unused")

    def unavailable(*_):
        raise PermissionError("备份目录只读")
    monkeypatch.setattr(accounts, "backup_database", unavailable)
    monkeypatch.setattr(accounts, "engine", factory.kw["bind"])
    monkeypatch.setattr(accounts, "SessionLocal", factory)
    monkeypatch.setattr(sys, "argv", ["accounts", "logout-all", "owner-a"])
    accounts.main()
    assert "备份" not in capsys.readouterr().out
    with factory() as db:
        assert db.scalar(select(LoginSession.id).where(LoginSession.user_id == owner)) is None
        assert db.scalar(select(AuditLog.id).where(AuditLog.action == "account.sessions_revoked", AuditLog.owner_user_id == owner))
    with factory.kw["bind"].begin() as connection:
        connection.exec_driver_sql("ALTER TABLE users RENAME COLUMN unused TO offer_approver_id")
    assert other.get("/api/candidates").status_code == 200
