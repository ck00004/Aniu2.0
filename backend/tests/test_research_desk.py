"""Offline collaboration, ledger and replay. No provider calls or credentials."""

import json
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from sqlalchemy import select
from test_automation_session import (
    _fake_run_result,
    _memory_read_call,
    _required_read_tool_calls,
    create_test_client,
    reset_db_state,
)

from app.db.database import session_scope
from app.db.models import NewsEvent
from app.services.aniu_service import aniu_service
from app.services.llm_service import llm_service
from app.services.mx_skill_service import mx_skill_service
from app.services.research.budget import Budget, BudgetExceeded, Options, role, scope
from app.services.research.events import Feed
from app.services.runs import news
from app.services.service_values import SHANGHAI_TZ


@pytest.fixture
def api(monkeypatch, tmp_path):
    with create_test_client(monkeypatch, tmp_path) as client:
        assert client.get("/api/aniu/research").status_code == 401
        token = client.post(
            "/api/aniu/login", json={"password": "release-pass"}
        ).json()["token"]
        client.headers["Authorization"] = f"Bearer {token}"
        yield client
    reset_db_state()


base = "/api/aniu/research"
now = datetime(2026, 12, 22, 10, 20, tzinfo=SHANGHAI_TZ)
sample = {
    "source_id": "1",
    "time": "10:01:01",
    "title": "进展",
    "content": "公司披露新公告",
}


def test_incremental_versions_and_cross_source_evidence(api):
    s = SimpleNamespace(llm_model="one")
    for src in ["cls", "jin10"]:
        feed = Feed(src, "https://test.invalid", now, s)
        meta = {}
        assert len(feed.ingest([sample, sample], meta)) == 1
        assert meta["new_count"] == 1
        feed.checkpoint("第一批", True)
    assert api.get(base + "/events?day=2026-12-22&source=cls").json()["items"][0][
        "related"
    ] == ["jin10"]
    new = Feed("cls", "https://test.invalid", now + timedelta(minutes=4), s)
    assert new.start.hour == 10 and new.start.minute == 10
    assert not new.ingest([sample], {})
    assert new.previous == "第一批"
    meta = {}
    assert len(new.ingest([{**sample, "content": "澄清公告"}], meta)) == 1
    assert meta["revised_count"] == 1 and new.previous == ""
    new.checkpoint("", False)
    retry = Feed("cls", "https://test.invalid", now + timedelta(minutes=5), s)
    assert len(retry.ingest([], {})) == 1 and not retry.previous
    retry.checkpoint("已澄清", True)
    res = api.get(base + "/events?day=2026-12-22&history=true&source=cls").json()
    assert [r["version"] for r in res["items"]] == [2, 1]
    assert res["items"][0]["kind"] == "澄清" and not res["items"][1]["active"]
    assert not Feed("cls", "https://test.invalid", now + timedelta(days=1), s).previous
    assert not Feed("cls", "https://other.invalid", now, s).previous
    with session_scope() as db:
        assert len(list(db.scalars(select(NewsEvent)))) == 3


def test_parallel_feed_failure_and_cache(api, monkeypatch):
    fetch = Mock(return_value=([sample], {"ok": True}))
    monkeypatch.setattr(news.jin10_news_service, "fetch_news_items", fetch)
    monkeypatch.setattr(
        news.cls_news_service,
        "fetch_news_items",
        Mock(side_effect=ValueError("failed")),
    )
    llm = Mock(return_value=("仅金十材料", {}, {}))
    monkeypatch.setattr(llm_service, "generate_text", llm)
    s = SimpleNamespace(
        llm_model="x",
        llm_base_url="https://test.invalid",
        llm_api_key="offline",
        cls_api_base_url="cls",
        jin10_api_base_url="jin",
    )
    token = scope.set(Budget(Options()))
    try:
        for i in range(2):
            text, meta = news.prefetch_analysis_context(
                now + timedelta(minutes=i), settings=s, emit=None
            )
            assert "仅金十材料" in text and meta["used_sources"] == ["jin10"]
        assert meta["sources"]["jin10"]["cached_count"] == 1
        assert fetch.call_args.kwargs["start_time"] < now
        assert llm.call_count == 1
    finally:
        scope.reset(token)


