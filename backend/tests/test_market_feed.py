"""All network traffic in these tests uses MockTransport. No remote orders."""

from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock
import httpx
import pytest
from app.services.research import market_feed as feed, breadth_feed as breadth
from app.services.research.team import Team
from app.services.research.simulator import experiment, Experiment
from app.services.service_values import SHANGHAI_TZ
from scripts.audit_market import probe
from skills.mx_core.history_audit import audit_history
from skills.mx_core.execution import _extract_self_select_rows, mx_execution_service
from test_portfolio_lab import record

NOW = datetime(2026, 1, 5, 9, 22, 0, tzinfo=SHANGHAI_TZ)
CODES = [str(600000 + i) for i in range(89)]


def client(handler):
    def serve(req):
        assert req.method == "GET" and "apikey" not in req.headers
        result = handler(req.url.path, req.url.params)
        if isinstance(result, httpx.Response):
            return result
        return httpx.Response(
            200,
            json=dict(
                source="gotdx",
                received_at=datetime.now(SHANGHAI_TZ).isoformat(),
                **result,
            ),
        )

    return httpx.Client(
        base_url="http://test.invalid", transport=httpx.MockTransport(serve)
    )


def quote(c):
    return dict(
        symbol=c,
        clock="09:21:30.000",
        price=11,
        prev_close=10,
        auction_state="undated",
        auction=[dict(Time="09:21:30", Price=10.8, Matched=100, Unmatched=20, Flag=-1)],
    )


def test_all_watchlist_batches_and_auction():
    batches = []

    def call(route, p):
        batch = p["symbols"].split(",")
        batches.append(len(batch))
        return dict(server_day=20260105, items=[quote(c) for c in reversed(batch)])

    with client(call) as c:
        r = feed.overview(c, CODES, NOW, auction=True)
    assert r["complete"] and batches == [40, 40, 9] and len(r["quotes"]) == 89
    assert r["quotes"][0]["price"] is None
    assert r["quotes"][0]["auction"]["side"] == "卖"
    assert r["quotes"][0]["auction"]["matched"] == 100


@pytest.mark.parametrize(
    "reason",
    ["yesterday", "stale", "future", "clock", "wrong_code", "duplicate", "unavailable"],
)
def test_never_substitute_missing_or_stale_quotes(reason):
    q = quote(CODES[0])
    if reason == "stale":
        q["auction"][0]["Time"] = "09:15:30"
    if reason == "future":
        q["auction"][0]["Time"] = "09:25:00"
    if reason == "clock":
        q["clock"] = "15:00:00"
    if reason == "unavailable":
        q["auction_state"] = "unavailable"
    if reason == "wrong_code":
        q["symbol"] = CODES[2]
    with client(
        lambda *_: dict(
            server_day=20260104 if reason == "yesterday" else 20260105,
            items=[q, q] if reason == "duplicate" else [q],
        )
    ) as c:
        r = feed.overview(c, CODES[:1], NOW, auction=True)
    assert not r["complete"]
    if reason == "clock":
        assert r["missing"] == CODES[:1] and r["auction_only"][0]["symbol"] == CODES[0]
    else:
        assert r["auction_missing"] == CODES[:1]


def test_watchlist_does_not_disappear_on_error():
    assert (
        _extract_self_select_rows(
            {"data": {"allResults": {"result": {"total": 89, "dataList": []}}}}
        )
        is None
    )
    with pytest.raises(feed.FeedError):
        feed.watch_codes(dict(codes=["600000"], total=2))
    with client(lambda *_: httpx.Response(502, text="upstream_unavailable")) as c:
        result = feed.overview(c, CODES[:3], NOW)
    assert (
        not result["complete"]
        and result["missing"] == CODES[:3]
        and "上游" in result["issues"][0]
    )


def test_mx_history_consistency_and_time():
    row = dict(
        id="X",
        time=1736000000,
        secCode="600000",
        drt=1,
        count=100,
        status=4,
        tradeCount=100,
        tradePrice=1100,
        priceDec=2,
    )
    doc = lambda *rows: dict(data=dict(orders=list(rows), totalNum=len(rows)))
    full = doc(row, dict(row, id="Y", time=1736200000, status=8, tradeCount=0))
    assert audit_history(full, doc(row)) == dict(
        ok=True, historical=True, multiple_days=True, matched_fills=True
    )
    assert not audit_history(full, doc(dict(row, tradeCount=99)))["ok"]
    assert not audit_history(full, doc(dict(row, tradePrice=10)))["ok"]
    assert not audit_history(full, doc())["ok"]
    assert not audit_history(dict(data=dict(orders=[], totalNum=5)), doc())["ok"]


