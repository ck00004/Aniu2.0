"""Clock-controlled replays with synthetic news and quotes. No broker, account or private prompts."""

import json
from datetime import datetime, timedelta, timezone
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from app.db.database import session_scope
from app.db.models import (
    StrategyRun,
    StrategyRunAction,
    SelfSelectIntent,
    ResearchRecord,
    StrategySchedule,
)
from app.services.aniu_service import aniu_service
from app.services.llm_service import llm_service, LLMStreamCancelled
from app.services.research.budget import BudgetExceeded, scope
from app.services.research.freshness import (
    EvidenceCycle,
    RenewDecision,
    phase_left,
    safe_to_discard,
    age_at,
)
from app.services.research.news_preparation import (
    NewsPreparationService,
    slot_key,
    missing_meta,
)
from app.services.research.team import Team
from app.services.runs import news, actions
from app.services.service_values import SHANGHAI_TZ
from scripts.audit_freshness_217 import inspect_run
from skills.mx_core.client import dispatch_timeout, WriteNotSent

NOW = datetime(2026, 12, 28, 10, 30, tzinfo=SHANGHAI_TZ)


def setup(now=NOW):
    cfg = SimpleNamespace(
        jin10_api_base_url="https://j.invalid",
        cls_api_base_url="https://c.invalid",
        run_type="trade",
        research={"seconds": 1800, "tokens": 5000000, "max_age": 300},
        schedule_id=23,
    )
    worker = NewsPreparationService()
    worker.current_lanes = lambda *a: {"jin10", "cls"}
    team = Team(1, cfg, Mock(), Event())
    key = slot_key(cfg, team.options, 23, now)
    clock = Mock(return_value=now)
    return team, worker, key, clock


def batch(key, at, pid=18):
    return (
        key[0],
        at,
        pid,
        "batch" + str(pid),
        dict(
            used_sources=["jin10", "cls"],
            sources={k: dict(feed_revision="v1") for k in ("jin10", "cls")},
        ),
        "ready",
        45,
    )


def market(team, stamp=NOW):
    team.snapshot["overview"] = dict(
        complete=True,
        as_of=stamp.isoformat(),
        issues=[],
        missing=[],
        quotes=[dict(symbol=f"{i:06}") for i in range(90)],
    )


def draft(code):
    return dict(
        id=code,
        name="mx_moni_trade",
        arguments={},
        result=dict(
            ok=True, planned_action=dict(action="BUY", symbol=code, quantity=100)
        ),
    )


def cycle_at(age=None):
    t, w, key, clock = setup()
    if age is None:
        return EvidenceCycle(t, w, None, None, None, clock)
    w.slots[key] = batch(key, NOW - timedelta(seconds=age))
    return EvidenceCycle(
        t, w, key, *w.consume(t.settings, t.options, NOW, key=key), clock
    )


@pytest.mark.parametrize("offset", [0, 55, 155])
def test_new_formal_slot_only(offset):
    t, w, key, clock = setup()
    warm = (key[0], key[1].replace(":slot", ":warm"))
    other = slot_key(t.settings, t.options, 24, NOW)
    old = slot_key(t.settings, t.options, 23, NOW - timedelta(minutes=10))
    for k in (warm, other, old):
        w.cache = w.slots[k] = batch(k, NOW, 12)
    c = EvidenceCycle(t, w, key, *w.consume(t.settings, t.options, NOW, key=key), clock)
    assert not c.text and c.meta["background_snapshot_state"] == "pending"
    clock.return_value = NOW + timedelta(seconds=offset)
    w.cache = w.slots[key] = batch(key, clock() - timedelta(seconds=65), 13)
    text, meta, _ = c.handover(None, "research")
    assert (
        text == "batch13"
        and meta["preparation_id"] == 13
        and set(meta["used_sources"]) == {"jin10", "cls"}
    )
    assert c.news_valid()


