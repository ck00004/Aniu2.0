import json
from types import SimpleNamespace
import httpx
import pytest
from scripts.audit_mx import probe, BASE
from app.db.database import session_scope
from app.db.models import TradeIntent
from app.services.trade_intent_service import trade_intent_service as service
from skills.mx_core.order_schema import parse_order_snapshot, ROWS_INVALID


def row(**overrides):
    return {
        **dict(id="A1", secCode="600001", drt=1, count=100, tradeCount=100, status=4),
        **overrides,
    }


def test_probe_only_queries_readonly_endpoints():
    calls = []

    def serve(req):
        calls.append(str(req.url))
        data = [
            {"orders": [row()]},
            {"posList": [{"availCount": 0}]},
            {"totalAssets": 1},
        ]
        return httpx.Response(200, json={"code": 200, "data": data[len(calls) - 1]})

    result = probe("offline-key", httpx.MockTransport(serve))
    assert calls == [BASE + k for k in ("orders", "positions", "balance")]
    assert all(r["ok"] for r in result.values())
    assert not any(
        k in json.dumps(result) for k in ("A1", "600001", "offline-key", "totalAssets")
    )


@pytest.mark.parametrize(
    "rows,total", [([row(), row()], 2), ([row(orderId="B2")], 1), ([], 1)]
)
def test_ambiguous_pages_block(rows, total):
    assert (
        parse_order_snapshot(dict(data=dict(orders=rows, totalNum=total)))[1]
        == ROWS_INVALID
    )


def test_batch_conflict_timeout_and_return(api):
    with session_scope() as db:
        for symbol, side, oid in [("600001", "BUY", "A1"), ("600002", "SELL", "B2")]:
            db.add(
                TradeIntent(
                    signal_date="2026-01-05",
                    intent_key=symbol,
                    symbol=symbol,
                    side=side,
                    provider_order_id=oid,
                    status="submitted",
                    quantity=100,
                )
            )
    calls = []
    rows = [row(drt=2), row(id="B2", secCode="600002", drt=2, count=200)]

    def get():
        calls.append(1)
        return dict(data=dict(orders=rows))

    client = SimpleNamespace(get_orders=get)
    assert not service.reconcile_all_open_intents(client)
    assert len(calls) == 1
    rows.clear()
    service.reconcile_all_open_intents(client)
    rows.extend([row(), row(id="B2", secCode="600002", drt=2, status=7, tradeCount=25)])
    assert service.reconcile_all_open_intents(client) == {
        "filled": 1,
        "canceled_partial": 1,
    }
    assert not service.reconcile_all_open_intents(client)


@pytest.mark.parametrize(
    "payload",
    [
        {"data": [], "totalNum": 1},
        {"totalNum": 2, "data": {"orders": [row()], "totalNum": 1}},
        {"data": {"list": [], "orders": [row()]}},
        {"data": {"posList": []}},
    ],
)
def test_snapshot_rejects_incomplete_or_ambiguous_envelopes(payload):
    assert parse_order_snapshot(payload) == ([], ROWS_INVALID)
