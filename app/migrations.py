"""旧库先备份；补充账号归属并重建唯一约束，保留历史记录与关联。"""
from __future__ import annotations

from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath, PureWindowsPath
import base64
import os
import sqlite3
import uuid
import json
import hashlib
import re
import shutil
import stat
import warnings

from sqlalchemy import JSON, Engine, MetaData, Table, and_, func, inspect, literal, or_, select, text, update
from sqlalchemy.schema import CreateTable

from app import config
from app.backup_paths import file_identity, path_key, storage_path


ADDED_COLUMNS = {
    "audit_logs": {"purged_at": "DATETIME"},
    "pending_upload_removals": {"file_identity": "VARCHAR"},
    "import_files": {"file_identity": "VARCHAR", "file_key": "VARCHAR"},
    "candidates": {"archived": "BOOLEAN NOT NULL DEFAULT 0"},
    "users": {"is_active": "BOOLEAN NOT NULL DEFAULT 1", "is_admin": "BOOLEAN NOT NULL DEFAULT 0",
              "can_approve_offers": "BOOLEAN NOT NULL DEFAULT 0", "offer_approver_id": "INTEGER REFERENCES users(id)"},
    "interviews": {"meeting_id": "VARCHAR(32)", "meeting_request": "JSON"},
    "jobs": {"recruitment_type": "VARCHAR(20) NOT NULL DEFAULT 'autumn'"},
    "exam_resources": {"job_id": "INTEGER REFERENCES jobs(id)", "request_key": "VARCHAR(64)",
                       "file_identity": "VARCHAR", "file_key": "VARCHAR"},
    "evaluations": {"input_snapshot": "JSON", "is_stale": "BOOLEAN NOT NULL DEFAULT 0"},
    "offers": {"terms": "JSON"},
    "offer_approvals": {"snapshot": "JSON"},
}


def _backup_source(db):
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='app_backup_source'").fetchone():
        return db.execute("SELECT identifier, original_database FROM app_backup_source WHERE id=1").fetchone()
    return None


def _record_backup_source(db, identifier, path):
    db.execute("CREATE TABLE IF NOT EXISTS app_backup_source "
               "(id INTEGER PRIMARY KEY CHECK(id=1), identifier TEXT NOT NULL, original_database TEXT NOT NULL)")
    db.execute("INSERT OR IGNORE INTO app_backup_source VALUES (1, ?, ?)", (identifier, str(path)))


def _first_backup_marker(path):
    info = path.stat()
    return storage_path(path.parent) / f".{path.name}.{info.st_dev:x}-{info.st_ino:x}.backup-id"


def _initial_backup_id(marker, *, reserve=False):
    # 首份快照写盘前先保存编号。即使进程中断，重试仍能识别同一份快照。
    if marker.is_symlink():
        raise ValueError("备份来源标记不能是文件链接")
    try:
        return uuid.UUID(marker.read_text(encoding="ascii")).hex
    except FileNotFoundError:
        if not reserve:
            return None
    identifier = uuid.uuid4().hex
    staged = marker.with_suffix(f".{identifier}.tmp")
    with staged.open("x", encoding="ascii") as stream:
        stream.write(identifier)
    staged.replace(marker)
    return identifier


def _backup_tag(identifier, database):
    value = (identifier + ":" + os.path.normcase(database.name)).encode()
    return base64.urlsafe_b64encode(hashlib.sha256(value).digest()[:16]).decode().rstrip("=")


def _retry_readonly(remove, path, error):
    # Windows 的 copy2 会复制只读属性。仅解除本份副本的只读位，不跟随链接或修改共享原件。
    if os.name != "nt" or not isinstance(error, PermissionError) or remove not in (os.unlink, os.rmdir):
        raise error
    info = os.lstat(path)
    if (info.st_nlink > 1 or info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT
            or not info.st_file_attributes & stat.FILE_ATTRIBUTE_READONLY):
        raise error
    os.chmod(path, stat.S_IWRITE)
    remove(path)