def test_bars_sanity_and_local_simulation():
    bars = [
        dict(time=f"2026-01-0{d} 09:31:00", price=d + 5, volume=5000) for d in (5, 6)
    ]
    data = dict(symbol="600001", period="1m", unit="shares", adjust="none", rows=bars)
    with client(lambda *_: data) as c:
        r = feed.history(c, record)
        result = experiment(Experiment(csv_text=r["csv_text"]), record, [])
        assert r["gaps"] and result["trials"][0]["orders"] == 2
        for override in (
            dict(unit="lots"),
            dict(period="day"),
            dict(symbol="600002"),
            dict(rows=bars + bars),
            dict(rows=[dict(bars[0], time="2026-01-05 12:30:00")]),
        ):
            data.clear()
            data.update(
                dict(
                    symbol="600001",
                    period="1m",
                    unit="shares",
                    adjust="none",
                    rows=bars,
                )
            )
            data.update(override)
            with pytest.raises(ValueError):
                feed.history(c, record)


def test_probe_distinguishes_gateway_from_upstream():
    with client(
        lambda route, p: (
            dict(service="aniu-marketd", version=1)
            if route == "/health"
            else httpx.Response(502)
        )
    ) as c:
        r = probe(c, "600000", NOW)
    assert r["gateway"] and not r["quote"] and not r["minutes"] and "上游" in r["error"]


def pool(keyword, rows):
    return {
        "data": {
            "data": dict(
                responseCode="100",
                executionTime="2026-01-05 12:10:00",
                responseConditionList=[
                    dict(describe="证券类型包含A股"),
                    dict(describe=keyword),
                ],
                securityCount=len(rows),
                allResults=dict(
                    result=dict(
                        dataList=rows, total=len(rows), totalRecordCount=len(rows)
                    )
                ),
            )
        }
    }


def mock_market():
    def dto(pairs):
        names = dict(pairs)
        return dict(
            entityName="2026-01-05(日)",
            rawTable={
                "headName": ["上证指数", "东方财富全A(沪深京)(800004.EI)(指数)"],
                **{k: ["99", v] for k, v in pairs},
            },
            nameMap={k: k for k in names},
        )

    today = "2026-01-05"
    yesterday = "2025-12-31"

    def streak(day, n):
        return {
            "SECURITY_CODE": "600000",
            f"010000_LIMIT_UP_DAYS<70>{{{day}}}": str(n),
            f"010000_IS_LIMIT_UP<70>{{{day}}}": "涨停",
        }

    data = [
        {
            "data": {
                "data": {
                    "searchDataResultDTO": {
                        "dataTableDTOList": [
                            dto([("上涨家数", "50家"), ("下跌家数", "60")]),
                            dto([("涨停家数", "1"), ("跌停家数", "2")]),
                        ]
                    }
                }
            }
        },
        pool("今日涨停", [streak(today, 3)]),
        pool("昨日涨停", [{**streak(yesterday, 2), "CHG<70>{2026-01-05}": "10.00"}]),
        pool(
            "今日曾涨停",
            [
                {
                    "SECURITY_CODE": "600009",
                    "010000_HAD_LIMIT_UP<70>{2026-01-05}": "是",
                    "010000_IS_LIMIT_UP<70>{2026-01-05}": "未涨停",
                }
            ],
        ),
    ]
    fn = lambda q: data[breadth.QUERIES.index(q)]
    return data, SimpleNamespace(query_market=fn, screen_stocks=fn)