def test_profile_and_timezone():
    t, w, key, clock = setup()
    assert key == slot_key(t.settings, t.options, 23, NOW.astimezone(timezone.utc))
    assert key != slot_key(t.settings, t.options, 23, NOW + timedelta(seconds=1))
    w.slots[key] = batch(key, NOW)
    t.settings.cls_api_base_url = "https://other.invalid"
    assert w.consume(t.settings, t.options, NOW, key=key)[0] is None
    with pytest.raises(ValueError):
        slot_key(t.settings, t.options, 23, NOW.replace(tzinfo=None))


@pytest.mark.parametrize(
    "second,ok", [(299.999, True), (300, False), (301, False), (-1, False)]
)
def test_exact_age_boundary(second, ok):
    c = cycle_at(second)
    assert c.news_valid() is ok
    assert (c.window()["news"] > 0) is ok


def test_late_slot_wait_bounded_by_deadline():
    t, w, key, clock = setup()
    c = EvidenceCycle(t, w, key, None, missing_meta(t.settings, "pending"), clock)
    t.budget.limit_seconds(50)

    def arrive(k, seconds, budget):
        assert k == key and budget is t.budget and 0 < seconds <= 35
        w.slots[key] = batch(key, NOW)

    w.wait_slot = arrive
    assert c.handover(None, "")[0] == "batch18"


def test_pending_mid_loop_invalidates_original_turn():
    t, w, key, clock = setup()
    c = EvidenceCycle(t, w, key, None, missing_meta(t.settings, "pending"), clock)
    w.inflight = key
    w.collection.acquire()
    w.wait_slot = Mock()
    c.handover(None, "")
    w.collection.release()
    assert c.reason() is None
    w.slots[key] = batch(key, NOW)
    assert c.reason() == "batch_ready"


def test_restart_recovery_without_other_slots(monkeypatch):
    t, w, key, clock = setup()
    w.cache = batch(key, NOW, 11)

    def fetch(at, **kw):
        assert at == NOW and scope.get() is t.budget
        return "new", dict(
            sources={
                k: dict(
                    ok=True, analysis_meta=dict(status="cached"), feed_revision="v1"
                )
                for k in ("jin10", "cls")
            }
        )

    fetch = Mock(side_effect=fetch)
    monkeypatch.setattr(news, "prefetch_analysis_context", fetch)
    c = EvidenceCycle(t, w, key, None, missing_meta(t.settings, "pending"), clock)
    token = scope.set(t.budget)
    try:
        assert c.handover(None, "")[0] == "new"
        assert c.inline and c.news_valid()
        clock.return_value += timedelta(seconds=300)
        assert c.handover(None, "")[0] is None
        assert not c.news_valid()
        assert fetch.call_count == 1
    finally:
        scope.reset(token)


def test_newer_failure_invalidates_even_inline():
    c = cycle_at(7)
    c.meta.pop("preparation_id")
    c.worker.cache = (*batch(c.key, NOW, 27)[:5], "failed", 3)
    assert not c.news_valid()


def test_cancel_wait():
    t, w, key, clock = setup()
    w.inflight = key
    t.budget.cancel.set()
    with pytest.raises(LLMStreamCancelled):
        w.wait_slot(key, 90, t.budget)


