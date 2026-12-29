"""Regression tests for the dispatch boundary, evidence and optional L3 controls."""

from datetime import datetime, timedelta, timezone
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock, patch

import httpx
import pytest
from sqlalchemy import select

from app.db.database import session_scope
from app.db.models import (
    ResearchRecord,
    ShadowRecord,
    StrategyRun,
    StrategyRunAction,
    StrategySchedule,
    TradeIntent,
)
from app.services.aniu_service import aniu_service
from app.services.execution_runner_service import execution_runner_service as runner
from app.services.research import team
from app.services.research.budget import Budget, Options, scope
from app.services.research.news_preparation import NewsPreparationService
from app.services.runs import news_context, reports
from app.services.service_values import SHANGHAI_TZ
from skills.mx_core.client import MXClient, WriteNotSent
from test_trade_intent_wiring import _FakeTradeClient


def _plan():
    with session_scope() as db:
        run = StrategyRun(status="running", run_type="trade", trigger_source="schedule")
        db.add(run)
        db.flush()
        rid = run.id
    action = dict(symbol="600000", action="BUY", quantity=100, price_type="MARKET")
    runner.replace_plan(
        run_id=rid,
        planned_actions=[
            dict(
                action_type="BUY",
                sequence_no=1,
                tool_name="mx_moni_trade",
                arguments=action,
                planned_action=action,
            )
        ],
    )
    return rid


@pytest.mark.parametrize("stop", ["deadline", "cancel", "revision"])
def test_last_dispatch_after_intent(api, monkeypatch, stop):
    from app.services.trade_intent_service import trade_intent_service

    monkeypatch.setattr("skills.mx_core.execution.is_market_open", lambda: True)
    client = _FakeTradeClient()
    event = Event()
    budget = Budget(Options())
    rid = _plan()
    register = trade_intent_service.check_and_register_trade_intent

    def after_registration(**kwargs):
        intent = register(**kwargs)
        if stop == "deadline":
            budget.limit_seconds(0)
        elif stop == "cancel":
            event.set()
        else:
            budget.snapshot_validator = lambda: False
        return intent

    monkeypatch.setattr(
        trade_intent_service, "check_and_register_trade_intent", after_registration
    )
    token = scope.set(budget)
    try:
        result = runner.execute_plan(
            run_id=rid, client=client, app_settings=None, cancel_event=event
        )
    finally:
        scope.reset(token)
    assert not client.trade_calls
    assert not result.unresolved_count and result.blocked[0]["write_attempts"] == 0
    with session_scope() as db:
        intent = db.scalar(select(TradeIntent).where(TradeIntent.run_id == rid))
        assert intent.status == "failed" and "未发送" in intent.note
        action = db.scalar(
            select(StrategyRunAction).where(StrategyRunAction.run_id == rid)
        )
        assert action.phase == "blocked_not_sent"
        aid = action.id
    with pytest.raises(RuntimeError, match="禁止补发"):
        runner.retry_action(aid)


def test_timeout_after_dispatch_is_not_unsent(api, monkeypatch):
    monkeypatch.setattr("skills.mx_core.execution.is_market_open", lambda: True)
    client = _FakeTradeClient(
        trade_error=httpx.ReadTimeout("synthetic response timeout")
    )
    rid = _plan()
    outcome = runner.execute_plan(run_id=rid, client=client, app_settings=None)
    assert outcome.unresolved_count == 1 and not outcome.blocked
    with session_scope() as db:
        assert (
            db.scalar(select(TradeIntent.status).where(TradeIntent.run_id == rid))
            == "unknown"
        )
        aid = db.scalar(
            select(StrategyRunAction.id).where(StrategyRunAction.run_id == rid)
        )
    with pytest.raises(RuntimeError, match="对账"):
        runner.retry_action(aid)
    assert len(client.trade_calls) == 1


def test_http_boundary_rechecks_after_validation_and_bounds_timeout(monkeypatch):
    from contextlib import nullcontext

    invocation = Mock()
    monkeypatch.setattr(
        "app.services.tool_invocation_log_service.instrument_invocation",
        lambda *args: nullcontext(invocation),
    )
    clock = [0]
    client = MXClient.__new__(MXClient)
    client.base_url = "https://test.invalid"
    client._client = Mock()
    client._client.post.return_value = httpx.Response(
        200, json={"code": 200}, request=httpx.Request("POST", "https://test.invalid")
    )
    with patch("app.services.research.budget.monotonic", side_effect=lambda: clock[0]):
        budget = Budget(Options(seconds=30))
        token = scope.set(budget)
        try:
            clock[0] = 29
            client.manage_self_select("合成请求")
            assert client._client.post.call_args.kwargs["timeout"] == 1

            def slow_check():
                clock[0] = 30
                return True

            budget.snapshot_validator = slow_check
            with pytest.raises(WriteNotSent):
                client.manage_self_select("合成请求")
            assert client._client.post.call_count == 1
        finally:
            scope.reset(token)


def test_phase_and_exact_boundary():
    with patch.object(team, "datetime", wraps=datetime) as wall:
        now = datetime(2026, 12, 25, 10, 0, tzinfo=SHANGHAI_TZ)
        wall.now.return_value = now
        for age in (-1, 299, 300, 301):
            issue = team.market_expiry((now - timedelta(seconds=age)).isoformat(), 300)
            assert bool(issue) == (age != 299)
        for hour, minute in ((9, 15), (9, 30), (11, 30), (13, 0), (15, 0), (0, 0)):
            boundary = now.replace(hour=hour, minute=minute)
            wall.now.return_value = boundary
            assert team.market_expiry(
                (boundary - timedelta(seconds=1)).isoformat(), 300
            )