def test_mx_full_universe_and_incomplete_pools(monkeypatch):
    monkeypatch.setattr(breadth, "previous_day", lambda _: "2025-12-31")
    data, mx = mock_market()
    now = NOW.replace(hour=12, minute=10)
    r = breadth.collect(mx, now)
    assert r["ready"] and r["values"] == dict(
        up=50,
        down=60,
        limit_up=1,
        limit_down=2,
        height=3,
        broken=1,
        eligible=1,
        promoted=1,
        high_count=1,
        high_loss=0,
    )
    data[3]["data"]["data"]["allResults"]["result"]["total"] = 999
    partial = breadth.collect(mx, now)
    assert not partial["ready"] and "broken" in partial["missing"]
    data[1]["data"]["data"]["executionTime"] = "2026-01-04 15:00:00"
    assert "height" in breadth.collect(mx, now)["missing"]
    assert not breadth.collect(mx, NOW)["ready"]


def test_analysis_preloads_without_prompt_rewrite_and_blocks_stale_watch(
    api, monkeypatch
):
    from app.services.research import team

    conf = SimpleNamespace(gotdx_url="http://test.invalid", mx_breadth=False)
    monkeypatch.setattr(team, "get_settings", lambda: conf)
    settings = SimpleNamespace(
        run_type="analysis", system_prompt="original", task_prompt="keep"
    )
    t = Team(1, settings, Mock(), None)
    t.read = Mock(return_value={"total": 1, "codes": ["600000"]})
    monkeypatch.setattr(
        feed,
        "watch_report",
        lambda *_: dict(
            quotes=[dict(symbol="600000")],
            total=1,
            complete=True,
            missing=[],
            auction_missing=[],
            issues=[],
        ),
    )
    assert "600000" in t.collect(None, {})
    assert settings.task_prompt == "keep" and settings.system_prompt == "original"
    decision = dict(
        tool_calls=[
            dict(
                name="mx_get_self_selects",
                arguments={},
                result=dict(ok=True, result=dict(total=0, codes=[])),
            )
        ],
        plan_revisions=[dict(revision=1)],
        data_validation_passed=True,
    )
    t.validate(decision)
    assert (
        not decision["data_validation_passed"]
        and "gotdx_overview" in decision["missing_required_tools"]
    )


def test_authenticated_market_routes(api, monkeypatch):
    from app.services.research import market_feed

    monkeypatch.setattr(
        market_feed, "gateway", lambda: client(lambda *_: httpx.Response(502))
    )
    base = "/api/aniu/research/market/overview"
    assert api.post(base, json=dict(symbols=["bad"])).status_code == 422
    r = api.post(base, json=dict(symbols=["600000"]))
    assert r.status_code == 200 and not r.json()["complete"]


def test_auction_0920_comparison_and_quiet_period():
    item = quote(CODES[0])
    item["clock"] = "09:25:00"
    item["auction"][0]["Time"] = "09:25:00"
    item["auction"].insert(
        0, dict(Time="09:19:59", Price=10, Matched=10, Unmatched=10, Flag=1)
    )
    with client(lambda *_: dict(server_day=20260105, items=[item])) as c:
        result = feed.overview(c, CODES[:1], NOW.replace(minute=29), auction=True)
    value = result["quotes"][0]["auction"]
    assert value["matched"] == 100 and value["after_0920_change"] == pytest.approx(0.08)
    assert result["complete"]


def test_delayed_count_only_confirms_positive_match():
    payload = {"data": {"rows": [{"code": "600000"}], "total": 0}}
    mx = Mock()
    mx.get_self_selects.return_value = payload
    read = mx_execution_service._read_self_select_state
    assert read(mx) is None
    assert read(mx, positive_target=("600000", "")) is not None
    assert read(mx, positive_target=("600002", "")) is None
    for count in (2, -1, "wrong"):
        payload["data"]["total"] = count
        assert read(mx, positive_target=("600000", "")) is None


def test_bad_gateway_config_returns_error(monkeypatch):
    for url in (
        "http://[x",
        "http://example.invalid:bad",
        "https://:pw@example.invalid",
    ):
        monkeypatch.setattr(
            feed, "get_settings", lambda: SimpleNamespace(gotdx_url=url)
        )
        with pytest.raises(feed.FeedError):
            feed.gateway()


