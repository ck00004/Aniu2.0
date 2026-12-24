"""Offline long-only portfolio experiments. No broker or model calls in this module."""

import csv, io, math, re
from collections import defaultdict
from datetime import datetime, timedelta
from pydantic import BaseModel, ConfigDict, Field
from app.services.service_values import SHANGHAI_TZ
from app.services.trading_calendar_service import trading_calendar_service
from .events import digest


class Experiment(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    csv_text: str = Field(min_length=20, max_length=5_000_000)
    cash: float = Field(default=100000, gt=0, le=1e10)
    fee: float = Field(default=3, ge=0, le=500)
    slippage: float = Field(default=2, ge=0, le=500)
    participation: float = Field(default=0.1, gt=0, le=1)
    hold: int = Field(default=1, ge=1, le=120)
    lot: int = Field(default=100, ge=1, le=1000)
    shadow_qty: int = Field(default=100, ge=1, le=1000000)
    sessions: list[str] = Field(default_factory=list, max_length=1500)
    following: int = Field(default=0, ge=0, le=30)
    shadow_ids: list[int] = Field(default_factory=list, max_length=6)


def parse(req):
    src = csv.DictReader(io.StringIO(req.csv_text.lstrip("\ufeff")))
    required = {"symbol", "time", "volume", "price"}
    keys = set(src.fieldnames or [])
    if (
        not required <= keys
        or keys - required - {"benchmark", "locked", "is_closed"}
        or len(keys) != len(src.fieldnames)
    ):
        raise ValueError("需要 symbol,time,price,volume，可选 benchmark,locked,is_closed")
    result = []
    seen = set()
    days = set(req.sessions)
    calendars = trading_calendar_service._load_calendar().get("months", {})
    for day in days:
        datetime.strptime(day, "%Y-%m-%d")
    cutoff = datetime.now(SHANGHAI_TZ)
    for i, r in enumerate(src, 2):
        if i > 50001 or None in r or None in r.values():
            raise ValueError("行数超限或列数错误")
        symbol = r["symbol"].strip()
        stamp = datetime.strptime(r["time"].strip(), "%Y-%m-%d %H:%M:%S").replace(
            tzinfo=SHANGHAI_TZ
        )
        if stamp > cutoff or r.get("is_closed", "true").strip().lower() not in ("1", "true"):
            raise ValueError(f"第 {i} 行未确认收盘，不能用于回测")
        day = stamp.date().isoformat()
        month = calendars.get(day[:7])
        hm = stamp.strftime("%H:%M:%S")
        if not month and not days:
            raise ValueError("日历缺失，请提供对应交易日列表")
        if day not in (month["trading_days"] if month else days) or stamp.weekday() > 4:
            raise ValueError(f"第 {i} 行不在交易日内")
        if not ("09:30:00" <= hm <= "11:30:00" or "13:00:00" <= hm <= "15:00:00"):
            raise ValueError(f"第 {i} 行不在交易时间内")
        price = float(r["price"])
        qty = int(r["volume"])
        locked = (r.get("locked") or "").strip().lower()
        index = float(r["benchmark"]) if r.get("benchmark") else None
        if (
            not re.fullmatch("[0-9]{6}", symbol)
            or not 0 < price < 1e7
            or not 0 <= qty <= 10**12
            or locked not in ("", "up", "down", "halt")
            or (index is not None and not 0 < index < 1e10)
            or (symbol, stamp) in seen
        ):
            raise ValueError(f"第 {i} 行数值无效或行情重复")
        seen.add((symbol, stamp))
        result.append((stamp, symbol, price, qty, locked, index))
    if not result:
        raise ValueError("行情文件为空")
    return sorted(result)


def observe(bars, start, targets):
    quotes = defaultdict(list)
    for at, code, price, qty, lock, idx in bars:
        if at > start and qty and lock != "halt":
            quotes[code].append((at, price, idx))
    out = []
    for code, kind in sorted(targets):
        path = quotes.get(code)
        if not path:
            continue
        first, base, bm = path[0]
        reactions = []
        for minutes in (5, 15, 30):
            point = start + timedelta(minutes=minutes)
            bar = next(
                (
                    r
                    for r in path
                    if point <= r[0] <= point + timedelta(minutes=1)
                    and r[0].date() == start.date()
                    and r[0] > first
                ),
                None,
            )
            move = (
                bar[1] / base - 1
                if bar and first <= start + timedelta(seconds=60)
                else None
            )
            excess = (
                move - (bar[2] / bm - 1) if move is not None and bm and bar[2] else None
            )
            reactions.append(dict(minutes=minutes, move=move, excess=excess))
        peak = base
        draw = 0
        for _, p, _ in path:
            peak = max(peak, p)
            draw = min(draw, p / peak - 1)
        out.append(
            dict(
                symbol=code,
                kind=kind,
                reactions=reactions,
                best=peak / base - 1,
                worst=min(r[1] for r in path) / base - 1,
                drawdown=draw,
            )
        )
    return out


def simulate(req, bars, start, plans, name, following=()):
    """Process decisions strictly before each quote. Positions contain individual T+1 lots."""
    from collections import deque

    cash = req.cash
    fee = req.fee / 10000
    slip = req.slippage / 10000
    pending = {}
    positions = defaultdict(deque)
    last = {}
    fills = []
    reasons = defaultdict(int)
    outcomes = []
    curve = []
    peak = cash
    dd = cost = 0
    sessions = sorted({at.date() for at, *_ in bars if at > start})
    index = {d: i for i, d in enumerate(sessions)}
    seen = set()
    signals = deque([(start, plans), *following])
    feed_count = 0

    def queue(actions, when):
        batch = set()
        for p in actions:
            code = str(p.get("symbol") or "").split(".")[0]
            action = p.get("action")
            if action not in ("BUY", "SELL"):
                reasons["忽略非买卖动作"] += 1
                continue
            qty = int(p.get("quantity") or 0)
            if (
                code in batch
                or not re.fullmatch("[0-9]{6}", code)
                or qty <= 0
                or qty % req.lot
            ):
                reasons["标的重复或委托单位不符"] += 1
                continue
            cap = float(p.get("price") or 0) if p.get("price_type") == "LIMIT" else None
            if cap is not None and (not math.isfinite(cap) or cap <= 0):
                reasons["限价无效"] += 1
                continue
            if code in pending:
                reasons["后续计划替换未成交余量"] += 1
            pending[code] = dict(
                qty=qty, limit=cap, side=action, day=None, signal=when.isoformat()
            )
            batch.add(code)

    def mark(at):
        nonlocal peak, dd
        value = cash + sum(
            sum(lot[0] for lot in lots) * last[k]
            for k, lots in positions.items()
            if lots
        )
        peak = max(peak, value)
        dd = min(dd, value / peak - 1)
        curve.append(dict(time=at.isoformat(), value=round(value, 2)))

    previous = None
    for at, code, price, vol, locked, _ in bars:
        if at <= start:
            continue
        if previous and at != previous:
            mark(previous)
        previous = at
        while signals and signals[0][0] < at:
            signal, actions = signals.popleft()
            queue(actions, signal)
            feed_count += 1
        if code not in pending and code not in positions:
            continue
        day = index[at.date()]
        seen.add(code)
        last[code] = price
        free = int(vol * req.participation) // req.lot * req.lot
        order = pending.get(code)
        lots = positions[code]
        if order and order["day"] is None:
            order["day"] = day
        if order and order["day"] != day:
            reasons["当日未成余量失效"] += 1
            del pending[code]
            order = None
        expiry = sum(lot[0] for lot in lots if day - lot[1] >= req.hold)
        sell = bool(order and order["side"] == "SELL")
        if sell or expiry:
            if locked in ("down", "halt") or not free:
                reasons["卖出受限"] += 1
                continue
            avail = sum(lot[0] for lot in lots if day > lot[1])
            if not avail:
                reasons["T+1 或无持仓"] += 1
                pending.pop(code, None)
                continue
            px = price * (1 - slip)
            if sell and order["limit"] is not None and px < order["limit"]:
                reasons["卖价低于限价"] += 1
                continue
            qty = min(avail, free, order["qty"] if sell else expiry)
            cash += qty * px * (1 - fee)
            remaining = qty
            while remaining:
                lot = lots[0]
                n = min(lot[0], remaining)
                lot[0] -= n
                lot[3] += n * px * (1 - fee)
                remaining -= n
                if not lot[0]:
                    outcomes.append(
                        dict(
                            symbol=code,
                            profit=round(lot[3] - lot[2], 2),
                            days=day - lot[1],
                        )
                    )
                    lots.popleft()
            action = "SELL"
        elif order:
            if locked in ("up", "halt") or not free:
                reasons["买入受限"] += 1
                continue
            px = price * (1 + slip)
            if order["limit"] is not None and px > order["limit"]:
                reasons["超限价"] += 1
                continue
            qty = min(
                order["qty"], free, int(cash / (px * (1 + fee))) // req.lot * req.lot
            )
            if not qty:
                reasons["资金不足"] += 1
                continue
            amount = qty * px * (1 + fee)
            cash -= amount
            if lots and lots[-1][1] == day:
                lots[-1][0] += qty
                lots[-1][2] += amount
            else:
                lots.append([qty, day, amount, 0.0])
            action = "BUY"
        else:
            continue
        source = "到期退出"
        if order and order["side"] == action:
            order["qty"] -= qty
            source = order["signal"]
            if order["qty"] == 0:
                del pending[code]
        cost += qty * (abs(px - price) + px * fee)
        fills.append(
            dict(
                symbol=code,
                action=action,
                time=at.isoformat(),
                qty=qty,
                price=round(px, 5),
                cash=round(cash, 2),
                signal=source,
            )
        )
    if not previous:
        raise ValueError("缺少快照之后的行情")
    mark(previous)
    for code in pending:
        reasons["未完成委托" if code in seen else "缺少该标的行情"] += 1
    wins = [r["profit"] for r in outcomes if r["profit"] > 0]
    losses = [r["profit"] for r in outcomes if r["profit"] < 0]
    step = max(1, math.ceil(len(curve) / 150))
    return dict(
        name=name,
        cash=round(cash, 2),
        end=curve[-1]["value"],
        net=curve[-1]["value"] / req.cash - 1,
        drawdown=dd,
        cost=round(cost, 2),
        orders=len(fills),
        frequency=len(fills) / len(sessions),
        trades=len(outcomes),
        win_rate=len(wins) / len(outcomes) if outcomes else None,
        payoff=(sum(wins) / len(wins)) / (-sum(losses) / len(losses))
        if losses and wins
        else None,
        avg_days=sum(r["days"] for r in outcomes) / len(outcomes) if outcomes else None,
        rounds=feed_count,
        holdings={
            k: sum(lot[0] for lot in lots) for k, lots in positions.items() if lots
        },
        fills=fills[:250],
        closed=outcomes,
        reasons=dict(reasons),
        curve=curve[:-1:step] + curve[-1:],
    )


def _anchor(data):
    stamp = data.get("decision_at") or (data.get("snapshot") or {}).get("as_of")
    if not stamp:
        raise ValueError("缺少决策时间")
    at = datetime.fromisoformat(stamp)
    if at.tzinfo is None:
        raise ValueError("时间缺少时区")
    return at.astimezone(SHANGHAI_TZ)


def _blocked(data):
    return (
        data.get("blocked")
        or data.get("validation_passed") is False
        or (data.get("execution") or {}).get("blocked_actions")
        or (data.get("usage") or {}).get("stop")
        or (
            (data.get("options") or {}).get("collaborate")
            and (data.get("review") or {}).get("verdict") != "PASS"
        )
    )


def _virtual(req, shadow):
    return [
        dict(
            action="BUY" if i["stance"] == "看多" else "SELL",
            symbol=i["symbol"],
            quantity=req.shadow_qty,
        )
        for i in shadow.result.get("ideas", [])
        if i.get("stance") in ("看多", "看空", "失效")
    ]


def experiment(req, record, shadows, subsequent=()):
    bars = parse(req)
    data = record.payload
    start = _anchor(data)
    asof = start.isoformat()
    blocked = _blocked(data)
    plans = data.get("plans", [])
    timeline = []
    for other, variants in subsequent:
        at = _anchor(other.payload)
        if at <= start or at >= bars[-1][0]:
            continue
        timeline.append((at, other, variants))
    timeline.sort(key=lambda t: t[0])
    targets = {
        (
            p["symbol"].split(".")[0],
            "拦截" if blocked else "卖后" if p["action"] == "SELL" else "计划买入",
        )
        for p in plans
        if p.get("symbol") and p.get("action") in ("BUY", "SELL")
    }
    planned = {code for code, _ in targets}
    targets.update(
        (i["symbol"], "未采纳")
        for i in data.get("notes", {}).get("stocks", {}).get("ideas", [])
        if i["symbol"] not in planned
    )
    steps = [
        (at, [] if _blocked(r.payload) else r.payload.get("plans", []))
        for at, r, _ in timeline
    ]
    results = [
        simulate(
            req,
            bars,
            start,
            [] if blocked else plans,
            "主计划 · " + record.model,
            steps,
        )
    ]
    for s in shadows:
        steps = []
        for at, r, variants in timeline:
            match = next(
                (
                    x
                    for x in variants
                    if x.model == s.model and x.strategy == s.strategy
                ),
                None,
            )
            if match:
                steps.append((at, _virtual(req, match)))
        trial = simulate(
            req, bars, start, _virtual(req, s), f"#{s.id} · {s.model}", steps
        )
        trial.update(
            strategy=s.strategy,
            latency_ms=s.result.get("latency_ms"),
            tokens=s.result.get("usage", {}).get("tokens"),
        )
        results.append(trial)
    return dict(
        start=asof,
        anchor="decision" if data.get("decision_at") else "snapshot",
        following_runs=[r.run_id for _, r, _ in timeline],
        fingerprint=digest(req.csv_text),
        bars=len(bars),
        trials=results,
        observations=observe(bars, start, targets),
    )
