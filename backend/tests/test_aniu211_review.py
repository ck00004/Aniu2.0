"""Aniu 2.1.1 独立验收，基线 27575273。合成数据、临时库和模拟客户端。

在 git archive 解出的 backend 中运行，详见下方命令。请勿接入账户或生产库。
PYTHONPATH=.:tests python -m pytest -q --disable-socket --allow-unix-socket /path/to/test_aniu211_review.py

断言描述验收目标。失败用于定位缺口，不能据此推断生产环境发生过写入。
"""
import json
from datetime import datetime, timedelta
from types import SimpleNamespace as NS
from unittest.mock import Mock, patch

import pytest

from app.core.config import get_settings
from app.db.database import init_db, session_scope
from app.db.models import StrategyRun
from app.services.daily_report_service import _run_section
from app.services.execution_reconcile_service import execution_reconcile_service
from app.services.execution_runner_service import execution_runner_service
from app.services.research import team, journal, market_feed
from app.services.memory_service import memory_service
from app.services.research.budget import Budget, BudgetExceeded, Options, scope
from app.services.research.news_preparation import NewsPreparationService, profile
from app.services.runs import actions, news, news_context, reports, revisions
from app.services.service_values import SHANGHAI_TZ
from skills.mx_core import execution as mx
from test_tool_audit_fixes import _SelfSelectClient, _use_temp_db, _reset_db_state
from test_trade_intent_wiring import _FakeTradeClient

AT = datetime(2026, 12, 25, 10, 0, tzinfo=SHANGHAI_TZ)
SYMBOL = "600519"


@pytest.fixture(autouse=True)
def isolated_db(monkeypatch, tmp_path):
    _use_temp_db(monkeypatch, tmp_path)
    try:
        if get_settings().sqlite_db_path.resolve() != (tmp_path / "test.db").resolve():
            raise RuntimeError("未能隔离 SQLite")
        init_db()
        yield
    finally:
        _reset_db_state()


def call(name, args, action):
    return dict(id="synthetic", name=name, arguments=args,
                result=dict(ok=True, planned_action=dict(args, action=action)))


def simulate(kind, *, already=False, delay=0, expired=False, blocked=False):
    """保留执行器、预检、意图登记、结果归并，只替换外部服务、开市状态和时钟。"""
    clock = [0.0]
    writes = []

    class Watch(_SelfSelectClient):
        def get_self_selects(self):
            clock[0] = max(clock[0], delay)
            return super().get_self_selects()

        def manage_self_select(self, query):
            writes.append(("watch", clock[0]))
            return super().manage_self_select(query)

    class Broker(_FakeTradeClient):
        def get_orders(self, **kw):
            clock[0] = max(clock[0], delay)
            return super().get_orders(**kw)

        def get_balance(self):
            return {"data": {"availBalance": 100000}}

        def trade(self, **kw):
            writes.append(("buy", clock[0]))
            return super().trade(**kw)

        def cancel_order(self, **kw):
            writes.append(("cancel", clock[0]))
            return super().cancel_order(**kw)

    if kind == "watch":
        client = Watch(rows=[dict(stockCode=SYMBOL, stockName="样例")] if already else [])
        tool = call("mx_manage_self_select", dict(query=f"将{SYMBOL}加入自选股"), "MANAGE_SELF_SELECT")
    elif kind == "buy":
        client = Broker()
        tool = call("mx_moni_trade", dict(action="BUY", symbol=SYMBOL, quantity=100,
                                         price_type="LIMIT", price=10), "BUY")
    else:
        client = Broker(orders_rows=[dict(orderId="123456", stockCode=SYMBOL, orderDrt="1",
                                          orderCount=100, dealCount=0, orderStatus="2")])
        tool = call("mx_moni_cancel", dict(cancel_type="order", order_id="123456",
                                          stock_code=SYMBOL), "CANCEL")
    with session_scope() as db:
        run = StrategyRun(status="running", trigger_source="schedule",
                          run_type="analysis" if kind == "watch" else "trade")
        db.add(run)
        db.flush()
        rid = run.id
    decision = dict(data_validation_passed=not blocked, tool_calls=[tool])
    with patch.object(mx, "is_market_open", return_value=True), patch(
            "app.services.research.budget.monotonic", side_effect=lambda: clock[0]):
        token = scope.set(Budget(Options(seconds=30)))
        try:
            if expired:
                clock[0] = 31.0
            result = actions.execute_decision(
                decision=decision, run_id=rid, settings=None, client=client,
                runner=execution_runner_service, reconciler=execution_reconcile_service,
                check_aborted=lambda: None, cancel_event=None, emit=lambda *a, **kw: None)
        finally:
            scope.reset(token)
    report = reports.build_execution_report_payload(
        decision=decision, executed_actions=result.executed, blocked_write_drafts=result.blocked,
        execution_summary=result.summary, planned_actions=result.planned)
    return writes, report, result