def test_probe_checks_heartbeat_and_minute_records_independently():
    def respond(route, params):
        if route == "/health":
            return dict(service="aniu-marketd", version=1)
        if route == "/v1/heartbeat":
            return dict(server_day=20260105)
        if route == "/v1/overview":
            return httpx.Response(502, text="upstream_connect_failed")
        return dict(
            symbol="600000",
            period="1m",
            unit="shares",
            adjust="none",
            rows=[dict(time="2026-01-05 12:01:00", price=10, volume=100)],
        )

    with client(respond) as c:
        result = probe(c, "600000", NOW)
    assert result["gateway"] and result["heartbeat"] and result["same_day"]
    assert not result["quote"] and "候选节点" in result["quote_issues"][0]
    assert not result["minutes"] and "时间" in result["error"]


def minute_fixture(
    monkeypatch, clock, bars, code="600988", delay=0, quote_clock=None, minute_path=None
):
    received = datetime.fromisoformat("2026-12-24T" + clock).replace(tzinfo=SHANGHAI_TZ)
    local = received + timedelta(seconds=delay)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return local.astimezone(tz)

    monkeypatch.setattr(feed, "datetime", Clock)

    def respond(route, params):
        doc = {
            "symbol": code,
            "unit": "shares",
            "period": "1m",
            "adjust": "none",
            "rows": bars,
        }
        if minute_path:
            doc["minute_path"] = minute_path
        if quote_clock:
            doc.update(
                as_of="2026-12-24T" + quote_clock + "+08:00", clock_source="quote"
            )
        if route == "/health":
            body = {"service": "aniu-marketd", "version": 1}
        elif route == "/v1/heartbeat":
            body = {"server_day": 20261224}
        elif route == "/v1/overview":
            item = dict(quote(code), clock=quote_clock or clock)
            if params.get("minutes") == "1":
                item["minutes"] = {**doc, "rows": bars[-3:]}
            body = {"server_day": 20261224, "items": [item]}
        elif route == "/v1/indices":
            body = {"server_day": 20261224, "indices": {}}
        else:
            assert route == "/v1/minutes" and params["symbol"] == code
            body = doc
        return httpx.Response(
            200, json=dict(source="gotdx", received_at=received.isoformat(), **body)
        )

    return client(respond), local


def minute_row(clock, **overrides):
    return {
        "time": "2026-12-24 " + clock,
        "price": 34.27,
        "volume": 100400,
        **overrides,
    }


def session_rows(day, count=240):
    rows = []
    for i in range(count):
        start = (
            datetime(2026, 12, day, 9, 30) if i < 120 else datetime(2026, 12, day, 13)
        )
        end = start + timedelta(minutes=i % 120 + 1)
        rows.append({"time": end.isoformat(sep=" "), "price": 10.0, "volume": 100})
    return rows


@pytest.mark.parametrize(
    "code,received,quote_clock,closed,tail",
    [
        ("600988", "10:13:35", None, 43, "10:14:00"),
        ("600000", "10:13:36", None, 43, "10:14:00"),
        ("600988", "14:29:41", "14:29:39", 209, "14:30:00"),
        ("600000", "14:29:43", "14:29:41", 209, "14:30:00"),
    ],
)
def test_identical_clocks_skip_only_the_open_bar(
    monkeypatch, code, received, quote_clock, closed, tail
):
    # Reconstruct the two captures, including three full days and a forming bar.
    bars = [row for day in (21, 22, 23) for row in session_rows(day)]
    bars.extend(session_rows(24, closed + 1))
    if quote_clock:
        for row in bars:
            row["is_closed"] = row is not bars[-1]
    c, now = minute_fixture(monkeypatch, received, bars, code, quote_clock=quote_clock)
    with c:
        audit = probe(c, code, now)
        assert audit["minutes"], audit
        stats = audit["minute_stats"]
        assert stats["received"] == 720 + closed + 1
        assert stats["accepted"] == 720 + closed
        assert stats["forming"] == 1
        assert audit["ai_minutes"]["rows"][-1]["is_closed"] is False
        assert audit["backtest_excludes_forming"] is True
        assert stats["skipped_unclosed"] == "2026-12-24 " + tail
        assert audit["gaps"] == []
        assert stats["coverage"]["2026-12-24"] == dict(
            closed=closed, expected=closed, missing=0
        )
        del bars[:720]
        data = feed.load_minutes(c, [code], now.date(), now.date())
    lines = data["csv_text"].splitlines()
    assert not data["gaps"] and len(lines) == closed + 1
    assert lines[-1].split(",")[1] == bars[-2]["time"]
    assert tail not in data["csv_text"]