def test_budget_limits_are_per_task():
    a = Budget(Options(repeats=2))
    for _ in range(2):
        a.tool("mx_query_market", {"q": "foo"})
    with pytest.raises(BudgetExceeded):
        a.tool("mx_query_market", {"q": "foo"})
    b = Budget(Options(tokens=2048))
    send = Mock(return_value={"usage": {"total_tokens": 2049}})
    b.transport(send, payload={"messages": []}, timeout_seconds=60)
    with pytest.raises(BudgetExceeded):
        b.check()
    assert b.report()["tokens"] == 2049


@pytest.mark.parametrize(
    "verdict", ["PASS", "BLOCK", "RECHECK", "WRONG_VERSION", "BAD_JSON"]
)
def test_team_through_automation_and_shadow(api, monkeypatch, verdict):
    opts = api.get(base).json()["options"]
    assert not opts["collaborate"]
    assert api.put(base + "/options", json={**opts, "max_orders": 0}).status_code == 422
    assert (
        api.put(base + "/options", json={**opts, "collaborate": True}).status_code
        == 200
    )
    with session_scope() as db:
        cfg = aniu_service.get_or_create_settings(db)
        cfg.llm_api_key = "offline"
        cfg.llm_base_url = "https://test.invalid"
        cfg.mx_api_key = "mx-test"
        cfg.llm_thinking_enabled = True
        cfg.llm_reasoning_effort = "max"
    monkeypatch.setattr(
        aniu_service, "_prefetch_analysis_context", lambda **k: (None, None)
    )
    monkeypatch.setattr(
        "app.services.trade_intent_service.trade_intent_service.reconcile_all_open_intents",
        lambda *_: {},
    )
    writes = []

    def mx(*, tool_name, **kwargs):
        if tool_name == "mx_moni_trade":
            writes.append(tool_name)
            return dict(
                ok=True,
                tool_name=tool_name,
                executed_action=dict(**kwargs["arguments"], status="submitted"),
                result={"order_id": "x"},
            )
        value = {
            "mx_get_positions": {
                "data": {
                    "posList": [
                        {
                            "stockCode": "300059",
                            "count": 100,
                            "availCount": 0,
                            "marketValue": 2500,
                            "price": 25,
                        }
                    ]
                }
            },
            "mx_get_balance": {"data": {"totalAsset": 10000}},
            "mx_get_orders": {"data": {"orders": []}},
            "mx_get_self_selects": {"codes": ["300059"]},
            "mx_query_market": {"result": "fixture 行情 300059"},
        }[tool_name]
        return dict(ok=True, result=value)

    monkeypatch.setattr(mx_skill_service, "execute_tool", mx)
    roles = []

    def generate(**kwargs):
        key = role.get()
        roles.append(key)
        frozen = json.loads(kwargs["messages"][0]["content"])["snapshot"]
        assert "tools_override" not in kwargs
        reply = dict(summary="模拟分析", risks=["可能过期"], evidence=["market"])
        if key == "review":
            assert frozen["plans"][0]["symbol"] == "300059"
            if verdict == "BAD_JSON":
                return "?", {}, {}
            reply.update(plan_id=frozen["plan_id"], verdict=verdict)
            if verdict == "WRONG_VERSION":
                reply.update(plan_id="x-v0", verdict="PASS")
        if key == "shadow":
            assert (
                "plans" not in frozen
                and "tools" not in frozen
                and "answer" not in frozen
            )
        return json.dumps(reply, ensure_ascii=False), {}, {}

    monkeypatch.setattr(llm_service, "generate_text", generate)

    def main(*, app_settings, tool_executor, messages, **kwargs):
        assert (
            app_settings.llm_thinking_enabled
            and app_settings.llm_reasoning_effort == "max"
        )
        assert "独立研究意见" in str(messages)
        args = dict(symbol="300059", action="BUY", quantity=100, price_type="MARKET")
        plan = tool_executor("mx_moni_trade", args, "plan")
        assert not writes
        return _fake_run_result(
            "本轮计划买入300059共100股",
            [
                *_required_read_tool_calls("trade"),
                _memory_read_call("300059"),
                dict(name="mx_moni_trade", arguments=args, result=plan, id="plan"),
            ],
        )

    monkeypatch.setattr(llm_service, "run_agent_with_messages", main)
    run = aniu_service.execute_run(trigger_source="manual", manual_run_type="trade")
    assert sorted(roles) == ["holdings", "market", "review", "stocks"]
    assert len(writes) == int(verdict == "PASS")
    res = api.get(base + f"/runs/{run.id}").json()
    assert res["snapshot"]["portfolio"]["top3"] == 0.25
    assert bool(res.get("blocked")) == (verdict != "PASS")
    assert res["execution"]["overall_status"] == (
        "SUBMITTED" if verdict == "PASS" else "NOT_CALLED"
    )
    assert not api.get(base + "/live").json()
    assert api.get(base).json()["runs"][0]["run_id"] == run.id
    out = api.post(base + f"/runs/{run.id}/shadow", json={"strategy": "换一个证据假设"})
    assert out.status_code == 200 and roles[-1] == "shadow"
    assert len(writes) == int(verdict == "PASS")
    assert (
        api.get(base + f"/runs/{run.id}").json()["shadows"][0]["result"]["summary"]
        == "模拟分析"
    )