@pytest.mark.parametrize("kind", ["watch", "buy", "cancel"])
@pytest.mark.parametrize("delay", [1, 31])
def test_dispatch_deadline(kind, delay):
    writes, _, result = simulate(kind, delay=delay)
    assert writes == ([(kind, delay)] if delay < 30 else []), (writes, result.summary)


@pytest.mark.parametrize("already,expected", [(False, "VERIFIED"), (True, "NOOP")])
def test_report_preserves_verified_or_noop(already, expected):
    writes, report, result = simulate("watch", already=already)
    assert len(writes) == (0 if already else 1)
    raw = result.tool_calls[0]["result"]["executed_action"]
    assert raw.get("verified") and bool(raw.get("noop")) == already
    assert report["self_selects"][0]["status"] == expected, report["overall_status"]


@pytest.mark.parametrize("stop", ["validation", "runner"])
def test_proven_zero_attempts_is_not_unknown(stop):
    writes, report, _ = simulate("watch", expired=stop == "runner", blocked=stop == "validation")
    assert not writes
    assert not report["unresolved_actions"] and report["unresolved_count"] == 0
    assert report["blocked_not_sent"][0]["write_attempts"] == 0


@pytest.mark.parametrize("offset,age,allowed", [(0, 0, True), (0, 294, True), (0, 296, False), (0, 299, False), (5398, 0, False)])
def test_post_review_market_validation(offset, age, allowed):
    """复核用时 5 秒。最后一组从 11:29:58 跨到午休。"""
    now = [AT + timedelta(seconds=offset)]
    mono = [1000.0]
    settings = NS(run_type="analysis", prompt_templates={"agent_stocks_guidance": "test"},
                  research={"collaborate": True, "max_age": 300})
    decision = revisions.current_revision(dict(data_validation_passed=True, tool_calls=[
        dict(name="mx_get_self_selects", result={"ok": True, "result": {"total": 1, "codes": [SYMBOL]}}),
        call("mx_manage_self_select", dict(query="移除" + SYMBOL), "MANAGE_SELF_SELECT")]))

    def review(*a, **kw):
        now[0] += timedelta(seconds=5)
        mono[0] += 5
        return {"verdict": "PASS", "summary": "ok", "plan_id": "1-v1"}

    with patch.object(team, "datetime", wraps=datetime) as wall, patch.object(
            team, "monotonic", side_effect=lambda: mono[0]), patch(
            "app.services.research.budget.monotonic", side_effect=lambda: mono[0]), patch.object(
            team, "opinion", side_effect=review) as reviewer:
        wall.now.side_effect = lambda *args: now[0]
        t = team.Team(1, settings, lambda *a, **kw: None, None)
        t.snapshot["overview"] = dict(as_of=(now[0] - timedelta(seconds=age)).isoformat(),
                                      complete=True, quotes=[{"symbol": SYMBOL}], missing=[], issues=[])
        # 采集结束比首个报价晚 10 秒。有效期由原始行情决定。
        t.collected_at = t.budget.snapshot_start = mono[0] - max(0, age - 10)
        try:
            t.validate(decision)
            t.budget.before_execution()
            passed = bool(decision["data_validation_passed"] and not decision.get("review_block"))
        except BudgetExceeded:
            passed = False
        if allowed:
            reviewer.assert_called_once()
        assert passed == allowed, (now[0], age + 5, decision.get("review_block"))


@pytest.mark.parametrize("count,empty", [(0, True), (1, False)])
def test_empty_requires_consistent_position_count(count, empty):
    data = {"mx_get_positions": {"data": {"posCount": count, "posList": []}},
            "mx_get_orders": {"data": {"totalNum": 0, "orders": []}}}
    result = team.empty_holdings_opinion(team._safe_portfolio(data), data)
    assert ((result or {}).get("mode") == "verified_empty_account") == empty


def test_daily_report_keeps_backend_facts():
    footer = "系统执行结果（后端权威记录）"
    answer = "模型分析" * 2200 + "\n## " + footer + "\n计划已拦截，未发送写请求。"
    row = _run_section(dict(id=1, run_type="trade", status="completed", started_at=AT,
                            finished_at=AT, skill_payloads={}, error_message=None,
                            final_answer=answer), [])
    assert footer in row["final_answer"] or row.get("execution_report")