@pytest.mark.parametrize(
    "quote_clock,received,expected",
    [
        ("09:25:00", "09:25:00", 0),
        ("09:30:59", "09:31:01", 0),
        ("09:31:00", "09:31:00", 1),
        ("11:29:59", "11:30:01", 119),
        ("11:30:00", "11:30:00", 120),
        ("12:15:00", "12:15:00", 120),
        ("13:00:59", "13:01:01", 120),
        ("13:01:00", "13:01:00", 121),
        ("14:59:59", "15:00:01", 239),
        ("15:00:00", "15:00:00", 240),
        ("15:10:00", "15:10:00", 240),
    ],
)
def test_gap_cutoffs_use_snapshot_not_delivery(
    monkeypatch, quote_clock, received, expected
):
    bars = [
        dict(row, is_closed=True)
        for row in session_rows(23) + session_rows(24, expected)
    ]
    c, now = minute_fixture(monkeypatch, received, bars, quote_clock=quote_clock)
    start = now.date() - timedelta(days=1)
    with c:
        data = feed.load_minutes(c, ["600988"], start, now.date())
        assert not data["gaps"]
        coverage = data["minute_stats"]["600988"]["coverage"]
        assert coverage["2026-12-23"]["expected"] == 240
        assert coverage["2026-12-24"] == dict(
            closed=expected, expected=expected, missing=0
        )
        if expected:
            bars.pop()
            data = feed.load_minutes(c, ["600988"], start, now.date())
            assert data["gaps"] == [
                f"600988 2026-12-24 · {expected - 1}/{expected} 条，缺 1 条"
            ]


def test_real_gap_survives_opening_prints_and_forming_bar(monkeypatch):
    bars = session_rows(24, 210)
    del bars[30]
    bars.extend([minute_row("09:30:00"), minute_row("13:00:00")])
    bars.sort(key=lambda row: row["time"])
    c, now = minute_fixture(monkeypatch, "14:29:39", bars)
    with c:
        data = feed.load_minutes(c, ["600988"], now.date(), now.date())
    assert data["gaps"] == ["600988 2026-12-24 · 208/209 条，缺 1 条"]
    assert "14:30:00" not in data["csv_text"]


def test_gap_check_includes_absent_trading_days_and_ignores_weekend(monkeypatch):
    bars = session_rows(21) + session_rows(23)
    c, now = minute_fixture(monkeypatch, "12:30:00", bars)
    with c:
        report = probe(c, "600988", now)
    assert report["gaps"] == [
        "600988 2026-12-22 · 0/240 条，缺 240 条",
        "600988 2026-12-24 · 0/120 条，缺 120 条",
    ]


@pytest.mark.parametrize(
    "clock,tail,delay,skipped",
    [
        ("10:13:59", "10:14:00", 2, True),
        ("10:14:01", "10:14:00", -2, False),
        ("10:14:00", "10:14:00", 0, False),
        ("11:29:55", "11:30:00", 0, True),
        ("11:30:00", "11:30:00", 0, False),
        ("13:00:00", "13:01:00", 0, True),
        ("14:59:59", "15:00:00", 0, True),
        ("15:00:00", "15:00:00", 0, False),
    ],
)
def test_minute_end_and_transport_delay(monkeypatch, clock, tail, delay, skipped):
    bars = [minute_row("10:13:00"), minute_row(tail)]
    c, now = minute_fixture(monkeypatch, clock, bars, delay=delay)
    with c:
        data = feed.load_minutes(c, ["600988"], now.date(), now.date())
    assert (tail not in data["csv_text"]) == skipped


@pytest.mark.parametrize(
    "clock,tail",
    [
        ("10:13:35", [minute_row("10:14:00", is_closed="false")]),
        ("10:13:35", [minute_row("10:14:00"), minute_row("10:12:00")]),
        ("10:13:35", [minute_row("10:14:00")] * 2),
        ("10:13:35", [minute_row("10:14:00", price=0)]),
        ("10:13:35", [minute_row("10:14:00", volume=-1)]),
        ("10:13:35", [minute_row("10:14:00", volume=True)]),
    ],
)
def test_open_bar_exception_is_narrow(monkeypatch, clock, tail):
    c, now = minute_fixture(monkeypatch, clock, [minute_row("10:13:00"), *tail])
    with c, pytest.raises(feed.FeedError):
        feed.load_minutes(c, ["600988"], now.date(), now.date())


