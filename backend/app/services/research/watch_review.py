"""Targeted evidence. Only a new planning call can propose an operation."""

from __future__ import annotations

import re
from datetime import datetime

from ..runs.tool_context import _extract, _fields
from . import market_feed
from .budget import stage

FIELDS = ("reason", "purpose", "trigger", "invalidate", "evidence")


def observations(calls):
    """Project identified rows, never a six-digit price/volume or nearby row."""
    for index, call in enumerate(calls, 1):
        if call.get("name") not in {"mx_screen_stocks", "mx_query_market"} or call.get(
            "projection_empty"
        ):
            continue
        result = call.get("result") or {}
        if not result.get("ok"):
            continue
        data = result.get("result")
        rows, _ = _extract(data)
        if rows is None and isinstance(data, dict):
            rows = [data]
        for row in (rows or [])[:2000]:
            if not isinstance(row, dict):
                continue
            symbol = next(
                (
                    v
                    for k, v in row.items()
                    if str(k).lower().replace("_", "")
                    in {
                        "securitycode",
                        "stockcode",
                        "symbol",
                        "code",
                        "股票代码",
                        "证券代码",
                        "代码",
                    }
                ),
                None,
            )
            if not isinstance(symbol, str) or not market_feed.VALID.fullmatch(symbol):
                continue
            yield index, symbol, row


def background(calls, codes):
    result = {}
    for _, symbol, row in observations(calls):
        if symbol not in codes:
            continue
        fields = _fields(row, False)
        # Only dates and numeric observations can cross generations, as background.
        result[symbol] = {
            k: v
            for k, v in fields.items()
            if k in {"price", "change", "turnover", "amount", "volume", "date"}
            and re.fullmatch(r"[-0-9.+:% /]{1,32}", str(v))
        }
    return result


def candidates(calls):
    """No old action, instruction, account result or free text crosses the boundary."""
    codes = []
    screening = list(dict.fromkeys(code for _, code, _ in observations(calls)))
    for call in calls:
        result = call.get("result") or {}
        if not result.get("ok"):
            continue
        draft = result.get("planned_action") or {}
        if not isinstance(draft, dict):
            continue
        code = draft.get("target_symbol") or draft.get("symbol")
        if isinstance(code, str) and market_feed.VALID.fullmatch(code):
            codes.append(code)
    return list(
        dict.fromkeys(c for c in codes + screening if market_feed.VALID.fullmatch(c))
    )[:8]


def quote_targets(team, codes, now):
    report = team.snapshot.get("overview") or {}
    quotes = {q["symbol"]: q for q in report.get("quotes", []) if q["symbol"] in codes}
    missing = [c for c in codes if c not in quotes]
    if missing:
        with stage("collection"):
            team.budget.tool("gotdx_watch_targets", {"symbols": missing})
            try:
                with market_feed.gateway() as client:
                    extra = market_feed.overview(
                        client,
                        missing,
                        now,
                        auction="09:15" <= now.strftime("%H:%M") < "09:30",
                    )
                if extra["complete"] and {q["symbol"] for q in extra["quotes"]} == set(
                    missing
                ):
                    quotes.update({q["symbol"]: q for q in extra["quotes"]})
            except market_feed.FeedError:
                pass
    return {
        "as_of": report.get("as_of"),
        "checked_at": now.isoformat(),
        "quotes": quotes,
        "missing": [c for c in codes if c not in quotes],
    }


