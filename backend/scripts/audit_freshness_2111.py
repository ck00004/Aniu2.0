"""Offline, read-only audit by position. Never print commands, symbols, memory contents or account data."""

import argparse
import gzip
import io
import json
import sqlite3
from collections import Counter
from contextlib import closing
from pathlib import Path

from app.services.runs.memory_reads import classify
from scripts.audit_freshness_2110 import inspect_run as previous


def _legacy_reads(db, run_id):
    # Only inspect the decision for a nominated old run. Bound decompression
    # and return aggregate labels even when old records contain private text.
    limit = 32 * 1024 * 1024
    try:
        row = db.execute(
            "select payload_data,compression from strategy_run_payloads where run_id=? and payload_type='decision' and length(payload_data)<=?",
            (run_id, limit),
        ).fetchone()
        if row and row[0]:
            raw = row[0]
            if (row[1] or "gzip") == "gzip":
                with gzip.GzipFile(fileobj=io.BytesIO(raw)) as gz:
                    raw = gz.read(limit + 1)
        else:
            row = db.execute(
                "select decision_payload from strategy_runs where id=? and length(decision_payload)<=?",
                (run_id, limit),
            ).fetchone()
            raw = row[0] if row else None
        if not raw or len(raw) > limit:
            return []
        calls = json.loads(raw).get("tool_calls") or []
        return [
            {"status": classify(call["result"])[0]}
            for call in calls
            if isinstance(call, dict)
            and call.get("name") == "memory_read"
            and isinstance(call.get("result"), dict)
        ]
    except (ValueError, TypeError, AttributeError, EOFError, OSError, sqlite3.Error):
        return []


def inspect_run(db, run_id, *, legacy=True):
    result = previous(db, run_id)
    row = db.execute(
        """SELECT json_extract(payload,'$.watch_checks'),
        json_extract(payload,'$.snapshot.watch'),
        json_extract(payload,'$.snapshot.overview.quotes'),
        json_extract(payload,'$.minute_diagnostics'),
        json_extract(payload,'$.usage.memory_reads'),
        json_extract(payload,'$.snapshot.tool_index')
        FROM research_records WHERE run_id=?""",
        (run_id,),
    ).fetchone()
    if not row:
        return result
    checks, watch, quotes, details, reads, index = [
        json.loads(x or "null") for x in row
    ]
    quoted = {q.get("symbol") for q in quotes or []}
    for item, check in zip(result.get("watch", {}).get("checks", []), checks or []):
        code = check.get("symbol")
        item.update(
            in_pool=code in watch if isinstance(watch, list) else None,
            quoted=code in quoted if quotes is not None else None,
            invalid_overview="overview" in (check.get("invalid_refs") or []),
            original_invalid=len(check.get("original_invalid_refs") or []),
            correction=check.get("correction"),
            roles={
                role: len(refs)
                for role, refs in (check.get("evidence_roles") or {}).items()
                if role
                in ("direct", "pool", "membership", "context", "market", "invalid")
            },
        )
    if details is not None:
        result["history"]["diagnostics"] = [
            dict(
                index=i,
                **{
                    k: v[k]
                    for k in (
                        "cause",
                        "expected",
                        "received",
                        "closed",
                        "first",
                        "last",
                        "missing_count",
                        "missing",
                        "extra",
                        "forming",
                        "quarantined",
                        "retry",
                        "path",
                        "as_of",
                    )
                    if k in v
                },
            )
            for i, v in enumerate(details, 1)
        ]
    source = "usage"
    if (
        reads is None
        and legacy
        and any(t.get("tool") == "memory_read" for t in (index or {}).values())
    ):
        reads = _legacy_reads(db, run_id)
        source = "legacy_decision" if reads else "unavailable"
    result["memory"] = {
        "source": source if reads is not None else "unavailable",
        "statuses": dict(
            Counter(
                v["status"]
                for v in reads or []
                if v.get("status") in ("matched", "no_match", "empty", "failed")
            )
        ),
        "reused": sum(bool(v.get("reused")) for v in reads or []),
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
        return [inspect_run(db, i, legacy=run_id is not None) for i in ids]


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
