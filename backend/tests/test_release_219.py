"""December 29 synthetic clocks, gateway, and offline upgrade checks."""

import json
import sqlite3
from contextlib import closing, nullcontext
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock
import pytest
from test_release_217 import setup, batch, market, NOW
from test_release_218 import plan, read, refuse
from app.db.database import session_scope
from app.db.models import ResearchRecord, StrategyRun
from app.services.research import team as tm, market_feed as feed
from app.services.research.budget import Options, BudgetExceeded
from app.services.research.freshness import EvidenceCycle
from app.services.research.news_preparation import slot_key, missing_meta
from app.services.runs import reports
from scripts import verify_upgrade_219 as upgrade
from scripts.audit_freshness_219 import inspect_run

DUE = NOW.replace(day=29, hour=8, minute=45)
CUTOFF = DUE - timedelta(seconds=96.758410)
CODES = [f"{i:06}" for i in range(90)]


@pytest.fixture
def calendar(monkeypatch):
    days = ["2026-12-25", "2026-12-28", "2026-12-29"]
    monkeypatch.setattr(
        feed.trading_calendar_service,
        "_load_calendar",
        lambda: dict(months={"2026-12": dict(trading_days=days)}),
    )
    monkeypatch.setattr(feed, "gateway", lambda: nullcontext(None))


@pytest.mark.parametrize(
    "day,hm,expected,closed",
    [
        (29, "09:14", "pre", 28),
        (29, "09:15", "auction", None),
        (29, "09:25", "auction", None),
        (29, "09:30", "morning", None),
        (29, "11:30", "lunch", 29),
        (29, "13:00", "afternoon", None),
        (29, "15:00", "closed", 29),
        (27, "10:00", "non_trading", 25),
        (28, "08:45", "pre", 25),
    ],
)
def test_phase_and_local_calendar(calendar, day, hm, expected, closed):
    h, m = map(int, hm.split(":"))
    at = DUE.replace(day=day, hour=h, minute=m)
    assert feed.market_phase(at.astimezone(timezone.utc)) == expected
    d = feed.research_day(at, expected)
    assert (d.day if d else None) == closed


def test_calendar_gap_and_no_lookahead(calendar):
    at = DUE.replace(month=11)
    assert feed.market_phase(at) == "unknown"
    assert not feed.historical_close_context(["600988"], at)["complete"]
    assert feed.research_day(DUE.replace(day=1), "pre") is None


def bars(day, now, n=240):
    rows = [
        dict(time=day + " " + hm + ":00", price=30, volume=100, is_closed=True)
        for hm in sorted(feed.MINUTE_ENDS)[:n]
    ]
    return dict(
        symbol="600988",
        unit="shares",
        period="1m",
        adjust="none",
        received_at=now.isoformat(),
        rows=rows,
    )


@pytest.mark.parametrize(
    "h,n,day",
    [(8, 240, "2026-12-28"), (12, 120, "2026-12-29"), (16, 240, "2026-12-29")],
)
def test_real_minute_validation(calendar, monkeypatch, h, n, day):
    at = DUE.replace(hour=h)
    doc = bars(day, at, n)
    monkeypatch.setattr(feed, "request", Mock(return_value=doc))
    ctx = feed.historical_close_context(["600988"], at)
    assert ctx["complete"] and not ctx["write_eligible"]
    assert ctx["quotes"][0]["closed_minutes"] == n
    assert feed.request.call_args.kwargs == dict(symbol="600988", start=day, end=day)


