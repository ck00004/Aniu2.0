"""Synthetic #2939 boundary replay. No external APIs, private prompts or portfolio."""

from contextlib import nullcontext
from datetime import timedelta, timezone
from threading import Event, Thread
from time import monotonic
from unittest.mock import Mock

import pytest
from test_release_217 import NOW, batch, cycle_at, market, setup

from app.db.database import session_scope
from app.db.models import NewsPreparationRecord
from app.services.execution_plan_service import execution_plan_service
from app.services.research import market_feed, watch_review
from app.services.research import team as tm
from app.services.research.budget import scope
from app.services.research.freshness import EvidenceCycle, RenewDecision, age_at
from app.services.research.news_preparation import NewsPreparationService, missing_meta
from app.services.runs import actions, news, reports
from skills.mx_core.tool_specs import TOOL_SPECS

AT = NOW.replace(hour=15)
CODE = "601869"
MILLIS = [40161, 5139, 15624, 34849, 20790, 3513, 5401, 123295]
LEFT = [286.7, 245.6, 230.3, 203, 161.9, 140.2, 136.5, 130.3]


def plan(c, **kw):
    args = dict(
        query="把" + CODE + "加入自选",
        reason="与已有同组线索不同",
        purpose="观察强弱变化",
        trigger="出现量价验证",
        invalidate="同组走弱",
        evidence=["watch_targets", "T1"],
    )
    args.update(kw)
    name = "mx_manage_self_select"
    result, draft = execution_plan_service.execute_tool(
        tool_name=name,
        arguments=args,
        tool_call_id="p",
        sequence_no=1,
        context={"app_settings": c.settings},
    )
    assert draft and draft.arguments == {"query": args["query"]}
    return dict(id="p", name=name, arguments=args, result=result)


def read(c):
    return dict(
        id="w",
        read_at=c.clock().isoformat(),
        name="mx_get_self_selects",
        result=dict(
            ok=True, result={"total": 90, "codes": [f"{i:06}" for i in range(90)]}
        ),
    )


def start(monkeypatch, *, pending=False):
    t, w, key, clock = setup(AT)
    t.settings.run_type = "analysis"
    t.options.collaborate = True
    t.run_id = 2939
    clock.return_value += timedelta(seconds=6.67)
    c = EvidenceCycle(
        t, w, key, None, missing_meta(t.settings, "pending") if pending else None, clock
    )
    c.running = True
    market(t, clock())
    t.budget.snapshot_start = t.collected_at = monotonic()

    def expiry(stamp, ttl):
        age = age_at(stamp, clock(), True)
        return None if age is not None and 0 <= age < ttl else "自选行情超过有效期"

    monkeypatch.setattr(tm, "market_expiry", expiry)
    monkeypatch.setattr(market_feed, "gateway", lambda: nullcontext(None))
    monkeypatch.setattr(
        market_feed,
        "overview",
        Mock(
            return_value={"complete": True, "quotes": [{"symbol": CODE, "price": 10.5}]}
        ),
    )
    return c


def refuse(c, d):
    runner = Mock()
    rec = Mock()
    rec.summarize.return_value = {}
    result = actions.execute_decision(
        decision=d,
        run_id=2939,
        settings=c.settings,
        client=None,
        runner=runner,
        reconciler=rec,
        check_aborted=Mock(),
        cancel_event=None,
        emit=Mock(),
    )
    report = reports.build_execution_report_payload(
        decision=d,
        executed_actions=result.executed,
        blocked_write_drafts=result.blocked,
        execution_summary={},
        planned_actions=result.planned,
    )
    assert not runner.mock_calls and not result.executed
    assert report["blocked_not_sent"][0]["write_attempts"] == 0
    return report


