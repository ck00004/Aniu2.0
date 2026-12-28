"""Read-only inspection of local run outcomes. No remote APIs or raw model data."""

import argparse
import json
import sqlite3
from contextlib import closing
from pathlib import Path


def inspect_run(db, run_id):
    row = db.execute(
        """SELECT status,run_type,started_at,finished_at,
        instr(coalesce(error_message,''),'服务重启')>0,
        error_message is not null FROM strategy_runs WHERE id=?""",
        (run_id,),
    ).fetchone()
    if row is None:
        return {"run_id": run_id, "found": False}
    result = dict(
        run_id=run_id,
        status=row[0],
        run_type=row[1],
        started_at_db=row[2],
        finished_at_db=row[3],
        error_class="restart" if row[4] else "other" if row[5] else None,
    )
    for table in ("strategy_run_actions", "trade_intents", "self_select_intents"):
        result[table] = dict(
            db.execute(
                f"SELECT status,count(*) FROM {table} WHERE run_id=? GROUP BY status",
                (run_id,),
            )
        )
    result["check_before_replay"] = (
        any(
            result[k]
            for k in ("trade_intents", "self_select_intents", "strategy_run_actions")
        )
        or row[0] != "completed"
    )
    record = db.execute(
        """SELECT json_extract(payload,'$.freshness'),json_extract(payload,'$.news_preparation.background_snapshot_state'),
         json_extract(payload,'$.market_data_state.fresh') FROM research_records WHERE run_id=?""",
        (run_id,),
    ).fetchone()
    if record:
        result.update(
            news=record[1],
            market_fresh=record[2],
            freshness=json.loads(record[0]) if record[0] else None,
        )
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
