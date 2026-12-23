"""Point-in-time projections for the investment journal. No execution permissions."""

from collections import defaultdict
from datetime import datetime, timedelta
from math import isfinite

from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import select
from app.db.database import session_scope
from app.db.models import MarketObservation, ResearchRecord
from app.services.service_values import SHANGHAI_TZ
from .analysis import symbols


class Breadth(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    as_of: datetime
    up: int = Field(ge=0, le=20000)
    down: int = Field(ge=0, le=20000)
    limit_up: int = Field(ge=0, le=20000)
    limit_down: int = Field(ge=0, le=20000)
    broken: int = Field(ge=0, le=20000)
    height: int = Field(ge=0, le=200)
    eligible: int = Field(ge=0, le=20000)
    promoted: int = Field(ge=0, le=20000)
    high_loss: int = Field(ge=0, le=20000)
    high_count: int = Field(ge=0, le=20000)
    leader: str = Field(default="", max_length=50)
    inflow: float | None = None
    turnover: float | None = Field(None, ge=0)
    index_close: float | None = Field(None, gt=0)
    small_return: float | None = None
    large_return: float | None = None

    @model_validator(mode="after")
    def check(self):
        if (
            not self.as_of.tzinfo
            or self.as_of > datetime.now(SHANGHAI_TZ)
            or self.as_of.year < 1990
        ):
            raise ValueError("使用含时区的历史时间")
        if (
            not self.up + self.down
            or self.limit_up > self.up
            or self.limit_down > self.down
            or self.promoted > min(self.eligible, self.limit_up)
            or self.high_loss > self.high_count
        ):
            raise ValueError("市场统计分母或涨跌家数不一致")
        return self


def ratio(a, b):
    return a / b if b else None


def classify(row, prev=None):
    x = Breadth.model_validate(row)
    rate = ratio(x.promoted, x.eligible)
    broken = ratio(x.broken, x.broken + x.limit_up)
    loss = ratio(x.high_loss, x.high_count)
    breadth = ratio(x.up, x.up + x.down)
    components = [
        (breadth, 35),
        (ratio(x.limit_up, x.limit_up + x.limit_down), 15),
        (rate, 20),
        (1 - broken if broken is not None else None, 10),
        (1 - loss if loss is not None else None, 10),
        (min(x.height / 6, 1), 10),
    ]
    weight = sum(w for v, w in components if v is not None)
    score = round(sum(w * v for v, w in components if v is not None) * 100 / weight, 1)
    delta = score - prev["score"] if prev and prev["coverage"] >= 80 else None
    if weight < 80:
        phase = "样本不足"
    elif score < 20:
        phase = "冰点"
    elif delta is not None and delta <= -15 and score < 55:
        phase = "退潮"
    elif score >= 80:
        phase = "高潮"
    elif delta is not None and delta < -5:
        phase = "分歧"
    elif score >= 65:
        phase = "加速"
    elif score >= 50:
        phase = "发酵"
    elif delta is not None and delta >= 5:
        phase = "修复"
    else:
        phase = "分歧" if score >= 35 else "退潮"
    style = None
    if x.small_return is not None and x.large_return is not None:
        style = (
            "小盘"
            if x.small_return > x.large_return
            else "大盘"
            if x.small_return < x.large_return
            else "均衡"
        )
    streak = (
        0
        if not x.leader
        else (prev["streak"] + 1 if prev and prev["leader"] == x.leader else 1)
    )
    return dict(
        **x.model_dump(mode="json"),
        score=score,
        phase=phase,
        coverage=weight,
        breadth=breadth,
        promotion=rate,
        broken_rate=broken,
        negative=loss,
        style=style,
        streak=streak,
    )


def series(db, now):
    rows = db.scalars(
        select(MarketObservation)
        .where(MarketObservation.observed <= int(now.timestamp()))
        .order_by(MarketObservation.observed.desc())
        .limit(1500)
    )
    days = {}
    for row in rows:
        days.setdefault(
            datetime.fromtimestamp(row.observed, SHANGHAI_TZ).date(), row.fields
        )
    out = []
    for d in sorted(days):
        out.append(classify(days[d], out[-1] if out else None))
    return out


def validation(rows):
    returns = defaultdict(list)
    for prev, next_ in zip(rows, rows[1:]):
        if prev["index_close"] and next_["index_close"]:
            returns[prev["phase"]].append(
                next_["index_close"] / prev["index_close"] - 1
            )
    return [
        dict(
            phase=k,
            count=len(v),
            mean=sum(v) / len(v),
            positive=sum(r > 0 for r in v) / len(v),
        )
        for k, v in returns.items()
    ]


def context(snapshot, run_id, market=None):
    now = datetime.fromisoformat(snapshot["as_of"])
    with session_scope() as db:
        history = series(db, now)
        previous = db.scalar(
            select(ResearchRecord)
            .where(ResearchRecord.run_id < run_id)
            .order_by(ResearchRecord.run_id.desc())
            .limit(1)
        )
        prior = (previous.payload.get("tracking") or {}) if previous else {}
    if snapshot.get("breadth"):
        return prior
    live = market_fields(market, now)
    if live:
        completed = [
            r
            for r in history
            if datetime.fromisoformat(r["as_of"]).astimezone(SHANGHAI_TZ).date()
            < now.date()
        ]
        snapshot["breadth"] = classify(live, completed[-1] if completed else None)
    elif history and now - datetime.fromisoformat(history[-1]["as_of"]) <= timedelta(
        hours=6
    ):
        snapshot["breadth"] = history[-1]
    return prior


def track_positions(snapshot, notes, prior, run_id):
    at = datetime.fromisoformat(snapshot["as_of"])
    positions = snapshot.get("portfolio", {})
    if not positions.get("positions_known"):
        return prior
    items = {}
    for p in positions.get("positions", []):
        code = p["symbol"].split(".")[0]
        old = prior.get(code, {})
        origin = snapshot.get("origins", {}).get(code, [])
        if (
            origin
            and old.get("origin")
            and not {x["plan"] for x in origin}.intersection(
                x["plan"] for x in old["origin"]
            )
        ):
            old = {}
        held = (
            (at.date() - datetime.fromisoformat(origin[0]["time"]).date()).days
            if origin
            else None
        )
        idea = next(
            (
                idea
                for role in ("holdings", "stocks")
                for idea in notes.get(role, {}).get("ideas", [])
                if idea["symbol"] == code
            ),
            None,
        )
        latest = idea or old.get("latest")
        price, cost = p.get("current_price"), p.get("cost_price")
        change = (
            price / cost - 1 if price and cost and cost > 0 else p.get("profit_ratio")
        )
        values = [
            v
            for v in (old.get("peak"), old.get("trough"), change)
            if v is not None and isfinite(v)
        ]
        start = old.get("since", snapshot["as_of"])
        point = dict(
            run=run_id,
            time=snapshot["as_of"],
            stance=(idea or {}).get("stance", "无新判断"),
            ratio=change,
            volume=p["volume"],
        )
        items[code] = dict(
            origin=origin,
            held_days=held,
            since=start,
            days=(at.date() - datetime.fromisoformat(start).date()).days,
            initial=old.get("initial") or idea,
            latest=latest,
            peak=max(values, default=None),
            trough=min(values, default=None),
            next_check=(
                at
                + timedelta(
                    minutes=15
                    if (latest or {}).get("stance") in ("减弱", "失效")
                    else 60
                )
            ).isoformat(),
            timeline=(old.get("timeline", []) + [point])[-30:],
        )
    return items


def dossiers(data):
    snapshot = data["snapshot"]
    docs = []
    for i, plan in enumerate(data["plans"]):
        code = str(plan.get("symbol") or "").split(".")[0]
        matched = []
        refs = set()
        for role, note in data.get("notes", {}).items():
            for idea in note.get("ideas", []):
                if code and idea["symbol"] == code:
                    matched.append(dict(role=role, **idea))
                    refs.update(note["evidence"])
        for t in snapshot.get("tools", []):
            if not t["ok"]:
                continue
            if code and code in symbols(t):
                refs.add(t["id"])
            if t["tool"] in ("mx_get_balance", "mx_get_positions", "mx_get_orders"):
                refs.add(t["id"])
        for f in snapshot.get("feeds", []):
            for e in f["events"]:
                if code and code in symbols(e["title"]):
                    refs.add("E" + str(e["id"]))
        docs.append(
            dict(
                id=f"{data['plan_id']}-{i + 1}",
                plan_id=data["plan_id"],
                symbol=code,
                action=plan["action"],
                reason=plan.get("reason") or "",
                quantity=plan.get("quantity"),
                expires_at=data.get("expires_at"),
                status=data["revisions"][-1]["status"],
                evidence_ids=sorted(refs),
                opinions=matched,
                review_refs=data.get("review", {}).get("evidence", []),
            )
        )
    return docs


def market_fields(response, now):
    """Accept only a complete labelled record. Never invent absent market data."""
    aliases = {
        "up": "上涨家数",
        "down": "下跌家数",
        "limit_up": "涨停家数",
        "limit_down": "跌停家数",
        "broken": "炸板家数",
        "height": "连板高度",
        "eligible": "昨日涨停家数",
        "promoted": "晋级家数",
        "high_loss": "高位大跌家数",
        "high_count": "高位股家数",
        "leader": "主线板块",
        "inflow": "主线净流入亿元",
        "turnover": "成交额亿元",
        "small_return": "小盘涨跌幅",
        "large_return": "大盘涨跌幅",
    }
    stack = [response]
    for _ in range(300):
        if not stack:
            break
        node = stack.pop()
        if isinstance(node, list):
            stack.extend(node[:35])
        if not isinstance(node, dict):
            continue
        if "上涨家数" in node or "up" in node:
            try:
                if node.get("日期") and node["日期"] != now.date().isoformat():
                    continue
                stamp = now
                for key in ("时间", "交易时间", "as_of"):
                    if key not in node:
                        continue
                    stamp = datetime.fromisoformat(str(node[key]))
                    if not stamp.tzinfo:
                        stamp = stamp.replace(tzinfo=SHANGHAI_TZ)
                    if not timedelta(0) <= now - stamp <= timedelta(hours=6):
                        raise ValueError("市场观测时间超出有效窗口")
                return Breadth(
                    as_of=stamp,
                    **{
                        k: node.get(k, node.get(v))
                        for k, v in aliases.items()
                        if v in node or k in node
                    },
                ).model_dump(mode="json")
            except ValueError:
                pass
        stack.extend(list(node.values())[:35])
    return None