@pytest.mark.parametrize(
    "rid,age,seconds",
    [
        (2922, 409, 274.166),
        (2923, 487, 303.933),
        (2925, 577, 303.148),
        (2926, 518, 329.041),
    ],
)
def test_slow_strategy_replay_and_one_renewal(rid, age, seconds):
    c = cycle_at()
    market(c.team)
    c.clock.return_value = NOW + timedelta(seconds=age - seconds)

    def refresh(client, meta):
        market(c.team, c.clock())
        return "live"

    c.team.live_frame = Mock(side_effect=refresh)
    assert c.handover(None, "old")[2] == "live"
    c.budget.context.rounds.append(dict(elapsed_ms=35000))
    c.clock.return_value += timedelta(seconds=seconds)
    d = dict(tool_calls=[draft("000001")])
    why = c.reason(d)
    assert why == ("market_short" if seconds < 300 else "market_expired")
    old_deadline = c.budget.deadline
    c.budget.tool("mx_get_balance", {})
    c.retire(why, d, {}, {}, rid)
    c.handover(None, "")
    assert c.team.live_frame.call_count == 2 and c.budget.deadline == old_deadline
    assert c.budget.calls == 1 and c.options.tokens == 5000000
    assert c.window()["market"] == 300
    c.clock.return_value += timedelta(seconds=300)
    assert not c.reason()
    latest = c.number(dict(tool_calls=[draft("000002")], data_validation_passed=True))
    c.team.data["plans"] = actions.extract_planned_actions(latest["tool_calls"])
    assert [p["symbol"] for p in c.team.data["plans"]] == ["000002"]
    assert latest["plan_revisions"][0]["status"] == "superseded"
    c.finish(latest)
    assert latest["review_block"] and not c.audit["eligible"]
    assert latest["plan_revisions"][-1]["status"] == "blocked"


def test_llm_loop_unwinds_before_old_tool_results_are_sent(monkeypatch):
    c = cycle_at()
    c.handover(None, "")
    market(c.team, NOW - timedelta(seconds=299))
    c.budget.prompt_limit = 10000
    tool = dict(
        id="one", type="function", function=dict(name="mx_get_balance", arguments="{}")
    )
    send = Mock(
        return_value={
            "choices": [dict(message=dict(role="assistant", tool_calls=[tool]))]
        }
    )
    monkeypatch.setattr(llm_service, "_call_llm_stream", send)
    token = scope.set(c.budget)
    try:
        with pytest.raises(RenewDecision) as exc:
            llm_service._agent_loop(
                model="test",
                base_url="https://test.invalid",
                api_key="dummy",
                initial_messages=[dict(role="user", content="test")],
                run_type="trade",
                timeout_seconds=20,
                tool_executor=lambda *a: {"ok": True},
                tools_override=[],
            )
        assert (
            send.call_count == 1
            and len(exc.value.responses) == 1
            and c.budget.context.audit[0]["name"] == "mx_get_balance"
        )
    finally:
        scope.reset(token)


@pytest.mark.parametrize(
    "call",
    [
        dict(name="memory_write"),
        dict(name="unknown"),
        dict(name="mx_moni_trade", result={"executed_action": {}}),
        dict(name="mx_manage_self_select", result={"ok": True}),
    ],
)
def test_never_repeat_mutations(call):
    c = cycle_at()
    c.running = True
    market(c.team, NOW - timedelta(seconds=301))
    assert safe_to_discard([draft("000001")])
    assert not safe_to_discard([call])
    c.budget.context.audit.append(call)
    assert c.reason() is None


@pytest.mark.parametrize(
    "hm,seconds",
    [
        ("09:14", 60),
        ("09:25", 300),
        ("11:29", 60),
        ("12:59", 60),
        ("14:59", 60),
        ("23:59", 60),
    ],
)
def test_phase_deadline(hm, seconds):
    h, m = map(int, hm.split(":"))
    now = NOW.replace(hour=h, minute=m)
    assert phase_left(now) == seconds
    assert age_at(now.isoformat(), now + timedelta(seconds=seconds), True) is None


def test_no_refresh_across_phase_or_followup():
    t, w, key, clock = setup(NOW.replace(hour=11, minute=29))
    c = EvidenceCycle(t, w, None, None, None, clock)
    market(t, clock())
    c.running = True
    clock.return_value += timedelta(seconds=60)
    assert c.reason() is None
    assert c.skip_followup({})
    d = c.number(dict(tool_calls=[draft("000001")], data_validation_passed=True))
    t.data["plans"] = [1]
    c.finish(d)
    assert d["market_reason"] == "phase" and not c.audit["eligible"]