def test_no_closed_bar_is_live_only(monkeypatch):
    c, now = minute_fixture(monkeypatch, "09:30:22", [minute_row("09:31:00")])
    with c:
        report = probe(c, "600988", now)
        assert report["minutes"] and not report["has_closed_minutes"]
        assert report["ai_minutes"]["rows"][-1]["is_closed"] is False
        with pytest.raises(feed.FeedError, match="未收盘"):
            feed.load_minutes(c, ["600988"], now.date(), now.date())


def test_stale_response_still_fails_before_minute_filter(monkeypatch):
    bars = [minute_row("10:13:00"), minute_row("10:14:00")]
    c, now = minute_fixture(monkeypatch, "10:13:35", bars, delay=61)
    with c, pytest.raises(feed.FeedError, match="时钟不同步"):
        feed.load_minutes(c, ["600988"], now.date(), now.date())


@pytest.mark.parametrize(
    "clock,end,quarantined",
    [
        ("10:13:01", "10:15:00", 0),
        ("10:13:00", "10:15:00", 0),
        ("10:12:59", "10:15:00", 1),
        ("12:59:59", "13:00:00", 1),
    ],
)
def test_120_second_boundary_does_not_expand_replay(
    monkeypatch, clock, end, quarantined
):
    bars = [minute_row("10:12:00"), minute_row(end, is_closed=True)]
    c, now = minute_fixture(monkeypatch, clock, bars)
    with c:
        data = feed.load_minutes(c, ["600988"], now.date(), now.date(), audit=True)
    counts = data["minute_stats"]["600988"]
    assert counts["quarantined"] == quarantined
    assert counts["forming"] == 1 - quarantined
    assert counts["accepted"] == 1 and end not in data["csv_text"]
    if not quarantined:
        assert counts["latest"]["is_closed"] is False
        assert "time_warning" in counts["latest"]


def test_quote_clock_controls_closure_even_across_delivery_boundary(monkeypatch):
    bars = [
        minute_row("10:13:00", is_closed=True),
        minute_row("10:14:00", is_closed=False),
        minute_row("10:15:00", is_closed=False),
    ]
    c, now = minute_fixture(monkeypatch, "10:14:01", bars, quote_clock="10:13:59")
    with c:
        report = probe(c, "600988", now)
        data = feed.load_minutes(c, ["600988"], now.date(), now.date())
    assert [b["is_closed"] for b in report["ai_minutes"]["rows"]] == [
        True,
        False,
        False,
    ]
    assert report["minute_stats"]["clock_source"] == "quote"
    assert report["minute_stats"]["forming"] == 2
    assert "10:14:00" not in data["csv_text"] and "10:15:00" not in data["csv_text"]


def test_backend_clock_behind_does_not_reject_entire_batch(monkeypatch):
    bars = [
        minute_row("10:14:00", is_closed=True),
        minute_row("10:15:00", is_closed=False),
    ]
    c, now = minute_fixture(
        monkeypatch, "10:14:01", bars, delay=-2, quote_clock="10:14:01"
    )
    with c:
        result = probe(c, "600988", now)
    assert result["minutes"] and result["minute_stats"]["accepted"] == 1
    assert result["minute_stats"]["forming"] == 1


def test_forming_flag_never_promoted_on_later_read(monkeypatch):
    bars = [minute_row("10:12:00"), minute_row("10:13:00", is_closed=False)]
    c, now = minute_fixture(monkeypatch, "10:13:35", bars)
    with c:
        data = feed.load_minutes(c, ["600988"], now.date(), now.date())
    assert "10:13:00" not in data["csv_text"]


