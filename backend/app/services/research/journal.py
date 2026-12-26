"""Observed account fills and evidence. This module cannot submit trades."""

from collections import defaultdict, deque
from datetime import datetime, timezone
from math import isfinite
from skills.mx_core.order_schema import parse_order_snapshot, order_terminal_status
from app.services.account_projection import build_orders_overview
import re
from sqlalchemy import select
from app.db.models import ResearchRecord, TradeIntent
from .analysis import performance
from app.services.memory_policy import compact, safe_snapshot

DIMENSIONS = (
    "strategy",
    "industry",
    "time",
    "source",
    "regime",
    "model",
    "profile",
    "roles",
    "prompt",
)


def capture(payload):
    rows, state = parse_order_snapshot(payload)
    if not rows or len(rows) > 1000:
        return []
    results = []
    for original in rows:
        if order_terminal_status(original) not in ("filled", "canceled_partial"):
            continue
        parsed = build_orders_overview({"data": {"orders": [original]}})
        if len(parsed) != 1:
            continue
        row = parsed[0]
        if (
            not row["order_time"]
            or row["order_id"] == "--"
            or not row["filled_price"]
            or not isfinite(row["filled_price"])
            or row["filled_price"] <= 0
        ):
            continue
        results.append(
            {
                k: row[k]
                for k in (
                    "order_id",
                    "order_time",
                    "symbol",
                    "side",
                    "filled_quantity",
                    "filled_price",
                    "order_quantity",
                )
            }
        )
    return results


def groups(samples):
    buckets = defaultdict(list)
    for x in samples:
        for name in DIMENSIONS:
            buckets[(name, x[name])].append(x)
    return [
        dict(dimension=name, key=key, **performance(rows))
        for (name, key), rows in sorted(buckets.items())
    ]


def _tags(record, doc, stamp):
    payload = record.payload
    snapshot = payload["snapshot"]
    cited = set(doc["evidence_ids"])
    sources = {
        f["source"]
        for f in snapshot.get("feeds", [])
        if f["source"] in cited or any("E" + str(e["id"]) in cited for e in f["events"])
    }
    return dict(
        model=record.model,
        profile=record.profile,
        prompt=payload.get("prompt_id", "未记录"),
        regime=snapshot.get("breadth", {}).get("phase", "未分类"),
        roles="+".join(sorted({r["role"] for r in doc["opinions"]})) or "无逐股意见",
        time=stamp[11:13] + "时",
        strategy=payload.get("strategy") or "未指定",
        industry=snapshot.get("industries", {}).get(doc["symbol"], "未分类"),
        source="+".join(sorted(sources)) or "未关联",
    )