def test_per_write_db_latency_cannot_revive_expired_news():
    c = cycle_at(290)
    c.team.data["plans"] = [1]
    c.finish(c.number(dict(data_validation_passed=True)))
    assert 0 < c.budget.remaining() <= 10
    token = scope.set(c.budget)
    try:
        assert dispatch_timeout(trading=False) <= 10

        def slow_check(*args):
            c.clock.return_value += timedelta(seconds=10)
            return True

        c.worker.still_current = slow_check
        with pytest.raises(WriteNotSent):
            dispatch_timeout(trading=False)
    finally:
        scope.reset(token)


def test_deadline_never_extended():
    c = cycle_at(10)
    c.running = True
    c.budget.limit_seconds(5)
    end = c.budget.deadline
    assert not c.reason()
    c.team.data["plans"] = [1]
    c.finish(c.number(dict(data_validation_passed=True)))
    assert c.budget.deadline <= end
    c.budget.limit_seconds(0)
    with pytest.raises(BudgetExceeded):
        c.budget.before_execution()


@pytest.mark.parametrize("fail", [False, True])
def test_measured_requests_and_redaction(fail):
    c = cycle_at(95)
    b = c.budget
    b.prompt_limit = 10000
    market(c.team)
    b.round_reason = "required_tools"
    for _ in range(3):
        b.tool("mx_get_positions", {"token": "private-value"})

    def send(**kwargs):
        if fail:
            raise RuntimeError("expected")
        return {"usage": {"total_tokens": 99}}

    try:
        b.transport(send, payload=dict(messages=[]), timeout_seconds=1)
    except RuntimeError:
        assert fail
    r = b.report()
    assert r["repeat_counts"] == {"mx_get_positions": 2}
    assert "private-value" not in json.dumps(r)
    turn = r["context_rounds"][0]
    assert turn["status"] == ("failed" if fail else "done")
    assert turn["elapsed_ms"] >= 0 and turn["request_reason"] == "required_tools"
    assert turn["seconds_left"]["news"] == 205


def test_audit_restart_does_not_disclose_arguments(api):
    with session_scope() as db:
        run = StrategyRun(status="running")
        db.add(run)
        db.flush()
        db.add(
            StrategyRunAction(
                run_id=run.id,
                tool_name="test",
                arguments_payload={"secret": "private-value"},
            )
        )
        db.add(
            SelfSelectIntent(
                run_id=run.id, operation="ADD", symbol="000001", status="unknown"
            )
        )
        db.flush()
        assert aniu_service.fail_stale_running_runs(db) == 1
        result = inspect_run(db.connection().connection.driver_connection, run.id)
        assert result["error_class"] == "restart" and result["check_before_replay"]
        assert result["self_select_intents"] == {"unknown": 1}
        assert "private-value" not in json.dumps(result)


@pytest.mark.parametrize("retry", [False, True])
def test_exact_due_from_scheduler(api, monkeypatch, retry):
    import app.services.aniu_service as module

    due = datetime.now(timezone.utc) - timedelta(seconds=129)
    with session_scope() as db:
        cfg = aniu_service.get_or_create_settings(db)
        cfg.mx_api_key = "fake"
        row = StrategySchedule(
            name="slot",
            run_type="analysis",
            enabled=True,
            cron_expression="15 10 * * *",
            next_run_at=due + timedelta(days=1) if retry else due,
            timeout_seconds=1800,
            retry_after_at=due if retry else None,
            retry_deadline_at=due + timedelta(seconds=800) if retry else None,
            retry_count=int(retry),
        )
        db.add(row)
        db.flush()
        sid = row.id
    monkeypatch.setattr(
        module.trading_calendar_service, "is_trading_day", lambda *a: True
    )
    _, settings = aniu_service._prepare_run("schedule", sid)
    assert settings["evidence_due"] == due
    assert settings["slot_deadline"] <= due + timedelta(seconds=800 if retry else 1800)