def news_setup(monkeypatch, *, partial=False, size=1000):
    settings = NS(jin10_api_base_url="https://jin.invalid" if partial else "",
                  cls_api_base_url="https://cls.invalid", llm_base_url="https://llm.invalid",
                  llm_api_key="synthetic", llm_model="sample", prompt_templates={})
    ok = ([dict(source_id="1", time="08:00:00", title="样例", content="合成事件")],
          dict(ok=True, has_more=False))
    for service in (news.jin10_news_service, news.cls_news_service):
        valid = service is news.jin10_news_service or not partial
        monkeypatch.setattr(service, "fetch_news_items",
                            Mock(return_value=ok if valid else ([], dict(ok=False, error="模拟失败"))))
    text = "".join(f"合成条目{i:04d}。" for i in range(1000))[:size]

    def synthetic_analysis(**kwargs):
        return (text, {"status": "ok"}) if kwargs["items"] else (None, {"status": "no_items"})

    monkeypatch.setattr(news, "analyze_news_source", synthetic_analysis)
    return settings, Options(parallel=False)


def test_partial_news_keeps_one_lane_for_read_only_analysis(monkeypatch):
    settings, opts = news_setup(monkeypatch, partial=True)
    worker = NewsPreparationService()
    worker.prepare((profile(settings, opts), "test-slot"), settings, opts, AT)
    context, meta = worker.consume(settings, opts, AT + timedelta(seconds=1))
    assert meta["background_snapshot_state"] != "ready"
    assert context and meta["used_sources"] == ["jin10"], meta["background_snapshot_state"]


@pytest.mark.parametrize("size", [1000, 7757])
def test_no_news_cache_reuses_verified_same_feed_text(monkeypatch, size):
    settings, opts = news_setup(monkeypatch, size=size)
    turns, diagnostics = [], []
    for seconds in (0, 30):
        token = scope.set(Budget(opts))
        try:
            text, meta = news.prefetch_analysis_context(
                AT + timedelta(seconds=seconds), settings=settings, emit=None)
        finally:
            scope.reset(token)
        lane = meta["sources"]["cls"]
        diagnostics.append(lane["analysis_text"])
        turns.append((dict(role="user", content=text), news_context.locate(text, text, meta)))
    assert lane["analysis_meta"]["status"] == "cached"
    assert diagnostics[0].endswith(diagnostics[1]) and len(diagnostics[1]) >= min(size, 6000)
    meter = news_context.NewsContext()
    meter.compact(turns)
    meter.observe([item[0] for item in turns])
    assert diagnostics[1] in turns[1][0]["content"]
    assert meter.report()["sources"]["cls"]["saved"] > 0, meter.report()


def test_research_json_escaping_and_omission_counts():
    idea = {"symbol": SYMBOL, "reason": '文本\n"中文"\\' * 24, "invalidate": "反例" * 40}
    role = {"summary": "样例" * 500, "evidence": ["portfolio"], "risks": ["警告" * 170] * 4,
            "ideas": [idea] * 20}
    raw = team.bounded_research_notes({"market": role, "stocks": role, "holdings": {"error": "不可用"}})
    out = json.loads(raw)
    assert len(raw) <= 7500 and out["holdings"]["degraded"]
    for lane in ("market", "stocks"):
        assert len(out[lane]["ideas"]) + out[lane]["omitted_ideas"] == 20
        assert all(item == idea for item in out[lane]["ideas"])


def test_weighted_closed_minute_evidence():
    ref = AT.replace(hour=13, minute=1, second=20)
    metric = dict(scope="closed_regular_session_minutes", as_of=ref.isoformat(), closed_minutes=121,
                  expected_minutes=121, volume_shares=12100, amount_yuan=121000, price=10)
    def accepted(**delta):
        return market_feed._verified_closed_vwap(
            dict(closed_session_vwap={**metric, **delta}, quarantined=0), ref, dict(low=9, high=11))
    assert accepted()["closed_minutes"] == 121
    assert not accepted(closed_minutes=122)
    assert not accepted(closed_minutes=120)
    assert not accepted(volume_shares=121)


def test_reviewed_memory_is_protected():
    with session_scope() as db:
        item = memory_service.create_memory(db, content="合成回放记录", trust_level="L2",
                                            review_evidence="离线复核")
        mid = item.id
    result = memory_service.write_for_agent(action="update", memory_id=mid, expected_version=1,
                                            content="不允许覆盖")
    assert not result["ok"]
    with session_scope() as db:
        memory_service.update_memory(db, memory_id=mid, expected_version=1,
                                     trust_level="L4", review_evidence="独立反例")
    assert not memory_service.search_for_agent(keywords=["合成回放记录"])["items"]


def test_memory_ranking_does_not_restore_invalidated_items():
    items = [dict(id=i, content="合成样例", trust_level=level)
             for i, level in enumerate(("L3", "L2", "L4"))]
    assert [r["trust_level"] for r in journal.rank_memory(items, [], AT)] == ["L2", "L3"]

