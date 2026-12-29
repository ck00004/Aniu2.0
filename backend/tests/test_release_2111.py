"""#2960 and strict counterexamples. All endpoints and clocks are offline."""

import json
from copy import deepcopy
from datetime import timedelta
from unittest.mock import Mock

import pytest
import test_release_2110 as prev
from test_release_219 import DUE, bars, calendar  # noqa: F401
from test_release_2110 import AT, A, decide, persist, plan, read, run, start, watch

from app.db.database import session_scope
from app.services.research import market_feed as feed
from app.services.research import team as tm
from app.services.research import watch_gate
from app.services.research.news_preparation import missing_meta
from app.services.research.watch_review import FIELDS, planning_tools
from app.services.runs.memory_reads import MemoryReads, classify

STOCKS = {"688561": "奇安信-U", "000938": "紫光股份"}
POOL = [f"{i:06}" for i in range(1, 91)]
REFS = ["overview", "mx_screen_stocks", "mx_search_news", "mx_get_self_selects"]


def fixture2960(mp):
    mp.setattr(prev, "NAMES", {**dict.fromkeys(POOL, "原自选"), **STOCKS})
    c = start(mp, phase="closed", at=AT.replace(hour=15, minute=30))
    t = c.team
    t.run_id = 2960
    c.meta = missing_meta(c.settings, "pending")
    t.set_feeds(c.meta)
    c.record_news()
    t.snapshot["historical_close"].update(
        expected=240,
        missing=POOL,
        not_requested=[],
        failures={"coverage": 83, "request_or_format": 7},
    )
    t.snapshot["watch"] = POOL
    t.snapshot["overview"].update(
        complete=True,
        research_only=False,
        quotes=[dict(symbol=k, price=31) for k in POOL],
    )
    current = watch(*POOL)
    t.read.return_value = current
    rows = [
        dict(SECURITY_CODE=code, SECURITY_SHORT_NAME=name)
        for code, name in STOCKS.items()
    ]
    calls = [read(c, "mx_get_self_selects", current)] + [
        read(c, k, {"data": {"sample": "dummy"}})
        for k in [
            "mx_get_balance",
            "mx_get_positions",
            "mx_get_orders",
            *(["mx_search_news"] * 3),
        ]
    ]
    calls.append(
        read(
            c,
            "mx_screen_stocks",
            {"data": {"allResults": {"result": {"dataList": rows}}}},
        )
    )
    calls += [read(c, "memory_read", {}) for _ in range(7)]
    return c, calls


def test_2960(api, monkeypatch):
    from scripts.audit_freshness_2111 import inspect_run

    c, calls = fixture2960(monkeypatch)
    persist(c)
    for code, name in STOCKS.items():
        p = plan(c, query=f"把{name}（{code}）加入我的自选股列表", evidence=REFS)
        p["id"] = code
        calls.append(p)
    d = c.number({"tool_calls": calls, "data_validation_passed": True})
    c.team.validate(d)
    c.team.recheck_watch(None, d)
    c.finish(d)
    items = d["watch_checks"]
    assert len(items) == 2 and all(x["status"] == "approved" for x in items), items
    watch_gate.llm_service.generate_text.assert_not_called()
    assert tm.opinion.call_count == 2
    for item, call in zip(items, tm.opinion.call_args_list):
        f = call.args[1]
        assert (
            f["overview"]["scope"] == "pool_background"
            and f["overview"]["quotes"] == []
        )
        assert not f["watch_targets"]["quoted"] and not f["watch_targets"]["in_watch"]
        assert f["watch_targets"]["observations"]["T8"]["code"] == item["symbol"]
        assert item["resolved_refs"]["mx_screen_stocks"]=="T8"
        assert "mx_screen_stocks" in tm._refset(f)
        assert "T8" in tm._refset(f) and "T9" not in tm._refset(f)
        assert item["evidence_roles"] == dict(
            direct=["mx_screen_stocks"],
            membership=["mx_get_self_selects"],
            pool=["overview"],
            market=["mx_search_news"],
        )
        assert item["correction"] == "classified" and item["evidence"] == REFS
    c.team.save()
    sent, r, _ = run(monkeypatch, c, d, initial=POOL)
    assert sent == [x["query"] for x in items], r
    assert [x["status"] for x in r["watch_results"]] == ["VERIFIED", "VERIFIED"]
    assert r["watch_results"][0]["evidence_roles"]["pool"] == ["overview"]
    c.team.data["execution"] = r
    c.team.save()
    with session_scope() as db:
        audit = inspect_run(db.connection().connection, 2960)
    assert not any(code in json.dumps(audit) for code in STOCKS)
    assert audit["watch"]["checks"][0]["roles"]["pool"] == 1