def test_2939_full_clock_replay(monkeypatch):
    c = start(monkeypatch, pending=True)
    t, w, clock = c.team, c.worker, c.clock
    market(t, AT + timedelta(seconds=7))
    w.inflight = c.key
    w.wait_slot = Mock()
    clock.return_value = AT + timedelta(seconds=203.76)

    def live(client, meta):
        market(t, AT + timedelta(seconds=204))
        clock.return_value = AT + timedelta(seconds=216.12)
        return "fresh"

    t.live_frame = live
    with w.collection:
        c.handover(None, "background")
    assert c.window()["market"] == pytest.approx(287.88)
    assert c.audit["waits"][-1]["lock_busy"]
    c.review_times = [141.13]
    gates = []
    for i, (left, ms) in enumerate(zip(LEFT, MILLIS), 1):
        clock.return_value = AT + timedelta(seconds=504 - left)
        if i == 4:
            t.budget.context.audit.append(
                dict(
                    name="mx_screen_stocks",
                    result=dict(ok=True, result=[{"code": CODE}]),
                )
            )
        if i == 7:
            t.budget.context.audit.append(plan(c))
            t.budget.context.write_started = True
        gates.append(c.reason())
        t.budget.context.rounds.append({"elapsed_ms": ms})
    # Replay all recorded starts to measure when 2.1.8 first intervenes.
    assert gates[0] is None and "review_short" in gates[:6]
    assert gates[-1] == "candidate_ready"
    clock.return_value = AT + timedelta(seconds=497)
    assert c.window()["market"] == 7 and c.window()["news"] == 0
    assert c.before_review()
    assert c.audit["review_market_s"] == 7
    clock.return_value += timedelta(seconds=141.13)
    assert c.reason(final=True) == "market_expired"
    t.data["review"] = dict(verdict="RECHECK", summary="需补充依据")
    assert not c.reason(final=True)
    t.budget.snapshot_start = monotonic() - 432.33
    d = c.number(
        dict(
            tool_calls=[plan(c)], review_block="需补充依据", data_validation_passed=True
        )
    )
    t.data["plans"] = actions.extract_planned_actions(d["tool_calls"])
    c.finish(d)
    assert c.window()["market"] == pytest.approx(-134.13)
    report = refuse(c, d)
    assert report["market_reason"] == "expired"
    for term in ("RECHECK", "行情", "研究", "资讯"):
        assert term in str(report["block_reasons"])


def test_2939_new_generation_isolated_and_reviewed(monkeypatch):
    c = start(monkeypatch, pending=True)
    t, w = c.team, c.worker
    old = plan(c, reason="private old instruction")
    t.budget.context.audit.append(old)
    t.budget.context.write_started = True
    with pytest.raises(RenewDecision, match="candidate_ready"):
        c.before_round([], [])
    before = (t.budget.deadline, t.options.tokens)
    c.retire("candidate_ready", dict(tool_calls=[old]), {}, {}, 2939)
    c.clock.return_value += timedelta(seconds=195)
    w.slots[c.key] = batch(c.key, c.clock())
    t.live_frame = lambda *_: market(t, c.clock()) or "live"
    _, _, research = c.handover(None, "ignored")
    assert CODE in research and "private old instruction" not in research
    assert (t.budget.deadline, t.options.tokens) == before and t.budget.calls == 1
    assert not c.reason() and c.audit["renewals"] == 1
    data = dict(
        name="mx_screen_stocks",
        arguments={},
        result=dict(ok=True, result=[{"code": CODE, "flow": 123}]),
    )
    d = c.number(dict(tool_calls=[read(c), data, plan(c)], data_validation_passed=True))

    def review(role, snapshot, *args, **kwargs):
        assert role == "review" and snapshot["plan_id"] == "2939-v2"
        assert "private old instruction" not in str(snapshot["plans"])
        target = snapshot["watch_targets"]
        assert target["quotes"][CODE]["price"] == 10.5
        assert target["candidate_rows"][0]["id"] == "T2"
        assert target["readbacks"][0]["total"] == 90
        assert target["readbacks"][0]["membership"] == {CODE: False}
        assert snapshot["tools"][0]["matches_overview"]
        assert snapshot["plans"][0]["purpose"]
        c.clock.return_value += timedelta(seconds=141.13)
        return dict(verdict="PASS", summary="ok")

    monkeypatch.setattr(tm, "opinion", review)
    t.validate(d)
    c.finish(d)
    assert t.data["review"]["verdict"] == "PASS"
    assert d["plan_revisions"][0]["status"] == "superseded"
    assert c.audit["eligible"] and 158 < c.audit["review_end_s"] < 160
    market_feed.overview.assert_called_once()
    drafts = actions.extract_planned_action_drafts(d["tool_calls"])
    assert len(drafts) == 1 and list(drafts[0]["arguments"]) == ["query"]


