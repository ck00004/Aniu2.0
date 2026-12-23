from types import SimpleNamespace
from unittest.mock import Mock
import json
import pytest
from test_research_desk import base
from app.db.database import session_scope
from app.db.models import ResearchRecord, StrategyRun, ShadowRecord, ReplayRecord
from app.services.research.simulator import Experiment, experiment, parse
from app.services.research.budget import Budget, Options, stage
from app.services.research.profiles import for_role
from app.services.research import variants

bars = """symbol,time,price,volume,benchmark,locked
600001,2026-01-05 09:30:00,1,2000,100,
600001,2026-01-05 09:31:00,10,1000,100,up
600001,2026-01-05 09:32:00,10,1000,100,
600001,2026-01-05 09:35:00,11,1000,101,
600001,2026-01-06 09:30:00,9,10000,101,down
600001,2026-01-06 09:31:00,12,3000,103,
"""
data = dict(
    snapshot=dict(
        as_of="2026-01-05T09:30:00+08:00", watch=["600001"], tools=[{"private": True}]
    ),
    plans=[dict(symbol="600001", action="BUY", quantity=300)],
    options=dict(collaborate=True),
    review=dict(verdict="PASS"),
    answer="after",
)
record = SimpleNamespace(payload=data, model="standard")


def test_mark_to_market_partial_and_limits():
    req = Experiment(csv_text=bars, cash=4000, fee=0, slippage=0)
    result = experiment(req, record, [])
    trial = result["trials"][0]
    assert trial["end"] == 4300
    assert [f["qty"] for f in trial["fills"]] == [100, 100, 200]
    assert trial["fills"][0]["price"] == 10 and trial["fills"][-1]["time"].startswith(
        "2026-01-06"
    )
    assert trial["drawdown"] < 0 and trial["avg_days"] == 1
    assert trial["reasons"] == {"买入受限": 1, "卖出受限": 1, "当日未成余量失效": 1}
    assert result["observations"][0]["reactions"][0]["excess"] == pytest.approx(0.09)
    assert (
        experiment(Experiment(csv_text=bars, cash=100), record, [])["trials"][0][
            "orders"
        ]
        == 0
    )
    blocked = SimpleNamespace(model="x", payload={**data, "blocked": "expired"})
    assert experiment(req, blocked, [])["trials"][0]["orders"] == 0


@pytest.mark.parametrize(
    "bad",
    [
        bars.replace("09:31", "12:40"),
        bars.replace("01-05", "01-04"),
        bars.replace("10,1000", "NaN,1000"),
        bars + bars.splitlines()[1],
    ],
)
def test_invalid_quotes(bad):
    with pytest.raises(ValueError):
        parse(Experiment(csv_text=bad))


def test_multiple_variants_isolated_and_persisted(api, monkeypatch):
    with session_scope() as db:
        r = StrategyRun(run_type="analysis")
        db.add(r)
        db.flush()
        rid = r.id
        db.add(ResearchRecord(run_id=rid, profile="p", model="m", payload=data))

    def opinion(role, inputs, *a, **kw):
        assert role == "shadow" and set(inputs) == {"as_of", "watch"}
        return {"ideas": [{"symbol": "600001", "stance": "看多"}]}

    monkeypatch.setattr(variants, "opinion", opinion)
    configs = [dict(model=m, strategy="区间突破") for m in ["one", "two"]]
    with session_scope() as db:
        opts = Options(variants=configs)
        result = variants.compare(
            db,
            rid,
            data["snapshot"],
            SimpleNamespace(llm_model="test"),
            opts,
            opts.variants,
        )
        assert all(x["ok"] for x in result)
        ids = [r.id for r in db.query(ShadowRecord).all()]
    url = base + f"/runs/{rid}/replay"
    assert (
        api.post(url, json=dict(csv_text=bars, shadow_ids=[99999])).status_code == 422
    )
    res = api.post(url, json=dict(csv_text=bars, shadow_ids=ids))
    assert res.status_code == 200 and len(res.json()["trials"]) == 3
    assert api.get(url + "s").json()[0]["id"] == res.json()["id"]
    with session_scope() as db:
        assert "csv_text" not in db.query(ReplayRecord).one().settings


