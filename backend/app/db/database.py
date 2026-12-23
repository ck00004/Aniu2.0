from __future__ import annotations

import logging
from collections.abc import Generator
from contextlib import contextmanager

from sqlalchemy import create_engine, event, inspect, text
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import get_settings
from app.db.models import Base as Base

_engine = None
_session_local = None


_SQLITE_BUSY_TIMEOUT_SECONDS = 30


def get_engine():
    global _engine
    if _engine is None:
        settings = get_settings()
        settings.sqlite_db_path.parent.mkdir(parents=True, exist_ok=True)
        _engine = create_engine(
            f"sqlite:///{settings.sqlite_db_path.as_posix()}",
            connect_args={
                "check_same_thread": False,
                # 写锁冲突时等待 30 秒而不是默认 5 秒后抛
                # "database is locked"（启动/调度/运行多线程并发场景）。
                "timeout": _SQLITE_BUSY_TIMEOUT_SECONDS,
            },
        )

        # WAL 模式：读写不互斥（调度线程读、运行线程写可并行），
        # 写写冲突由上面的 busy timeout 兜底等待。
        @event.listens_for(_engine, "connect")
        def _set_sqlite_pragma(dbapi_connection, _connection_record):
            # Decline unknown schemas before changing their journal mode.
            from app.db.migrations import _state

            if dbapi_connection.execute("PRAGMA journal_mode").fetchone()[0] != "wal":
                _state(dbapi_connection)
            cursor = dbapi_connection.cursor()
            cursor.execute("PRAGMA journal_mode=WAL")
            # 耐久性/缓存/映射策略走配置：交易库可用 SQLITE_SYNCHRONOUS=FULL。
            synchronous = str(settings.sqlite_synchronous or "NORMAL").strip().upper()
            if synchronous not in {"OFF", "NORMAL", "FULL", "EXTRA"}:
                synchronous = "NORMAL"
            cursor.execute(f"PRAGMA synchronous={synchronous}")
            # 外键约束默认关闭，必须逐连接显式开启（阶段 D）。
            cursor.execute("PRAGMA foreign_keys=ON")
            if settings.sqlite_cache_kib:
                cursor.execute(f"PRAGMA cache_size={int(settings.sqlite_cache_kib)}")
            if settings.sqlite_mmap_bytes:
                cursor.execute(f"PRAGMA mmap_size={int(settings.sqlite_mmap_bytes)}")
            cursor.close()

    return _engine


def get_session_local():
    global _session_local
    if _session_local is None:
        _session_local = sessionmaker(
            bind=get_engine(),
            autocommit=False,
            autoflush=False,
            expire_on_commit=False,
        )
    return _session_local


logger = logging.getLogger(__name__)


def _schema_meta_get(engine, key: str) -> str | None:
    with engine.connect() as connection:
        if not inspect(connection).has_table("schema_meta"):
            return None
        return connection.execute(
            text("SELECT value FROM schema_meta WHERE key=:key"), {"key": key}
        ).scalar()


def init_db(report=None) -> None:
    from app.db.migrations import migrate

    def log_step(phase, progress):
        if report:
            report(phase, progress)
        if phase not in ("backup", "backfill"):
            logger.info("init_db step: %s %d%%", phase, progress)

    migrate(get_engine(), get_settings().sqlite_db_path, log_step)


def get_db() -> Generator[Session, None, None]:
    session = get_session_local()()
    try:
        yield session
    finally:
        session.close()


@contextmanager
def session_scope() -> Generator[Session, None, None]:
    session = get_session_local()()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()
