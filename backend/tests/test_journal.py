from datetime import datetime, timezone
from time import time
from test_research_desk import base
from app.db.database import session_scope
from app.db.models import NewsEvent, StrategyRun, ResearchRecord, TradeIntent
from app.services.research import journal


def test_events_validate_corroboration_and_revision(api):
    with session_scope() as db:
        for i, (source, fp) in enumerate(
            [("jin10", "a"), ("cls", "a"), ("cls", "b")], 1
        ):
            db.add(
                NewsEvent(
                    id=i,
                    source=source,
                    day="2025-01-01",
                    feed=source,
                    external_id=str(i),
                    version=1,
                    fingerprint=fp,
                    published="10:00",
                    first_seen=int(time()),
                    kind="快讯",
                    title="test",
                    content=fp,
                )
            )
    url = base + "/events/1/reviews"

    def move(stage, revision, refs=[]):
        return api.post(
            url,
            json=dict(stage=stage, revision=revision, evidence=refs, reason="人工核验"),
        )

    assert api.get(url).json()["stage"] == "发现"
    assert move("确认", 0).status_code == 409
    assert move("验证", 0).status_code == 200
    assert move("验证", 0).status_code == 409
    assert move("确认", 1, [2]).status_code == 422
    assert move("确认", 1, [3]).status_code == 200
    assert move("跟踪", 2).status_code == 200
    assert move("兑现", 3).status_code == 200
    assert len(move("归档", 4).json()["history"]) == 5
    assert move("验证", 5).status_code == 409


def test_attribution_uses_execution_and_real_prices_only(api):
    rows = [
        dict(
            id=str(i),
            secCode="600001",
            drt=i,
            count=100,
            tradeCount=100,
            status=4,
            priceDec=2,
            tradePrice=900 + 100 * i,
            time=1704099600 + 86400 * i,
        )
        for i in (1, 2)
    ]
    fills = journal.capture({"data": {"orders": rows}})
    assert len(fills) == 2
    with session_scope() as db:
        for i, side in enumerate(("BUY", "SELL"), 1):
            r = StrategyRun(run_type="trade")
            db.add(r)
            db.flush()
            doc = dict(
                id=str(i),
                symbol="600001",
                quantity=100,
                action=side,
                opinions=[],
                evidence_ids=["E1"],
                status="current",
            )
            db.add(
                ResearchRecord(
                    run_id=r.id,
                    model="offline",
                    profile="p",
                    payload=dict(
                        observed_fills=fills if i == 2 else fills[:1],
                        snapshot=dict(
                            as_of="2024-01-02T09:30:00+08:00",
                            feeds=[dict(source="cls", events=[dict(id=1)])],
                        ),
                        dossiers=[doc],
                    ),
                )
            )
            db.add(
                TradeIntent(
                    intent_key=str(i),
                    symbol="600001",
                    signal_date="2024-01-02",
                    side=side,
                    quantity=100,
                    run_id=r.id,
                    status="filled",
                    provider_order_id=str(i),
                )
            )
    with session_scope() as db:
        portfolio = dict(
            positions_known=True, positions=[dict(symbol="600001", volume=100)]
        )
        opened = journal.open_origins(db, fills[:1], portfolio)
        assert opened["600001"][0]["plan"] == "1"
        assert not journal.open_origins(db, fills, portfolio)
    report = api.get(base + "/attribution?fee=10&slippage=10").json()
    assert report["samples"][0]["profit"] == 95.8
    assert report["samples"][0]["source"] == "cls" and report["stats"]["count"] == 1
    assert len(report["groups"]) == len(journal.DIMENSIONS)
    with session_scope() as db:
        db.query(TradeIntent).filter(TradeIntent.side == "SELL").update(
            {"status": "unknown"}
        )
    assert not api.get(base + "/attribution").json()["samples"]
    assert api.get(base + "/attribution?fee=-1").status_code == 422


def test_memory_excludes_explicitly_invalidated_from_ranked_research():
    now = datetime.now(timezone.utc)
    result = journal.rank_memory(
        [
            dict(id=i, content=t, updated_at=now.isoformat())
            for i, t in enumerate(["【失效】600001", "【错误】600001", "【策略】框架"])
        ],
        ["600001"],
        now,
    )
    assert result[0]["kind"] == "错误" and all(item["id"] != 0 for item in result)