def test_live_only_context_reaches_analysis_and_trade_but_not_shadow(monkeypatch):
    from app.services.research import team, variants

    cfg = SimpleNamespace(gotdx_url="http://test.invalid", mx_breadth=False)
    monkeypatch.setattr(team, "get_settings", lambda: cfg)
    for mode in ("analysis", "trade"):
        bars = [minute_row("10:14:00", is_closed=False, amount=3441308)]
        minute_fixture(monkeypatch, "10:13:35", bars, quote_clock="10:13:33")
        monkeypatch.setattr(team, "datetime", feed.datetime)
        monkeypatch.setattr(feed, "gateway", lambda: minute_fixture(
            monkeypatch, "10:13:35", bars, quote_clock="10:13:33"
        )[0])
        settings = SimpleNamespace(
            run_type=mode, prompt_templates={"agent_stocks_guidance": "test"}
        )
        obj = Team(1, settings, Mock(), None)
        obj.read = Mock(return_value={"total": 1, "codes": ["600988"]})
        context = obj.collect(None, {})
        assert obj.snapshot["overview"]["complete"]
        assert '"is_closed":false' in context and "只供盘中分析" in context
        live = obj.snapshot["intraday_minutes"]["by_symbol"]["600988"]
        assert live["rows"][0]["amount"] == 3441308
        assert live["rows"][0]["status"] == "forming"
        frozen = {k: v for k, v in obj.snapshot.items() if k in variants.FROZEN}
        assert "intraday_minutes" not in frozen and "is_closed" not in str(frozen)


def test_no_bad_minute_fallback_to_ai(monkeypatch):
    bars = [minute_row("10:14:00", is_closed=False, price=-1)]
    c, now = minute_fixture(monkeypatch, "10:13:35", bars, quote_clock="10:13:33")
    with c:
        r = feed.overview(c, ["600988"], now, minutes=True)
    assert r["complete"] and r["intraday_minutes"]["missing"] == ["600988"]
    assert not r["intraday_minutes"]["by_symbol"]
    assert r["intraday_minutes"]["errors"]["600988"] == "stale_or_invalid"


def test_simulator_and_extractor_block_explicitly_unclosed_inputs():
    from app.services.research.history import extract
    from app.services.research.simulator import parse

    header = "symbol,time,price,volume,is_closed\n"
    line = "600988,2026-01-05 10:14:00,34.27,100400,"
    for flag in ("false", "0", "", "unknown"):
        with pytest.raises(ValueError, match="未确认收盘"):
            parse(Experiment(csv_text=header + line + flag))
    assert len(parse(Experiment(csv_text=header + line + "true"))) == 1
    rows = [
        dict(minute_row("10:13:00"), symbol="600988", is_closed=True),
        dict(minute_row("10:14:00"), symbol="600988", is_closed=False),
    ]
    day = datetime(2026, 12, 24).date()
    csv = extract({"data": rows}, ["600988"], day, day)
    assert "10:13:00" in csv and "10:14:00" not in csv
    table = {
        "headName": [r["time"] for r in rows],
        "收盘价": [34.2, 34.3],
        "成交量(股)": [100, 200],
        "is_closed": [True, False],
    }
    dto = {"table": table, "code": "600988", "nameMap": {}}
    payload = {"data": {"data": {"searchDataResultDTO": {"dataTableDTOList": [dto]}}}}
    assert extract(payload, ["600988"], day, day).splitlines()[1:] == [
        "600988,2026-12-24 10:13:00,34.2,100"
    ]


@pytest.mark.parametrize("code", ["600988", "600000"])
def test_security_bars_keep_live_status_out_of_replay(monkeypatch, code):
    bars = [
        minute_row("14:20:00", is_closed=True),
        minute_row("14:21:00", is_closed=False),
    ]
    c, now = minute_fixture(
        monkeypatch,
        "14:20:03",
        bars,
        code,
        quote_clock="14:20:00",
        minute_path="security_bars",
    )
    with c:
        report = probe(c, code, now)
        replay = feed.load_minutes(c, [code], now.date(), now.date())
    assert report["ai_minutes"]["minute_path"] == "security_bars"
    assert report["ai_minutes"]["rows"][-1]["is_closed"] is False
    assert report["minute_stats"]["minute_path"] == "security_bars"
    assert (
        report["backtest_excludes_forming"] and report["minute_stats"]["accepted"] == 1
    )
    assert "14:20:00" in replay["csv_text"] and "14:21:00" not in replay["csv_text"]