@pytest.mark.parametrize(
    "bad", ["missing", "forming", "quarantine", "negative", "future", "wrong_symbol"]
)
def test_partial_never_promoted(calendar, monkeypatch, bad):
    doc = bars("2026-12-28", DUE)
    row = doc["rows"][-1]
    if bad == "missing":
        del doc["rows"][0]
    if bad == "forming":
        row["is_closed"] = False
    if bad == "quarantine":
        doc["quarantined"] = 1
    if bad == "negative":
        row["volume"] = -1
    if bad == "future":
        row["time"] = "2026-12-29 15:00:00"
    if bad == "wrong_symbol":
        doc["symbol"] = "600000"
    monkeypatch.setattr(feed, "request", Mock(return_value=doc))
    ctx = feed.historical_close_context(["600988", "600000"], DUE, limit=1)
    assert not ctx["complete"] and not ctx["quotes"] and not ctx["write_eligible"]
    assert ctx["missing"] == ["600988"] and ctx["not_requested"] == ["600000"]


def make(at=NOW, ttl=600):
    t, w, _, clock = setup(at)
    t.settings.run_type = "analysis"
    t.settings.schedule_id = 2
    t.settings.research["max_age"] = ttl
    t = tm.Team(2941, t.settings, t.emit, t.budget.cancel)
    key = slot_key(t.settings, t.options, 2, at)
    c = EvidenceCycle(t, w, key, None, missing_meta(t.settings, "partial"), clock)
    return c


def pin(monkeypatch, clock):
    dt = Mock(wraps=datetime)
    dt.now.side_effect = lambda tz: clock().astimezone(tz)
    monkeypatch.setattr(tm, "datetime", dt)


def replay(monkeypatch, ttl=600, partial=False, draft=False):
    c = make(DUE, ttl)
    t, w, clock = c.team, c.worker, c.clock
    pin(monkeypatch, clock)
    monkeypatch.setattr(
        tm,
        "get_settings",
        lambda: SimpleNamespace(gotdx_url="offline", mx_breadth=False),
    )
    t.read = Mock(return_value=dict(total=90, codes=CODES))
    monkeypatch.setattr(
        feed, "request", Mock(return_value=dict(server_day=20261228, items=[]))
    )

    def history(client, codes, start, end, audit):
        assert start == end == DUE.date() - timedelta(days=1)
        s = codes[0]
        return dict(
            minute_stats={
                s: dict(
                    coverage={
                        str(start): dict(
                            closed=240, missing=int(partial and s == CODES[0])
                        )
                    },
                    latest=dict(
                        price=30, time=str(start) + " 15:00:00", is_closed=True
                    ),
                )
            }
        )

    monkeypatch.setattr(feed, "load_minutes", history)
    t.options.collaborate = False
    clock.return_value = DUE + timedelta(seconds=4)
    text = t.collect(None, c.meta)
    m = t.snapshot["overview"]
    assert m["research_only"] and not m["complete"] and not m["quotes"]
    assert m["filtered"]["date"] == len(m["missing"]) == 90
    assert [x["count"] for x in m["date_checks"]] == [40, 40, 10, 3]
    assert m["date_checks"][0]["server_day"] == "20261228"
    assert "2026-12-28 15:00:00" in text
    clock.return_value = DUE + timedelta(seconds=103.81)
    w.slots[c.key] = batch(c.key, CUTOFF, 39)
    w.manual_or_cached = Mock(side_effect=AssertionError("unnecessary repair"))
    t.live_frame = Mock(
        side_effect=AssertionError("historical research must not reacquire live quotes")
    )
    assert c.handover(None, text)[0] == "batch39"
    clock.return_value = DUE + timedelta(seconds=116.96)
    assert c.window()["news"] == pytest.approx(ttl - 213.718410)
    for left, ms in zip(
        [85.5, 79, 62.7, 54.3, 46.6, 39.8], [5317, 6709, 7545, 3776, 4401, 141420]
    ):
        clock.return_value = CUTOFF + timedelta(seconds=300 - left)
        assert c.reason() is None
        c.budget.context.rounds.append(dict(elapsed_ms=ms))
    clock.return_value = DUE + timedelta(seconds=304.92)
    d = c.number(
        dict(
            tool_calls=[read(c)] + ([plan(c)] if draft else []),
            data_validation_passed=True,
        )
    )
    t.validate(d)
    assert not c.reason(d, final=True)
    c.finish(d)
    assert c.audit["renewals"] == 0 and not c.audit["eligible"]
    assert not d["data_validation_passed"] and d["market_reason"] == "pre_open"
    assert t.data["news_preparation"]["decision_age_seconds"] == 401.7
    return c, d