def test_role_settings_and_usage(monkeypatch):
    settings = SimpleNamespace(llm_api_key="default", llm_model="main")
    opts = Options(models={"market": "local::alt"})
    monkeypatch.setenv(
        "ANIU_RESEARCH_PROVIDERS",
        json.dumps(dict(local=dict(url="http://127.0.0.1:8001/v1", key="demo"))),
    )
    cfg = for_role(settings, opts, "market")
    assert (
        cfg.llm_model == "alt"
        and cfg.llm_api_key == "demo"
        and settings.llm_api_key == "default"
    )
    b = Budget(opts)
    with stage("market"):
        b.tool("mx_query_market", {"query": "hidden"})
        b.transport(
            Mock(return_value={"usage": {"total_tokens": 20}}),
            payload={"messages": [], "model": "test"},
            timeout_seconds=2,
        )
    report = b.report()
    assert not report["active"] and report["tool_counts"] == {"market": 1}
    assert "hidden" not in str(report) and [e["kind"] for e in report["events"]] == [
        "tool",
        "start",
        "done",
    ]


def test_history_strict():
    from app.services.research.history import history

    client = Mock()
    client.query_market.return_value = {"content": "600001 价格 10"}
    with pytest.raises(ValueError):
        history(client, record)
    client.query_market.return_value = {
        "data": [
            {
                "symbol": "600001",
                "time": "2026-01-05 10:00:00",
                "price": 11,
                "volume": 5000,
            }
        ]
    }
    assert "600001,2026-01-05 10:00:00,11.0,5000" in history(client, record)
    assert all(call[0] == "query_market" for call in client.mock_calls)


def test_sequential_orders_after_decision_only_and_t1():
    req = Experiment(csv_text=bars, fee=0, slippage=0, hold=5, participation=1)

    def sell(rid, at):
        return SimpleNamespace(
            run_id=rid,
            payload=dict(
                decision_at=at,
                plans=[dict(symbol="600001", action="SELL", quantity=300)],
            ),
        )

    early = sell(2, "2026-01-05T09:32:00+08:00")
    late = sell(3, "2026-01-06T09:30:00+08:00")
    after = sell(4, "2026-01-06T09:31:00+08:00")
    result = experiment(req, record, [], [(early, []), (late, []), (after, [])])
    assert result["following_runs"] == [2, 3]
    t = result["trials"][0]
    assert t["rounds"] == 3 and t["reasons"]["T+1 或无持仓"] == 1
    assert [r["action"] for r in t["fills"]] == ["BUY", "SELL"]
    assert not t["holdings"] and t["end"] == 100600
    assert t["fills"][1]["signal"] == late.payload["decision_at"]


def test_mx_columnar_price_and_volume_require_matching_instrument_and_timestamp():
    from app.services.research.history import history

    client = Mock()

    def dto(label, value):
        return dict(
            code="600001.SH",
            table={"headName": ["2026-01-05 10:15"], "i": [value]},
            nameMap={"i": label},
        )

    tables = [dto("收盘价", "12.4"), dto("分钟成交量（手）", "10")]
    client.query_market.return_value = {
        "data": {"data": {"searchDataResultDTO": {"dataTableDTOList": tables}}}
    }
    assert "600001,2026-01-05 10:15:00,12.4,1000" in history(client, record)
    tables[1]["table"]["headName"] = ["2026-01-05 10:16"]
    with pytest.raises(ValueError):
        history(client, record)
    tables[1] = dto("累计成交量（股）", "1000")
    with pytest.raises(ValueError):
        history(client, record)


def test_missing_review_cannot_unlock_a_collaborative_plan():
    from app.services.research.simulator import _blocked

    data = dict(options={"collaborate": True}, review=None, execution=None, usage=None)
    assert _blocked(data)
    assert not _blocked(dict(data, review={"verdict": "PASS"}))
