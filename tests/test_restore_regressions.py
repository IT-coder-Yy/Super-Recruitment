"""恢复旧附件路径时必须只读取备份副本，不能回到原目录。"""
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from app.backup_paths import file_identity, path_key
from app.services.imports import build_rule_parse, extract_text_from_file
from scripts.restore_backup import restore


def test_retention_uses_configured_days_and_only_our_backup_sets(tmp_path, monkeypatch):
    from app.db import create_db_engine
    from app.migrations import expire_backups
    database = tmp_path / "recruitment.db"
    engine = create_db_engine("sqlite:///" + database.as_posix())
    folder = tmp_path / "backups"
    folder.mkdir()
    def backup(age, origin):
        stamp = (datetime.now(timezone.utc) - timedelta(days=age)).strftime("%Y%m%dT%H%M%SZ")
        db = folder / f"recruitment-{stamp}-abcdef01.db"
        db.touch()
        db.with_suffix(".files").mkdir()
        db.with_suffix(".json").write_text(json.dumps({"database": db.name, "created_at": stamp,
                                                      "original_database": str(origin)}), encoding="utf-8")
        return db
    expired = backup(8, database)
    nested = expired.with_suffix(".files") / "uploads" / "resume.txt"
    nested.parent.mkdir()
    nested.write_text("synthetic")
    for item in (nested, expired, expired.with_suffix(".json")):
        item.chmod(0o444)
    recent = backup(6, database)
    foreign = backup(12, tmp_path / "unrelated.db")
    monkeypatch.setenv("BACKUP_RETENTION_DAYS", "14")
    expire_backups(engine)
    assert expired.is_file()
    monkeypatch.delenv("BACKUP_RETENTION_DAYS")
    expire_backups(engine)
    assert all(not expired.with_suffix(suffix).exists() for suffix in (".db", ".files", ".json"))
    assert recent.is_file() and foreign.is_file()
    engine.dispose()


