"""Read-only timing inspection. No upstream requests, prompts, summaries or order details."""

import argparse
import json
import sqlite3
from contextlib import closing
from pathlib import Path

from scripts.audit_freshness_219 import inspect_run as previous


def inspect_run(db, run_id):
    result = previous(db, run_id)
    row = db.execute(
        """SELECT json_extract(payload, '$.watch_checks'),
            json_extract(payload, '$.execution.watch_results'),
            json_extract(payload, '$.snapshot.tool_index'),
            json_extract(payload, '$.snapshot.historical_close.failures'),
            json_extract(payload, '$.snapshot.historical_close.expected'),
            json_array_length(payload, '$.snapshot.historical_close.missing')
           FROM research_records WHERE run_id=?""",
        (run_id,),
    ).fetchone()
    if row:
        result["history"].update(
            failures=json.loads(row[3] or "{}"), expected=row[4], missing=row[5]
        )
        if row[0]:
            result["watch"] = {
                "indexed": len(json.loads(row[2] or "{}")),
                "checks": [
                    {
                        "index": i,
                        "operation": v.get("operation"),
                        "status": v.get("status"),
                        "verdict": v.get("verdict"),
                        "invalid": len(v.get("invalid_refs") or []),
                        "citations": len(v.get("evidence") or []),
                    }
                    for i, v in enumerate(json.loads(row[0]), 1)
                ],
                "results": [
                    {
                        "index": i,
                        "status": v.get("status"),
                        "attempts": v.get("write_attempts"),
                    }
                    for i, v in enumerate(json.loads(row[1] or "[]"), 1)
                ],
            }
    return result


def audit(path, run_id, limit):
    uri = path.expanduser().resolve(strict=True).as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=3)) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        ids = (
            [run_id]
            if run_id is not None
            else [
                row[0]
                for row in db.execute(
                    "SELECT id FROM strategy_runs ORDER BY id DESC LIMIT ?", (limit,)
                )
            ]
        )
        return [inspect_run(db, i) for i in ids]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, required=True)
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--run-id", type=int)
    group.add_argument("--latest", type=int, default=5)
    args = parser.parse_args()
    if not 1 <= args.latest <= 50:
        parser.error("仅支持 1 到 50 条记录")
    print(
        json.dumps(
            audit(args.db, args.run_id, args.latest), indent=2, ensure_ascii=False
        )
    )
    print(
        "只读核查。未查到记录不能证明没有发送委托。中断、未知或未决状态应先对账，不要直接重跑。"
    )


if __name__ == "__main__":
    main()