@pytest.mark.parametrize("when", ["round", "final", "review"])
def test_run_body_never_replays_old_plan(api, monkeypatch, when):
    import app.services.aniu_service as module
    import app.services.research.team as teams
    from sqlalchemy import select
    from test_automation_session import _required_read_tool_calls
    from app.services.research.news_preparation import news_preparation

    with session_scope() as db:
        cfg = aniu_service.get_or_create_settings(db)
        cfg.mx_api_key = "offline"
    now = Mock(return_value=NOW)
    monkeypatch.setattr(module, "now_shanghai", now)
    monkeypatch.setattr(
        module.trading_calendar_service, "is_trading_day", lambda *a: True
    )
    monkeypatch.setattr(module, "MXClient", Mock())
    monkeypatch.setattr(news_preparation, "active", False)
    monkeypatch.setattr(
        aniu_service, "_prefetch_analysis_context", lambda **kw: (None, None)
    )
    rid, settings = aniu_service._prepare_run("manual", None, "analysis")
    settings["research"]["max_age"] = 300  # 2.1.7 replay

    def collect(self, *a, live_only=False, **kw):
        self.snapshot.update(
            as_of=now().isoformat(),
            overview=dict(
                as_of=now().isoformat(),
                complete=True,
                quotes=[],
                missing=[],
                issues=[],
                auction_missing=[],
                total=0,
            ),
        )
        return "NEW_FRAME" if live_only else "OLD_FRAME"

    monkeypatch.setattr(teams.Team, "collect", collect)
    monkeypatch.setattr(
        teams,
        "market_expiry",
        lambda at, ttl: None if 0 <= age_at(at, now(), True) < ttl else "过期",
    )
    validate = teams.Team.validate

    def review(self, d):
        validate(self, d)
        if when == "review" and not self.budget.evidence_cycle.retired:
            now.return_value += timedelta(seconds=301)
            self.data["review"] = {"verdict": "PASS", "summary": "obsolete"}

    monkeypatch.setattr(teams.Team, "validate", review)
    attempts = []

    def respond(**kwargs):
        b = scope.get()
        attempts.append(b)
        payload = json.dumps(kwargs["messages"])
        if len(attempts) == 1:
            assert "OLD_FRAME" in payload
            old = draft("000099")
            past = _required_read_tool_calls("analysis")
            past[0]["result"]["result"] = {"codes": [], "total": 0}
            past[1]["result"]["result"] = {"rows": [{"title": "old"}]}
            b.context.audit.extend([*past, old])
            if when != "review":
                now.return_value += timedelta(seconds=301)
            if when == "round":
                b.evidence_cycle.before_round(
                    kwargs["messages"], [{"usage": {"total_tokens": 80}}]
                )
            return (
                dict(tool_calls=[*past, old], final_answer="old"),
                {},
                {"responses": []},
                {},
            )
        assert "NEW_FRAME" in payload and "OLD_FRAME" not in payload
        calls = _required_read_tool_calls("analysis")
        calls = [item for item in calls if item["name"] != "mx_search_news"]
        calls[0]["result"]["result"] = {"codes": [], "total": 0}
        return dict(tool_calls=calls, final_answer="new"), {}, {"responses": []}, {}

    monkeypatch.setattr(aniu_service, "_run_agent_with_optional_tool_executor", respond)
    execute = Mock(wraps=actions.execute_decision)
    monkeypatch.setattr(module.actions, "execute_decision", execute)
    monkeypatch.setattr(teams.Team, "read", lambda *args: {"codes": [], "total": 0})
    runner = Mock()
    monkeypatch.setattr(module, "execution_runner_service", runner)
    aniu_service._run_body(
        run_id=rid,
        settings_snapshot=settings,
        trigger_source="manual",
        schedule_id=None,
    )
    assert len(attempts) == 2 and attempts[0] is attempts[1]
    assert execute.call_count == 1 and not runner.mock_calls
    final = execute.call_args.kwargs["decision"]
    assert actions.extract_planned_actions(final["tool_calls"]) == []
    assert [r["status"] for r in final["plan_revisions"]] == ["withdrawn", "empty"]
    assert (
        not final["data_validation_passed"]
        and "mx_search_news" in final["missing_required_tools"]
    )
    with session_scope() as db:
        saved = aniu_service.get_run(db, rid)
        data = db.get(ResearchRecord, rid).payload
        assert "review" not in data
        assert data["freshness"]["renewals"] == 1
        assert saved.skill_payloads["retired_decision"]["reason"] == "market_expired"
        prompts = db.scalars(
            select(module.ChatMessageRecord).where(
                module.ChatMessageRecord.run_id == rid,
                module.ChatMessageRecord.role == "user",
            )
        ).all()
        assert (
            len(prompts) == 1
            and "NEW_FRAME" in prompts[0].content
            and "OLD_FRAME" not in prompts[0].content
        )


