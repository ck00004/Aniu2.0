"""Check a stopped 2.1.10 database with 2.1.11 on a temporary copy only."""

import argparse
import json
from pathlib import Path

from scripts.verify_upgrade_211 import check, verify
from scripts.verify_upgrade_214 import records


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--backup", type=Path, required=True)
    args = parser.parse_args()
    source = args.db.expanduser().resolve(strict=True)
    from app import __version__
    from app.db.migrations import NUMBER, pending

    if (
        __version__ != "2.1.11"
        or NUMBER != 20104
        or check(source) != NUMBER
        or pending(source)
    ):
        raise RuntimeError(
            "需要已就绪的 2.1.4 结构 20104 和 2.1.11 代码。请核对版本与数据库。"
        )
    before = records(source)

    columns, data = before[0]
    config = [
        dict(zip(columns["research_config"], row)) for row in data["research_config"]
    ]
    options = next((json.loads(row["options"]) for row in config if row["id"] == 1), {})
    print("证据有效期保持", options.get("max_age", 600), "秒。")

    def validate(path):
        if check(path) != NUMBER or pending(path) or records(path) != before:
            raise RuntimeError(
                "配置或历史核对失败。请保持停机，核对数据库和其他写入进程。"
            )

    saved = verify(source, args.backup.expanduser(), verbose=False, validate=validate)
    validate(source)
    validate(saved)
    count = len(before[0][1]["strategy_schedules"])
    print(
        f"Aniu 2.1.11 已核对应用与研究配置、完整提示词、{count} 条定时记录、记忆、意图和调用记录。"
    )
    print("结构保持 20104，未迁移源库，未启动服务。")


if __name__ == "__main__":
    main()
