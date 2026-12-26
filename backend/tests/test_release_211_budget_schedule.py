from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from sqlalchemy import select
from app.db.database import session_scope
from app.db.models import StrategyRun, StrategySchedule
from app.services.aniu_service import aniu_service
from app.services.llm_service import llm_service
from app.services.research.budget import Budget, BudgetExceeded, Options
from app.services.service_values import SHANGHAI_TZ


def test_main_context_discards_whole_old_turn_without_truncating_current(monkeypatch):
    monkeypatch.setattr(llm_service, "build_request_payload_from_messages", lambda app_settings, messages:
        {"messages":[{"role":"system","content":"固定核心规则"},*messages],"tools":[{"name":"必需工具"}]})
    old = [SimpleNamespace(role="user", run_id=1, source="automation_run", content="旧行情"*10000, meta_payload={}),
           SimpleNamespace(role="assistant", run_id=1, source="automation_run", content="旧结论", meta_payload={})]
    latest = SimpleNamespace(role="user",run_id=2,source="automation_run",content="本轮完整策略与任务规则",meta_payload={})
    settings = SimpleNamespace(automation_target_prompt_tokens=2048, automation_context_window_tokens=4096)
    msgs, estimate = aniu_service._fit_automation_prompt(session=SimpleNamespace(archived_summary="旧归档"*10000),
        settings=settings,records=old+[latest],memories=[])
    assert msgs[-1]["content"] == latest.content and "旧结论" not in str(msgs)
    assert "上下文预算" in str(msgs) and estimate <= 1792
    latest.content = "不能截断本轮规则"*1000
    with pytest.raises(BudgetExceeded, match="完整任务"):
        aniu_service._fit_automation_prompt(session=SimpleNamespace(archived_summary=None),settings=settings,records=[latest],memories=[])


def test_transport_late_response_cannot_be_used_and_cost_is_recorded(monkeypatch):
    import app.services.research.budget as module
    t = [0.0]
    monkeypatch.setattr(module,"monotonic",lambda:t[0])
    budget=Budget(Options(seconds=30))
    budget.limit_seconds(5)
    def send(**kw):
        assert kw["timeout_seconds"] <= 5
        t[0] = 6
        return {"usage":{"total_tokens":20}}
    with pytest.raises(BudgetExceeded,match="时间预算"):
        budget.transport(send,payload={"messages":[]},timeout_seconds=60)
    assert budget.report()["tokens"] == 20
    budget=Budget(Options()); budget.prompt_limit=10
    send=Mock()
    with pytest.raises(BudgetExceeded,match="目标上下文"):
        budget.transport(send,payload={"messages":[{"role":"user","content":"中文"*30}]},timeout_seconds=10)
    send.assert_not_called()


def test_scheduler_skips_expired_older_slot_and_legacy_retry(api, monkeypatch):
    from app.services import aniu_service as module
    now = datetime(2026, 12, 24, 10, 30, 5, tzinfo=SHANGHAI_TZ)
    utc=now.astimezone(timezone.utc)
    monkeypatch.setattr(module,"now_shanghai",lambda:now)
    monkeypatch.setattr(module.trading_calendar_service,"is_trading_day",lambda _:True)
    with session_scope() as db:
        old=StrategySchedule(name="old",run_type="analysis",cron_expression="15 10 * * 1-5",enabled=True,
            timeout_seconds=1800,next_run_at=utc-timedelta(minutes=15))
        new=StrategySchedule(name="new",run_type="analysis",cron_expression="30 10 * * 1-5",enabled=True,
            timeout_seconds=1800,next_run_at=utc-timedelta(seconds=5))
        legacy=StrategySchedule(name="legacy",run_type="analysis",cron_expression="45 9 * * 1-5",enabled=True,
            timeout_seconds=1800,next_run_at=utc+timedelta(days=1),retry_after_at=utc-timedelta(minutes=5),retry_count=1)
        db.add_all([old,new,legacy]);db.flush();ids=[x.id for x in (old,new,legacy)]
    called=[]
    monkeypatch.setattr(aniu_service,"execute_run",lambda trigger_source,schedule_id:called.append(schedule_id))
    monkeypatch.setattr(aniu_service,"_safe_compute_next_run_at",lambda schedule,from_time:utc+timedelta(days=1))
    aniu_service.process_due_schedule()
    assert called==[ids[1]]
    with session_scope() as db:
        rows=list(db.scalars(select(StrategyRun).where(StrategyRun.schedule_id.in_([ids[0],ids[2]]))).all())
        assert len(rows)==2 and all("已跳过" in r.error_message and r.executed_trade_count==0 for r in rows)
        assert db.get(StrategySchedule,ids[2]).retry_after_at is None


def test_idle_reconcile_is_read_only_and_yields_to_due_slot(api, monkeypatch):
    from app.services import aniu_service as module
    from app.db.models import TradeIntent
    from app.services.trade_intent_service import trade_intent_service
    now=datetime.now(timezone.utc)
    monkeypatch.setattr(module,"now_utc",lambda:now)
    with session_scope() as db:
        settings=aniu_service.get_or_create_settings(db); settings.mx_api_key="synthetic"
        schedule=StrategySchedule(name="next",run_type="trade",cron_expression="30 10 * * 1-5",enabled=True,next_run_at=now+timedelta(minutes=10))
        db.add(schedule);db.flush();sid=schedule.id
        db.add(TradeIntent(signal_date="2026-12-24",symbol="600001",side="BUY",quantity=100,intent_key="synthetic-unknown",status="unknown"))
    fake=Mock();factory=Mock(return_value=fake)
    monkeypatch.setattr(module,"MXClient",factory)
    read=Mock(return_value={"unknown":1})
    monkeypatch.setattr(trade_intent_service,"reconcile_all_open_intents",read)
    assert aniu_service.reconcile_idle_intents()=={"unknown":1}
    read.assert_called_once_with(fake);fake.close.assert_called_once()
    with session_scope() as db:
        db.get(StrategySchedule,sid).next_run_at=now+timedelta(seconds=30)
    assert aniu_service.reconcile_idle_intents()=={}
    assert factory.call_count==1
