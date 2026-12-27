"""Offline upgrade of a stopped 20101 database. Default to a disposable copy."""

import argparse
import hashlib
import os
import sqlite3
from contextlib import closing
from pathlib import Path

from scripts.verify_upgrade_211 import check, verify
from scripts.verify_upgrade_212 import configuration
from scripts.verify_upgrade_213 import memory_signature


def records(path):
    digest = hashlib.sha256()
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("BEGIN")
        for query in (
            "SELECT id,symbol,operation,run_id,status,note,request_time,verified_at,updated_at FROM self_select_intents ORDER BY id",
            "SELECT * FROM trade_intents ORDER BY id",
            "SELECT id,provider,operation,request_summary,status,status_code,duration_ms,response_size,error_summary,created_at FROM tool_invocation_logs ORDER BY id",
        ):
            for row in db.execute(query):
                digest.update(repr(row).encode())
    return configuration(path), memory_signature(path), digest.digest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--backup", type=Path, required=True)
    parser.add_argument(
        "--apply", action="store_true", help="副本通过后迁移指定库，需先停机"
    )
    args = parser.parse_args()
    source = args.db.expanduser().resolve(strict=True)
    if check(source) != 20101:
        raise ValueError("仅用于从 20101 升级到 20104，请检查库路径和版本。")
    os.environ["SQLITE_DB_PATH"] = str(source)
    from app.core.config import get_settings
    from app.db.database import init_db
    from app.db.migrations import NUMBER, pending

    if NUMBER != 20104 or get_settings().sqlite_db_path.resolve(strict=True) != source:
        raise RuntimeError("目标版本或数据库路径不一致")
    before = records(source)

    def validate(path):
        if check(path) != NUMBER or pending(path) or records(path) != before:
            raise RuntimeError("结构、配置或历史内容核对失败，请保持停机并核对备份。")

    saved = verify(source, args.backup.expanduser(), verbose=False, validate=validate)
    if records(saved) != before or records(source) != before or check(source) != 20101:
        raise RuntimeError("备份与原库不一致，请停止其他写入。")
    if args.apply:
        init_db()
        validate(source)
    print("已迁移指定库。" if args.apply else "仅验证副本，原库未迁移。")
    count = len(before[0][1]["strategy_schedules"])
    print(
        f"Aniu 2.1.4 结构 20104 验证通过，已核对 {count} 条定时记录、应用和研究配置、记忆、意图与调用记录。"
    )
    print("未启动服务，未触发调度。")


if __name__ == "__main__":
    main()
