"""Back up an existing Aniu 2.1.2 database and audit the new read policy offline."""

import argparse
import hashlib
import sqlite3
from collections import Counter
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.services.memory_policy import Inventory
from scripts.verify_upgrade_211 import check, verify
from scripts.verify_upgrade_212 import configuration


def memory_signature(path):
    digest = hashlib.sha256()
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("BEGIN")
        for name in ("memory_items", "memory_activities", "memory_dreams"):
            for row in db.execute(f'SELECT * FROM "{name}" ORDER BY id'):
                digest.update(repr(row).encode())
    return digest.digest()


def audit(source, backup):
    source = source.expanduser().resolve(strict=True)
    if check(source) != 20101:
        raise ValueError("仅适用于已升级至 20101 的数据库，请先核对应用版本和库路径。")
    original = configuration(source), memory_signature(source)
    saved = verify(source, backup, verbose=False)
    engine = create_engine(
        "sqlite://",
        creator=lambda: sqlite3.connect(saved.as_uri() + "?mode=ro", uri=True),
    )
    try:
        with Session(engine) as session:
            view = Inventory(session, datetime.now(UTC))
            stats = Counter(
                "执行记录"
                if view.kind[mid] == "execution"
                else "仅保留边界"
                if mid in view.excerpts
                else "候选经验"
                if view.eligible(mid)
                else "隔离经验"
                for mid in view.rows
            )
    finally:
        engine.dispose()
    for path in (saved, source):
        if original != (configuration(path), memory_signature(path)):
            raise RuntimeError("配置或记忆已变化，请保持停机，核对目标库和备份。")
    print(
        f"Aniu 2.1.3 核验完成，结构 20101，{len(original[0][1]['strategy_schedules'])} 条定时记录。"
    )
    print("已核对应用、研究、定时配置及三张记忆表。原库未写入，未运行清理或调度。")
    print("只读预览（不含软删除）", dict(stats))
    return stats


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--backup", type=Path, required=True, help="新的备份文件路径")
    args = parser.parse_args()
    audit(args.db, args.backup.expanduser())


if __name__ == "__main__":
    main()
