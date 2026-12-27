"""Offline 2.1.0 / 2.1.1 upgrade. Never start the application or scheduler."""

from __future__ import annotations

import argparse
import os
import sqlite3
from contextlib import closing
from datetime import datetime
from pathlib import Path

from scripts.verify_upgrade_211 import check, verify


def configuration(path: Path, columns=None):
    """Compare all pre-existing settings in memory. Never print prompts or keys."""
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("BEGIN")
        if columns is None:
            columns = {
                name: [row[1] for row in db.execute(f'PRAGMA table_info("{name}")')]
                for name in ("app_settings", "strategy_schedules", "research_config")
            }
        data = {}
        for table, names in columns.items():
            if "id" not in names:
                raise RuntimeError(f"缺少 {table} 配置表或主键")
            projection = ",".join('"' + name.replace('"', '""') + '"' for name in names)
            data[table] = db.execute(
                f'SELECT {projection} FROM "{table}" ORDER BY id'
            ).fetchall()
        return columns, data


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument(
        "--backup", type=Path, help="全新的备份路径，默认保存在库旁的 upgrade_backups"
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="先备份和验证，再初始化指定库。需先停止所有实例",
    )
    args = parser.parse_args()
    from app.db.migrations import NUMBER
    if args.apply and NUMBER != 20101:
        raise RuntimeError("请改用与当前代码版本相符的升级脚本。")
    source = args.db.expanduser().resolve(strict=True)
    if check(source) not in (20100, 20101):
        raise RuntimeError("此工具仅用于已有的 Aniu 2.1.0 或 2.1.1 结构")
    before = configuration(source)
    backup = args.backup or source.parent / "upgrade_backups" / (
        source.name + datetime.now().strftime(".pre212-%Y%m%dT%H%M%S%f.bak")
    )
    saved = verify(source, backup, verbose=False)
    if before != configuration(saved) or before != configuration(source):
        raise RuntimeError("备份期间配置发生变化，停止升级")
    if not args.apply:
        print("Aniu 2.1.2 副本检查完成，应用库未迁移。结构版本沿用 20101。")
        return
    os.environ["SQLITE_DB_PATH"] = str(source)
    from app.core.config import get_settings
    from app.db.database import init_db
    from app.db.migrations import pending

    if get_settings().sqlite_db_path.resolve(strict=True) != source:
        raise RuntimeError("应用与目标数据库路径不一致")
    if pending(source):
        init_db()
    if (
        check(source) != 20101
        or pending(source)
        or before != configuration(source, before[0])
    ):
        raise RuntimeError("结构、完整性或配置核对失败，请保持停机并核对备份")
    print(
        f"Aniu 2.1.2 升级检查通过，结构 20101，{len(before[1]['strategy_schedules'])} 条定时记录。"
    )
    print("已核对原有应用配置、定时任务与研究配置，未启动服务。")


if __name__ == "__main__":
    main()