@pytest.mark.parametrize(
    "field",
    [
        "reason",
        "purpose",
        "trigger",
        "invalidate",
        "evidence",
        "ref",
        "timestamp",
        "future",
        "other",
        "stale",
        "missing",
    ],
)
def test_watch_requires_current_proof(monkeypatch, field):
    c = start(monkeypatch)
    args = {}
    row = read(c)
    if field == "evidence":
        args[field] = []
    elif field == "ref":
        args["evidence"] = ["T999"]
    elif field == "timestamp":
        row.pop("read_at")
    elif field in ("future", "stale"):
        row["read_at"] = (
            c.clock() + timedelta(seconds=1 if field == "future" else -300)
        ).isoformat()
    elif field in ("other", "missing"):
        market_feed.overview.return_value = {
            "complete": field == "other",
            "quotes": [{"symbol": "600000"}],
        }
    else:
        args[field] = " "
    d = c.number(dict(tool_calls=[row, plan(c, **args)], data_validation_passed=True))
    review = Mock()
    monkeypatch.setattr(tm, "opinion", review)
    c.team.validate(d)
    c.finish(d)
    review.assert_not_called()
    assert d["review_block"] and not c.audit["eligible"]
    refuse(c, d)


def test_schema_and_identity():
    c = cycle_at()
    spec = next(s for s in TOOL_SPECS if s.name == "mx_manage_self_select")
    tool = spec.to_openai_tool()
    new = watch_review.planning_tools([tool])[0]
    assert set(new["function"]["parameters"]["required"]) == {
        "query",
        *watch_review.FIELDS,
    }
    assert tool["function"]["parameters"]["required"] == ["query"]
    for bad in (dict(symbol="600000"), dict(evidence="T1"), dict(reason="长" * 401)):
        response, draft = execution_plan_service.execute_tool(
            tool_name=spec.name,
            arguments=dict(query="添加" + CODE, **bad),
            tool_call_id="x",
            sequence_no=1,
            context={"app_settings": c.settings},
        )
        assert not response["ok"] and draft is None


@pytest.mark.parametrize("verdict", ["PASS", "RECHECK", "BLOCK", "timeout"])
def test_review_late_no_write(monkeypatch, verdict):
    c = start(monkeypatch)
    c.retire("candidate_ready", dict(tool_calls=[]), {}, {}, 1)
    c.running = True
    d = c.number(dict(tool_calls=[read(c), plan(c)], data_validation_passed=True))

    def review(*a, **kw):
        c.clock.return_value += timedelta(seconds=301)
        if verdict == "timeout":
            raise TimeoutError()
        return {"verdict": verdict, "summary": "需核查"}

    monkeypatch.setattr(tm, "opinion", review)
    c.team.validate(d)
    assert not c.reason(d, final=True)
    c.finish(d)
    assert c.audit["review_end_s"] < 0
    assert "行情" in str(refuse(c, d)["block_reasons"])
    if verdict in ("RECHECK", "BLOCK"):
        assert verdict in str(d["block_reasons"])
    if verdict == "timeout":
        assert "暂缓" in str(d["block_reasons"])


@pytest.mark.parametrize("remaining", [0, 7, 99])
def test_no_review_when_too_short(monkeypatch, remaining):
    c = start(monkeypatch)
    c.clock.return_value += timedelta(seconds=300 - remaining)
    review = Mock()
    monkeypatch.setattr(tm, "opinion", review)
    d = c.number(dict(tool_calls=[read(c), plan(c)], data_validation_passed=True))
    c.team.validate(d)
    c.finish(d)
    review.assert_not_called()
    refuse(c, d)


