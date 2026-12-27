"""SQLite startup migrations. One writer, one consistent backup, one atomic commit."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import sqlite3
import tempfile
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from app.db import legacy
from app.db.models import Base

log = logging.getLogger(__name__)
VERSION = "2.1.4"
NUMBER = 20104
RESEARCH = {
    "research_config",
    "news_events",
    "news_checkpoints",
    "research_records",
    "shadow_records",
}
HISTORY = "schema_migrations"
LEGACY_VERSION = "2026-11-03-stage-d"
# Data that must not be modified by a structural migration. Only digests live in memory.
PROTECTED = {
    "app_settings": (
        "id",
        "system_prompt",
        "prompt_templates_json",
        "llm_model",
        "llm_api_key",
        "mx_api_key",
        "jin10_api_base_url",
        "cls_api_base_url",
        "llm_reasoning_effort",
        "automation_context_window_tokens",
        "automation_target_prompt_tokens",
        "trade_enabled",
        "max_actions",
    ),
    "strategy_schedules": (
        "id",
        "name",
        "enabled",
        "run_type",
        "task_prompt",
        "cron_expression",
        "market_day_type",
        "timeout_seconds",
    ),
    "trade_intents": (
        "id",
        "intent_key",
        "run_id",
        "action_id",
        "status",
        "symbol",
        "side",
        "quantity",
        "provider_order_id",
    ),
    "self_select_intents": ("id", "symbol", "run_id", "operation", "status"),
    "trade_orders": ("id", "run_id", "symbol", "action", "quantity", "price", "status"),
    "strategy_run_actions": ("id", "run_id", "status", "action_type", "tool_call_id"),
    "strategy_runs": ("id", "status", "started_at", "schedule_id"),
    "strategy_run_payloads": (
        "id",
        "run_id",
        "payload_type",
        "sha256",
        "original_size",
        "compressed_size",
    ),
    "chat_messages": ("id", "session_id", "role", "content"),
    "memory_items": ("id", "version", "content", "reason", "trust_level", "review_evidence"),
}


class MigrationError(RuntimeError):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def _tables(db):
    return {
        r[0]
        for r in db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        )
    }


def _state(db):
    tables = _tables(db)
    meta = (
        dict(db.execute("SELECT key,value FROM schema_meta"))
        if "schema_meta" in tables
        else {}
    )
    number = db.execute("PRAGMA user_version").fetchone()[0]
    version = meta.get("schema_version")
    if number not in (0, 20000, 20001, 20100, 20101, NUMBER) or version not in (
        None,
        LEGACY_VERSION,
        "2.0.1",
        "2.0.0",
        "2.1.0",
        "2.1.1",
        VERSION,
    ):
        raise MigrationError(
            "unsupported_version",
            f"无法识别或高于当前版本的数据库 {version!r} / {number}",
        )
    if tables and not (
        tables
        & {
            "app_settings",
            "strategy_runs",
            "strategy_schedules",
            "chat_sessions",
            "trade_intents",
            "self_select_intents",
        }
    ):
        raise MigrationError("not_aniu", "数据库缺少 Aniu 的核心表，已停止写入")
    if HISTORY in tables:
        latest = db.execute(
            "SELECT version FROM schema_migrations ORDER BY id DESC LIMIT 1"
        ).fetchone()
        if latest and latest[0] not in ("2.0.0", "2.0.1", "2.1.0", "2.1.1", VERSION):
            raise MigrationError("unsupported_version", "迁移记录包含不支持的版本")
    else:
        latest = None
    current = (
        number == NUMBER
        and version == VERSION
        and latest
        and latest[0] == VERSION
        and meta.get(legacy.BACKFILL) == "done"
        and not _missing(db, tables)
    )
    return tables, meta, bool(current)


def _missing(db, tables):
    for table in Base.metadata.sorted_tables:
        if table.name not in tables:
            return table.name
        columns = {r[1] for r in db.execute(f'PRAGMA table_info("{table.name}")')}
        missing = set(table.columns.keys()) - columns
        if missing:
            return table.name + "." + sorted(missing)[0]
    return None


def pending(path: Path):
    """Read-only hint for serving a maintenance page. Rechecked under the writer lock."""
    if not path.exists() or path.stat().st_size == 0:
        return False
    try:
        with closing(
            sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0.1)
        ) as db:
            return not _state(db)[2]
    except (sqlite3.Error, MigrationError):
        return True


def _snapshot(db, tables):
    result = {}
    for name in sorted(tables.intersection(Base.metadata.tables)):
        count = db.execute(f'SELECT count(*) FROM "{name}"').fetchone()[0]
        result[name] = count
    return result


# Compare the expected canonical value only for legacy null/empty defaults.
_CANONICAL_DEFAULTS = {
    ("app_settings", "llm_reasoning_effort"): "high",
    ("app_settings", "prompt_templates_json"): "{}",
    ("app_settings", "automation_context_window_tokens"): 131072,
    ("app_settings", "automation_target_prompt_tokens"): 111411,
    ("strategy_schedules", "run_type"): "analysis",
    ("strategy_schedules", "market_day_type"): "trading_day",
}


def _protected(db, fields=None):
    if fields is None:
        tables = _tables(db)
        fields = {}
        for table, keys in PROTECTED.items():
            if table not in tables:
                continue
            names = {row[1] for row in db.execute(f'PRAGMA table_info("{table}")')}
            fields[table] = [k for k in keys if k in names]
    digest = hashlib.sha256()
    for name, keys in fields.items():
        if "id" not in keys:
            raise MigrationError("schema", "旧表缺少主键 " + name)
        query = f'SELECT {",".join(keys)} FROM "{name}" ORDER BY id'
        for row in db.execute(query):
            for key, val in zip(keys, row):
                if val is None or (isinstance(val, str) and not val.strip()):
                    val = _CANONICAL_DEFAULTS.get((name, key), val)
                digest.update(repr((name, row[0], key, val)).encode())
    return fields, digest.digest()


def _verify(db):
    check = db.execute("PRAGMA integrity_check(1)").fetchone()
    if not check or check[0] != "ok":
        raise MigrationError("integrity", "SQLite 完整性检查失败")
    if db.execute("PRAGMA foreign_key_check").fetchone():
        raise MigrationError("foreign_key", "数据库存在无效外键，请核对原库")


def _backup(path, db, report, unmarked):
    size = (
        db.execute("PRAGMA page_count").fetchone()[0]
        * db.execute("PRAGMA page_size").fetchone()[0]
    )
    # Reserve space for the WAL as well. Disk-full errors still roll back the transaction.
    need = size + max(64 * 1024**2, size if unmarked else size // 10)
    if shutil.disk_usage(path.parent).free < need:
        raise MigrationError("space", f"数据库迁移至少需要 {need} 字节可用空间")
    folder = path.parent / "migration_backups"
    folder.mkdir(mode=0o700, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")
    fd, name = tempfile.mkstemp(
        dir=folder, prefix=f"{path.name}.{stamp}-", suffix=".partial"
    )
    os.close(fd)
    temp = Path(name)
    dest = temp.with_suffix(".bak")
    try:
        # The caller owns BEGIN IMMEDIATE. A distinct reader sees every committed WAL frame.
        with (
            closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as reader,
            closing(sqlite3.connect(temp)) as backup,
        ):
            reader.backup(
                backup,
                pages=1024,
                progress=lambda _, remaining, total: report(
                    "backup", 5 + int(32 * (total - remaining) / max(1, total))
                ),
            )
            backup.execute("PRAGMA journal_mode=DELETE")
            report("backup_check", 38)
            _verify(backup)
        with temp.open("rb") as f:
            os.fsync(f.fileno())
        temp.replace(dest)
        if os.name == "posix":
            fd = os.open(folder, os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        log.info("Verified migration backup %s", dest)
        return dest.name
    finally:
        temp.unlink(missing_ok=True)


def _history(conn):
    conn.exec_driver_sql(
        "CREATE TABLE IF NOT EXISTS schema_meta(key TEXT PRIMARY KEY, value TEXT NOT NULL)"
    )
    conn.exec_driver_sql("""CREATE TABLE IF NOT EXISTS schema_migrations(
        id INTEGER PRIMARY KEY, previous TEXT NOT NULL, version TEXT NOT NULL,
        kind TEXT NOT NULL, applied_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        backup TEXT, counts TEXT NOT NULL)""")


def _upgrade_200(conn, report):
    report("schema", 50)
    Base.metadata.create_all(bind=conn)


def _upgrade_201(conn, report):
    report("repair", 55)
    legacy.repair_columns(conn)
    legacy.backfill_runs(conn, report)


def _upgrade_210(conn, report):
    report("research", 82)
    Base.metadata.create_all(bind=conn)


def _upgrade_211(conn, report):
    report("schedule_deadline", 84)
    # Additive only. A legacy retry without a proven deadline is never replayed.
    legacy.repair_columns(conn)


def _upgrade_214(conn, report):
    report("self_select_review", 84)
    for name in ("self_select_intents", "tool_invocation_logs"):
        columns = {r[1] for r in conn.exec_driver_sql(f'PRAGMA table_info("{name}")')}
        legacy.add_missing_columns(conn, Base.metadata.tables[name], columns)


STEPS = (
    ("2.0.0", _upgrade_200),
    ("2.0.1", _upgrade_201),
    ("2.1.0", _upgrade_210),
    ("2.1.1", _upgrade_211),
    (VERSION, _upgrade_214),
)


def _validate(db, before, protected):
    missing = _missing(db, _tables(db))
    if missing:
        raise MigrationError("schema", "迁移后缺少 " + missing)
    if before != _snapshot(db, set(before)):
        raise MigrationError("counts", "迁移改变了旧表行数")
    if protected != _protected(db, protected[0]):
        raise MigrationError("data", "受保护字段发生变化")
    _verify(db)


def migrate(engine, path: Path, report):
    report("checking", 1)
    with engine.connect() as conn:
        db = conn.connection.driver_connection
        conn.exec_driver_sql("BEGIN IMMEDIATE")
        try:
            tables, meta, current = _state(db)
            if current:
                conn.rollback()
                return
            fresh = not tables
            old = meta.get("schema_version")
            source = old or (
                "empty" if fresh else "2.0.0" if RESEARCH <= tables else "legacy"
            )
            backup = None
            if not fresh:
                report("backup", 5)
                backup = _backup(path, db, report, meta.get(legacy.BACKFILL) != "done")
            report("inventory", 43)
            counts = _snapshot(db, tables)
            protected = _protected(db)
            _history(conn)
            kind = "create" if fresh else "repair" if source == VERSION else "upgrade"
            previous = source
            for version, step in STEPS:
                if version == "2.0.0" and source in ("2.0.0", "2.0.1", "2.1.0", "2.1.1", VERSION):
                    if not set(Base.metadata.tables) <= tables:
                        _upgrade_200(conn, report)
                    continue
                if version == "2.0.1" and source in ("2.0.1", "2.1.0", "2.1.1", VERSION):
                    # Repair incomplete older structures without replaying their history.
                    if source != "2.1.1" or meta.get(legacy.BACKFILL) != "done":
                        _upgrade_201(conn, report)
                    continue
                if version == "2.1.0" and source in ("2.1.0", "2.1.1", VERSION):
                    _upgrade_210(conn, report)
                    continue
                if version == "2.1.1" and source in ("2.1.1", VERSION):
                    continue
                step(conn, report)
                conn.exec_driver_sql(
                    "INSERT INTO schema_migrations(previous,version,kind,backup,counts) VALUES(?,?,?,?,?)",
                    (
                        previous,
                        version,
                        kind,
                        backup,
                        json.dumps(counts, sort_keys=True),
                    ),
                )
                previous = version
            report("validate", 85)
            _validate(db, counts, protected)
            conn.exec_driver_sql(
                "INSERT OR REPLACE INTO schema_meta(key,value) VALUES('schema_version',?)",
                (VERSION,),
            )
            conn.exec_driver_sql(f"PRAGMA user_version={NUMBER}")
            if not _state(db)[2]:
                raise MigrationError("schema", "版本或迁移标记写入失败")
            report("commit", 96)
            conn.commit()
        except BaseException:
            conn.rollback()
            log.exception(
                "SQLite migration aborted; no scheduler or trading service may start"
            )
            raise
