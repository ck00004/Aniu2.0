"""Derive breadth from the same trading day and universe. Never treat missing rows as zero."""

from datetime import datetime, timedelta
from math import isfinite
import re
from app.services.service_values import SHANGHAI_TZ
from app.services.trading_calendar_service import trading_calendar_service
from .intelligence import Breadth

QUERIES = (
    "A股今日上涨家数、下跌家数、涨停家数、跌停家数、炸板家数、最高连板数",
    "今日A股涨停，列出连续涨停天数和昨日是否涨停",
    "昨日A股涨停，列出昨日连续涨停天数、今日涨跌幅",
    "今日A股曾涨停且未涨停",
)
NAMES = {
    "上涨家数": "up",
    "下跌家数": "down",
    "涨停家数": "limit_up",
    "跌停家数": "limit_down",
}
REQUIRED = {k for k, v in Breadth.model_fields.items() if v.is_required()} - {"as_of"}


def _payload(doc):
    data = doc["data"]["data"]
    if (
        not isinstance(data, dict)
        or doc.get("success") is False
        or str(doc.get("status", 0)) != "0"
    ):
        raise ValueError
    return data


def _market(doc, day):
    src = _payload(doc)
    if src.get("tableTruncated"):
        raise ValueError
    values = {}
    for dto in src["searchDataResultDTO"]["dataTableDTOList"]:
        if str(dto.get("entityName", "")).removesuffix("(日)") != day:
            continue
        table = dto.get("rawTable") or dto["table"]
        for i, label in enumerate(table["headName"]):
            if not re.fullmatch(
                r"东方财富全A\(沪深京\)\(800004\.EI\)(?:\(指数\))?", label
            ):
                continue
            for key, name in dto["nameMap"].items():
                if name not in NAMES:
                    continue
                if len(table[key]) != len(table["headName"]):
                    raise ValueError
                value = str(table[key][i]).removesuffix("家").replace(",", "")
                if not value.isdecimal():
                    raise ValueError
                if values.setdefault(NAMES[name], int(value)) != int(value):
                    raise ValueError
    return values


def _pool(doc, day, keyword):
    info = _payload(doc)
    if str(info["responseCode"]) != "100" or not str(info["executionTime"]).startswith(
        day + " "
    ):
        raise ValueError
    filters = [r["describe"] for r in info["responseConditionList"]]
    if "证券类型包含A股" not in filters or keyword not in filters:
        raise ValueError
    result = info["allResults"]["result"]
    items = result["dataList"]
    if not isinstance(items, list) or any(
        int(n) != len(items)
        for n in (info["securityCount"], result["total"], result["totalRecordCount"])
    ):
        raise ValueError
    rows = {row["SECURITY_CODE"]: row for row in items}
    if len(rows) != len(items) or any(not re.fullmatch("[0-9]{6}", k) for k in rows):
        raise ValueError
    return rows


def _field(r, key, day):
    matches = [
        v
        for k, v in r.items()
        if re.fullmatch(r"(?:010000_)?" + key + r"<70>\{" + day + r"\}", k)
    ]
    if len(matches) != 1:
        raise ValueError
    return matches[0]


def _streak(r, day):
    n = int(_field(r, "LIMIT_UP_DAYS", day))
    if not 1 <= n <= 200 or _field(r, "IS_LIMIT_UP", day) != "涨停":
        raise ValueError
    return n


def previous_day(day):
    months = trading_calendar_service._load_calendar()["months"]
    for offset in range(1, 18):
        d = (datetime.fromisoformat(day) - timedelta(days=offset)).date().isoformat()
        if d[:7] not in months:
            break
        if d in months[d[:7]]["trading_days"]:
            return d
    raise ValueError("上个交易日无法确认")


def collect(client, now, budget=None):
    now = now.astimezone(SHANGHAI_TZ)
    day = now.date().isoformat()
    vals = {}
    issues = []
    today = prior = None

    def result():
        missing = sorted(REQUIRED - vals.keys())
        if not missing and not issues:
            try:
                # Use collection time, never backdate an observation to the open.
                Breadth(as_of=now, **vals)
            except ValueError:
                issues.append("统计口径冲突")
        return dict(
            ready=not missing and not issues,
            values=vals,
            missing=missing,
            issues=issues,
            as_of=now.isoformat(timespec="seconds"),
        )

    months = trading_calendar_service._load_calendar()["months"]
    if (
        day not in months.get(day[:7], {}).get("trading_days", [])
        or now.strftime("%H:%M") < "09:30"
    ):
        issues.append("尚未开市或非已知交易日")
        return result()
    # No fallback to an unrelated index or to a partial stock-screen result.
    if budget:
        budget.tool("mx_query_market", {"query": QUERIES[0]})
    try:
        vals.update(_market(client.query_market(QUERIES[0]), day))
    except Exception:
        issues.append("全 A 广度不可核验")
    if budget:
        budget.tool("mx_screen_stocks", {"query": QUERIES[1]})
    try:
        rows = _pool(client.screen_stocks(QUERIES[1]), day, "今日涨停")
        height = max((_streak(r, day) for r in rows.values()), default=0)
        if len(rows) != vals.get("limit_up", len(rows)):
            raise ValueError
        vals.update(height=height, limit_up=len(rows))
        today = set(rows)
    except Exception:
        issues.append("今日涨停池不完整或与全 A 口径冲突")
    if budget:
        budget.tool("mx_screen_stocks", {"query": QUERIES[2]})
    try:
        prev = previous_day(day)
        rows = _pool(client.screen_stocks(QUERIES[2]), day, "昨日涨停")
        high = [r for r in rows.values() if _streak(r, prev) >= 2]
        changes = [float(_field(r, "CHG", day)) for r in high]
        if not all(isfinite(c) for c in changes):
            raise ValueError
        prior = set(rows)
        vals.update(
            eligible=len(rows),
            high_count=len(high),
            high_loss=sum(c <= -5 for c in changes),
        )
    except Exception:
        issues.append("昨日涨停池或当日高位股涨跌幅缺失")
    if today is not None and prior is not None:
        vals["promoted"] = len(today & prior)
    if budget:
        budget.tool("mx_screen_stocks", {"query": QUERIES[3]})
    try:
        rows = _pool(client.screen_stocks(QUERIES[3]), day, "今日曾涨停")
        if (
            not rows
            or (today and today.intersection(rows))
            or any(
                _field(r, "HAD_LIMIT_UP", day) != "是"
                or _field(r, "IS_LIMIT_UP", day) != "未涨停"
                for r in rows.values()
            )
        ):
            raise ValueError
        vals["broken"] = len(rows)
    except Exception:
        issues.append("炸板池不可核验")
    return result()
