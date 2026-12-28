"""Read-only replay of archived MX news projections. Never call a model or an MX endpoint."""

import argparse
import gzip
import hashlib
import io
import json
import sqlite3
from contextlib import closing
from pathlib import Path

from app.services.runs.requirements import _tool_result_has_valid_payload
from app.services.runs.tool_context import NEWS, MainContext, dump

LIMIT = 128 * 1024 * 1024


def load_calls(db, run):
    for kind, column in (("skill", "skill_payloads"), ("decision", "decision_payload")):
        row = db.execute(
            "SELECT CASE WHEN length(payload_data)<=? THEN payload_data END,compression,sha256,length(payload_data) "
            "FROM strategy_run_payloads WHERE run_id=? AND payload_type=?",
            (LIMIT, run, kind),
        ).fetchone()
        if row:
            body, compression, digest, size = row
            if size > LIMIT:
                raise ValueError("archive too large")
            if (compression or "gzip").lower() == "gzip":
                with gzip.GzipFile(fileobj=io.BytesIO(body)) as stream:
                    body = stream.read(LIMIT + 1)
            if len(body) > LIMIT or (
                digest and hashlib.sha256(body).hexdigest() != digest
            ):
                raise ValueError("archive integrity")
            origin = "cold"
        else:
            row = db.execute(
                f"SELECT {column} FROM strategy_runs WHERE id=? AND length({column})<=?",
                (run, LIMIT),
            ).fetchone()
            if not row or not row[0]:
                continue
            body = row[0]
            origin = "hot"
        payload = json.loads(body)
        if isinstance(payload, dict):
            calls = [
                c
                for c in payload.get("tool_calls") or []
                if isinstance(c, dict) and c.get("name") == NEWS
            ]
            if calls:
                return origin + "_" + kind, calls
    return "missing", []


def replay(db, run):
    origin, calls = load_calls(db, run)
    details = []
    for n, old in enumerate(calls, 1):
        wrapper = old.get("result")
        if not isinstance(wrapper, dict):
            raise ValueError("missing result")
        # Independent re-projection, ignoring prior failure flags. No keyword or raw text is printed.
        call = dict(id=str(n), name=NEWS, result=wrapper)
        obj = json.loads(MainContext().register(call, dump(wrapper)))
        details.append(
            {
                "n": n,
                "previous_gate": _tool_result_has_valid_payload(old),
                "status": obj["status"],
                "received": obj["received"],
                "valid": obj["valid"],
                "shown_preview": len(obj["rows"]),
                "omitted": obj["omitted"],
                "duplicates": obj["duplicates"],
                "invalid": obj["invalid"],
                "news_gate": _tool_result_has_valid_payload(call),
            }
        )
    return {"run": run, "origin": origin, "calls": details}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--run", type=int, nargs="+", default=[2918, 2920])
    parser.add_argument(
        "--check-1228",
        action="store_true",
        help="Strict comparison for the two original archives only",
    )
    args = parser.parse_args()
    if args.check_1228 and args.run != [2918, 2920]:
        parser.error("--check-1228 requires runs 2918 2920")
    ok = True
    with closing(
        sqlite3.connect(
            args.db.expanduser().resolve(strict=True).as_uri() + "?mode=ro", uri=True
        )
    ) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        for run in args.run:
            try:
                result = replay(db, run)
            except (
                OSError,
                EOFError,
                ValueError,
                RecursionError,
                TypeError,
                sqlite3.Error,
            ) as exc:
                print(json.dumps(dict(run=run, archive_error=type(exc).__name__)))
                ok = False
                continue
            print(json.dumps(result, ensure_ascii=False))
            calls = result["calls"]
            ok &= bool(calls) and all(
                c["news_gate"] and c["shown_preview"] > 0 for c in calls
            )
            if args.check_1228:
                ok &= len(calls) == {2918: 1, 2920: 6}[run] and all(
                    c["received"] == 15 for c in calls
                )
    print("离线解析通过" if ok else "请核对归档完整性和失败分类。未修改历史记录。")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