def test_watch_identity_on_return_from_review():
    obj = team.Team(1, SimpleNamespace(), Mock(), None)
    obj.data["plans"] = [{"symbol": "600000"}]
    obj.snapshot["overview"] = dict(
        quotes=[{"symbol": "600000"}], missing=[], issues=[], complete=True
    )
    obj.read = Mock(return_value={"total": 1, "codes": ["600001"]})
    decision = dict(data_validation_passed=True, plan_revisions=[{}])
    obj.recheck_watch(None, decision)
    assert not decision["data_validation_passed"] and "清单" in decision["review_block"]


def test_noop_is_only_counted_once():
    record = {
        "action": "MANAGE_SELF_SELECT",
        "verified": True,
        "noop": True,
        "query": "合成目标",
    }
    text = reports.build_backend_execution_report(
        decision={},
        executed_actions=[record],
        blocked_write_drafts=[],
        execution_summary={},
    )
    assert text.count("合成目标") == 1 and "NOOP" in text


def test_bad_position_evidence_never_proves_empty():
    row = {"secCode": "600000", "count": 1}
    for rows in ([{}], [row, row], [dict(row, count=-1)], [dict(row, count="unknown")]):
        assert not team.positions_complete({"data": {"posList": rows}})
    assert not team.positions_complete({"data": {"posList": [], "hasMore": True}})
    assert team.positions_complete({"data": {"posList": [row], "posCount": "1"}})


def test_checkpoint_never_references_a_revision_or_another_day():
    at = datetime(2026, 12, 25, 10, tzinfo=SHANGHAI_TZ)
    tail = "合成" * 3000
    for revision, delta in (("b", 0), ("a", 1)):
        turns = []
        for i, text in enumerate(("旧内容" + tail, tail)):
            meta = dict(
                analysis_text=text,
                diagnosis_version=str(i) * 64,
                feed_revision=(revision if i else "a") * 64,
                analysis_meta=dict(status="cached" if i else "ok"),
            )
            block = news_context.describe(
                "cls", text, meta, at + timedelta(days=delta * i)
            )
            turns.append(({"role": "user", "content": text}, [dict(block, start=0)]))
        news_context.NewsContext().compact(turns)
        assert turns[0][0]["content"] == "旧内容" + tail


def test_warm_and_near_slot_are_distinct_without_shifting_task(api):
    now = datetime(2026, 12, 25, 2, 0, tzinfo=timezone.utc)
    due = now + timedelta(seconds=150)
    with session_scope() as db:
        cfg = aniu_service.get_or_create_settings(db)
        cfg.jin10_api_base_url = "https://test.invalid"
        row = StrategySchedule(
            name="demo",
            enabled=True,
            run_type="trade",
            next_run_at=due,
            cron_expression="0 10 * * 1-5",
            timeout_seconds=1800,
        )
        db.add(row)
        db.flush()
        sid = row.id
    worker = NewsPreparationService()
    first, _, _ = worker._select_slot(now)
    assert first[1].endswith(":warm")
    worker.attempted[first] = now.timestamp()
    assert worker._select_slot(now) is None
    second, _, _ = worker._select_slot(due - timedelta(seconds=8))
    assert second[1].endswith(":slot")
    with session_scope() as db:
        assert (
            db.get(StrategySchedule, sid).next_run_at.replace(tzinfo=timezone.utc)
            == due
        )


def test_memory_comparison_same_frozen_inputs_and_no_writes(api, monkeypatch):
    assert api.get("/health").json()["version"] == "2.1.10"
    with session_scope() as db:
        cfg = aniu_service.get_or_create_settings(db)
        cfg.llm_api_key, cfg.llm_base_url = "offline", "https://test.invalid"
        run = StrategyRun(status="completed", run_type="trade")
        db.add(run)
        db.flush()
        rid = run.id
        snapshot = {
            "as_of": "2026-12-25T10:00:00+08:00",
            "watch": ["600000"],
            "memory": [
                {"id": 1, "trust_level": "L2"},
                {"id": 2},
                {"id": 3, "trust_level": "L4"},
            ],
            "intraday_minutes": {"forming": 1},
            "tools": [{"later": True}],
        }
        db.add(
            ResearchRecord(
                run_id=rid,
                model="test",
                profile="v1",
                payload=dict(snapshot=snapshot, options={"collaborate": True}),
            )
        )
    observed = []

    def fake_opinion(role, data, *_args, **kw):
        assert role == "shadow"
        observed.append((data, kw))
        return dict(
            summary="test",
            risks=[],
            evidence=["watch"],
            ideas=[
                dict(
                    symbol="600000",
                    stance="观察" if len(data["memory"]) == 2 else "保留",
                )
            ],
        )

    monkeypatch.setattr("app.api.research.opinion", fake_opinion)
    response = api.post(
        f"/api/aniu/research/runs/{rid}/shadow",
        json=dict(strategy="合成对照", compare_memory=True),
    )
    assert response.status_code == 200
    comparison = response.json()["result"]["memory_comparison"]
    assert comparison["unverified"] == 1 and len(comparison["changes"]) == 1
    assert len(observed) == 2 and observed[0][1] == observed[1][1]
    left, right = (item[0] for item in observed)
    assert len(left["memory"]) == 2 and len(right["memory"]) == 1
    assert set(left) == {"memory", "watch", "as_of"}
    assert dict(left, memory=right["memory"]) == right
    with session_scope() as db:
        assert len(db.scalars(select(ShadowRecord)).all()) == 1
        assert db.scalar(select(TradeIntent.id)) is None