@pytest.mark.parametrize(
    "issue",
    [
        "context",
        "membership",
        "failed",
        "another",
        "stale",
        "missing",
        "revoked",
        "fake",
    ],
)
def test_no_implicit_proof(monkeypatch, issue):
    c, calls = fixture2960(monkeypatch)
    code = next(iter(STOCKS))
    refs = REFS.copy()
    if issue == "context":
        refs.remove("mx_screen_stocks")
    if issue == "membership":
        refs = ["watch", "T1"]
    if issue == "failed":
        calls[7]["result"]["ok"] = False
    if issue == "another":
        calls[7]["result"]["result"]["data"]["allResults"]["result"]["dataList"].pop(0)
    if issue == "stale":
        c.team.snapshot["overview"]["as_of"] = (
            c.clock() - timedelta(seconds=600)
        ).isoformat()
    if issue == "missing":
        c.team.snapshot["overview"]["missing"] = [code]
    if issue == "revoked":
        refs.append("E123")
    if issue == "fake":
        refs.append("external_data")
    d = decide(c, (code,), refs={code: refs}, calls=calls)
    assert d["watch_checks"][0]["status"] == "blocked"
    tm.opinion.assert_not_called()
    watch_gate.llm_service.generate_text.assert_not_called()


@pytest.mark.parametrize(
    "ref", ["overview", "gotdx_overview", "intraday_minutes", "historical_close"]
)
@pytest.mark.parametrize("valid", [True, False])
def test_semantic_resubmission(monkeypatch, ref, valid):
    c = start(monkeypatch)

    def generate(**kw):
        (req,) = json.loads(kw["messages"][0]["content"])
        p = req["plan"]
        assert "T1" in req["roles"]["direct"]
        p["evidence"] = ["T1", "watch"] if valid else ["watch"]
        return json.dumps([p]), {}, {}

    watch_gate.llm_service.generate_text.side_effect = generate
    d = decide(c, (A,), refs={A: [ref, "watch"]})
    check = d["watch_checks"][0]
    assert watch_gate.llm_service.generate_text.call_count == 1
    assert check["correction"] == ("repaired" if valid else "rejected")
    assert check["original_invalid_refs"] == [ref]
    assert (check["status"] == "approved") == valid
    assert len(d["plan_revisions"]) == 1 + int(valid)
    assert tm.opinion.call_count == int(valid)


def test_dynamic_refs(monkeypatch):
    c, calls = fixture2960(monkeypatch)
    tools = [
        {
            "function": {
                "name": "mx_manage_self_select",
                "parameters": {"properties": {k: {} for k in FIELDS}},
            }
        }
    ]
    before = deepcopy(tools)
    calls.insert(1, {"name": "other"})
    calls[5]["projection_empty"] = True
    calls[6]["read_at"] = (c.clock() - timedelta(seconds=600)).isoformat()
    out = planning_tools(tools, c, calls)
    desc = out[0]["function"]["parameters"]["properties"]["evidence"]["description"]
    assert "T9=mx_screen_stocks" in desc and "T8=mx_search_news" in desc
    assert "T6=" not in desc and "T7=" not in desc and "T10=" not in desc
    assert "池外" in desc and tools == before and "tool_index" not in c.team.snapshot
    c.settings.run_type = "trade"
    assert planning_tools(tools, c, calls) == planning_tools(tools)