def test_expiry_between_writes_and_after_restart(api, monkeypatch):
    from time import monotonic

    from app.db.models import ResearchRecord, StrategyRun, StrategyRunAction
    from app.services.execution_runner_service import execution_runner_service as runner

    with session_scope() as db:
        r = StrategyRun()
        db.add(r)
        db.flush()
        rid = r.id
        db.add(
            ResearchRecord(
                run_id=rid,
                model="offline",
                profile="one",
                payload={
                    "options": {"collaborate": True},
                    "plan_id": "v2",
                    "review": {"verdict": "PASS", "plan_id": "v2"},
                    "expires_at": 1,
                },
            )
        )
    runner.replace_plan(
        run_id=rid,
        planned_actions=[
            dict(
                sequence_no=i,
                tool_name="mx_moni_trade",
                action_type="BUY",
                arguments={"symbol": str(i)},
            )
            for i in (1, 2)
        ],
    )
    budget = Budget(Options(collaborate=True))
    budget.snapshot_start = monotonic()

    def first(**kwargs):
        budget.snapshot_start -= 310
        return dict(
            ok=True, executed_action=dict(symbol="300059", action="BUY", quantity=100)
        )

    mx = Mock(side_effect=first)
    monkeypatch.setattr(mx_skill_service, "execute_tool", mx)
    token = scope.set(budget)
    try:
        summary = runner.execute_plan(run_id=rid, client=None, app_settings=None)
    finally:
        scope.reset(token)
    assert summary.action_status_counts == {"completed": 1, "failed_terminal": 1}
    assert "有效期" in summary.error_message
    with session_scope() as db:
        action_id = db.scalar(
            select(StrategyRunAction.id).where(
                StrategyRunAction.run_id == rid, StrategyRunAction.sequence_no == 2
            )
        )
    with pytest.raises(RuntimeError, match="过期"):
        runner.retry_action(action_id)
    assert mx.call_count == 1


def test_separate_cancel_orders_for_one_stock():
    from app.services.runs.actions import extract_planned_actions

    rows = [
        dict(
            name="mx_cancel_order",
            result=dict(
                ok=True,
                planned_action=dict(action="CANCEL", symbol="300059", order_id=oid),
            ),
        )
        for oid in ("1", "1", "2")
    ]
    assert [p["order_id"] for p in extract_planned_actions(rows)] == ["1", "2"]


def test_withdrawn_jin10_evidence_is_retired(api):
    s = SimpleNamespace(llm_model="x")
    f = Feed("jin10", "one", now, s)
    f.ingest([sample], {})
    f.checkpoint("不可继续引用的摘要", True)
    f = Feed("jin10", "one", now + timedelta(minutes=1), s)
    rows = f.ingest([sample, dict(source_id="1", withdrawn="true", title="撤回")], {})
    assert len(rows) == 1 and "撤回" in rows[0]["title"] and not f.previous
    f.checkpoint("撤回", True)
    assert not Feed("jin10", "one", now + timedelta(minutes=2), s).ingest([sample], {})
    res = api.get(base + "/events?day=2026-12-22&history=true").json()
    assert [r["kind"] for r in res["items"]] == ["撤回", "公告"]
    assert not res["items"][-1]["active"]