def attribution(db, fee=0, slippage=0, limit=100):
    records = {}
    orders = {}
    bad = set()
    seen_ids = {}
    candidates = []
    # Keep compact fields from the last N records. A broker snapshot is a cumulative
    # view of each order, never sum repeated observations across runs.
    for rec in db.scalars(
        select(ResearchRecord)
        .order_by(ResearchRecord.run_id.desc())
        .limit(limit)
        .execution_options(yield_per=5)
    ):
        p = rec.payload
        docs = p.get("dossiers", [])
        for d in docs:
            key = (rec.run_id, d["symbol"], d["action"])
            records.setdefault(key, []).append(
                (_tags(rec, d, p["snapshot"].get("as_of", "")), d)
            )
        planned = {d["symbol"] for d in docs if d["action"] in ("BUY", "SELL")}
        candidates.extend(
            dict(
                run=rec.run_id,
                symbol=d["symbol"],
                kind="被拦截",
                reason=p.get("blocked") or d["reason"],
            )
            for d in docs
            if d["status"] == "blocked"
        )
        candidates.extend(
            dict(run=rec.run_id, symbol=i["symbol"], kind="未采纳", reason=i["reason"])
            for i in p.get("notes", {}).get("stocks", {}).get("ideas", [])
            if i["symbol"] not in planned
        )
        for f in p.get("observed_fills", []):
            code = f["symbol"].split(".")[0]
            oid = f["order_id"]
            if oid in seen_ids and seen_ids[oid] != f:
                bad.update([code, seen_ids[oid]["symbol"].split(".")[0]])
            seen_ids[oid] = f
            orders[oid] = f
    bound = {}
    order_ids = list(orders)
    for i in range(0, len(orders), 400):
        keys = order_ids[i : i + 400]
        for intent in db.scalars(
            select(TradeIntent).where(TradeIntent.provider_order_id.in_(keys))
        ):
            bound[intent.provider_order_id] = intent
    lots = defaultdict(deque)
    samples = []
    for oid, f in sorted(orders.items(), key=lambda kv: kv[1]["order_time"]):
        code = f["symbol"].split(".")[0]
        intent = bound.get(oid)
        pair = records.get(
            (getattr(intent, "run_id", None), code, f["side"].upper()), []
        )
        if (
            not intent
            or intent.symbol.split(".")[0] != code
            or intent.side.lower() != f["side"]
            or intent.status not in ("filled", "canceled_partial")
            or intent.quantity != f["order_quantity"]
            or len(pair) != 1
            or pair[0][1]["status"] == "blocked"
            or pair[0][1]["quantity"] != intent.quantity
        ):
            bad.add(code)
            continue
        tags, doc = pair[0]
        qty = f["filled_quantity"]
        price = f["filled_price"]
        if f["side"] == "buy":
            lots[code].append([qty, price, doc, tags, f["order_time"], intent.run_id])
            continue
        while qty and lots[code]:
            lot = lots[code][0]
            n = min(lot[0], qty)
            gross = (price - lot[1]) * n
            cost = (lot[1] + price) * n * (fee + slippage) / 10000
            days = (
                datetime.fromisoformat(f["order_time"]).date()
                - datetime.fromisoformat(lot[4]).date()
            ).days
            if days <= 0:
                bad.add(code)
            samples.append(
                dict(
                    symbol=code,
                    buy=lot[2]["id"],
                    sell=doc["id"],
                    entry_run=lot[5],
                    exit_run=intent.run_id,
                    date=f["order_time"],
                    days=days,
                    qty=n,
                    entry=lot[1],
                    exit=price,
                    gross=round(gross, 2),
                    cost=round(cost, 2),
                    profit=round(gross - cost, 2),
                    **lot[3],
                )
            )
            qty -= n
            lot[0] -= n
            if lot[0] == 0:
                lots[code].popleft()
        if qty:
            bad.add(code)
    valid = [x for x in samples if x["symbol"] not in bad]
    return dict(
        samples=valid[-250:][::-1],
        stats=performance(valid),
        groups=groups(valid),
        excluded=sorted(bad),
        candidates=candidates[:100],
        window=limit,
    )


def rank_memory(items, codes, now):
    ranked = []
    for item in items:
        if not safe_snapshot(item):
            continue
        text = item["content"]
        tags = re.findall(r"[【\[]([^】\]]{1,12})[】\]]", text)
        symbols = [c for c in codes if c in text]
        category = next(
            (n for n in ("错误", "策略", "市场", "短期", "个股") if n in tags), None
        )
        if not category:
            category = (
                "错误"
                if re.search("亏损|误判|失误|止损|失败", text)
                else "个股"
                if symbols
                else "策略"
            )
        stamp = (
            datetime.fromisoformat(item["updated_at"])
            if item.get("updated_at")
            else now
        )
        age = max(0, (now - stamp.replace(tzinfo=stamp.tzinfo or timezone.utc)).days)
        score = (
            1 + min(3, len(symbols)) * 2 + ("重要" in tags) + ("错误" == category)
        ) / (1 + age / (7 if category == "短期" else 90))
        level = item.get("trust_level", "L3")
        if level == "L4" or "失效" in tags or "已纠正" in tags:
            continue
        if level not in {"L2", "L3"}:
            level = "L3"
        if level == "L2":
            score *= 1.5
        ranked.append(
            dict(
                id=item["id"], content=compact(text), kind=category, trust_level=level,
                weight=round(score, 3),
                **{k: item[k] for k in ("version", "digest", "excerpt_only", "category", "support_days", "counter_days")
                   if k in item},
            )
        )
    return sorted(ranked, key=lambda r: r["weight"], reverse=True)[:8]


