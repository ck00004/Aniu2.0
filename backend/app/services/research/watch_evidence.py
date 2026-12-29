"""Per-generation, target-bound evidence for analysis watchlist drafts only."""

from __future__ import annotations

import re
from collections import defaultdict
from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError

from app.db.database import session_scope
from app.db.models import NewsEvent
from app.services.mx_skill_service import mx_skill_service
from app.services.runs.tool_context import _extract, _fields

from . import market_feed
from .analysis import tool_evidence
from .events import digest
from .lifecycle import states

INVALID = {"撤回", "证伪", "归档", "旧版本"}
MARKET = {"mx_screen_stocks", "mx_query_market"}
NEWS = {"jin10", "cls"}


def age(stamp, now):
    try:
        at = datetime.fromisoformat(stamp)
        if at.tzinfo is not None and at.astimezone(now.tzinfo).date() == now.date():
            return (now - at).total_seconds()
    except (ValueError, TypeError, OverflowError):
        pass
    return -1


def normalized(name):
    return "".join(str(name or "").split()).upper()


def targets(call):
    data = call["result"]["result"]
    rows, _ = _extract(data)
    if rows is None and isinstance(data, dict):
        rows = [data]
    if isinstance(data, dict):
        rows = list(rows or [])
        for key in ("entities", "observations"):
            if isinstance(data.get(key), list):
                rows.extend(data[key])
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        fields = _fields(row, False)
        code = fields.get("code")
        if isinstance(code, str) and re.fullmatch(r"[0-9]{6}(?:\.(?:SZ|SH|BJ))?", code):
            yield code[:6], fields


def parse(plan):
    intent = mx_skill_service._parse_self_select_intent(plan["query"])
    if not intent:
        return None
    op, code, name = intent
    if code != plan.get("target_symbol") or not market_feed.VALID.fullmatch(code):
        return None
    # The existing parser may leave a verb on abbreviated commands.
    name = re.sub(r"^(?:加入|添加|放入|纳入|删除|移除|移出|去掉)", "", name)
    return op, code, normalized(name)


