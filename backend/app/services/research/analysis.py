"""Display-only projections. Never turn an opinion, order or price observation into a fill."""

from __future__ import annotations

import json
import re
from datetime import datetime
from math import isfinite

from app.services import account_projection as account
from app.services.service_values import SHANGHAI_TZ


def compact(obj, limit=2000):
    return json.dumps(obj, ensure_ascii=False, default=str, separators=(",", ":"))[
        :limit
    ]


def symbols(obj):
    return list(
        dict.fromkeys(re.findall(r"(?<!\d)[036489]\d{5}(?!\d)", compact(obj, 15000)))
    )


def performance(closed):
    realized = [r["profit"] for r in closed if r.get("profit") is not None]
    wins, losses = [x for x in realized if x > 0], [x for x in realized if x < 0]
    return dict(
        count=len(realized),
        gross=round(sum(realized), 2) if realized else None,
        win_rate=len(wins) / len(realized) if realized else None,
        payoff=(sum(wins) / len(wins)) / (-sum(losses) / len(losses))
        if wins and losses
        else None,
    )


def _matched_samples(orders, positions, rows):
    # A limit price is not a fill. Reject incomplete histories and ambiguous duplicates.
    raw = positions.get("data") if isinstance(positions, dict) else None
    if isinstance(raw, dict):
        raw = next(
            (
                raw[k]
                for k in ("data", "rows", "list", "posList")
                if isinstance(raw.get(k), list)
            ),
            None,
        )
    if not isinstance(raw, list) or any(not isinstance(p, dict) for p in raw):
        return [], ["持仓列表不可确认"]
    blocked = {p["symbol"].split(".")[0] for p in rows}
    excluded = set()
    seen = {}
    balances = {}
    for order in sorted(orders, key=lambda o: o["order_time"] or ""):
        code = order["symbol"]
        if not code or code.split(".")[0] in blocked:
            continue
        qty = order["filled_quantity"]
        if qty == 0:
            continue
        oid = order["order_id"]
        if oid in seen:
            excluded.update([code, seen[oid]])
        seen[oid] = code
        price = order["filled_price"]
        if (
            not qty
            or qty < 0
            or qty > (order["order_quantity"] or 0)
            or not price
            or price < 0
            or not isfinite(price)
            or not order["order_time"]
            or oid == "--"
            or order["side"] == "unknown"
            or order["status_text"] == "待核对"
        ):
            excluded.add(code)
            continue
        balances[code] = balances.get(code, 0) + (
            qty if order["side"] == "buy" else -qty
        )
        if balances[code] < 0:
            excluded.add(code)
    excluded.update(code for code, balance in balances.items() if balance)
    valid = [
        o for o in orders if o["symbol"] in balances and o["symbol"] not in excluded
    ]
    return account.build_trade_summaries(valid, rows), sorted(excluded)[:40]


def positions_complete(positions):
    """Only an unambiguous, complete response can prove an empty account."""
    body = positions.get("data") if isinstance(positions, dict) else None
    if isinstance(body, list):
        rows = body
    elif isinstance(body, dict):
        lists = [body[k] for k in ("posList", "rows", "data", "list") if k in body]
        if len(lists) != 1 or not isinstance(lists[0], list):
            return False
        rows = lists[0]
        if body.get("hasMore") or body.get("has_more"):
            return False
        for field in ("posCount", "totalNum", "total", "totalRecordCount"):
            if field in body and str(body[field]).strip() != str(len(rows)):
                return False
    else:
        return False
    seen = set()
    for row in rows:
        if not isinstance(row, dict):
            return False
        symbol = str(row.get("secCode") or row.get("stockCode") or row.get("symbol") or "").split(".")[0]
        qty = str(row.get("count", "")).strip()
        if (not re.fullmatch(r"[0-9]{6}", symbol) or symbol in seen
                or not re.fullmatch(r"[0-9]+", qty)):
            return False
        seen.add(symbol)
    return len(rows) <= 80


def portfolio(data):
    balance = data.get("mx_get_balance")
    positions = data.get("mx_get_positions")
    if not balance and not positions:
        return {}
    acct = account.build_account_overview(
        datetime.now(SHANGHAI_TZ).date(), balance, positions
    )
    rows = [r for r in acct["positions"] if (r.get("volume") or 0) > 0]
    weights = sorted(
        (r["position_ratio"] for r in rows if r.get("position_ratio") is not None),
        reverse=True,
    )
    orders = account.build_orders_overview(data.get("mx_get_orders"))
    closed, excluded = _matched_samples(orders, positions, rows)
    return dict(
        positions_known=positions_complete(positions),
        assets=acct.get("total_assets"),
        cash=acct.get("cash_balance"),
        ratio=acct.get("total_position_ratio"),
        top3=sum(weights[:3]) if weights else None,
        positions=rows[:80],
        position_count=len(rows),
        closed=closed[:40],
        excluded=excluded,
        stats=performance(closed),
    )


def read_results(decision):
    out = {}
    for call in decision.get("tool_calls") or []:
        if not isinstance(call, dict):
            continue
        name = call.get("name")
        result = call.get("result")
        if (
            isinstance(result, dict)
            and result.get("ok")
            and isinstance(result.get("result"), dict)
        ):
            out[name] = result["result"]
    return out


def tool_evidence(decision, *, limit=24, samples=True):
    rows = []
    for index, item in enumerate(decision.get("tool_calls") or []):
        if not isinstance(item, dict) or item.get("name") not in (
            "mx_query_market",
            "mx_get_balance",
            "mx_get_positions",
            "mx_get_orders",
            "memory_read",
            "mx_screen_stocks",
            "mx_search_news",
            "mx_get_self_selects",
        ):
            continue
        result = item.get("result") or {}
        if not isinstance(result, dict):
            continue
        row = dict(id=f"T{index + 1}", tool=item["name"], ok=result.get("ok") is True)
        if samples and item["name"] in ("mx_query_market", "mx_search_news", "mx_screen_stocks"):
            row["query"] = str((item.get("arguments") or {}).get("query", ""))[:160]
            row["sample"] = compact(result.get("result"), 600)
        rows.append(row)
    return rows if limit is None else rows[-limit:]