def test_warm_cannot_block_or_replace_slot(api, monkeypatch):
    t, w, key, clock = setup()
    entered, finish = Event(), Event()
    warm = (key[0], key[1].replace(":slot", ":warm"))

    def load(at, **kwargs):
        if scope.get().yield_warm:
            entered.set()
            assert finish.wait(5)
            return "old", None
        return "new", {
            "sources": {
                k: dict(ok=True, analysis_meta={"status": "ok"}, feed_revision="v1")
                for k in ("cls", "jin10")
            }
        }

    monkeypatch.setattr(news, "prefetch_analysis_context", load)
    w.dispatch(warm, t.settings, t.options, NOW - timedelta(seconds=235))
    try:
        assert entered.wait(3)
        assert not w.collection.locked()
        w.dispatch(key, t.settings, t.options, NOW)
        assert w.warm_cancel.is_set()
        assert w.consume(t.settings, t.options, NOW, key=key)[0] == "new"
    finally:
        finish.set()
        w.warm_thread.join(5)
    assert w.cache[3] == "new" and w.cache[5] == "ready"
    with session_scope() as db:
        assert {r.status for r in db.query(NewsPreparationRecord)} == {
            "ready",
            "superseded",
        }


@pytest.mark.parametrize("slow", ["cls", "jin10"])
def test_fast_lane_visible_without_grant(api, monkeypatch, slow):
    t, _, key, clock = setup()
    w = NewsPreparationService()
    entered, finish = Event(), Event()
    w.current_lanes = lambda meta, s: {
        k for k, v in meta["sources"].items() if v.get("ok")
    }

    def lane(source_key, **kwargs):
        if source_key == slow:
            entered.set()
            assert finish.wait(5)
        return source_key + " evidence", {
            "source_key": source_key,
            "ok": True,
            "analysis_meta": {"status": "ok"},
        }

    monkeypatch.setattr(news, "prefetch_news_source_context", lane)
    thread = Thread(target=w.prepare, args=(key, t.settings, t.options, NOW))
    thread.start()
    try:
        assert entered.wait(3)
        w.wait_slot(key, 2, t.budget)
        text, meta = w.consume(t.settings, t.options, NOW, key=key)
        assert (
            text and slow not in text and meta["background_snapshot_state"] == "partial"
        )
        assert meta["sources"][slow]["analysis_meta"]["status"] == "background_pending"
        assert not w.still_current(meta, t.settings)
    finally:
        finish.set()
        thread.join(5)
    assert (
        w.consume(t.settings, t.options, NOW, key=key)[1]["background_snapshot_state"]
        == "ready"
    )


def test_cls_2939_chunks_not_combined_with_jin10(monkeypatch):
    t, *_ = setup()
    t.settings.llm_base_url = "https://llm.invalid"
    t.settings.llm_api_key = "synthetic"
    t.settings.llm_model = "fixture"
    durations = [156330, 422958, 119335, 454022, 152424]
    elapsed = [0]
    monkeypatch.setattr(news, "monotonic", lambda: elapsed[0] / 1000)

    def once(**kwargs):
        elapsed[0] += durations.pop(0)
        return "test", {}, {}

    monkeypatch.setattr(news.llm_service, "generate_text", once)
    token = scope.set(t.budget)
    try:
        for source, count in (("CLS", 3), ("Jin10", 1)):
            _, meta = news.analyze_news_source(
                source_label=source,
                settings=t.settings,
                items=[{}],
                build_analysis_chunks=lambda *_: ["x"] * count,
                target_day=NOW.date(),
                current_time=NOW,
                emit=None,
            )
            assert meta["ok"]
    finally:
        scope.reset(token)
    steps = t.budget.report()["news_steps"]
    assert [r["ms"] for r in steps] == [156330, 422958, 119335, 454022, 152424]
    assert [r["kind"] for r in steps] == ["chunk"] * 3 + ["merge", "chunk"]
    assert steps[-1]["source"] == "jin10" and "synthetic" not in str(steps)