class Index:
    def __init__(self, cycle, decision):
        self.cycle = cycle
        self.snap = snap = cycle.team.snapshot
        self.reads = []
        self.index = {}
        self.rows = defaultdict(dict)
        self.names = defaultdict(set)
        self.events = {}
        calls = decision["tool_calls"]
        now = cycle.clock()
        self.tools = tool_evidence(decision, limit=None)
        for row in self.tools:
            ref = row["id"]
            call = calls[int(ref[1:]) - 1]
            name = row["tool"]
            data = call["result"].get("result")
            stamp = call.get("read_at")
            ok = bool(
                row["ok"]
                and not call.get("projection_empty")
                and call.get("news_status", "SUCCESS") == "SUCCESS"
                and data
                and 0 <= age(stamp, now) < cycle.ttl
                and age(stamp, now) <= age(cycle.team.watch_started, now)
            )
            if name == "mx_get_self_selects":
                try:
                    codes = set(market_feed.watch_codes(data))
                except (ValueError, TypeError):
                    ok = False
                    codes = set()
                self.reads.append((ref, codes if ok else None))
                if ok:
                    for item in data.get("items") or []:
                        if (
                            isinstance(item, dict)
                            and item.get("code") in codes
                            and item.get("name")
                        ):
                            self.names[item["code"]].add(normalized(item["name"]))
            elif ok and name in MARKET:
                for code, fields in targets(call):
                    self.rows[code][ref] = fields
                    if fields.get("name"):
                        self.names[code].add(normalized(fields["name"]))
            self.index[ref] = {"tool": name, "ok": ok, "read_at": stamp}
        snap["tool_index"] = self.index
        for row in snap["tools"]:
            row["ok"] = self.index[row["id"]]["ok"]
        for source in snap.get("feeds", []):
            if source.get("used") and not source.get("incomplete"):
                for item in source.get("events", []):
                    if type(item.get("id")) is int:
                        self.events["E" + str(item["id"])] = (source["source"], item)
        self.current = self.reads[-1][1] if self.reads else None
        self.by_name = {
            item["tool"]: ref for ref, item in self.index.items() if item["ok"]
        }
        self.history = {
            x["symbol"] for x in (snap.get("historical_close") or {}).get("quotes", [])
        }
        self.quotes = {
            x["symbol"] for x in (snap.get("overview") or {}).get("quotes", [])
        }
        self.minutes = set((snap.get("intraday_minutes") or {}).get("by_symbol", {}))

    def tool_ref(self, ref, code):
        if ref in self.index:
            return ref
        if ref in MARKET:
            return next(
                (
                    i
                    for i in reversed(self.rows.get(code, {}))
                    if self.index[i]["tool"] == ref
                ),
                None,
            )
        return self.by_name.get(ref)

    def allowed(self, code):
        # Keep the entire ID index out of prompts. Only IDs and tools usable by
        # this exact target can be cited by its independent reviewer.
        result = set()
        for key, item in self.index.items():
            if not item["ok"] or (
                item["tool"] in MARKET and key not in self.rows.get(code, {})
            ):
                continue
            result.update((key, item["tool"]))
        if code in self.quotes:
            result.add("overview")
        if code in self.history:
            result.add("historical_close")
        if code in self.minutes:
            result.add("intraday_minutes")
        if (
            self.rows.get(code)
            or code in self.quotes
            or code in self.history
            or code in (self.current or set())
        ):
            result.add("watch_targets")
        if self.current is not None:
            result.add("watch")
        result.update(
            k
            for k, (_, e) in self.events.items()
            if e.get("stage") not in INVALID and e.get("kind") not in INVALID
        )
        result.update(
            f["source"]
            for f in self.snap.get("feeds", [])
            if f.get("used") and not f.get("incomplete")
        )
        return result

    def unchanged_prefix(self, source):
        # New unrelated IDs are allowed. Any correction/withdrawal within
        # a broadly cited digest changes its original active prefix.
        meta = self.cycle.meta or {}
        entry = meta["sources"][source]
        last = entry.get("last_event_id")
        if type(last) is not int:
            return source in self.cycle.worker.current_lanes(meta, self.cycle.settings)
        with session_scope() as db:
            count, latest = db.execute(
                select(func.count(), func.max(NewsEvent.id)).where(
                    NewsEvent.feed == entry["feed_id"],
                    NewsEvent.day == entry["feed_day"],
                    NewsEvent.active.is_(True),
                    NewsEvent.id <= last,
                )
            ).one()
            return (
                digest(
                    (
                        entry["feed_id"],
                        entry["feed_day"],
                        entry["feed_profile"],
                        count,
                        latest,
                    )
                )
                == entry["feed_revision"]
            )

    def news_issue(self, refs):
        cited = set(refs) & (NEWS | self.events.keys())
        if not cited:
            return ""
        c = self.cycle
        meta = c.meta or {}
        now = c.clock()
        if not 0 <= age(meta.get("background_cutoff"), now) < c.ttl:
            return "直接引用的资讯过期或时间无法核实"
        try:
            lanes = cited & NEWS
            if any(not self.unchanged_prefix(lane) for lane in lanes):
                return "引用的资讯来源已变化，请改用可核验的具体事件"
            ids = [
                pair
                for ref, pair in self.events.items()
                if ref in cited or pair[0] in lanes
            ]
            if ids:
                with session_scope() as db:
                    rows = {
                        e.id: e
                        for e in db.scalars(
                            select(NewsEvent).where(
                                NewsEvent.id.in_([item["id"] for _, item in ids])
                            )
                        )
                    }
                    status = states(db, list(rows.values()), now.timestamp())
                    for source, item in ids:
                        row = rows.get(item["id"])
                        lane = meta["sources"][source]
                        if (
                            not row
                            or not row.active
                            or row.source != source
                            or row.feed != lane["feed_id"]
                            or row.day != lane["feed_day"]
                            or row.version != item.get("version")
                            or row.kind in INVALID
                            or item.get("stage") in INVALID
                            or status[row.id]["stage"] in INVALID
                        ):
                            return f"直接引用的 E{item['id']} 已修订、撤回、证伪或失效"
        except (KeyError, TypeError, ValueError, SQLAlchemyError):
            return "直接引用的资讯无法核验"
        return ""

    def check(self, code, refs):
        c = self.cycle
        if self.current is None:
            return "未取得本轮完整自选清单"
        if issue := self.news_issue(refs):
            return issue
        if set(refs) - self.allowed(code):
            return "自选证据引用无法核实"
        now = c.clock()
        stamps = [c.team.watch_started, self.index[self.reads[-1][0]]["read_at"]]
        if (c.meta or {}).get("used_sources") and not 0 <= age(
            c.meta.get("background_cutoff"), now
        ) < c.ttl:
            return "已用于决策的后台资讯超过有效期"
        for ref in refs:
            ident = self.tool_ref(ref, code)
            if ident:
                stamps.append(self.index[ident]["read_at"])
        if set(refs) & {"overview", "intraday_minutes"}:
            stamps.append((self.snap.get("overview") or {}).get("as_of"))
        if set(refs) & (NEWS | self.events.keys()):
            stamps.append((c.meta or {}).get("background_cutoff"))
        if any(not 0 <= age(x, now) < c.ttl for x in stamps):
            return "自选清单或所引证据已过期或时间异常"
        return ""

    def frame(self, code, refs):
        ids = {self.tool_ref(k, code) for k in refs} | {self.reads[-1][0]}
        observed = self.rows.get(code, {})
        if observed:
            ids.add(next(reversed(observed)))
        tools = [
            dict(r) for r in self.tools if r["id"] in ids and self.index[r["id"]]["ok"]
        ]
        for row in tools:
            row["read_at"] = self.index[row["id"]]["read_at"]
        data = {
            k: v
            for k, v in self.snap.items()
            if k not in ("tool_index", "tools", "watch_targets")
        }
        data["tools"] = tools
        data["watch"] = {
            "symbol": code,
            "in_watch": code in self.current,
            "total": len(self.current),
        }
        for key in ("overview", "historical_close"):
            if data.get(key):
                frame = data[key]
                data[key] = {
                    "phase": frame.get("phase"),
                    "as_of": frame.get("as_of"),
                    "date": frame.get("date"),
                    "complete": frame.get("complete"),
                    "research_only": frame.get("research_only"),
                    "quotes": [
                        q for q in frame.get("quotes", []) if q["symbol"] == code
                    ],
                }
        if data.get("intraday_minutes"):
            data["intraday_minutes"] = (
                data["intraday_minutes"].get("by_symbol") or {}
            ).get(code)

        data["watch_review_refs"] = sorted(
            k for k in self.allowed(code) if k not in self.index or k in ids
        )
        # Review sees only actually validated handles. The uncapped ID index
        # remains in the audit record, not in each model input.
        data["watch_targets"] = {
            "symbol": code,
            "names": sorted(self.names[code]),
            "in_watch": code in self.current,
            "total": len(self.current),
            "read_at": self.index[self.reads[-1][0]]["read_at"],
            "observations": {
                k: v for k, v in self.rows.get(code, {}).items() if k in ids
            },
            "historical": code in self.history,
            "quoted": code in self.quotes,
        }
        return data
