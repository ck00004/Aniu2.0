"""Lossless audit data and bounded, explicitly partial views for two MX reads only."""

from __future__ import annotations

import json
import re
from collections import defaultdict, deque

from app.services.token_estimator import estimate_messages_tokens as count
from app.services.token_estimator import estimate_text_tokens as tokens

from . import news_search
from .memory_reads import MemoryReads

SCREEN = "mx_screen_stocks"
NEWS = news_search.NEWS
CAP = {SCREEN: 12000, NEWS: 6000}
ALERT = re.compile(
    r"风险|澄清|否认|更正|修订|反证|辟谣|下调|撤回|利空|亏损|处罚|减持|跌停|预警|correction|denies|risk|negative|revision",
    re.I,
)
FIELDS = {
    "code": "SECURITY_CODE stockCode symbol code 股票代码 证券代码 代码",
    "name": "SECURITY_SHORT_NAME stockName name 股票简称 证券简称 名称",
    "sector": "INDUSTRY_NAME industry industryName sector board 所属行业 行业 板块",
    "date": "tradeDate TRADE_DATE date day time 数据日期 交易日期 日期",
    "price": "NEW_PRICE latestPrice price close 最新价 收盘价",
    "change": "CHG CHANGE_RATE CHG_PCT pctChange changePercent changeRate change 涨跌幅",
    "turnover": "TURNOVERRATE turnoverRate 换手率",
    "amount": "DEAL_AMOUNT amount 成交额",
    "volume": "DEAL_VOLUME vol volume 成交量",
    "risk": "risk warning negative evidence counterEvidence 风险 反证",
}
NEWS_FIELDS = {
    "source": "source sourceName media mediaName publisher origin 来源 媒体",
    "time": "publishTime showTime pubTime date time publishDate newsTime 发布时间 时间",
    "title": "title newsTitle headline 标题",
    "revision": "revision version corrected updateTime correction 修订 更正",
    "body": "content newsContent body text summary digest description snippet 正文 摘要 内容",
    "url": "url link newsUrl 链接",
    "id": "newsId id infoCode",
    "date": "date",
    "publishDate": "publishDate",
    "code": "code",
    "informationType": "informationType",
    "authorityLevel": "authorityLevel",
    "communityFlag": "communityFlag",
    "rankScore": "rankScore",
    "insName": "insName",
    "jumpUrl": "jumpUrl",
    "risk": "risk warning negative evidence counterEvidence 风险 反证",
}


def dump(obj):
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


def _decode(value):
    if isinstance(value, str) and value.lstrip().startswith(("{", "[")):
        try:
            return json.loads(value)
        except (ValueError, RecursionError):
            pass
    return value


def _extract(root):
    """Follow known envelopes only. Never substitute previews for allResults."""
    meta = {}
    node = root
    for _ in range(10):
        node = _decode(node)
        if isinstance(node, list):
            return node, meta
        if not isinstance(node, dict):
            break
        for k in (
            "total",
            "securityCount",
            "executionTime",
            "responseConditionList",
            "totalCount",
            "totalRecordCount",
            "hasMore",
            "pageNo",
            "pageSize",
            "tradeDate",
            "date",
            "dataDate",
            "updateTime",
            "source",
            "sort",
            "unit",
            "units",
        ):
            v = node.get(k)
            if v is not None:
                meta[k] = v if isinstance(v, (int, float, bool)) else _clip(v, 120)
        if "partialResults" in node and "allResults" not in node:
            meta["preview"] = True
        key = next(
            (
                k
                for k in (
                    "allResults",
                    "dataList",
                    "newsList",
                    "newsSearchResultDTO",
                    "newsSearchResult",
                    "newsData",
                    "news",
                    "articles",
                    "searchResultList",
                    "resultList",
                    "dataSearchResult",
                    "newsItems",
                    "rows",
                    "list",
                    "items",
                    "records",
                    "results",
                    "result",
                    "data",
                    "partialResults",
                )
                if k in node and isinstance(_decode(node[k]), (list, dict))
            ),
            None,
        )
        if not key:
            # Single opaque envelope, never guess between unrelated tables.
            children = [
                k
                for k, v in node.items()
                if isinstance(v, (dict, list))
                and v
                and k
                not in ("responseConditionList", "nameMap", "columns", "units", "sort")
            ]
            if len(children) != 1:
                break
            key = children[0]
        node = node[key]
    return None, meta


