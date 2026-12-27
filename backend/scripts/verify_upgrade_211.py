#!/usr/bin/env python3
"""Make a consistent private snapshot and prove migration on a disposable copy.

Run only after old services stop. Never launches the application or touches a
broker/model. The original database is opened read-only; backup remains yours.
"""
from __future__ import annotations
import argparse
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile


def check(path: Path):
    with closing(sqlite3.connect(path.as_uri()+"?mode=ro",uri=True)) as db:
        if db.execute("PRAGMA integrity_check").fetchone() != ("ok",):
            raise RuntimeError("SQLite 完整性检查失败")
        if db.execute("PRAGMA foreign_key_check").fetchone():
            raise RuntimeError("SQLite 外键核对失败")
        return db.execute("PRAGMA user_version").fetchone()[0]


def verify(source: Path, backup: Path, *, verbose=True, validate=None):
    source=source.resolve(strict=True); backup=backup.resolve()
    if not source.is_file() or source.stat().st_size == 0 or backup == source or backup.exists():
        raise ValueError("请指定现有的非空数据库及不存在的独立备份文件")
    size=source.stat().st_size + (Path(str(source)+"-wal").stat().st_size if Path(str(source)+"-wal").exists() else 0)
    if shutil.disk_usage(source.parent).free < max(256*1024*1024, size*4):
        raise RuntimeError("磁盘空间不足：需要为一致性备份、验证副本及迁移事务预留至少四倍空间")
    backup.parent.mkdir(parents=True,exist_ok=True)
    if shutil.disk_usage(backup.parent).free < size*2:
        raise RuntimeError("备份目录磁盘空间不足")
    fd=os.open(backup,os.O_CREAT|os.O_EXCL|os.O_WRONLY,0o600);os.close(fd)
    with closing(sqlite3.connect(source.as_uri()+"?mode=ro",uri=True)) as old, closing(sqlite3.connect(backup)) as new:
        old.backup(new)
        new.commit()
    original_version=check(backup)
    root=Path(__file__).resolve().parents[1]
    with tempfile.TemporaryDirectory(prefix="aniu-verify-211-",dir=source.parent) as scratch:
        candidate=Path(scratch)/"candidate.sqlite3"
        shutil.copy2(backup,candidate)
        env=dict(os.environ,SQLITE_DB_PATH=str(candidate),MX_APIKEY="offline",MX_API_URL="https://test.invalid",
                 OPENAI_API_KEY="offline",OPENAI_BASE_URL="https://test.invalid",ANIU_GOTDX_URL="",
                 ANIU_MX_BREADTH="false",JIN10_API_BASE_URL="",CLS_API_BASE_URL="",PYTHONUNBUFFERED="1")
        subprocess.run([sys.executable,"-c", "from pathlib import Path; import os; from app.core.config import get_settings; from app.db.database import init_db; assert get_settings().sqlite_db_path.resolve()==Path(os.environ['SQLITE_DB_PATH']).resolve(); init_db()"],
                       env=env,cwd=root,check=True)
        from app.db.migrations import NUMBER
        if check(candidate)!=NUMBER:
            raise RuntimeError("验证副本未升级到当前结构")
        if validate is not None:
            validate(candidate)
    print(f"备份已核对：{backup}\n原结构 {original_version}，复制数据库迁移验证 {NUMBER} 通过。")
    if verbose:
        print("原数据库未迁移，未启动服务；实际升级须在确认所有旧实例停止后另行执行。")
    return backup


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--db",type=Path,required=True)
    p.add_argument("--backup",type=Path,help="必须是不存在的文件；默认数据库目录下 upgrade_backups")
    args=p.parse_args()
    backup=args.backup or args.db.resolve().parent/"upgrade_backups"/(args.db.name+"."+datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")+".bak")
    verify(args.db,backup)

if __name__=="__main__":
    main()