def review_targets(team, decision, plans, refs):
    watches = [p for p in plans if p["action"] == "MANAGE_SELF_SELECT"]
    if not watches:
        return []
    errors = []
    codes = list(
        dict.fromkeys(
            p["target_symbol"]
            for p in watches
            if market_feed.VALID.fullmatch(p.get("target_symbol") or "")
        )
    )
    if (
        not codes
        or len(codes) > 40
        or any(p.get("target_symbol") not in codes for p in watches)
    ):
        return ["自选目标六位代码缺失、无效或超出单批核验范围"]
    clock = team.budget.evidence_cycle.clock
    now = clock()

    def timely(stamp):
        try:
            at = datetime.fromisoformat(stamp)
            return (
                at.tzinfo is not None
                and 0 <= (now - at).total_seconds() < team.options.max_age
                and at >= datetime.fromisoformat(report.get("as_of"))
            )
        except (ValueError, TypeError, OverflowError):
            return False

    snap = team.snapshot
    report = snap.get("overview") or {}
    expected = {q["symbol"] for q in report.get("quotes", [])}
    frame = snap.get("candidate_frame") or {}
    if frame.get("as_of") == report.get("as_of") and all(
        c in frame.get("quotes", {}) for c in codes
    ):
        evidence = dict(
            as_of=frame["as_of"],
            checked_at=frame["checked_at"],
            quotes={c: frame["quotes"][c] for c in codes},
            missing=[],
        )
    else:
        evidence = quote_targets(team, codes, now)
    snap["watch_targets"] = evidence
    if (
        evidence["missing"]
        or not report.get("complete")
        or not timely(evidence["checked_at"])
    ):
        errors.append("自选目标行情未核实")
    else:
        refs.add("watch_targets")
    evidence["ideas"] = [
        v
        for v in team.notes.get("stocks", {}).get("ideas", [])
        if v.get("symbol") in codes
    ]
    evidence["candidate_rows"] = []
    reads = []
    for i, call in enumerate(decision.get("tool_calls") or [], 1):
        result = call.get("result") or {}
        if call.get("name") == "mx_get_self_selects":
            entry = {"id": f"T{i}", "read_at": call.get("read_at"), "verified": False}
            try:
                actual = set(
                    market_feed.watch_codes(
                        result.get("result") if result.get("ok") else None
                    )
                )
                entry.update(
                    total=len(actual),
                    matches_overview=actual == expected,
                    membership={c: c in actual for c in codes},
                    verified=timely(entry["read_at"]),
                )
            except market_feed.FeedError:
                pass
            reads.append(entry)
    for i, code, row in observations(decision.get("tool_calls") or []):
        if code in codes:
            fields = _fields(row, False)
            evidence["candidate_rows"].append(
                dict(id=f"T{i}", symbol=code, fields=fields)
            )
    evidence["candidate_rows"] = evidence["candidate_rows"][-12:]
    evidence["readbacks"] = reads[-4:]
    for row in snap["tools"]:
        call = decision["tool_calls"][int(row["id"][1:]) - 1]
        if call.get("projection_empty"):
            row["ok"] = False
        if row["tool"] == "mx_get_self_selects":
            row.update(next((r for r in reads if r["id"] == row["id"]), {}))
            row["ok"] = row.get("verified", False) and row.get(
                "matches_overview", False
            )
        if row["ok"]:
            refs.add(row["tool"])
        else:
            refs.discard(row["id"])
    if not reads or not reads[-1].get("matches_overview") or not reads[-1]["verified"]:
        errors.append("自选回读不完整或与本轮行情不一致")
    for plan in watches:
        absent = [k for k in FIELDS if not plan.get(k)]
        if absent:
            errors.append(f"{plan['target_symbol']} 自选依据缺失 " + "、".join(absent))
        if set(plan.get("evidence", [])) - refs:
            errors.append(f"{plan['target_symbol']} 自选证据引用无法核实")
    return errors


def planning_tools(tools, cycle=None, calls=()):
    """Require planning fields on collaborative or live analysis requests. Keep global schemas immutable."""
    output = []
    for tool in tools:
        spec = tool.get("function") or {}
        params = spec.get("parameters") or {}
        if spec.get("name") == "mx_manage_self_select" and all(
            k in params.get("properties", {}) for k in FIELDS
        ):
            from .watch_evidence import planning_hint

            properties = dict(params["properties"])
            hint = planning_hint(cycle, calls)
            if hint:
                evidence = properties["evidence"]
                properties["evidence"] = dict(
                    evidence, description=evidence.get("description", "") + hint
                )
            tool = dict(
                tool,
                function=dict(
                    spec,
                    parameters=dict(
                        params, properties=properties, required=["query", *FIELDS]
                    ),
                ),
            )
        output.append(tool)
    return output
