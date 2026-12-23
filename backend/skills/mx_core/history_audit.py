"""Compare two read-only order snapshots without publishing any account values."""

from datetime import datetime
from zoneinfo import ZoneInfo

from .order_schema import (
    parse_order_snapshot,
    get_order_side,
    get_order_status,
    get_order_symbol,
    get_order_quantities,
    order_terminal_status,
    row_str,
)

SHANGHAI = ZoneInfo("Asia/Shanghai")


def _snapshot(doc, filtered):
    rows, state = parse_order_snapshot(doc)
    data = doc.get("data") if isinstance(doc, dict) else None
    if (
        not state.startswith("VALID")
        or not isinstance(data, dict)
        or "totalNum" not in data
        or str(data.get("rc", 0)) != "0"
        or doc.get("success") is False
        or str(doc.get("status", 0)) != "0"
        or str(doc.get("code", 0)) not in {"0", "200"}
    ):
        raise ValueError
    fills = {}
    days = set()
    for row in rows:
        oid = row_str(row, "id", "orderID", "orderId", "order_id", "entrustNo")
        if not oid or (filtered and get_order_status(row) != "4"):
            raise ValueError
        ts = int(row_str(row, "orderTime", "entrustTime", "time"))
        if ts <= 0:
            raise ValueError
        at = datetime.fromtimestamp(ts / 1000 if ts > 10**10 else ts, SHANGHAI)
        days.add(at.date())
        if get_order_status(row) == "4":
            if order_terminal_status(row) != "filled":
                raise ValueError
            fills[oid] = (
                get_order_symbol(row),
                get_order_side(row),
                get_order_quantities(row),
                at,
                row_str(row, "tradePrice", "dealPrice", "filledPrice"),
                row_str(row, "priceDec", "dealPriceDec"),
            )
    return days, fills


def audit_history(all_orders, filled_orders):
    try:
        days, full = _snapshot(all_orders, False)
        _, subset = _snapshot(filled_orders, True)
        for key in ("accID", "uid", "currency"):
            if all_orders["data"].get(key) != filled_orders["data"].get(key):
                raise ValueError
    except (ValueError, OSError, OverflowError, TypeError):
        return {"ok": False, "reason": "incomplete"}
    if full != subset:
        return {"ok": False, "reason": "disagreement"}
    today = datetime.now(SHANGHAI).date()
    if days and max(days) > today:
        return {"ok": False, "reason": "invalid_time"}
    return dict(
        ok=True,
        historical=any(d < today for d in days),
        multiple_days=len(days) > 1,
        matched_fills=bool(full),
    )
