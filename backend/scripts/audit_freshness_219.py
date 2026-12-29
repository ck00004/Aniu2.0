"""Read-only timing inspection. No upstream requests, prompts, summaries or order details."""

import argparse
import json
import sqlite3
from contextlib import closing
from pathlib import Path

from scripts.audit_freshness_218 import inspect_run as previous


def inspect_run(db, run_id):
    result = previous(db, run_id)
    row = db.execute(
        """select
        json_extract(payload,'$.analysis_outcome.status'),
        json_extract(payload,'$.snapshot.overview.phase'),
        json_extract(payload,'$.snapshot.overview.total'),
        json_array_length(payload,'$.snapshot.overview.quotes'),
        json_array_length(payload,'$.snapshot.overview.missing'),
        json_extract(payload,'$.snapshot.overview.date_checks'),
        json_extract(payload,'$.snapshot.overview.filtered'),
        json_extract(payload,'$.snapshot.historical_close.date'),
        json_extract(payload,'$.snapshot.historical_close.end'),
        json_array_length(payload,'$.snapshot.historical_close.quotes'),
        json_array_length(payload,'$.snapshot.historical_close.not_requested'),
        json_extract(payload,'$.news_preparation.background_cutoff'),
        json_extract(payload,'$.news_preparation.decision_age_seconds'),
        json_extract(payload,'$.analysis_outcome.news_state'),
        json_array_length(payload,'$.plans')
        from research_records where run_id=?""",
        (run_id,),
    ).fetchone()
    if row:
        result.update(
            analysis=row[0],
            phase=row[1],
            market=dict(
                total=row[2],
                quotes=row[3],
                missing=row[4],
                date_checks=json.loads(row[5] or "[]"),
                filtered=json.loads(row[6] or "{}"),
            ),
            history=dict(date=row[7], end=row[8], quotes=row[9], not_requested=row[10]),
            news_cutoff=row[11],
            news_age=row[12],
            final_news=row[13],
            plans=row[14],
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