def test_interrupted_backup_expires_with_its_attachments(tmp_path, monkeypatch):
    from app import migrations
    from app.db import create_db_engine
    database = tmp_path / "instance.db"
    with sqlite3.connect(database) as db:
        db.execute("CREATE TABLE sample (id INTEGER)")
    db.close()
    engine = create_db_engine("sqlite:///" + database.as_posix())
    uploads = tmp_path / "uploads"
    uploads.mkdir()
    class LastWeek(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.now(tz) - timedelta(days=8)
    def interrupted(source, destination):
        destination.mkdir()
        (destination / "resume.txt").write_text("test")
        raise OSError("copy interrupted")
    with monkeypatch.context() as patch:
        patch.setattr(migrations, "datetime", LastWeek)
        patch.setattr(migrations.config, "UPLOAD_DIR", uploads)
        patch.setattr(shutil, "copytree", interrupted)
        with pytest.raises(OSError, match="copy interrupted"):
            migrations.backup_database(engine)
    folder = tmp_path / "backups"
    backup, = folder.glob("*.db")
    assert (backup.with_suffix(".files") / "uploads" / "resume.txt").is_file()
    with pytest.raises(ValueError, match="哈希不匹配"):
        restore(backup, tmp_path / "restored")
    monkeypatch.setenv("BACKUP_RETENTION_DAYS", "7")
    migrations.expire_backups(engine)
    assert not list(folder.iterdir())
    engine.dispose()


@pytest.mark.parametrize("scenario", ["snapshot-interrupted", "linked-directory"])
def test_owned_backup_expires_on_day_fifteen(tmp_path, monkeypatch, scenario):
    from app import migrations
    from app.db import create_db_engine

    database = tmp_path / "staff.db"
    with sqlite3.connect(database) as conn:
        conn.execute("CREATE TABLE fixture(value INTEGER)")
    conn.close()
    engine = create_db_engine("sqlite:///" + database.as_posix())
    folder = tmp_path / "backups"
    if scenario == "linked-directory":
        target = tmp_path / "archive"
        target.mkdir()
        if os.name == "nt":
            import _winapi
            _winapi.CreateJunction(str(target), str(folder))
        else:
            folder.symlink_to(target, target_is_directory=True)
    monkeypatch.setattr(migrations.config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(migrations.config, "UPLOAD_DIR", tmp_path / "uploads")
    monkeypatch.setattr(migrations.config, "ENV_FILE", tmp_path / "runtime.env")
    monkeypatch.setenv("BACKUP_RETENTION_DAYS", "7")
    day = datetime.now(timezone.utc)
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return day.astimezone(tz)
    monkeypatch.setattr(migrations, "datetime", Clock)
    if scenario == "snapshot-interrupted":
        connect = sqlite3.connect
        class Interrupted(sqlite3.Connection):
            def backup(self, destination, **kwargs):
                super().backup(destination, **kwargs)
                raise OSError("测试快照写入后中断")
        with monkeypatch.context() as fault:
            fault.setattr(sqlite3, "connect", lambda *args, **kw: connect(*args, factory=Interrupted, **kw))
            with pytest.raises(OSError, match="快照"):
                migrations.backup_database(engine)
        partial, = folder.glob("*.db")
        assert partial.is_file()
        day += timedelta(days=1)
    migrations.backup_database(engine)
    assert list(folder.glob("*.db"))
    foreign = folder / "keep.txt"
    foreign.write_text("fixture")
    day += timedelta(days=15 if scenario == "linked-directory" else 14)
    migrations.expire_backups(engine)
    assert {entry.name for entry in folder.iterdir()} == {foreign.name}
    engine.dispose()


def backup_with_attachments(tmp_path, relative_name="relative.txt"):
    origin = tmp_path / "old-project"
    uploads = origin / "data" / "uploads"
    uploads.mkdir(parents=True)
    text = "姓名：原始备份人\n手机号：13800139991\n邮箱：backup@example.test\n项目：Python API"
    for name in (relative_name, "absolute.txt"):
        (uploads / name).write_text(text, encoding="utf-8")
    database = uploads.parent / "legacy.db"
    with sqlite3.connect(database) as connection:
        connection.execute("CREATE TABLE import_files (id INTEGER PRIMARY KEY, file_path TEXT)")
        connection.execute("CREATE TABLE exam_resources (id INTEGER PRIMARY KEY, file_path TEXT)")
        connection.execute("CREATE TABLE applications (id INTEGER PRIMARY KEY, status TEXT)")
        connection.execute("INSERT INTO import_files VALUES (1, ?)", ("data/uploads/" + relative_name,))
        connection.execute("INSERT INTO exam_resources VALUES (1, ?)", (str(uploads / "absolute.txt"),))
        connection.execute("INSERT INTO exam_resources VALUES (2, NULL)")
        connection.execute("INSERT INTO applications VALUES (1, 'next_round')")
    backup = tmp_path / "backup.db"
    shutil.copy2(database, backup)
    assets = backup.with_suffix(".files")
    shutil.copytree(uploads, assets / "uploads")
    manifest = {
        "original_database": str(database),
        "sha256": hashlib.sha256(backup.read_bytes()).hexdigest(),
        "counts": {"import_files": 1, "exam_resources": 2, "applications": 1},
        "assets": {str(path.relative_to(assets)): hashlib.sha256(path.read_bytes()).hexdigest()
                   for path in assets.rglob("*") if path.is_file()},
    }
    backup.with_suffix(".json").write_text(json.dumps(manifest), encoding="utf-8")
    return backup, origin, manifest


@pytest.mark.parametrize("original_action", ["replace", "remove"])
def test_restore_regressions_read_archived_relative_and_absolute_files(tmp_path, original_action):
    backup, origin, _ = backup_with_attachments(tmp_path)
    original_database = (origin / "data" / "legacy.db").read_bytes()
    for path in (origin / "data" / "uploads").iterdir():
        if original_action == "replace":
            path.write_text("姓名：备份后替换人\n邮箱：changed@example.test", encoding="utf-8")
        else:
            path.unlink()
    restored = restore(backup, tmp_path / "restored")
    with sqlite3.connect(restored) as connection:
        for table in ("import_files", "exam_resources"):
            value = connection.execute(f"SELECT file_path FROM {table} WHERE id=1").fetchone()[0]
            assert Path(value).is_absolute() and Path(value).is_relative_to(restored.parent / "uploads")
            # 与导入解析器相同的路径拼接；不能误读原目录，或依赖其文件仍存在。
            parsed = build_rule_parse(extract_text_from_file(origin / value, "txt"))
            assert parsed["candidate"]["name"] == "原始备份人"
            assert parsed["candidate"]["email"] == "backup@example.test"
        assert connection.execute("SELECT status FROM applications").fetchone()[0] == "next_round"
        assert connection.execute("SELECT file_path FROM exam_resources WHERE id=2").fetchone()[0] is None
    assert (origin / "data" / "legacy.db").read_bytes() == original_database


def test_restore_long_destination(tmp_path, monkeypatch):
    destination = tmp_path / ("d" * (220 - len(str(tmp_path))))
    name = "r" * (284 - len(str(destination / "uploads" / ".txt"))) + ".txt"
    assert len(str(destination / "uploads" / name)) == 284
    backup, _, _ = backup_with_attachments(tmp_path, name)
    short = restore(backup, tmp_path / "short")
    restored = restore(backup, destination)
    with sqlite3.connect(restored) as db:
        path = Path(db.execute("SELECT file_path FROM import_files").fetchone()[0])
        assert path.read_bytes() == (short.parent / "uploads" / name).read_bytes()
        assert path.parent.samefile(restored.parent / "uploads")
    from app.services import imports
    monkeypatch.setattr(imports, "UPLOAD_DIR", restored.parent / "uploads")
    data = "姓名：虚构新简历".encode()
    stored = imports.store_upload_bytes(original_filename="new.txt", content=data, content_type="text/plain")
    assert stored.file_path.read_bytes() == data


def test_restore_revokes_old_login_sessions(tmp_path):
    backup, _, manifest = backup_with_attachments(tmp_path)
    with sqlite3.connect(backup) as db:
        db.execute("CREATE TABLE login_sessions (id TEXT PRIMARY KEY)")
        db.execute("INSERT INTO login_sessions VALUES ('old-login')")
    manifest["counts"]["login_sessions"] = 1
    manifest["sha256"] = hashlib.sha256(backup.read_bytes()).hexdigest()
    backup.with_suffix(".json").write_text(json.dumps(manifest), encoding="utf-8")
    restored = restore(backup, tmp_path / "restore")
    with sqlite3.connect(restored) as db:
        assert db.execute("SELECT COUNT(*) FROM login_sessions").fetchone()[0] == 0
    with sqlite3.connect(backup) as db:
        assert db.execute("SELECT COUNT(*) FROM login_sessions").fetchone()[0] == 1


@pytest.mark.parametrize("failure", ["copy", "update"])
def test_restore_failure_leaves_destination_available_for_retry(tmp_path, monkeypatch, failure):
    backup, _, _ = backup_with_attachments(tmp_path)
    destination = tmp_path / "restore"
    def interrupt(source, target, **kwargs):
        Path(target).mkdir()
        (Path(target) / "partial.txt").touch()
        raise OSError("模拟附件复制中断")
    class Interrupted(sqlite3.Connection):
        def execute(self, statement, *args):
            if statement.startswith("UPDATE"):
                raise sqlite3.OperationalError("模拟数据库写入中断")
            return super().execute(statement, *args)
    with monkeypatch.context() as fault:
        if failure == "copy":
            fault.setattr(shutil, "copytree", interrupt)
        else:
            connect = sqlite3.connect
            fault.setattr(sqlite3, "connect", lambda *args: connect(*args, factory=Interrupted))
        with pytest.raises((OSError, sqlite3.OperationalError), match="中断"):
            restore(backup, destination)
    assert not destination.exists() and not list(tmp_path.glob(".restore-*"))
    assert restore(backup, destination).is_file()
    with pytest.raises(FileExistsError):
        restore(backup, destination)


@pytest.mark.parametrize("invalid", ["unknown_relative", "outside_absolute", "traversal", "missing_manifest", "missing_asset"])
def test_restore_regressions_reject_unmapped_or_unarchived_paths(tmp_path, invalid):
    backup, _, manifest = backup_with_attachments(tmp_path)
    value = {
        "unknown_relative": "uploads/relative.txt",
        "outside_absolute": str(tmp_path / "unrelated" / "relative.txt"),
        "traversal": "data/uploads/../outside.txt",
        "missing_manifest": "data/uploads/relative.txt",
        "missing_asset": "data/uploads/relative.txt",
    }[invalid]
    with sqlite3.connect(backup) as connection:
        connection.execute("UPDATE import_files SET file_path=? WHERE id=1", (value,))
    if invalid == "missing_manifest":
        manifest["assets"].pop(str(Path("uploads") / "relative.txt"))
    if invalid == "missing_asset":
        (backup.with_suffix(".files") / "uploads" / "relative.txt").unlink()
    manifest["sha256"] = hashlib.sha256(backup.read_bytes()).hexdigest()
    backup.with_suffix(".json").write_text(json.dumps(manifest), encoding="utf-8")
    destination = tmp_path / "rejected-restore"
    with pytest.raises(ValueError, match="附件"):
        restore(backup, destination)
    assert not destination.exists()


@pytest.mark.parametrize("in_memory", [False, True], ids=["disk", "memory"])
def test_first_account_reports_backup_status(tmp_path, monkeypatch, in_memory):
    import subprocess
    import sys

    database = tmp_path / "first.db"
    monkeypatch.setenv("DATABASE_URL", "sqlite:///:memory:" if in_memory else f"sqlite:///{database.as_posix()}")
    monkeypatch.setenv("APP_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("APP_RUNTIME_ENV", str(tmp_path / "runtime.env"))
    command = "from app import accounts; accounts._password = lambda: 'synthetic-password'; accounts.main()"
    result = subprocess.run([sys.executable, "-X", "utf8", "-B", "-c", command, "create", "first-hr"],
                            capture_output=True, encoding="utf-8", check=True, timeout=45)
    assert ("内存库无需备份" if in_memory else "没有旧 SQLite 数据库文件可备份") in result.stdout
    assert database.exists() == (not in_memory)


@pytest.mark.parametrize("source", ["dotenv", "process"])
@pytest.mark.parametrize("operation", ["assign-legacy", "reset-password", "create"])
def test_maintenance_backup_uses_deployment_paths(tmp_path, monkeypatch, source, operation):
    import subprocess
    import sys
    from sqlalchemy.orm import Session
    from app.db import create_db_engine, init_db
    from app.models import ExamResource, User

    shutil.copytree(Path(__file__).resolve().parents[1] / "app", tmp_path / "app",
                    ignore=shutil.ignore_patterns("__pycache__", "static", "templates"))
    data = tmp_path / "recruitment data"
    # 在 Windows 上固定复现个人配置备份超过 260 字符的部署深度。
    if os.name == "nt" and len(str(data)) < 169:
        data /= "d" * (169 - len(str(data)))
    database = data / "sqlite" / "recruitment.db"
    runtime = tmp_path / "deployed settings.env"
    files = {"uploads/resume.txt": data / "uploads" / "resume.txt", "runtime.env": runtime,
             "users/1/smtp.runtime.env": data / "users" / "1" / "smtp.runtime.env"}
    for name, path in files.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("LLM_PROVIDER=mock\n" if path == runtime else name, encoding="utf-8")
    engine = create_db_engine(f"sqlite:///{database.as_posix()}")
    init_db(engine)
    with Session(engine) as session:
        session.add(User(username="existing-hr", normalized_username="existing-hr", password_hash="synthetic"))
        session.add(ExamResource(kind="assessment", title="虚构试卷", url="https://example.test/paper",
                                 file_path=str(files["uploads/resume.txt"])))
        session.commit()
    engine.dispose()
    settings = {"APP_DATA_DIR": data.as_posix(), "APP_RUNTIME_ENV": runtime.as_posix(),
                "DATABASE_URL": f"sqlite:///{database.as_posix()}"}
    (tmp_path / ".env").write_text("".join(f"{k}='{v}'\n" for k, v in settings.items()), encoding="utf-8")
    for name, value in settings.items():
        if source == "process":
            monkeypatch.setenv(name, value)
        else:
            monkeypatch.delenv(name, raising=False)
    command = "from app import accounts; accounts._password = lambda: 'synthetic-password'; accounts.main()"
    username = "new-hr" if operation == "create" else "existing-hr"
    subprocess.run([sys.executable, "-B", "-c", command, operation, username], cwd=tmp_path, check=True, capture_output=True, timeout=45)
    backup, = (database.parent / "backups").glob("*.db")
    restored = restore(backup, tmp_path / "restored")
    for name, original in files.items():
        assert (restored.parent / name).read_bytes() == original.read_bytes()
    with sqlite3.connect(restored) as connection:
        copy = restored.parent / "uploads/resume.txt"
        assert connection.execute("SELECT file_path, file_key, file_identity FROM exam_resources").fetchone() == (
            str(copy), path_key(copy), file_identity(copy))