@pytest.mark.parametrize(
    "ttl,partial,expected",
    [(600, False, "completed"), (300, False, "expired"), (600, True, "degraded")],
)
def test_2941_clock_and_no_phantom_action(
    calendar, monkeypatch, ttl, partial, expected
):
    c, d = replay(monkeypatch, ttl, partial)
    assert c.window()["news"] == pytest.approx(ttl - 401.678410)
    assert d["analysis_outcome"]["status"] == expected
    assert d["analysis_outcome"]["history_verified"] != partial
    assert d["analysis_outcome"]["news_state"] == ("ready" if ttl == 600 else "stale")
    assert d["block_reasons"] == []
    args = dict(
        decision=d, executed_actions=[], blocked_write_drafts=[], execution_summary={}
    )
    assert (
        reports.build_execution_report_payload(**args)["overall_status"] == "NO_ACTION"
    )
    assert "本轮未生成操作计划" in reports.build_backend_execution_report(**args)
    with pytest.raises(BudgetExceeded):
        c.budget.before_execution()


@pytest.mark.parametrize("ttl", [300, 600])
def test_preopen_draft_cannot_send(calendar, monkeypatch, ttl):
    c, d = replay(monkeypatch, ttl, draft=True)
    assert d["analysis_outcome"]["status"] == "blocked"
    assert "gotdx_overview" in str(d["block_reasons"])
    assert ("后台资讯" in str(d["block_reasons"])) == (ttl == 300)
    refuse(c, d)


@pytest.mark.parametrize(
    "age,valid", [(599.999, True), (600, False), (601, False), (-1, False)]
)
def test_600_boundary(monkeypatch, age, valid):
    assert Options().max_age == 600
    c = make()
    w = c.worker
    w.slots[c.key] = batch(c.key, NOW)
    c.text, c.meta = c.pickup()
    pin(monkeypatch, c.clock)
    c.clock.return_value += timedelta(seconds=age)
    assert c.news_valid() == valid
    assert (tm.market_expiry(NOW.isoformat(), 600) is None) == valid


def test_600_never_crosses_session(monkeypatch):
    c = make(NOW.replace(hour=11, minute=29))
    pin(monkeypatch, c.clock)
    c.clock.return_value += timedelta(seconds=60)
    assert "跨" in tm.market_expiry(c.start.isoformat(), 600)


@pytest.mark.parametrize(
    "day,status",
    [
        (0, "invalid"),
        (None, "missing"),
        ("sensitive", "invalid"),
        (20261225, "mismatch"),
    ],
)
def test_diagnostic_allowlist(calendar, monkeypatch, day, status):
    monkeypatch.setattr(
        feed, "request", Mock(return_value=dict(server_day=day, day_error="sensitive"))
    )
    r = feed.overview(None, ["600988"], NOW, indices=True)
    assert [check["status"] for check in r["date_checks"]] == [status, status]
    assert r["filtered"]["date"] == 1 and "sensitive" not in str(r)
    assert tm.market_reason(r) == "server_day"


def test_filter_categories(calendar, monkeypatch):
    rows = [dict(symbol=c, price=1, prev_close=2, clock="10:30:00") for c in CODES[:4]]
    rows[0]["prev_close"] = 0
    rows[1]["price"] = 0
    rows[2]["clock"] = "10:27:59"
    monkeypatch.setattr(
        feed,
        "request",
        Mock(
            return_value=dict(
                server_day=20261228, items=rows, received_at=NOW.isoformat()
            )
        ),
    )
    r = feed.overview(None, CODES[:5] + ["bad"], NOW)
    assert len(r["quotes"]) == 1 and not r["complete"]
    for key in ["prev_close", "price", "clock", "invalid_code", "missing"]:
        assert r["filtered"][key] == 1