def expire_backups(engine: Engine) -> None:
    try:
        days = int(config.get_setting("BACKUP_RETENTION_DAYS", "7"))
        if days < 1:
            raise ValueError
    except ValueError as exc:
        raise ValueError("BACKUP_RETENTION_DAYS 必须为正整数") from exc
    if engine.dialect.name != "sqlite" or engine.url.database in (None, ":memory:"):
        return
    database = Path(engine.url.database).resolve()
    try:
        folder = storage_path(database.parent / "backups")
        if not folder.is_dir():
            return
        manifests = {item.with_suffix(".json") for item in folder.iterdir() if item.suffix in {".json", ".db", ".files", ".partial"}}
        source = None
        if database.is_file():
            with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as db:
                source = _backup_source(db)
            if not source and (identifier := _initial_backup_id(_first_backup_marker(database))):
                source = (identifier, str(database))
    except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
        warnings.warn(f"无法扫描备份，将在下次重试：{exc}", stacklevel=2)
        return
    prefix = "(?:b-([A-Za-z0-9_-]{22})|" + re.escape(database.stem) + ")"
    pattern = re.compile(prefix + r"-(\d{8}T\d{6}Z)-[0-9a-f]{8}\.json")
    known_paths = {str(database)}
    if source and PureWindowsPath(source[1]).name == database.name:
        known_paths.add(source[1])
    previous = config.get_setting("BACKUP_PREVIOUS_DATABASE_PATH")
    if (PurePosixPath(previous).is_absolute() or PureWindowsPath(previous).is_absolute()) and PureWindowsPath(previous).name == database.name:
        known_paths.add(previous)
    now = datetime.now(timezone.utc)
    for manifest in manifests:
        match = pattern.fullmatch(manifest.name)
        if not match:
            continue
        tag, stamp = match.groups()
        try:
            created = datetime.strptime(stamp, "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
            if (now - created).days < days or manifest.resolve() != manifest:
                continue
            if tag and (not source or tag != _backup_tag(source[0], database)):
                continue
            backup, assets = manifest.with_suffix(".db"), manifest.with_suffix(".files")
            if assets.resolve() != assets or backup.resolve() != backup:
                continue
            if manifest.exists():
                data = json.loads(manifest.read_text(encoding="utf-8"))
                if (not isinstance(data, dict) or not isinstance(data.get("original_database"), str)
                        or data.get("database") != backup.name or data.get("created_at") != stamp
                        or (tag and data.get("source_id") != source[0])
                        or (not tag and (data.get("source_id") is not None or data.get("original_database") not in known_paths))):
                    continue
            elif not tag:
                warnings.warn(f"无清单备份 {backup.name} 缺少来源凭证，请核对归属", stacklevel=2)
                continue
            if assets.is_dir():
                shutil.rmtree(assets, onerror=lambda remove, path, exc: _retry_readonly(remove, path, exc[1]))
            for path in (backup, manifest.with_suffix(".partial"), manifest):
                try:
                    path.unlink(missing_ok=True)
                except PermissionError as exc:
                    _retry_readonly(os.unlink, path, exc)
        except (OSError, ValueError, RuntimeError) as exc:
            warnings.warn(f"保留未能清理的备份 {manifest.name}，下次重试：{exc}", stacklevel=2)


def backup_database(engine: Engine) -> Path | None:
    """本机维护与结构迁移共用同一份数据库、附件及运行配置备份。"""
    if engine.dialect.name != "sqlite" or engine.url.database in (None, ":memory:"):
        return None
    path = Path(engine.url.database).resolve()
    if not path.is_file():
        return None
    folder = storage_path(path.parent / "backups")
    folder.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    # 数据库快照与附件复制期间保持同一个写锁，避免清除操作移走快照引用的原件。
    with closing(sqlite3.connect(path)) as guard:
        guard.execute("BEGIN IMMEDIATE")
        origin = _backup_source(guard)
        marker = _first_backup_marker(path)
        identifier = origin[0] if origin else _initial_backup_id(marker, reserve=True)
        backup = folder / f"b-{_backup_tag(identifier, path)}-{stamp}-{uuid.uuid4().hex[:8]}.db"
        assets, manifest_path = backup.with_suffix(".files"), backup.with_suffix(".json")
        manifest = {"database": backup.name, "created_at": stamp, "original_database": str(path),
                    "source_id": identifier, "sha256": None}
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        with closing(sqlite3.connect(path)) as source, closing(sqlite3.connect(backup)) as destination:
            source.backup(destination)
        # 首次升级也先保存原库快照。即使附件复制中断，来源标识仍随本库保留。
        if not origin:
            _record_backup_source(guard, identifier, path)
        try:
            assets.mkdir()
            for name, original in (("uploads", config.UPLOAD_DIR), ("runtime.env", config.ENV_FILE), ("users", config.DATA_DIR / "users")):
                original = storage_path(original)
                if original.is_dir():
                    shutil.copytree(original, assets / name)
                elif original.is_file():
                    shutil.copy2(original, assets / name)
        finally:
            guard.commit()
            if not origin:
                try:
                    marker.unlink(missing_ok=True)
                except OSError as exc:
                    warnings.warn(f"备份来源已登记，临时标记暂时无法移除：{exc}", stacklevel=2)
    with closing(sqlite3.connect(backup)) as source:
        tables = [row[0] for row in source.execute("SELECT name FROM sqlite_master WHERE type='table'")]
        counts = {name: source.execute(f'SELECT COUNT(*) FROM "{name}"').fetchone()[0] for name in tables if name.replace("_", "").isalnum()}
    manifest.update(sha256=hashlib.sha256(backup.read_bytes()).hexdigest(), counts=counts,
                    original_uploads=str(config.UPLOAD_DIR.resolve()),
                    assets={str(item.relative_to(assets)): hashlib.sha256(item.read_bytes()).hexdigest() for item in assets.rglob("*") if item.is_file()})
    staged = manifest_path.with_suffix(".partial")
    staged.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    staged.replace(manifest_path)
    expire_backups(engine)
    return backup


def prepare_upgrade(engine: Engine) -> Path | None:
    from app.db import Base
    inspector = inspect(engine)
    tables = set(inspector.get_table_names())
    if not tables:
        return None
    added_columns = {name: dict(columns) for name, columns in ADDED_COLUMNS.items()}
    for table in Base.metadata.tables.values():
        if "owner_user_id" in table.c:
            added_columns.setdefault(table.name, {})["owner_user_id"] = "INTEGER REFERENCES users(id)"
    pending = [
        (table, column, ddl)
        for table, columns in added_columns.items() if table in tables
        for column, ddl in columns.items()
        if column not in {item["name"] for item in inspector.get_columns(table)}
    ]
    interviews = {c["name"] for c in inspector.get_columns("interviews")} if "interviews" in tables else set()
    split_rounds = "round" in interviews and "booking_number" not in interviews
    backup = None
    with engine.connect() as connection:
        version_pending = ("app_schema_versions" not in tables or
                           connection.scalar(text("SELECT COUNT(*) FROM app_schema_versions WHERE version BETWEEN 1 AND 15")) != 15)
    if (pending or version_pending or split_rounds) and engine.dialect.name == "sqlite" and engine.url.database not in (None, ":memory:"):
        backup = backup_database(engine)
    with engine.begin() as connection:
        if split_rounds:
            # 旧轮次是唯一的预约序号。连同唯一约束一起改名，保留每次取消及其时段。
            with connection.begin_nested():
                connection.exec_driver_sql("ALTER TABLE interviews RENAME COLUMN round TO booking_number")
                connection.exec_driver_sql("ALTER TABLE interviews ADD COLUMN round INTEGER NOT NULL DEFAULT 1")
                connection.exec_driver_sql("""
                    UPDATE interviews SET round = booking_number - (
                        SELECT COUNT(*) FROM interviews AS prior
                        WHERE prior.application_id = interviews.application_id AND prior.status = 'cancelled'
                          AND prior.booking_number < interviews.booking_number
                    ) WHERE booking_number > 1
                """)
        for table, column, ddl in pending:
            connection.exec_driver_sql(f'ALTER TABLE "{table}" ADD COLUMN "{column}" {ddl}')
        if ("audit_logs", "purged_at", "DATETIME") in pending and "import_tasks" in tables:
            _date_legacy_purges(connection)
    return backup


def _date_legacy_purges(connection) -> None:
    """旧版没有清除时间。只给有清除凭证且快照已清空的同一代记录补日期。"""
    from app.models import AuditLog, ImportTask, sqlite_timestamp

    logs, tasks = AuditLog.__table__, ImportTask.__table__
    a, t = logs.c, tasks.c
    empty = and_(*(col.is_(None) | (col == JSON.NULL) for col in (a.before_data, a.after_data, a.details)))
    receipts = select(a.id, a.owner_user_id, a.entity_type, a.entity_id, a.action, a.created_at).where(a.owner_user_id.is_not(None), empty, or_(
        (a.entity_type == "candidate") & (a.action == "candidate.deleted"),
        (a.entity_type == "import_task") & (a.action == "import_task.purged")))
    for receipt in connection.execute(receipts):
        owner = a.owner_user_id == receipt.owner_user_id
        cleared_at = receipt.created_at
        subject = and_(owner, a.entity_type == receipt.entity_type, a.entity_id == receipt.entity_id)
        previous = connection.scalar(select(func.max(a.id)).where(subject, a.action == receipt.action, a.id < receipt.id)) or 0
        period = and_(a.id > previous, a.id <= receipt.id)
        if receipt.entity_type == "candidate":
            pending = select(t.id).join(logs, t.id == a.entity_id).where(owner, t.owner_user_id == receipt.owner_user_id,
                t.confirmed_application_id.is_(None), t.status == "confirmed", a.entity_type == "import_task",
                a.action == "import_task.confirmed", a.created_at >= sqlite_timestamp(t.created_at), period,
                a.after_data["candidate_id"].as_integer() == receipt.entity_id).limit(1)
            if connection.scalar(pending) is not None:
                continue
            later_purge = select(a.id).where(owner, a.action == "import_task.purged", a.id > receipt.id).limit(1)
            if connection.scalar(later_purge) is not None:
                # 旧版可能在后续遗留清除时才擦去删除快照，原关联已丢失。
                cleared_at = datetime.now(timezone.utc)
        birth = connection.scalar(select(func.max(a.id)).where(subject, period, a.action == receipt.entity_type + ".created"))
        connection.execute(update(logs).where(subject, empty, a.id.between(birth or receipt.id, receipt.id))
                           .values(purged_at=cleared_at))


def _hold_legacy_file_audits(connection):
    from app.models import AuditLog, PendingPurgeAudit, PendingPurgeFile, PendingUploadRemoval

    queue, logs = PendingUploadRemoval.__table__, AuditLog.__table__
    names = connection.scalars(select(queue.c.filename)).all()
    if not names:
        return
    # 旧待办没有对应凭证。用保留的编号 0 把升级时已有的待办归为一批。
    connection.execute(PendingPurgeFile.__table__.insert(), [{"receipt_id": 0, "filename": name} for name in names])
    held = logs.c.owner_user_id.is_not(None) & logs.c.purged_at.is_not(None)
    connection.execute(PendingPurgeAudit.__table__.insert().from_select(
        ["receipt_id", "audit_id"], select(literal(0), logs.c.id).where(held)))
    connection.execute(logs.update().where(held).values(purged_at=None))
    uploads = config.UPLOAD_DIR.resolve()
    for name in names:
        path = uploads / name
        try:
            if Path(name).name == name and path.resolve().parent == uploads:
                connection.execute(queue.update().where(queue.c.filename == name).values(file_identity=file_identity(path)))
        except (OSError, RuntimeError):
            continue


def upgrade_account_constraints(engine: Engine) -> None:
    """SQLite 需重建表才能调整唯一约束或启用 AUTOINCREMENT，保留全部行及索引。"""
    from app.db import Base
    inspector = inspect(engine)
    tables = [name for name in ("candidates", "candidate_sources", "jobs", "exam_resources")
              if any("owner_user_id" not in item["column_names"] for item in inspector.get_unique_constraints(name))]
    sequence_only = []
    if engine.dialect.name == "sqlite":
        with engine.connect() as connection:
            ordinary = connection.scalars(text("SELECT name FROM sqlite_master WHERE type='table' AND sql NOT LIKE '%AUTOINCREMENT%'"))
            sequence_only = [name for name in ordinary if name not in tables and name in Base.metadata.tables
                             and Base.metadata.tables[name].dialect_options["sqlite"]["autoincrement"]]
    if not tables and not sequence_only:
        return
    if engine.dialect.name != "sqlite":
        raise ValueError("旧库账号隔离迁移目前支持 SQLite")
    with engine.connect() as connection:
        connection.exec_driver_sql("PRAGMA foreign_keys=OFF")
        connection.commit()
        try:
            connection.exec_driver_sql("BEGIN IMMEDIATE")
            for name in tables + sequence_only:
                table = Base.metadata.tables[name]
                old_columns = {item["name"] for item in inspect(connection).get_columns(name)}
                if old_columns - set(table.c.keys()):
                    raise ValueError(f"{name} 含未知字段，停止迁移以保留数据")
                if name in sequence_only:
                    # 只改变新编号的分配，不给已有重复投递的旧表强加唯一约束。
                    table = Table(name, MetaData(), autoload_with=connection, sqlite_autoincrement=True)
                schema_objects = connection.exec_driver_sql(
                    "SELECT sql FROM sqlite_master WHERE tbl_name=? AND type IN ('index','trigger') AND sql IS NOT NULL", (name,),
                ).scalars().all()
                temporary = name + "__account_upgrade"
                ddl = str(CreateTable(table).compile(engine))
                ddl = ddl.replace("CREATE TABLE " + engine.dialect.identifier_preparer.format_table(table), f'CREATE TABLE "{temporary}"', 1)
                connection.exec_driver_sql(ddl)
                columns = ", ".join(f'"{column}"' for column in table.c.keys() if column in old_columns)
                connection.exec_driver_sql(f'INSERT INTO "{temporary}" ({columns}) SELECT {columns} FROM "{name}"')
                connection.exec_driver_sql(f'DROP TABLE "{name}"')
                connection.exec_driver_sql(f'ALTER TABLE "{temporary}" RENAME TO "{name}"')
                for sql in schema_objects:
                    connection.exec_driver_sql(sql)
            if connection.exec_driver_sql("PRAGMA foreign_key_check").fetchone():
                raise ValueError("账号隔离迁移外键检查失败，已回滚")
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.exec_driver_sql("PRAGMA foreign_keys=ON")
            connection.commit()


def _repair_rejected_imports(connection):
    """旧版废弃可能晚于确认提交。只恢复能核实的入库状态，不自动清除资料。"""
    from app.models import AuditLog, ImportTask, ImportTaskStatus, PendingPurgeAudit
    from app.services.privacy import _import_creation_id, _import_events

    confirmed = _import_events(ImportTask).where(
        AuditLog.action == "import_task.confirmed", AuditLog.id > _import_creation_id(ImportTask).scalar_subquery(),
        AuditLog.after_data["candidate_id"].as_integer().is_not(None),
        AuditLog.after_data["application_id"].as_integer().is_not(None)).correlate(ImportTask)
    rejected = ImportTask.status == ImportTaskStatus.REJECTED
    # 旧版可能已清除候选人并开始计时。只暂停这次确认所属的创建和删除凭证。
    orphans = confirmed.where(rejected, ImportTask.confirmed_application_id.is_(None)).with_only_columns(
        AuditLog.id, AuditLog.owner_user_id, AuditLog.after_data["candidate_id"].as_integer())
    for event_id, owner, cid in connection.execute(orphans):
        events = select(AuditLog.id, AuditLog.action).where(AuditLog.owner_user_id == owner,
            AuditLog.entity_type == "candidate", AuditLog.entity_id == cid,
            AuditLog.action.in_(["candidate.created", "candidate.deleted"]))
        end = connection.execute(events.where(AuditLog.id > event_id).order_by(AuditLog.id).limit(1)).first()
        if not end or end.action != "candidate.deleted":
            continue
        birth = connection.execute(events.where(AuditLog.id < event_id).order_by(AuditLog.id.desc()).limit(1)).first()
        ids = [end.id] + ([birth.id] if birth and birth.action == "candidate.created" else [])
        connection.execute(update(AuditLog).where(AuditLog.id.in_(ids)).values(purged_at=None))
        # 其他原件先清完时不能重启计时，最后一笔遗留清除会重新关联待办。
        held = PendingPurgeAudit.__table__
        connection.execute(held.delete().where(held.c.receipt_id == end.id, held.c.audit_id.in_(ids)))
    connection.execute(update(ImportTask).where(rejected,
        or_(ImportTask.confirmed_application_id.is_not(None), confirmed.exists())
    ).values(status=ImportTaskStatus.CONFIRMED, updated_at=ImportTask.updated_at))


def _repair_legacy_mail_history(connection) -> None:
    from app.models import AuditLog, Notification

    mail = Notification.__table__
    auth = AuditLog.__table__
    transfer = auth.alias("transfer")
    meta = mail.c.provider_response
    recorded = meta["handover_audit_id"].as_integer()
    current = meta["current_handover_audit_id"].as_integer()
    authorized = auth.c.details["handover_audit_id"].as_integer()
    attempts = (select(mail.c.id, meta, authorized)
        .join(transfer, transfer.c.id == recorded)
        .outerjoin(auth, (auth.c.id == meta["resend_authorization_id"].as_integer())
                   & (auth.c.action == "notification.resend_authorized") & (auth.c.entity_type == "notification")
                   & (auth.c.entity_id == meta["retry_of"].as_integer()) & (auth.c.created_at <= mail.c.created_at))
        .where(mail.c.channel == "email",
               transfer.c.action.in_(["account.data_transferred", "account.legacy_assigned"]),
               transfer.c.entity_type == "user", current.is_not(None) | (transfer.c.entity_id == mail.c.owner_user_id)))
    corrections = attempts.where((authorized.is_not(None) & ((recorded != authorized) | current.is_(None))) |
                                 (authorized.is_(None) & (transfer.c.created_at > mail.c.created_at)))
    for mail_id, values, sent_handover in connection.execute(corrections).all():
        # 后来的交接只能证明当前归属；只有本次发送引用的授权能证明当时的编号。
        old_id = values.pop("handover_audit_id")
        values["current_handover_audit_id"] = values.get("current_handover_audit_id") or old_id
        if sent_handover is not None:
            values["handover_audit_id"] = sent_handover
        connection.execute(mail.update().where(mail.c.id == mail_id).values(
            provider_response=values, updated_at=mail.c.updated_at))

    # 旧版只在首次确认后重发的那一条记录上保存授权 ID，后续失败尝试通过双向重试关联核对。
    awaiting_verification = mail.c.status.in_(["unknown", "sending"]) & meta["retry_id"].as_integer().is_(None)
    retries = (attempts.add_columns(auth.c.after_data, mail.c.owner_user_id, mail.c.target_type,
                                    mail.c.target_id, mail.c.template, mail.c.recipient)
        .where((mail.c.status == "failed") | awaiting_verification, meta["retry_of"].as_integer().is_not(None),
               transfer.c.entity_id == mail.c.owner_user_id, transfer.c.created_at <= mail.c.created_at,
               current.is_(None) | (current == recorded)).order_by(mail.c.id))
    confirmed_links = {}
    for mail_id, values, authorized_id, authorized_sender, *business_record in connection.execute(retries):
        handover_id = values["handover_audit_id"]
        sender = {key: values[key] for key in ("smtp_source", "smtp_owner_id", "smtp_from", "smtp_username") if key in values}
        context = (handover_id, business_record, sender)
        previous = confirmed_links.pop((values["retry_of"], mail_id), None)
        if values.get("resend_authorization_id"):
            if authorized_id != handover_id or authorized_sender != sender:
                continue
        elif previous != context:
            continue
        if values.get("current_handover_audit_id") is None:
            connection.execute(mail.update().where(mail.c.id == mail_id).values(
                provider_response={**values, "current_handover_audit_id": handover_id}, updated_at=mail.c.updated_at))
        if next_id := values.get("retry_id"):
            confirmed_links[mail_id, next_id] = context


def _reopen_simulated_offers(connection) -> None:
    from app.models import Application, AuditLog, Notification, Offer, utc_now

    now = utc_now()
    mail = select(Notification.id).where(Notification.channel == "email", Notification.target_type == "offer",
                                          Notification.target_id == Offer.id)
    retryable = select(Offer.id, Offer.application_id, Offer.owner_user_id, Offer.candidate_token).join(Offer.application).where(
        Offer.status == "sent", Offer.responded_at.is_(None), Offer.expires_at > now,
        Application.status == "offer_sent", mail.where(Notification.status == "mocked").exists(),
        ~mail.where(Notification.status.not_in(["mocked", "failed"])).exists(),
    )
    for offer_id, application_id, owner_id, token in connection.execute(retryable).all():
        connection.execute(Offer.__table__.update().where(Offer.id == offer_id).values(status="approved", sent_at=None))
        connection.execute(Application.__table__.update().where(Application.id == application_id).values(
            status="offer_pending", status_changed_at=now, decision_reason="历史模拟邮件未送达，等待 HR 发放"))
        connection.execute(AuditLog.__table__.insert().values(owner_user_id=owner_id, actor="版本升级",
            action="offer.delivery_corrected", entity_type="offer", entity_id=offer_id,
            before_data={"status": "sent", "application_status": "offer_sent"},
            after_data={"status": "approved", "application_status": "offer_pending",
                        "candidate_link_sha256": hashlib.sha256(token.encode()).hexdigest() if token else None}))


def _scoring_requirements_changed(snapshot, scores) -> bool:
    """同一版 JD 的计分项也可能随解析规则变化。只比较条款，不按分数判断。"""
    from app.ai.prompts import ScoringInputError, build_scoring_contract

    if not snapshot.get("job"):
        return False
    try:
        contract = build_scoring_contract(snapshot)
    except ScoringInputError:
        return True
    current = {r["id"]: r["text"] for d in contract if d["weight"] for r in d["requirements"]}
    former = {r["id"]: r["requirement"] for d in scores for r in d.get("criteria") or []
              if "id" in r and "requirement" in r}
    return not current or bool(former and former != current)


def _repair_resume_scores(connection, *, upgraded_v14: bool) -> None:
    """只在升级时比对旧评估，避免列表和导出逐行读取大快照。"""
    from sqlalchemy.orm import Session
    from app.models import Application, AuditLog, Candidate, Evaluation
    from app.ownership import account_scope
    from app.services.candidates import recover_shared_resume_edits
    from app.services.evaluations import matching_input, resume_input_changed

    multiple = (select(Application.candidate_id).join(Application.source_links)
                .group_by(Application.candidate_id).having(func.count() > 1))
    edited = select(AuditLog.entity_id).filter_by(entity_type="candidate", action="candidate.supplemented")
    with account_scope(None), Session(connection) as session:
        for person in session.scalars(select(Candidate).where(Candidate.id.in_(multiple), Candidate.id.in_(edited))):
            recover_shared_resume_edits(session, person, upgraded_v14=upgraded_v14)
        check_resume = or_(Application.candidate_id.in_(multiple), Application.extra_data["manual_chat"].as_string() == "")
        scores = select(Evaluation, check_resume).join(Evaluation.application).where(
            Evaluation.is_stale.is_(False), Evaluation.owner_user_id.is_not_distinct_from(Application.owner_user_id))
        for score, check_facts in session.execute(scores.execution_options(yield_per=100)):
            old = score.input_snapshot or {}
            if (_scoring_requirements_changed(old, score.scores) or
                    (check_facts and old.get("candidate") and resume_input_changed(old, matching_input(score.application)))):
                score.is_stale = True
                score.updated_at = Evaluation.updated_at
        session.flush()


def finish_upgrade(engine: Engine) -> list[dict]:
    from app.db import Base
    upgrade_account_constraints(engine)
    with engine.begin() as connection:
        if engine.dialect.name == "sqlite" and engine.url.database not in (None, ":memory:"):
            db = connection.connection.driver_connection
            if not _backup_source(db):
                path = Path(engine.url.database).resolve()
                _record_backup_source(db, _initial_backup_id(_first_backup_marker(path)) or uuid.uuid4().hex, path)
        for table in Base.metadata.tables.values():
            for index in table.indexes:
                if (any(name in index.columns for name in ("owner_user_id", "file_identity", "file_key"))
                        or index.name in {"ix_evaluations_latest", "ix_offers_latest"}):
                    index.create(connection, checkfirst=True)
        connection.execute(text("""
            INSERT INTO application_sources (source_id, application_id, owner_user_id)
            SELECT a.source_id, a.id, a.owner_user_id FROM applications a
            WHERE a.source_id IS NOT NULL AND NOT EXISTS (
                SELECT 1 FROM application_sources s WHERE s.source_id = a.source_id
            )
        """))
        duplicates = [dict(row) for row in connection.execute(text("""
            SELECT candidate_id, job_id, COUNT(*) AS count FROM applications
            GROUP BY candidate_id, job_id HAVING COUNT(*) > 1
        """)).mappings()]
        if not duplicates:
            connection.execute(text("CREATE UNIQUE INDEX IF NOT EXISTS uq_application_candidate_job_idx ON applications(candidate_id, job_id)"))
        existing = inspect(connection).get_indexes("exam_resources")
        if any(item["name"] == "uq_exam_resource_request_idx" and item["column_names"] == ["request_key"] for item in existing):
            connection.execute(text("DROP INDEX uq_exam_resource_request_idx"))
        connection.execute(text("CREATE UNIQUE INDEX IF NOT EXISTS uq_exam_resource_request_idx ON exam_resources(owner_user_id, request_key)"))
        connection.execute(text("CREATE UNIQUE INDEX IF NOT EXISTS uq_interview_meeting_id_idx ON interviews(meeting_id)"))
        connection.execute(text("CREATE TABLE IF NOT EXISTS app_schema_versions (version INTEGER PRIMARY KEY)"))
        connection.execute(text("INSERT INTO app_schema_versions(version) SELECT 1 WHERE NOT EXISTS (SELECT 1 FROM app_schema_versions WHERE version=1)"))
        connection.execute(text("INSERT INTO app_schema_versions(version) SELECT 2 WHERE NOT EXISTS (SELECT 1 FROM app_schema_versions WHERE version=2)"))
        missing_mail_versions = {3, 5, 6, 7} - set(connection.scalars(text("SELECT version FROM app_schema_versions")))
        if missing_mail_versions:
            _repair_legacy_mail_history(connection)
            for version in sorted(missing_mail_versions):
                connection.execute(text("INSERT INTO app_schema_versions(version) VALUES (:version)"), {"version": version})
        if not connection.scalar(text("SELECT 1 FROM app_schema_versions WHERE version=4")):
            users, audit = Base.metadata.tables["users"], Base.metadata.tables["audit_logs"]
            granted = users.c.can_approve_offers.is_(True)
            changes = select(
                users.c.id, literal("旧账号权限迁移"), literal("account.permissions_updated"), literal("user"), users.c.id,
                literal({"can_approve_offers": True}, audit.c.before_data.type),
                literal({"can_approve_offers": False}, audit.c.after_data.type),
            ).where(granted)
            connection.execute(audit.insert().from_select(
                ["owner_user_id", "actor", "action", "entity_type", "entity_id", "before_data", "after_data"], changes))
            connection.execute(users.update().where(granted).values(can_approve_offers=False))
            connection.execute(text("INSERT INTO app_schema_versions(version) VALUES (4)"))
        if not connection.scalar(text("SELECT 1 FROM app_schema_versions WHERE version=8")):
            _reopen_simulated_offers(connection)
            connection.execute(text("INSERT INTO app_schema_versions(version) VALUES (8)"))
        if not connection.scalar(text("SELECT 1 FROM app_schema_versions WHERE version=9")):
            _hold_legacy_file_audits(connection)
            connection.execute(text("INSERT INTO app_schema_versions(version) VALUES (9)"))
        # 旧库升级时不可读的文件只有路径标识，后续启动只重试这些未取得物理标识的引用。
        for table in ("import_files", "exam_resources"):
            files = connection.execute(text(f"SELECT id, file_path FROM {table} WHERE file_path IS NOT NULL "
                "AND (file_key IS NULL OR file_identity IS NULL OR file_identity = file_key)")).all()
            if files:
                connection.execute(text(f"UPDATE {table} SET file_identity=:identity, file_key=:key WHERE id=:id"), [
                    {"id": key, "key": path_key(config.ROOT_DIR / path),
                     "identity": file_identity(config.ROOT_DIR / path, allow_unreadable=True)} for key, path in files])
        if not connection.scalar(text("SELECT 1 FROM app_schema_versions WHERE version=10")):
            connection.execute(text("INSERT INTO app_schema_versions(version) VALUES (10)"))
        if not connection.scalar(text("SELECT 1 FROM app_schema_versions WHERE version=11")):
            _repair_rejected_imports(connection)
            # 旧页面仍可能携带已删除的最大编号。升级时同时计入审计中留下的编号。
            if engine.dialect.name == "sqlite":
                for table in Base.metadata.tables.values():
                    if not table.dialect_options["sqlite"]["autoincrement"]:
                        continue
                    connection.execute(text("UPDATE sqlite_sequence SET seq=max(seq, coalesce("
                        "(SELECT max(entity_id) FROM audit_logs WHERE entity_type=:kind), 0)) WHERE name=:table"),
                        {"table": table.name, "kind": table.name.removesuffix("s")})
            connection.execute(text("INSERT INTO app_schema_versions(version) VALUES (11)"))
        if not connection.scalar(text("SELECT 1 FROM app_schema_versions WHERE version=12")):
            # 旧版创建空单即待审。只恢复未填条款、未签发的草稿，保留审批历史。
            offers = Base.metadata.tables["offers"]
            connection.execute(offers.update().where(
                offers.c.status == "pending_approval", offers.c.candidate_token.is_(None),
                or_(offers.c.terms.is_(None), offers.c.terms == JSON.NULL)).values(status="draft"))
            connection.execute(text("INSERT INTO app_schema_versions(version) VALUES (12)"))
        if engine.dialect.name == "sqlite" and not connection.scalar(text("SELECT 1 FROM app_schema_versions WHERE version=13")):
            # 旧版投递和提醒沿用了岗位联系人，或交接前的经办人。已结任务保留原记录。
            users = Base.metadata.tables["users"]
            for name in ("applications", "follow_up_tasks", "onboarding_tasks"):
                table = Base.metadata.tables[name]
                correction = table.update().where(table.c.owner_user_id == users.c.id,
                                                  table.c.owner.is_distinct_from(users.c.username))
                if name != "applications":
                    correction = correction.where(table.c.status == "open")
                connection.execute(correction.values(owner=users.c.username, updated_at=table.c.updated_at))
            connection.execute(text("INSERT INTO app_schema_versions(version) VALUES (13)"))
        # v15 修正 v14 的跨岗追加和旧计分项。从更早版本升级只扫描一次。
        versions = set(connection.scalars(text("SELECT version FROM app_schema_versions")))
        if not {14, 15} <= versions:
            _repair_resume_scores(connection, upgraded_v14=14 in versions)
        if 14 not in versions:
            connection.execute(text("INSERT INTO app_schema_versions(version) VALUES (14)"))
        if 15 not in versions:
            connection.execute(text("INSERT INTO app_schema_versions(version) VALUES (15)"))
        if engine.dialect.name == "sqlite" and connection.exec_driver_sql("PRAGMA foreign_key_check").fetchone():
            raise ValueError("迁移后的外键检查未通过，请保留失败副本并从备份恢复")
    return duplicates