def _clip(value, limit):
    if not isinstance(value, str):
        if isinstance(value, (int, float, bool)):
            return value
        value = dump(value)
    if len(value) <= limit:
        return value
    # Retain the first risk/correction clause even in the middle of long text.
    hit = ALERT.search(value)
    if hit and limit // 2 < hit.start() < len(value) - limit // 4:
        return (
            value[: limit // 2]
            + "…"
            + value[hit.start() - 8 : hit.start() + limit // 4]
            + "…"
            + value[-limit // 4 :]
        )
    return value[: limit * 2 // 3] + "…" + value[-limit // 3 :]


def _fields(record, news):
    aliases = NEWS_FIELDS if news else FIELDS
    by_name = {str(k).lower().replace("_", ""): k for k in record}
    values = {}
    used = set()
    dated = []
    for k in record:
        match = re.search(r"\{(\d{4}-\d{2}-\d{2})\}", str(k))
        if match:
            dated.append((k, match[1]))
    for label, names in aliases.items():
        for alias in names.split():
            k = by_name.get(alias.lower().replace("_", ""))
            if k is not None and record[k] not in ("", None):
                if news:
                    value = record[k]
                    if isinstance(value, (dict, list)) or (
                        isinstance(value, str) and not value.strip()
                    ):
                        continue
                    if label in {"title", "body"} and not isinstance(value, str):
                        continue
                values[label] = _clip(record[k], 360 if label == "body" else 112)
                used.add(k)
                break
    if news:
        return values
    if dated:
        dates = sorted({day for _, day in dated})
        if len(dates) == 1 and "date" not in values:
            values["date"] = dates[0]
        for label, names in aliases.items():
            if label in values:
                continue
            matches = [
                k
                for k, _ in dated
                if re.sub(r"^\d+_", "", str(k).split("<")[0]).lower()
                in names.lower().split()
            ]
            if len(matches) == 1 and record[matches[0]] not in ("", None):
                k = matches[0]
                values[label + "@" + str(k)[:64]] = _clip(record[k], 96)
                used.add(k)
    # Preserve dated/source-specific indicator keys, with original labels and units.
    extra = [k for k in record if k not in used and record[k] not in ("", None)]
    extra.sort(key=lambda k: not bool(ALERT.search(str(k) + str(record[k]))))
    for k in extra[:4]:
        values["+" + str(k)[:56]] = _clip(record[k], 96)
    if len(extra) > 4:
        values["other_fields"] = len(extra) - 4
    return values


class Evidence:
    """One immutable raw response. Views can be shrunk again on a later turn."""

    def __init__(self, name, raw, reason=None):
        self.status = None
        self.news_n = None
        self.name = name
        self.raw = tokens(raw)
        self.rows = []
        self.known = False
        self.duplicates = 0
        self.invalid = 0
        self.meta = {}
        self.received = 0
        self.unrecognized = False
        self.default = raw
        if name not in CAP:
            return
        obj = json.loads(raw)
        news = name == NEWS
        if news:
            failure = reason or news_search.business_error(obj.get("result"))
            if not obj.get("ok") or obj.get("error"):
                failure = failure or news_search.error_status(obj.get("error"))
            rows, self.meta = (
                news_search.extract(obj.get("result")) if not failure else (None, {})
            )
            if rows is None:
                self.unrecognized = not failure
                self.status = failure or "SCHEMA_UNKNOWN"
                self.default = dump(
                    dict(
                        ok=False,
                        tool_name=name,
                        status=self.status,
                        error=news_search.MESSAGES[self.status],
                        partial=True,
                        received=None,
                        valid=0,
                        invalid=0,
                        duplicates=0,
                        shown=0,
                        omitted=0,
                        rows=[],
                    )
                )
                return
        elif not obj.get("ok") or obj.get("error"):
            return
        else:
            rows, self.meta = _extract(obj.get("result"))
        if rows is None:
            self.unrecognized = True
            self.default = dump(
                dict(
                    ok=False,
                    tool_name=name,
                    partial=True,
                    error="未识别可核对的数据行。原始响应已留作审计，请细化条件补查，不能视为已核验。",
                )
            )
            return
        self.known = True
        self.received = len(rows)
        seen = set()
        groups = defaultdict(deque)
        flagged = defaultdict(deque)
        for i, r in enumerate(rows, 1):
            r = _decode(r)
            if (
                isinstance(r, str)
                and news
                and not self.meta.get("path")
                and not r.lstrip().startswith(("{", "["))
            ):
                r = {"content": r}
            if not isinstance(r, dict) or not r:
                self.invalid += 1
                continue
            # Exact, unabridged content. A shared title/code is NOT a duplicate.
            identity = json.dumps(r, sort_keys=True, ensure_ascii=False)
            if identity in seen:
                self.duplicates += 1
                continue
            seen.add(identity)
            values = _fields(r, news)
            if not values or not (
                values.keys() & ({"title", "body"} if news else {"code", "name"})
            ):
                self.invalid += 1
                continue
            group = values.get("source" if news else "sector", "?")
            row = {"#": i, **values}
            groups[group].append(row)
            if (
                values.get("risk")
                or values.get("revision")
                or any(ALERT.search(str(v)) for v in r.values())
                or (
                    not news
                    and any(
                        k.split("@")[0] == "change" and str(v).startswith("-")
                        for k, v in values.items()
                    )
                )
            ):
                flagged[group].append(row)
        self.groups = len(groups)
        # Interleave source/sector heads and adverse evidence. Display selected
        # records in provider order, never synthesize a trading rank.
        included = set()
        first = next(iter(groups.values()), None)
        for bucket in [first] + list(flagged.values()) + list(groups.values()):
            if bucket and bucket[0]["#"] not in included:
                self.rows.append(bucket[0])
                included.add(bucket[0]["#"])
        while groups:
            for group in list(groups):
                bucket = groups[group]
                item = bucket.popleft()
                if item["#"] not in included:
                    self.rows.append(item)
                if not bucket:
                    del groups[group]
        if news:
            self.status = (
                "SUCCESS"
                if self.rows
                else ("PROJECTION_EMPTY" if rows else "NO_RESULTS")
            )
        self.default = self.render(CAP[name])

    def render(self, room, *, minimum=False):
        if not self.known:
            return self.default
        keys = (
            ("source", "time", "title")
            if self.name == NEWS
            else ("code", "name", "sector", "date")
        )

        def output(n):
            selected = sorted(self.rows[:n], key=lambda item: item["#"])
            n = len(selected)
            info = {}
            if self.name == NEWS:
                status = "BUDGET_LIMITED" if not n and self.rows else self.status
                info["status"] = status
                if status != "SUCCESS":
                    info["error"] = news_search.MESSAGES[status]
            missing = {k: sum(k not in row for row in selected) for k in keys}
            return dump(
                dict(
                    ok=bool(selected),
                    tool_name=self.name,
                    **info,
                    valid=len(self.rows),
                    note=info.get("error")
                    or "原序号#可回查。按来源或板块取样，优先保留风险线索。@或+保留原字段，单位以源为准。…为截断，缺项未知，勿视为全量或排名。可细化条件补查。",
                    metadata=self.meta,
                    received=self.received,
                    duplicates=self.duplicates,
                    invalid=self.invalid,
                    groups=self.groups,
                    shown=n,
                    omitted=len(self.rows) - n,
                    missing=missing,
                    partial=True,
                    rows=selected,
                )
            )

        # Estimate a prefix cheaply then verify the exact serialized envelope.
        if minimum or not self.rows:
            return output(1 if self.rows else 0)
        n = 0
        left = room - tokens(output(0)) - 8
        for row in self.rows:
            left -= tokens(dump(row) + ",")
            if left < 0:
                break
            n += 1
        n = max(1, n)
        text = output(n)
        while n and tokens(text) > room:
            n -= 1
            text = output(n)
        return text


class MainContext:
    def __init__(self):
        self.searches = news_search.SearchLedger()
        self.memory_reads = MemoryReads()
        self.audit = []
        self.views = {}
        self.history = set()
        self.rounds = []
        self.recovered = False
        self.write_started = False

    def register(self, call, raw, stats=None):
        self.audit.append(call)
        name = call["name"]
        view = Evidence(name, raw, (stats or {}).get("reason"))
        if name == NEWS:
            view.news_n = self.searches.record(call, view, stats or {})
        if (
            (name == NEWS and view.status != "SUCCESS")
            or view.unrecognized
            or (view.known and not view.rows)
        ):
            call["projection_empty"] = True
        self.views[(call["id"], view.default)] = view
        return view.default

    def fit(self, messages, room):
        """Only registered MX results and prior automation inputs can shrink."""
        msgs = [dict(m) for m in messages]
        eligible = {}
        before = []
        for i, m in enumerate(msgs):
            v = (
                self.views.get((m.get("tool_call_id"), m["content"]))
                if m.get("role") == "tool" and isinstance(m.get("content"), str)
                else None
            )
            before.append((v, count([m])))
            if v and v.known:
                eligible[i] = v
        if count(msgs) > room:
            # Oldest first, never remove a later news anchor while an earlier
            # reference survives. Keep paired authoritative assistant reports.
            for m in msgs:
                if (
                    m.get("role") == "user"
                    and isinstance(m.get("content"), str)
                    and m["content"] in self.history
                ):
                    marker = "[已省略旧任务输入，执行事实以配对后端报告及实时核验为准]"
                    if tokens(marker) < tokens(m["content"]):
                        m["content"] = marker
                    if count(msgs) <= room:
                        break
        if count(msgs) > room and eligible:
            for i in eligible:
                msgs[i]["content"] = ""
            remaining = room - count(msgs) - len(eligible)
            # Account for the minimum of *every* tool before distributing slack.
            minima = {i: v.render(0, minimum=True) for i, v in eligible.items()}
            slack = remaining - sum(tokens(t) for t in minima.values())
            order = sorted(
                eligible, key=lambda i: tokens(eligible[i].default) - tokens(minima[i])
            )
            for j, i in enumerate(order):
                view = eligible[i]
                share = max(0, slack // (len(order) - j))
                cap = tokens(minima[i]) + share
                text = view.default if tokens(view.default) <= cap else view.render(cap)
                if view.rows and not json.loads(text)["shown"]:
                    # Preserve one row or let the hard budget block sending.
                    text = minima[i]
                slack -= tokens(text) - tokens(minima[i])
                msgs[i]["content"] = text
                self.views[(msgs[i].get("tool_call_id"), text)] = view
        detail = []
        for i, m in enumerate(msgs):
            v, old = before[i]
            entry = dict(
                role=m.get("role"),
                before=v.raw if v else old,
                after=tokens(m["content"]) if v else count([m]),
            )
            if m.get("role") == "tool":
                entry.update(
                    tool=v.name if v else "unknown",
                    call_id=str(m.get("tool_call_id") or "")[:128],
                )
                if v and v.news_n:
                    entry.update(news_n=v.news_n, news_status=v.status)
                if v and v.known:
                    obj = json.loads(m["content"])
                    entry.update(
                        {
                            k: obj[k]
                            for k in (
                                "shown",
                                "received",
                                "omitted",
                                "duplicates",
                                "invalid",
                            )
                        }
                    )
            detail.append(entry)
        return msgs, detail