@pytest.mark.parametrize(
    "delay,measured,stage", [(0, 150, "before_frame"), (15, 0, "after_frame")]
)
def test_reserve_around_live_refresh(delay, measured, stage):
    c = make()
    t, w, clock = c.team, c.worker, c.clock
    market(t, NOW - timedelta(seconds=45))
    w.slots[c.key] = batch(c.key, NOW - timedelta(seconds=505))
    c.main_times = [measured] if measured else []

    def repair(*a, **kw):
        assert kw["renew"] and c.audit["news_checks"][-1]["stage"] == stage
        w.slots[c.key] = batch(c.key, clock(), 41)
        return c.pickup()

    def live(*a):
        clock.return_value += timedelta(seconds=delay)
        market(t, clock())
        return "new"

    t.live_frame = live
    w.manual_or_cached = Mock(side_effect=repair)
    assert c.handover(None, "old") == ("batch41", c.meta, "new")
    assert c.news_valid() and w.manual_or_cached.call_count == 1
    assert c.audit["news_checks"][-1]["seconds"] >= 585
    assert t.data["news_preparation"]["preparation_id"] == 41


def test_incomplete_market_does_not_mask_expired_news():
    c = make()
    market(c.team)
    c.team.snapshot["overview"]["complete"] = False
    c.worker.slots[c.key] = batch(c.key, NOW - timedelta(seconds=580))
    c.text, c.meta = c.pickup()
    c.clock.return_value += timedelta(seconds=25)
    c.running = True
    assert c.reason(dict(tool_calls=[plan(c)]), final=True) == "news_expired"
    assert c.audit["news_signal"] == "news_expired"
    assert c.reason(dict(tool_calls=[]), final=True) is None
    c.team.data["review"] = {"verdict": "RECHECK"}
    assert not c.reason(dict(tool_calls=[plan(c)]), final=True)


def test_timing_and_safe_audit(api):
    c = make()
    t = c.team
    t.settings.llm_model = "model"
    with session_scope() as db:
        for model, profile, ms in [
            ("model", t.profile_for(300), 169168),
            ("other", t.profile, 270000),
            ("model", "different", 240000),
        ]:
            r = StrategyRun(status="completed")
            db.add(r)
            db.flush()
            payload = dict(
                analysis_outcome=dict(status="completed", notes=["private"]),
                plans=[],
                usage=dict(stages=dict(strategy=dict(ms=ms))),
                snapshot=dict(
                    overview=dict(
                        phase="pre",
                        quotes=[{"symbol": "private"}],
                        missing=["private"],
                        filtered=dict(clock=1),
                    ),
                    historical_close=dict(
                        date="2026-12-28", quotes=[{"symbol": "private"}]
                    ),
                ),
            )
            db.add(
                ResearchRecord(
                    run_id=r.id, model=model, profile=profile, payload=payload
                )
            )
        db.flush()
        info = inspect_run(db.connection().connection.driver_connection, r.id)
        assert "private" not in str(info)
        assert (
            info["market"]["missing"] == 1
            and info["history"]["quotes"] == 1
            and info["plans"] == 0
        )
    c.load_review_times()
    assert c.main_times == [169.168] and c.news_reserve() == 191.08


