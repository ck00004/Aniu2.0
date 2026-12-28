"""Read-only timing inspection. No upstream requests, prompts, summaries or order details."""

import argparse
import json
import sqlite3
from contextlib import closing
from pathlib import Path

from scripts.audit_freshness_217 import inspect_run as previous


def inspect_run(db, run_id):
    result = previous(db, run_id)
    if not result.get("started_at_db"):
        return result
    timeline = result.get("freshness") or {}
    # The full reasons on an authenticated page can contain model-generated text.
    timeline.pop("reason", None)
    timeline["block_count"] = len(timeline.pop("block_reasons", None) or [])
    record = db.execute(
        """select json_extract(payload,'$.review.verdict'),
      json_extract(payload,'$.usage.stages.review.ms'),
      json_extract(payload,'$.usage.context_rounds'),
      json_extract(payload,'$.usage.news_steps') from research_records where run_id=?""",
        (run_id,),
    ).fetchone()
    if record:
        result.update(
            verdict=record[0],
            review_ms=record[1],
            rounds=[
                dict(ms=r.get("elapsed_ms"), left=r.get("seconds_left"))
                for r in json.loads(record[2] or "[]")
            ],
            inline_steps=json.loads(record[3] or "[]"),
        )
    slot = timeline.get("slot")
    if slot and slot.endswith(":slot"):
        result["batches"] = [
            dict(
                id=i,
                stage=key.rsplit(":", 1)[-1],
                status=status,
                seconds=sec,
                source_status=json.loads(sources or "{}"),
                steps=json.loads(steps or "[]"),
            )
            for i, key, status, sec, sources, steps in db.execute(
                """
                select id,slot,status,json_extract(usage,'$.preparation_seconds'),
                  source_status,json_extract(usage,'$.news_steps') from news_preparation_records
                where slot in (?,?) order by id desc limit 8""",
                (slot, slot[:-4] + "warm"),
            )
        ]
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
