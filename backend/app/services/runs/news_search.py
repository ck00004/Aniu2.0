"""MX search response normalization and per-run diagnostics. No external I/O."""

from __future__ import annotations

import json
import re
from contextvars import ContextVar

NEWS = "mx_search_news"
PARSE_ERRORS = {"SCHEMA_UNKNOWN", "PROJECTION_EMPTY"}
MESSAGES = {
    "SCHEMA_UNKNOWN": "本地无法识别新闻响应结构，修改关键词无法修复。请注明证据缺口，勿重复请求。",
    "PROJECTION_EMPTY": "原始记录缺少可核对的新闻标题或正文，本轮不可据此确认。请勿重复请求。",
    "NO_RESULTS": "未检索到新闻，可更换关键词补查。",
    "QUOTA_EXCEEDED": "妙想新闻额度已用尽，请停止本轮新闻请求。",
    "NETWORK_ERROR": "新闻请求网络故障，未获得可核对结果。",
    "UPSTREAM_ERROR": "新闻服务返回异常，未获得可核对结果。",
    "BUDGET_LIMITED": "本轮剩余上下文无法容纳新闻证据。",
}
# Only the current tool invocation owns this object. No global response cache.
probe: ContextVar[dict | None] = ContextVar("mx_news_http", default=None)


def decode(value):
    if isinstance(value, str) and value.lstrip().startswith(("[", "{")):
        try:
            return json.loads(value)
        except (ValueError, RecursionError):
            pass
    return value


def business_error(root):
    """Check only response envelopes. Article codes and request metadata are not statuses."""
    node = decode(root)
    for depth in range(10):
        if not isinstance(node, dict):
            break
        for key in ("status", "code"):
            value = str(node.get(key, "")).strip()
            if value == "113":
                return "QUOTA_EXCEEDED"
            allowed = (0,) if not depth and key == "status" else (0, 200)
            if re.fullmatch(r"-?\d{1,12}", value) and int(value) not in allowed:
                return "UPSTREAM_ERROR"
        if node.get("success") is False or node.get("error") or node.get("errorMsg"):
            return "UPSTREAM_ERROR"
        if "llmSearchResponse" in node:
            node = decode(node["llmSearchResponse"])
        else:
            node = decode(node.get("data"))
    return None


def error_status(error):
    text = str(error)
    if re.search(
        r"\b(?:status|code)\s*[:=]\s*113\b|额度已用尽|调用次数已达", text, re.I
    ):
        return "QUOTA_EXCEEDED"
    if re.search(
        r"timed? ?out|超时|网络|connect|reset by peer|unreachable|ssl|name resolution|dns|proxy",
        text,
        re.I,
    ) and not re.search(r"HTTP\s+\d+", text):
        return "NETWORK_ERROR"
    return "UPSTREAM_ERROR"


# Only traverse known containers. Never descend into llmSearchRequest, extraInfos,
# decomposedQueries, or an arbitrary sole list.
CONTAINERS = (
    "llmSearchResponse",
    "data",
    "newsList",
    "newsItems",
    "articles",
    "news",
    "newsData",
    "newsSearchResultDTO",
    "newsSearchResult",
    "searchResultList",
    "resultList",
    "dataSearchResult",
    "allResults",
    "result",
    "results",
    "dataList",
    "rows",
    "list",
    "items",
    "records",
    "partialResults",
)


def extract(root):
    """Prefer the canonical response even if it is empty. Support earlier envelopes."""

    def walk(node, depth):
        node = decode(node)
        if isinstance(node, list):
            return node, {}
        if not isinstance(node, dict) or depth >= 10:
            return None, {}
        if "llmSearchResponse" in node:
            result = decode(node["llmSearchResponse"])
            rows = decode(result.get("data")) if isinstance(result, dict) else None
            return (rows if isinstance(rows, list) else None), {
                "path": "llmSearchResponse.data"
            }
        empty = False
        for key in CONTAINERS:
            if key not in node:
                continue
            rows, meta = walk(node[key], depth + 1)
            if rows or "path" in meta:
                if key == "partialResults":
                    meta["preview"] = True
                return rows, meta
            empty |= rows == []
        return ([] if empty else None), {}

    return walk(root, 0)


def shape(root, depth=0):
    """Private structural key. Ignore query text, changing field values and row count."""
    if depth >= 5:
        return type(root).__name__
    if isinstance(root, dict):
        return tuple((k, shape(root[k], depth + 1)) for k in sorted(root)[:32])
    if isinstance(root, list):
        return ("list", shape(root[0], depth + 1) if root else None)
    return type(root).__name__


class SearchLedger:
    """One entry per call, even when later model rounds carry the same evidence."""

    def __init__(self):
        self.rows = []
        self.required_verified = None
        self.failed_queries = {}
        self.last_failure = None
        self.paused = None

    @property
    def deterministic(self):
        return self.paused is not None or self.last_failure is not None

    def invoke(self, args, executor):
        query = str(args.get("query", "")).strip() if isinstance(args, dict) else ""
        if self.paused:
            return {
                "ok": False,
                "tool_name": NEWS,
                "error": MESSAGES[self.paused],
            }, dict(mode="blocked", reason=self.paused, sent=False)
        if query in self.failed_queries:
            # Re-parse the archived response locally, never replay an action or an
            # unrelated query. Empty searches and network failures are not cached.
            return self.failed_queries[query], dict(mode="replay", sent=False)
        stats = dict(mode="call")
        token = probe.set(stats)
        try:
            return executor(), stats
        finally:
            probe.reset(token)

    def record(self, call, view, stats):
        mode = stats.get("mode", "call")
        status = view.status
        if mode == "call":
            if status in PARSE_ERRORS:
                args = call.get("arguments")
                query = (
                    str(args.get("query", "")).strip() if isinstance(args, dict) else ""
                )
                if query:
                    self.failed_queries[query] = call["result"]
                failure = (status, shape((call.get("result") or {}).get("result")))
                if failure == self.last_failure:
                    self.paused = status
                self.last_failure = failure
            else:
                self.last_failure = None
                if status == "QUOTA_EXCEEDED":
                    self.paused = status
        call["news_status"] = status
        index = len(self.rows) + 1
        entry = dict(
            n=index,
            mode=mode,
            status=status,
            sent=stats.get("sent"),
            http=stats.get("http"),
            business=stats.get("business"),
            received=view.received if view.known else None,
            valid=len(view.rows),
            invalid=view.invalid,
            duplicates=view.duplicates,
            shown=0,
            saved=0,
            delivered=False,
        )
        self.rows.append(entry)
        return index

    def report(self, rounds):
        if not self.rows:
            return None
        rows = [dict(x) for x in self.rows]
        for turn in rounds:
            for msg in turn["messages"]:
                n = msg.get("news_n")
                if not n or n > len(rows):
                    continue
                row = rows[n - 1]
                if (
                    turn["status"] == "blocked"
                    and row["status"] == "SUCCESS"
                    and not row["delivered"]
                ):
                    row["status"] = "BUDGET_LIMITED"
                if turn["status"] == "done" and msg.get("shown", 0) > row["shown"]:
                    row.update(
                        shown=msg["shown"],
                        delivered=True,
                        status="SUCCESS",
                        saved=max(0, msg["before"] - msg["after"]),
                    )
        for row in rows:
            row["omitted"] = row["valid"] - row["shown"]
        return rows
