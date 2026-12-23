"""All network traffic in these tests uses MockTransport. No remote orders."""

from datetime import datetime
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
