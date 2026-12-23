"""Read-only compatibility probe. No application DB, trading client, redirects or payload logging."""

from getpass import getpass
import argparse
from skills.mx_core.history_audit import audit_history
import json
import os
import httpx
from skills.mx_core.order_schema import (
    parse_order_snapshot,
    order_terminal_status,
    get_order_status,
    row_str,
)

BASE = "https://mkapi2.dfcfs.com/finskillshub/api/claw/mockTrading/"
QUERIES = (
    ("orders", {"fltOrderDrt": 0, "fltOrderStatus": 0}),
    ("positions", {"moneyUnit": 1}),
    ("balance", {"moneyUnit": 1}),
)


def inspect_payload(name, doc):
    if (
        not isinstance(doc, dict)
        or doc.get("success") is False
        or str(doc.get("status", 0)) != "0"
        or str(doc.get("code", 0)) not in ("0", "200")
    ):
        return {"ok": False, "reason": "business_error"}
    data = doc.get("data")
    if name == "orders":
        rows, state = parse_order_snapshot(doc)
        ids = [
            row_str(r, "id", "orderID", "orderId", "order_id", "entrustNo")
            for r in rows
        ]
        codes = sorted(
            {
                c if c in {str(i) for i in range(1, 11)} else "other"
                for c in map(get_order_status, rows)
            }
        )
        incomplete = isinstance(data, dict) and str(
            data.get("totalNum", len(rows))
        ) != str(len(rows))
        return dict(
            ok=state.startswith("VALID")
            and all(ids)
            and len(set(ids)) == len(ids)
            and not incomplete,
            state=state,
            codes=codes,
            partial_page=incomplete,
            classifications=sorted(set(map(order_terminal_status, rows))),
        )
    if name == "positions":
        ps = data.get("posList") if isinstance(data, dict) else None
        return dict(
            ok=isinstance(ps, list)
            and all(isinstance(p, dict) and "availCount" in p for p in ps)
        )
    return dict(
        ok=isinstance(data, dict)
        and any(
            k in data
            for k in ("availBalance", "totalAssets", "available", "availableBalance")
        )
    )


def probe(key, transport=None, *, history=False):
    orders = None
    report = {}
    with httpx.Client(
        timeout=18, follow_redirects=False, transport=transport
    ) as client:
        for endpoint, payload in QUERIES:
            try:
                r = client.post(BASE + endpoint, headers={"apikey": key}, json=payload)
                r.raise_for_status()
                doc = r.json()
                if endpoint == "orders":
                    orders = doc
                report[endpoint] = inspect_payload(endpoint, doc)
            except Exception as exc:
                report[endpoint] = dict(ok=False, reason=type(exc).__name__)
            if report[endpoint].get("reason"):
                break
        if history and report.get("orders", {}).get("ok"):
            try:
                r = client.post(
                    BASE + "orders",
                    headers={"apikey": key},
                    json={"fltOrderDrt": 0, "fltOrderStatus": 4},
                )
                r.raise_for_status()
                report["history"] = audit_history(orders, r.json())
            except Exception as exc:
                report["history"] = dict(ok=False, reason=type(exc).__name__)
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--history", action="store_true", help="用已成交筛选复核跨日委托"
    )
    args = parser.parse_args()
    key = os.getenv("MX_APIKEY") or getpass("MX_APIKEY: ")
    result = probe(key.strip(), history=args.history) if key.strip() else {}
    print(json.dumps(result))
    raise SystemExit(
        0
        if len(result) == 3 + int(args.history)
        and all(r["ok"] for r in result.values())
        else 1
    )