def test_fresh_plan_requires_its_own_review(api, monkeypatch):
    import app.services.research.team as teams

    t, w, k, clock = setup()
    t.options.collaborate = True
    c = EvidenceCycle(t, w, None, None, None, clock)
    c.retire("market_expired", {"tool_calls": [draft("000001")]}, {}, {}, 42)
    t.snapshot.update(market="live", as_of=NOW.isoformat())
    t.collected_at = teams.monotonic()
    t.notes.update(market={}, stocks={}, holdings={})
    review = Mock(return_value=dict(verdict="BLOCK", summary="new review"))
    monkeypatch.setattr(teams, "opinion", review)
    new = c.number(dict(tool_calls=[draft("000002")], data_validation_passed=True))
    t.validate(new)
    assert review.call_count == 1 and review.call_args.args[0] == "review"
    evidence = review.call_args.args[1]
    assert evidence["plan_id"] == "1-v2" and [
        p["symbol"] for p in evidence["plans"]
    ] == ["000002"]
    assert (
        new["review_block"] == "new review"
        and t.data["revisions"][-1]["status"] == "blocked"
    )


def test_live_only_rereads_broker_and_keeps_opinions_as_background(api, monkeypatch):
    import app.services.research.team as teams

    t, w, k, clock = setup()
    t.options.collaborate = True
    t.notes.update(market={"summary": "back"}, holdings={}, stocks={})
    market(t)
    t.snapshot.update(
        as_of=NOW.isoformat(),
        tools=["must not survive"],
        portfolio={"positions": [{"symbol": "old"}]},
    )
    monkeypatch.setattr(
        teams,
        "get_settings",
        lambda: SimpleNamespace(gotdx_url="https://test.invalid", mx_breadth=False),
    )
    monkeypatch.setattr(teams.market_feed, "_intraday", lambda *_: False)
    monkeypatch.setattr(teams.market_feed, "_session", lambda *_: True)
    monkeypatch.setattr(
        teams.market_feed,
        "watch_report",
        lambda *a: dict(
            as_of=NOW.isoformat(),
            complete=True,
            quotes=[],
            issues=[],
            missing=[],
            auction_missing=[],
        ),
    )
    study = Mock(side_effect=AssertionError("unexpected full research"))
    monkeypatch.setattr(teams, "opinion", study)
    t.read = Mock(
        side_effect=lambda client, k, *a: (
            {"codes": [], "total": 0} if k == "mx_get_self_selects" else {}
        )
    )
    result = t.live_frame(None, {})
    assert not study.called and "背景研究时间" in result
    assert {m.args[1] for m in t.read.call_args_list} >= {
        "mx_get_self_selects",
        "mx_get_orders",
        "mx_get_positions",
        "mx_get_balance",
        "mx_query_market",
    }
    assert "tools" not in t.snapshot and "old" not in str(t.snapshot["portfolio"])
    assert t.snapshot["background_research_at"] == NOW.isoformat()