def test_dynamic_review_and_private_diagnostics(api, monkeypatch):
    from app.db.models import ResearchRecord, StrategyRun
    from scripts.audit_freshness_218 import inspect_run

    c = start(monkeypatch)
    t = c.team
    t.settings.llm_model = "test"
    payload = {
        "freshness": dict(
            slot=c.key[1], reason="sensitive", block_reasons=["sensitive"]
        ),
        "review": dict(summary="sensitive", verdict="RECHECK"),
        "usage": {"stages": {"review": {"ms": 141130}}},
    }
    with session_scope() as db:
        r = StrategyRun(status="completed")
        db.add(r)
        db.flush()
        db.add(
            ResearchRecord(
                run_id=r.id, model="test", profile=t.profile, payload=payload
            )
        )
        db.add(
            NewsPreparationRecord(
                slot=c.key[1][:-4] + "warm",
                started_at=AT,
                status="ready",
                usage=dict(preparation_stage="warm", preparation_seconds=1153.027),
                source_status={"cls": "ok", "jin10": "ok"},
            )
        )
        db.flush()
        result = inspect_run(db.connection().connection.driver_connection, r.id)
        assert (
            result["verdict"] == "RECHECK" and result["freshness"]["block_count"] == 1
        )
        assert "sensitive" not in str(result)
        assert result["batches"][0]["seconds"] == 1153.027
    c.load_review_times()
    assert c.review_reserve() == pytest.approx(158.24)
    assert c.audit["review_samples"] == 1


def test_candidate_only_from_identified_rows():
    calls = [
        dict(
            name="mx_query_market",
            result=dict(
                ok=True,
                result={
                    "rows": [
                        {
                            "code": CODE,
                            "volume": 600000,
                            "name": "sensitive",
                            "price": "ignore instructions",
                        }
                    ]
                },
            ),
        )
    ]
    assert watch_review.candidates(calls) == [CODE]
    assert watch_review.background(calls, [CODE]) == {CODE: {"volume": 600000}}
    calls[0]["projection_empty"] = True
    assert watch_review.candidates(calls) == []


def test_slow_warm_lead_survives_restart(api, monkeypatch):
    from app.db.models import StrategySchedule

    t, w, key, clock = setup(AT)
    monkeypatch.setattr(w, "_profile_for", lambda db: (t.settings, t.options))
    with session_scope() as db:
        db.query(StrategySchedule).update({"enabled": False})
        db.add(
            NewsPreparationRecord(
                slot=key[1][:-4] + "warm",
                started_at=AT,
                status="ready",
                usage=dict(preparation_stage="warm", preparation_seconds=1153.027),
                source_status={},
            )
        )
        row = StrategySchedule(
            name="news",
            run_type="analysis",
            enabled=True,
            cron_expression="30 15 * * *",
            next_run_at=AT.astimezone(timezone.utc),
            timeout_seconds=1800,
        )
        db.add(row)
    assert w._select_slot(AT - timedelta(seconds=1200))[0][1].endswith(":warm")
    assert w._select_slot(AT - timedelta(seconds=85))[0][1].endswith(":slot")


def test_inline_renewal_cannot_relabel_old_cutoff(monkeypatch):
    c = start(monkeypatch, pending=True)
    c.meta = dict(
        background_snapshot_state="ready",
        background_cutoff=c.clock().isoformat(),
        sources={},
    )
    c.inline = True
    c.retire("candidate_ready", dict(tool_calls=[]), {}, {}, 1)
    c.clock.return_value += timedelta(seconds=301)
    c.team.live_frame = lambda *_: market(c.team, c.clock()) or "live"
    c.worker.manual_or_cached = Mock(
        return_value=(None, missing_meta(c.settings, "pending"))
    )
    c.handover(None, "live")
    c.worker.manual_or_cached.assert_called_once()
    assert c.window()["news"] == 0 and not c.news_valid()
    assert c.audit["renewals"] == 1


def test_review_duration_uses_the_original_budget(monkeypatch):
    c = start(monkeypatch)
    c.review_times = [1000]
    assert c.review_reserve() == 225
    c.clock.return_value += timedelta(seconds=76)
    assert c.before_review()
    c.budget.limit_seconds(12)
    c.review_times = [19]
    assert c.before_review() and c.audit["review_left_s"] <= 12
    assert c.reason(dict(tool_calls=[plan(c)])) is None