def fixture_db(tmp_path, options):
    p = tmp_path / "fixture.sqlite3"
    with closing(sqlite3.connect(p)) as db, db:
        for table in [
            "app_settings",
            "strategy_schedules",
            "memory_items",
            "memory_activities",
            "memory_dreams",
            "trade_intents",
        ]:
            db.execute(f"CREATE TABLE {table}(id integer primary key,value text)")
            db.execute(f"INSERT INTO {table} values (1,'unchanged')")
        db.execute("CREATE TABLE research_config(id integer primary key,options json)")
        db.execute(
            "CREATE TABLE self_select_intents(id,symbol,operation,run_id,status,note,request_time,verified_at,updated_at)"
        )
        db.execute(
            "CREATE TABLE tool_invocation_logs(id,provider,operation,request_summary,status,status_code,duration_ms,response_size,error_summary,created_at)"
        )
        if options is not None:
            db.execute(
                "INSERT INTO research_config values(1,?)",
                (json.dumps(options, ensure_ascii=False),),
            )
    return p


@pytest.mark.parametrize("config", [None, {}, dict(max_age=300), dict(max_age=600)])
def test_upgrade_and_restore_only_age(tmp_path, config):
    if config is not None:
        config.update(
            tokens=5000000, collaborate=True, models={"jin10": "x", "cls": "y"}
        )
    path = fixture_db(tmp_path, config)
    original = upgrade.records(path)
    result = upgrade.transition(path, original)
    assert Options.model_validate(upgrade.options(result)).max_age == 600
    assert upgrade.options(result) == (
        dict(config, max_age=600) if config and "max_age" in config else (config or {})
    )
    assert upgrade.transition(path, result) == result
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("insert into trade_intents values (2,'later')")
    restored = upgrade.transition(path, upgrade.records(path), restore=original)
    assert restored[:2] == original[:2] and restored[2] != original[2]


def test_ttl_upgrade_stops_on_drift(tmp_path):
    path = fixture_db(tmp_path, {"max_age": 300})
    original = upgrade.records(path)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("insert into memory_items values (2,'later')")
    with pytest.raises(RuntimeError, match="记录有变化"):
        upgrade.transition(path, original)
    assert upgrade.options(upgrade.records(path)) == {"max_age": 300}


@pytest.mark.parametrize("age", [120, 1200, "300", None])
def test_ttl_upgrade_protects_custom(tmp_path, age):
    path = fixture_db(tmp_path, {"max_age": age})
    original = upgrade.records(path)
    with pytest.raises(RuntimeError, match="未覆盖"):
        upgrade.transition(path, original)
    assert upgrade.records(path) == original


def test_ttl_upgrade_stops_on_trigger(tmp_path):
    path = fixture_db(tmp_path, {"max_age": 300})
    with closing(sqlite3.connect(path)) as db, db:
        db.execute(
            "create trigger injected after update on research_config begin delete from app_settings; end"
        )
    before = upgrade.records(path)
    with pytest.raises(RuntimeError, match="额外触发器"):
        upgrade.transition(path, before)
    assert upgrade.records(path) == before


def test_same_closed_snapshot_reused_only_for_matching_list(monkeypatch, calendar):
    c = make(DUE.replace(hour=16))
    pin(monkeypatch, c.clock)
    t = c.team
    monkeypatch.setattr(
        tm,
        "get_settings",
        lambda: SimpleNamespace(gotdx_url="offline", mx_breadth=False),
    )
    monkeypatch.setattr(
        feed,
        "watch_report",
        lambda *args: dict(
            complete=True,
            as_of=c.clock().isoformat(),
            total=1,
            quotes=[dict(symbol="600988")],
            missing=[],
            auction_missing=[],
            issues=[],
        ),
    )
    monkeypatch.setattr(
        feed, "request", Mock(return_value=bars("2026-12-29", c.clock()))
    )
    t.read = Mock(return_value=dict(total=1, codes=["600988"]))
    t.options.collaborate = False
    t.collect(None, c.meta)
    t.live_frame(None, c.meta)
    assert t.snapshot["historical_close"]["complete"] and feed.request.call_count == 1
    t.read.return_value = dict(total=1, codes=["600000"])
    t.live_frame(None, c.meta)
    assert (
        not t.snapshot["historical_close"]["complete"] and feed.request.call_count == 2
    )