@pytest.mark.parametrize(
    "hh,mm,late,old_id,new_id,ready,spent",
    [
        (9, 25, 4, 9, 10, 55, 120),
        (9, 45, 8, 12, 13, 155, 214),
        (10, 15, 129, None, 16, 112, 113),
    ],
)
def test_current_slot_replaces_stale_or_waiting(
    hh, mm, late, old_id, new_id, ready, spent, monkeypatch
):
    at = NOW.replace(hour=hh, minute=mm)
    t, w, key, clock = setup(at)
    clock.return_value = at + timedelta(seconds=late)
    if old_id:
        w.cache = batch(key, at - timedelta(seconds=675), old_id)
    c = EvidenceCycle(
        t, w, key, *w.consume(t.settings, t.options, clock(), key=key), clock
    )
    assert c.meta["background_snapshot_state"] == "pending" and not c.text
    market(t, clock())
    clock.return_value += timedelta(seconds=ready)
    w.cache = w.slots[key] = batch(key, clock() - timedelta(seconds=spent), new_id)

    def live(client, meta):
        market(t, clock())
        return "fresh"

    t.live_frame = live

    def refresh(now, **kw):
        return "increment", dict(
            used_sources=["jin10", "cls"],
            sources={
                k: dict(
                    ok=True, analysis_meta=dict(status="cached"), feed_revision="v1"
                )
                for k in ("jin10", "cls")
            },
        )

    monkeypatch.setattr(news, "prefetch_analysis_context", refresh)
    text, meta, context = c.handover(None, "old")
    assert meta["background_snapshot_state"] == "ready" and c.news_valid()
    assert context == "fresh"
    if spent > 210:
        assert text == "increment" and c.inline
        assert w.slots[key][1] == clock() - timedelta(seconds=spent)
    else:
        assert meta["preparation_id"] == new_id and c.window()["news"] == 300 - spent


def test_recheck_same_batch_keeps_original_clock():
    c = cycle_at(85.2)
    c.handover(None, "")
    c.clock.return_value += timedelta(seconds=518.5)
    assert c.reason() == "news_expired"
    assert c.window()["news"] == pytest.approx(-303.7)
    assert not c.news_valid()


def test_missing_report_is_not_an_expired_quote():
    c = cycle_at()
    c.team.snapshot["overview"] = dict(
        complete=False, quotes=[], issues=["行情上游连接或协议失败"]
    )
    c.running = True
    assert c.reason() is None
    d = c.number(dict(data_validation_passed=True))
    c.finish(d)
    assert d["market_reason"] == "upstream"
    assert not c.audit["eligible"]


def test_no_second_chance_for_veto_or_unknown_write():
    c = cycle_at()
    c.running = True
    market(c.team, NOW - timedelta(seconds=350))
    c.team.data["review"] = {"verdict": "BLOCK"}
    assert c.reason() is None
    c.team.data.pop("review")
    c.budget.context.write_started = True
    assert c.reason() is None


def test_recent_slow_batch_influences_prewarm_after_fast_hit(api, monkeypatch):
    t, w, key, clock = setup()
    w.samples[key[0]] = [214, 1]
    w.recent_seconds[key[0]] = 1
    monkeypatch.setattr(w, "_profile_for", lambda db: (t.settings, t.options))
    with session_scope() as db:
        for existing in db.query(StrategySchedule).all():
            existing.enabled = False
        row = StrategySchedule(
            name="news",
            run_type="analysis",
            enabled=True,
            cron_expression="30 10 * * *",
            next_run_at=NOW.astimezone(timezone.utc),
            timeout_seconds=1800,
        )
        db.add(row)
        db.flush()
        sid = row.id
    assert w._select_slot(NOW - timedelta(seconds=240))[0][1].endswith(":warm")
    assert w._select_slot(NOW - timedelta(seconds=85))[0] == slot_key(
        t.settings, t.options, sid, NOW
    )


def test_late_watch_change_does_not_trigger_ordinary_renewal():
    c = cycle_at()
    market(c.team)
    c.running = True
    c.team.data["plans"] = [draft("000001")]
    c.team.read = Mock(return_value={"total": 0, "codes": []})
    d = c.number(dict(tool_calls=[draft("000001")], data_validation_passed=True))
    c.team.recheck_watch(None, d)
    assert d["market_reason"] == "watch_changed" and not d["data_validation_passed"]
    assert not c.reason(d, final=True)
