from __future__ import annotations

import hashlib
import os
from collections.abc import Generator, Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from sqlalchemy import Engine, create_engine, event
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.config import DATA_DIR

DEFAULT_DATABASE_URL = f"sqlite:///{(DATA_DIR / 'recruitment.db').as_posix()}"
DATABASE_URL = os.getenv("DATABASE_URL", DEFAULT_DATABASE_URL)


class Base(DeclarativeBase):
    pass


def _calendar_year(value):
    # 旧记录可能是 ISO 周日期，周所属的年份与实际公历年份并不总是一致。
    try:
        return datetime.fromisoformat(value).year
    except (TypeError, ValueError):
        return None


def create_db_engine(database_url: str = DATABASE_URL) -> Engine:
    kwargs: dict[str, object] = {}
    if database_url.startswith("sqlite"):
        kwargs["connect_args"] = {"check_same_thread": False}
        if database_url in {"sqlite://", "sqlite:///:memory:"}:
            kwargs["poolclass"] = StaticPool

    db_engine = create_engine(database_url, **kwargs)

    if database_url.startswith("sqlite"):

        @event.listens_for(db_engine, "connect")
        def _configure_sqlite(dbapi_connection, _connection_record) -> None:
            from app.services.candidates import normalize_phone

            # 旧档案可能含其他字形的十进制数字。比较时统一，保留原记录供人工核对。
            dbapi_connection.create_function("normalize_phone", 1, normalize_phone, deterministic=True)
            dbapi_connection.create_function("calendar_year", 1, _calendar_year, deterministic=True)
            # 在库内核对签发指纹，跨账号判断录用冲突只需返回是否存在。
            dbapi_connection.create_function("sha256_hex", 1, lambda s: hashlib.sha256(s.encode()).hexdigest() if s else None,
                                             deterministic=True)
            cursor = dbapi_connection.cursor()
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.close()

    return db_engine


engine = create_db_engine()
SessionLocal = sessionmaker(
    bind=engine,
    class_=Session,
    autoflush=False,
    expire_on_commit=False,
)


def get_db() -> Generator[Session, None, None]:
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


@contextmanager
def session_scope(
    session_factory: sessionmaker[Session] = SessionLocal,
) -> Iterator[Session]:
    session = session_factory()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def init_db(bind: Engine | None = None) -> None:
    from app import models  # noqa: F401
    from app.migrations import prepare_upgrade, finish_upgrade

    target = bind or engine
    if str(target.url).startswith("sqlite:///"):
        database_path = target.url.database
        if database_path and database_path != ":memory:":
            Path(database_path).parent.mkdir(parents=True, exist_ok=True)
    prepare_upgrade(target)
    Base.metadata.create_all(target)
    conflicts = finish_upgrade(target)
    if conflicts:
        import warnings
        warnings.warn(f"历史重复投递保留，未添加全局唯一索引：{conflicts}", stacklevel=2)