@pytest.mark.parametrize(
    "reason,issue",
    [
        ("no_bars_both", "no_bars_both"),
        ("upstream_timeout", "upstream_timeout"),
        ("invalid_data", "invalid_data"),
        ("unavailable", "unavailable"),
        ("unknown raw message", "unavailable"),
        (None, "missing_minutes"),
    ],
)
def test_probe_explains_empty_minutes_without_losing_quote(monkeypatch, reason, issue):
    now = NOW.replace(hour=14, minute=20, second=3)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz)

    monkeypatch.setattr(feed, "datetime", Clock)

    def respond(req):
        if req.url.path == "/health":
            data = dict(
                service="aniu-marketd",
                version=1,
                minute_capability="history+security_bars",
            )
        elif req.url.path == "/v1/heartbeat":
            data = dict(server_day=20260105)
        elif req.url.path == "/v1/overview":
            item = dict(quote("600988"), clock="14:20:00.000")
            if reason:
                item["minute_error"] = reason
            data = dict(server_day=20260105, items=[item])
        else:
            assert req.url.path == "/v1/minutes"
            return httpx.Response(502, text="no_bars_both")
        return httpx.Response(
            200, json=dict(source="gotdx", received_at=now.isoformat(), **data)
        )

    with httpx.Client(
        base_url="http://test.invalid:18765", transport=httpx.MockTransport(respond)
    ) as c:
        report = probe(c, "600988", now)
    assert (
        report["gateway_port"] == 18765
        and report["minute_capability"] == "history+security_bars"
    )
    assert report["quote"] and not report["minutes"]
    assert report["ai_minutes"] is None and report["ai_minute_error"] == issue
    assert "均未返回" in report["error"] and "unknown raw message" not in str(report)


def test_vwap_requires_verified_complete_closed_session_metadata():
    ref = datetime.fromisoformat("2026-12-24T09:32:35+08:00")
    metric = dict(scope="closed_regular_session_minutes", as_of=ref.isoformat(),
                  closed_minutes=2, expected_minutes=2, volume_shares=400,
                  amount_yuan=4300, price=10.75)
    doc = dict(closed_session_vwap=metric, quarantined=0)
    assert feed._verified_closed_vwap(doc, ref, dict(low=10, high=11))["price"] == 10.75
    for bad in (dict(closed_minutes=1), dict(expected_minutes=1), dict(price=1075),
                dict(volume_shares=4), dict(as_of="2026-12-24T09:33:00+08:00")):
        assert feed._verified_closed_vwap(dict(doc, closed_session_vwap=dict(metric, **bad)), ref, {}) is None
    assert feed._verified_closed_vwap({}, ref, {}) is None


def test_trade_minute_budget_prioritizes_holdings_orders_and_full_watch(monkeypatch):
    from app.services.research import team
    monkeypatch.setattr(team, "_safe_portfolio", lambda _: {"positions": [{"symbol":"600999.SH"}]})
    order = {"orderId":"x", "stockCode":"600998", "orderDrt":"1", "orderCount":100, "dealCount":0, "orderStatus":"2"}
    selected, omitted = team.trade_detail_codes([f"600{i:03d}" for i in range(90)], {"mx_get_orders":{"data":{"rows":[order]}}})
    assert len(selected) == 12 and selected[:2] == ["600999", "600998"]
    assert len(omitted) == 80 and set(selected).isdisjoint(omitted)


def test_nontrading_historical_close_never_claims_live_write_eligibility(monkeypatch):
    from contextlib import nullcontext
    now=datetime.fromisoformat("2026-12-26T10:00:00+08:00")
    monkeypatch.setattr(feed,"_session",lambda day:day=="2026-12-25")
    monkeypatch.setattr(feed,"gateway",lambda:nullcontext(None))
    def history(client,codes,start,end,audit=False):
        code=codes[0]
        return {"minute_stats":{code:{"coverage":{"2026-12-25":{"closed":240,"missing":0}},"forming":0,
            "latest":{"time":"2026-12-25 15:00:00","price":10.5}}}}
    monkeypatch.setattr(feed,"load_minutes",history)
    result=feed.historical_close_context(["600001"],now)
    assert result["date"]=="2026-12-25" and result["quotes"][0]["close"]==10.5
    assert "不能作为实时行情或写操作资格" in result["usage"]
