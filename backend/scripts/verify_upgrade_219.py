"""Check a private copy by default. Explicit activation changes only max_age."""

import argparse
import json
import sqlite3
from contextlib import closing
from copy import deepcopy
from pathlib import Path

from scripts.verify_upgrade_211 import check, verify
from scripts.verify_upgrade_214 import records


def options(snapshot):
    columns, tables = snapshot[0]
    rows = tables["research_config"]
    cols = columns["research_config"]
    if not rows:
        return {}
    if len(rows) != 1 or rows[0][cols.index("id")] != 1:
        raise RuntimeError("研究配置记录不唯一或主键异常。")
    raw = rows[0][cols.index("options")]
    value = json.loads(raw)
    if not isinstance(value, dict) or (
        "max_age" in value
        and (type(value["max_age"]) is not int or value["max_age"] not in (300, 600))
    ):
        raise RuntimeError("研究配置异常或存在自定义有效期，未覆盖。")
    return value


def transition(path, before, *, restore=None):
    """Compare the stopped database again under a write lock. Preserve other fields."""
    current = options(before)
    desired = deepcopy(current)
    if restore is None:
        if "max_age" in current:
            desired["max_age"] = 600
    else:
        previous = options(restore)
        if "max_age" in previous:
            desired["max_age"] = previous["max_age"]
        else:
            desired.pop("max_age", None)
    expected = deepcopy(before)
    with (
        closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=3)) as db,
        db,
    ):
        db.execute("BEGIN IMMEDIATE")
        if records(path) != before:
            raise RuntimeError("停机备份后记录有变化，已中止。")
        if desired != current:
            if db.execute(
                "select 1 from sqlite_master where type='trigger' and tbl_name='research_config'"
            ).fetchone():
                raise RuntimeError("研究配置表存在额外触发器，已中止。")
            if restore and desired == previous and restore[0][1]["research_config"]:
                # Preserve the original serialization only when all other options
                # still match. Later configuration edits always take precedence.
                cols, tables = restore[0]
                raw = tables["research_config"][0][
                    cols["research_config"].index("options")
                ]
                cur = db.execute(
                    "UPDATE research_config SET options=? WHERE id=1", (raw,)
                )
            elif "max_age" in desired:
                cur = db.execute(
                    "UPDATE research_config SET options=json_set(options,'$.max_age',?) WHERE id=1",
                    (desired["max_age"],),
                )
            else:
                cur = db.execute(
                    "UPDATE research_config SET options=json_remove(options,'$.max_age') WHERE id=1"
                )
            if cur.rowcount != 1 or db.total_changes != 1:
                raise RuntimeError("研究配置更新数量异常。")
            cols, data = expected[0]
            updated = db.execute(
                "SELECT options FROM research_config WHERE id=1"
            ).fetchone()[0]
            row = list(data["research_config"][0])
            row[cols["research_config"].index("options")] = updated
            data["research_config"] = [tuple(row)]
        if options(expected) != desired:
            raise RuntimeError("有效期以外的研究配置发生变化，已回滚。")
    if records(path) != expected:
        raise RuntimeError("核对失败，请保持停机并检查备份。")
    return expected


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--backup", type=Path)
    group = parser.add_mutually_exclusive_group()
    group.add_argument(
        "--apply-from", type=Path, help="用已验证的停机备份核对原库后启用 600 秒"
    )
    group.add_argument(
        "--rollback-from", type=Path, help="按升级前备份恢复时限，保留升级后记录"
    )
    args = parser.parse_args()
    if bool(args.backup) == bool(args.apply_from):
        parser.error("预演或回退需指定新 --backup，启用仅指定 --apply-from")
    source = args.db.expanduser().resolve(strict=True)
    from app import __version__
    from app.db.migrations import NUMBER, pending

    def require_ready(path):
        if (
            __version__ != "2.1.9"
            or NUMBER != 20104
            or check(path) != NUMBER
            or pending(path)
        ):
            raise RuntimeError("需要已就绪的 20104 数据库和 2.1.9 代码。")

    require_ready(source)
    before = records(source)
    options(before)
    reference = args.apply_from or args.rollback_from
    restore = None
    if reference:
        reference = reference.expanduser().resolve(strict=True)
        if reference.samefile(source):
            raise RuntimeError("必须使用独立的升级前备份。")
        require_ready(reference)
        original = records(reference)
        if args.rollback_from:
            restore = original
        elif original != before:
            raise RuntimeError("停机备份与原库不符。")
    if args.backup:

        def validate(path):
            require_ready(path)
            transition(path, before, restore=restore)

        saved = verify(
            source, args.backup.expanduser(), verbose=False, validate=validate
        )
        if records(saved) != before or records(source) != before:
            raise RuntimeError("备份与原库不符。")
    if reference:
        transition(source, before, restore=restore)
        print("已恢复升级前有效期设置。" if restore else "已启用 600 秒证据有效期。")
    else:
        print("仅在副本预演 600 秒有效期，未修改源库。")
    count = len(before[0][1]["strategy_schedules"])
    print(
        f"Aniu 2.1.9 已核对应用与研究配置、完整提示词、{count} 条定时记录、记忆、意图和调用记录。结构保持 20104，未启动服务。"
    )


if __name__ == "__main__":
    main()