def test_reconcile_partial_fill_and_cancel_in_same_journal(api, monkeypatch):
    from test_trade_intent_wiring import _execute_trade, _FakeTradeClient

    from app.db.models import ResearchRecord, StrategyRun
    from app.services import account_projection as account
    from app.services.trade_intent_service import trade_intent_service as intents
    from skills.mx_core import execution

    monkeypatch.setattr(execution, "is_market_open", lambda: True)
    monkeypatch.setattr(execution, "preflight_trade", lambda **k: None)
    monkeypatch.setattr(execution, "preflight_cancel", lambda **k: None)
    with session_scope() as db:
        r = StrategyRun(run_type="trade")
        db.add(r)
        db.flush()
        rid = r.id
        db.add(ResearchRecord(run_id=rid, model="offline", profile="one", payload={}))
    broker = _FakeTradeClient()

    def read():
        return api.get(base + f"/runs/{rid}").json()["intents"]

    assert _execute_trade(broker, rid)["ok"]
    assert read()[0]["status"] == "submitted"
    row = dict(
        stockCode="600000",
        orderID="ORD-1001",
        orderDrt="1",
        orderCount=100,
        dealCount=40,
        orderStatus="3",
    )
    broker._orders_rows = [row]
    intents.reconcile_all_open_intents(broker)
    assert read()[0]["status"] == "partially_filled"
    assert not _execute_trade(broker, rid)["ok"]
    broker._orders_rows = []
    intents.reconcile_all_open_intents(broker)
    assert read()[0]["status"] == "partially_filled"
    broker._orders_rows = [row]
    result = execution.mx_execution_service.execute_tool(
        client=broker,
        app_settings=None,
        tool_name="mx_moni_cancel",
        arguments={"cancel_type": "order", "order_id": "ORD-1001"},
        run_id=rid,
    )
    assert result["ok"]
    row.update(orderStatus="7")
    intents.reconcile_all_open_intents(broker)
    assert [(x["status"], x["order_id"]) for x in read()] == [
        ("canceled_partial", "ORD-1001"),
        ("verified", "ORD-1001"),
    ]
    overview = account.build_orders_overview(broker.get_orders())[0]
    assert (
        overview["status_text"] == "部分成交后撤单"
        and overview["order_id"] == "ORD-1001"
    )
    assert len(broker.trade_calls) == len(broker.cancel_calls) == 1


def test_unmatched_and_unpriced_fills_excluded_from_research():
    from app.services.research.analysis import portfolio

    buy = dict(
        stockCode="600000",
        orderTime=1700000000,
        orderDrt="1",
        orderCount=100,
        dealCount=100,
        dealPrice=20,
        orderStatus="4",
        orderID="a",
    )
    sell = dict(buy, orderDrt="2", orderID="b", orderTime=1700100000, dealPrice=21)

    def sample(rows):
        return portfolio(
            {
                "mx_get_orders": {"data": {"rows": rows}},
                "mx_get_positions": {"data": {"posList": []}},
            }
        )

    good = sample([sell, buy])
    assert good["stats"]["gross"] == 100 and good["stats"]["win_rate"] == 1
    for items in [
        [buy, buy, sell],
        [dict(buy, dealPrice=None, orderPrice=19), sell],
        [dict(buy, orderDrt="xx"), sell],
        [buy, dict(sell, dealCount=200, orderCount=200)],
    ]:
        data = sample(items)
        assert data["stats"]["count"] == 0 and data["excluded"] == ["600000"]


def test_report_distinguishes_unresolved_cancel_targets():
    from app.services.execution_runner_service import execution_runner_service
    from app.services.runs.reports import build_execution_report_payload

    a, b = [
        dict(action="CANCEL", order_id=oid, stock_code="600000", symbol="600000")
        for oid in ("a", "b")
    ]
    executed = execution_runner_service._normalize_executed_action(
        dict(executed_action=a)
    )
    report = build_execution_report_payload(
        decision={},
        executed_actions=[executed],
        blocked_write_drafts=[],
        execution_summary={},
        planned_actions=[a, b],
    )
    assert report["cancels"][0]["order_id"] == "a"
    assert [r["symbol"] for r in report["unresolved_actions"]] == ["b"]