@pytest.mark.parametrize(
    "payload,status",
    [
        ({"ok": True, "items": [{"content": "sample"}], "result_count": 1}, "matched"),
        ({"ok": True, "keywords": ["x"], "items": [], "result_count": 0}, "no_match"),
        ({"ok": True, "items": [], "result_count": 0}, "empty"),
        ({"ok": True, "items": [{}], "result_count": 1}, "empty"),
        ({"ok": True, "items": [{"content": "sample"}], "result_count": 3}, "empty"),
        ({"ok": False, "items": [{"content": "sample"}]}, "failed"),
    ],
)
def test_memory_state(monkeypatch, payload, status):
    c = start(monkeypatch)
    assert classify(payload)[0] == status
    cache = MemoryReads()
    action = Mock(return_value=payload)
    for i in range(2):
        result, at, info = cache.invoke({"keywords": ["x"]}, action, c)
        assert info["status"] == status and info["reused"] == (
            i == 1 and status in ("matched", "no_match")
        )
    calls = [
        read(c, "mx_get_self_selects", watch()),
        read(c, "mx_screen_stocks", {"rows": watch(A)["items"]}),
        dict(name="memory_read", result=result, read_at=at, memory_read=info),
    ]
    d = decide(c, (A,), refs={A: ["T2", "T3"]}, calls=calls)
    assert (d["watch_checks"][0]["status"] == "approved") == (status == "matched")
    assert c.team.snapshot["tool_index"]["T3"]["memory_status"] == status


def test_memory_cache_does_not_extend_time(monkeypatch):
    c = start(monkeypatch)
    cache = MemoryReads()
    call = Mock(
        return_value={"ok": True, "items": [{"content": "a"}], "result_count": 1}
    )
    args = {"keywords": "X"}
    result, at, _ = cache.invoke(args, call, c)
    result["items"][0]["content"] = "b"
    c.clock.return_value = AT + timedelta(seconds=599)
    again, original, info = cache.invoke(args, call, c)
    assert original == at and info["reused"] and again["items"][0]["content"] == "a"
    c.clock.return_value = AT + timedelta(seconds=600)
    assert not cache.invoke(args, call, c)[2]["reused"]
    c.settings.run_type = "trade"
    assert not cache.invoke(args, call, c)[2]["reused"]


@pytest.mark.parametrize(
    "mode",
    [
        "missing",
        "unexpected",
        "forming",
        "price",
        "identity",
        "expired",
        "timeout",
        "recover",
        "malformed",
    ],
)
@pytest.mark.usefixtures("calendar")
def test_research_diagnostics(monkeypatch, mode):
    now = DUE.replace(hour=16)
    full = bars(str(now.date()), now)
    partial = deepcopy(full)
    partial["minute_path"] = "history"
    row = partial["rows"][0]
    if mode in ("missing", "recover"):
        partial["rows"].pop(11)
    if mode == "unexpected":
        row["time"] = str(now.date()) + " 09:30:00"
    if mode == "forming":
        row["is_closed"] = False
    if mode == "identity":
        partial["symbol"] = "600000"
    if mode == "price":
        row["price"] = 0
    if mode == "expired":
        partial.update(
            as_of=(now - timedelta(seconds=400)).isoformat(), clock_source="quote"
        )
    if mode == "timeout":
        partial = feed.FeedError(feed.GATEWAY_FAILURES["upstream_timeout"])
    if mode == "malformed":
        partial = ValueError("private-token")
    mock = Mock(side_effect=[partial, full if mode == "recover" else partial])
    monkeypatch.setattr(feed, "request", mock)
    out = feed.historical_close_context(["600988"], now)
    detail = out["diagnostics"][0]
    assert (
        detail["cause"]
        == dict(
            missing="missing_labels",
            unexpected="unexpected_labels",
            forming="forming",
            identity="identity",
            price="invalid_bar",
            expired="clock",
            timeout="upstream_timeout",
            recover="missing_labels",
            malformed="malformed",
        )[mode]
    )
    assert mock.call_count == 1 + int(mode in ("missing", "timeout", "recover"))
    assert out["complete"] == (mode == "recover") and not out["write_eligible"]
    assert "private-token" not in json.dumps(out)
    if mode == "recover":
        assert (
            detail["retry"] == "recovered"
            and detail["missing"] == ["09:42"]
            and not out["failures"]
        )
    if mode == "unexpected":
        assert detail["extra"] == ["09:30"]


@pytest.mark.usefixtures("calendar")
def test_minute_retry_is_bounded(monkeypatch):
    codes = ["60000" + str(i) for i in range(6)]
    request = Mock(side_effect=feed.FeedError("区间内未返回分钟线"))
    monkeypatch.setattr(feed, "request", request)
    out = feed.historical_close_context(codes, DUE)
    assert [a.kwargs["symbol"] for a in request.call_args_list] == codes + codes[:3]
    assert out["missing"] == codes and out["failures"] == {"request_or_format": 6}


