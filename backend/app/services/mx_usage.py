"""Local MX request accounting. Only a recorded upstream 113 opens the breaker."""

import re
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime, timedelta
from functools import wraps
from typing import NamedTuple

from sqlalchemy import select

from app.db.database import session_scope
from app.db.models import ToolInvocationLog as Log
from app.services.service_values import SHANGHAI_TZ, _assume_utc

PREFIX = "/api/claw/"
WATCH = PREFIX + "self-select/get"
MANAGE = PREFIX + "self-select/manage"
ORDERS = PREFIX + "mockTrading/orders"
AUTOMATED_READS = frozenset(
    PREFIX + path
    for path in (
        "query",
        "news-search",
        "stock-screen",
        "mockTrading/balance",
        "mockTrading/positions",
        "mockTrading/orders",
    )
)
# Reference budgets for display only. No trade/permission decisions depend on them.
GROUPS = (
    ("自选股", 200, (WATCH, MANAGE)),
    ("行情查询", 50, (PREFIX + "query",)),
    ("资讯搜索", 50, (PREFIX + "news-search",)),
    ("条件选股", 50, (PREFIX + "stock-screen",)),
    (
        "模拟交易",
        1000,
        tuple(
            PREFIX + "mockTrading/" + k
            for k in ("balance", "positions", "orders", "trade", "cancel")
        ),
    ),
)
_QUOTA = re.compile(r"\b(?:status|code)\s*=\s*113\b", re.IGNORECASE)


class Origin(NamedTuple):
    source: str
    run_id: int | None = None
    schedule_id: int | None = None


_MANUAL = Origin("manual")
origin = ContextVar("mx_origin", default=_MANUAL)


@contextmanager
def calling(source, *, run_id=None, schedule_id=None):
    parent = origin.get()
    token = origin.set(
        Origin(source, run_id or parent.run_id, schedule_id or parent.schedule_id)
    )
    try:
        yield
    finally:
        origin.reset(token)


def track_run(method):
    @wraps(method)
    def tracked(*args, **kwargs):
        with calling(
            "main", run_id=kwargs["run_id"], schedule_id=kwargs.get("schedule_id")
        ):
            return method(*args, **kwargs)

    return tracked


def local_time(value):
    return _assume_utc(value).astimezone(SHANGHAI_TZ).isoformat() if value else None


def _window(now):
    start = (
        _assume_utc(now)
        .astimezone(SHANGHAI_TZ)
        .replace(hour=0, minute=0, second=0, microsecond=0)
    )
    return start, start + timedelta(days=1)


def _today(now):
    # SQLite CURRENT_TIMESTAMP writes whole seconds, ORM timestamps include micros.
    lo, hi = (t.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S") for t in _window(now))
    return (Log.provider == "mx", Log.created_at >= lo, Log.created_at < hi)


def paused(db, endpoint, now):
    endpoints = (WATCH, MANAGE) if endpoint in (WATCH, MANAGE) else (endpoint,)
    errors = db.scalars(
        select(Log.error_summary).where(
            *_today(now),
            Log.operation.in_(endpoints),
            Log.status == "failed",
            Log.error_summary.contains("113"),
        )
    )
    return any(_QUOTA.search(error) for error in errors)


def before_read(endpoint):
    """Never gate trading writes, cancellations or mandatory trade preflight."""
    ctx = origin.get()
    automated = ctx.source == "account" or (
        ctx.schedule_id is not None and ctx.source in ("main", "research")
    )
    if (
        endpoint == WATCH
        or (automated and endpoint in AUTOMATED_READS)
        or (ctx.source == "idle_trade" and endpoint == ORDERS)
    ):
        with session_scope() as db:
            if paused(db, endpoint, datetime.now(UTC)):
                raise RuntimeError(
                    "妙想该接口今日额度已用尽，上海时间次日零点恢复。此次未请求上游。"
                )


def usage(db, now):
    start, end = _window(now)
    groups = []
    lookup = {}
    for name, limit, paths in GROUPS:
        group = {
            "name": name,
            "limit": limit,
            "success": 0,
            "failed": 0,
            "quota_errors": 0,
            "first_113": None,
            "endpoints": [],
        }
        groups.append(group)
        for path in paths:
            item = {
                "operation": path,
                "success": 0,
                "failed": 0,
                "quota_errors": 0,
                "sources": {},
            }
            group["endpoints"].append(item)
            lookup[path] = group, item
    rows = db.execute(
        select(
            Log.operation,
            Log.status,
            Log.error_summary,
            Log.source,
            Log.run_id,
            Log.schedule_id,
            Log.created_at,
        )
        .where(*_today(now))
        .order_by(Log.created_at, Log.id)
    )
    for path, status, error, source, run_id, schedule_id, created in rows:
        if path not in lookup:
            item = {
                "operation": path,
                "success": 0,
                "failed": 0,
                "quota_errors": 0,
                "sources": {},
            }
            group = {
                "name": path,
                "limit": None,
                "success": 0,
                "failed": 0,
                "quota_errors": 0,
                "first_113": None,
                "endpoints": [item],
            }
            groups.append(group)
            lookup[path] = group, item
        group, item = lookup[path]
        key = (source or "unknown", run_id, schedule_id)
        origin_row = item["sources"].setdefault(
            key,
            {
                "source": key[0],
                "run_id": run_id,
                "schedule_id": schedule_id,
                "success": 0,
                "failed": 0,
                "quota_errors": 0,
            },
        )
        exhausted = status == "failed" and _QUOTA.search(error or "")
        for counts in (group, item, origin_row):
            counts["success" if status == "success" else "failed"] += 1
            if exhausted:
                counts["quota_errors"] += 1
        if exhausted and not group["first_113"]:
            group["first_113"] = local_time(created)
    for group in groups:
        group["remaining"] = (
            0
            if group["quota_errors"]
            else max(0, group["limit"] - group["success"])
            if group["limit"]
            else None
        )
        for item in group["endpoints"]:
            item["sources"] = list(item["sources"].values())
    return {
        "day": start.date().isoformat(),
        "reset_at": end.isoformat(),
        "groups": groups,
    }