def feedback(report, codes):
    grouped = defaultdict(list)
    for r in report["samples"]:
        if r["symbol"] in codes:
            grouped[r["symbol"]].append(r)
    return [
        dict(
            symbol=code,
            count=len(rows),
            gross=round(sum(r["gross"] for r in rows), 2),
            losses=sum(r["gross"] < 0 for r in rows),
            last_entry=rows[0]["buy"],
            reminder="核对最近亏损样本和原假设，不据此直接下单"
            if rows[0]["gross"] < 0
            else "仅供检验历史假设",
        )
        for code, rows in grouped.items()
    ]


def industries(data):
    result = {}
    todo = [data]
    for _ in range(500):
        if not todo:
            break
        obj = todo.pop()
        if isinstance(obj, list):
            todo.extend(obj[:40])
        if not isinstance(obj, dict):
            continue
        code = str(
            obj.get("stockCode")
            or obj.get("SECURITY_CODE")
            or obj.get("证券代码")
            or obj.get("secCode")
            or ""
        )[:6]
        name = obj.get("industry") or obj.get("INDUSTRY") or obj.get("所属行业")
        if code.isdigit() and len(code) == 6 and isinstance(name, str):
            result[code] = name[:32]
        todo.extend(list(obj.values())[:35])
    return result


def open_origins(db, fills, portfolio):
    """Map open lots only when the visible ledger reconciles to the holding quantity."""
    if not fills or not portfolio.get("positions_known"):
        return {}
    volumes = {
        x["symbol"].split(".")[0]: x["volume"] for x in portfolio.get("positions", [])
    }
    books = defaultdict(deque)
    for f in sorted(fills, key=lambda x: x["order_time"]):
        symbol = f["symbol"].split(".")[0]
        if symbol not in volumes:
            continue
        queue = books[symbol]
        qty = f["filled_quantity"]
        if f["side"] == "buy":
            queue.append([f, qty])
        else:
            while queue and qty:
                used = min(queue[0][1], qty)
                qty -= used
                queue[0][1] -= used
                if not queue[0][1]:
                    queue.popleft()
    keys = [lot[0]["order_id"] for queue in books.values() for lot in queue]
    if not keys or len(keys) > 500:
        return {}
    matches = {
        t.provider_order_id: (t, rec.payload)
        for t, rec in db.execute(
            select(TradeIntent, ResearchRecord)
            .join(ResearchRecord, TradeIntent.run_id == ResearchRecord.run_id)
            .where(
                TradeIntent.provider_order_id.in_(keys),
                TradeIntent.side == "BUY",
                TradeIntent.status.in_(["filled", "canceled_partial"]),
            )
        )
    }
    origins = {}
    for symbol, queue in books.items():
        if sum(q[1] for q in queue) != volumes[symbol] or not queue:
            continue
        items = []
        for f, qty in queue:
            match = matches.get(f["order_id"])
            if not match:
                break
            intent, payload = match
            if (
                intent.symbol.split(".")[0] != symbol
                or intent.quantity != f["order_quantity"]
            ):
                break
            docs = [
                d
                for d in payload.get("dossiers", [])
                if d["action"] == "BUY"
                and d["status"] != "blocked"
                and d["symbol"] == symbol
                and d["quantity"] == intent.quantity
            ]
            if len(docs) != 1:
                break
            d = docs[0]
            items.append(
                dict(
                    plan=d["id"],
                    run=intent.run_id,
                    time=f["order_time"],
                    price=f["filled_price"],
                    remaining=qty,
                    reason=d.get("reason", ""),
                    evidence=d["evidence_ids"],
                )
            )
        else:
            origins[symbol] = items
    return origins