def test_agent_followup_indices_and_reuse(monkeypatch):
    from app.services.research.budget import scope, stage

    llm = watch_gate.llm_service
    c = start(monkeypatch)
    b = c.budget
    b.prompt_limit = 111411
    b.context.audit.extend(
        [
            read(c, "mx_get_self_selects", watch(A)),
            read(c, "mx_screen_stocks", {"rows": watch(A)["items"]}),
        ]
    )
    c.team.watch_offset = len(b.context.audit)
    b.context.audit.append(read(c, "mx_get_self_selects", watch()))
    tools = [
        {
            "function": {
                "name": "mx_manage_self_select",
                "parameters": {"properties": {k: {} for k in FIELDS}},
            }
        }
    ]
    seen = []

    def send(**kwargs):
        seen.append(
            kwargs["payload"]["tools"][0]["function"]["parameters"]["properties"][
                "evidence"
            ]["description"]
        )
        msg = {"role": "assistant", "content": "结束"}
        if len(seen) == 1:
            msg["content"] = ""
            msg["tool_calls"] = [
                {
                    "id": str(i),
                    "type": "function",
                    "function": {"name": "memory_read", "arguments": args},
                }
                for i, args in enumerate(
                    ["{", '{"keywords":["x"]}', '{"keywords":["x"]}']
                )
            ]
        return {"choices": [{"message": msg}], "usage": {"total_tokens": 100}}

    monkeypatch.setattr(llm, "_call_llm_stream", send)
    monkeypatch.setattr(c, "before_round", lambda *a: None)
    execute = Mock(
        return_value={
            "ok": True,
            "items": [{"content": "sensitive"}],
            "result_count": 1,
        }
    )
    key = scope.set(b)
    try:
        with stage("strategy"):
            llm._agent_loop(
                model="mock",
                base_url="",
                api_key="",
                initial_messages=[{"role": "user", "content": "合成验证"}],
                run_type="analysis",
                timeout_seconds=20,
                tools_override=tools,
                tool_executor=execute,
            )
    finally:
        scope.reset(key)
    assert len(seen) == 2 and "T1=mx_get_self_selects" in seen[0]
    assert (
        "T3=memory_read" in seen[1]
        and "T4=memory_read" in seen[1]
        and "T2=" not in seen[1]
    )
    assert "sensitive" not in str(seen)
    assert execute.call_count == 1
    assert b.report()["tools"] == 2 and [
        s["reused"] for s in b.report()["memory_reads"]
    ] == [False, True]


def test_read_only_legacy_decision():
    import gzip
    import sqlite3

    from scripts.audit_freshness_2111 import _legacy_reads

    db = sqlite3.connect(":memory:")
    db.execute(
        "create table strategy_run_payloads (run_id,payload_type,payload_data,compression)"
    )
    results = [
        {"ok": True, "items": [{"content": "private"}]},
        {"ok": True, "items": [], "result_count": 0, "keywords": ["abc"]},
        {"ok": False},
    ]
    raw = json.dumps(
        {"tool_calls": [{"name": "memory_read", "result": item} for item in results]}
    ).encode()
    db.execute(
        "insert into strategy_run_payloads values (2960,'decision',?,'gzip')",
        (gzip.compress(raw),),
    )
    db.execute("pragma query_only=on")
    assert _legacy_reads(db, 2960) == [
        {"status": k} for k in ("matched", "no_match", "failed")
    ]
    db.close()


def test_corrected_item_still_needs_review(monkeypatch):
    c = start(monkeypatch)

    def reply(**kw):
        p = json.loads(kw["messages"][0]["content"])[0]["plan"]
        p["evidence"] = ["T1"]
        return json.dumps([p]), {}, {}

    watch_gate.llm_service.generate_text.side_effect = reply
    tm.opinion.side_effect = lambda role, snap, *a, **kw: dict(
        plan_id=snap["plan_id"], verdict="RECHECK", evidence=["T1"]
    )
    d = decide(c, (A,), {A: ["overview", "T1"]})
    check = d["watch_checks"][0]
    assert (check["correction"], check["status"], check["verdict"]) == (
        "repaired",
        "blocked",
        "RECHECK",
    )


def test_no_optional_correction_without_tool_reserve(monkeypatch):
    c = start(monkeypatch)
    c.budget.calls = c.budget.options.tools - 1
    d = decide(c, refs={A: ["T999", "T1"]})
    assert [x["status"] for x in d["watch_checks"]] == ["blocked", "approved"]
    watch_gate.llm_service.generate_text.assert_not_called()
