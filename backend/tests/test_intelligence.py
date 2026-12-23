import pytest
from test_research_desk import base
from app.services.research.intelligence import (
    classify,
    market_fields,
    dossiers,
    track_positions,
)
from datetime import datetime


def sample(day, **fields):
    return {
        **dict(
            as_of=f"2025-01-0{day}T15:00:00+08:00",
            up=2500,
            down=2200,
            limit_up=50,
            limit_down=5,
            broken=10,
            height=4,
            eligible=45,
            promoted=15,
            high_loss=3,
            high_count=10,
            leader="A",
            index_close=100,
        ),
        **fields,
    }


def test_metrics_and_import(api):
    url = base + "/breadth"
    assert api.post(url, json=[sample(1, eligible=0)]).status_code == 422
    res = api.post(url, json=[sample(1), sample(2, index_close=110)])
    assert res.status_code == 200
    data = res.json()
    assert data["rows"][0]["streak"] == 2
    assert data["validation"][0]["mean"] == pytest.approx(0.1)
    assert api.post(url, json=[sample(3), sample(1)]).status_code == 409
    assert len(api.get(url).json()["rows"]) == 2
    assert (
        classify(sample(1, eligible=0, promoted=0, high_count=0, high_loss=0))["phase"]
        == "样本不足"
    )
    now = datetime.fromisoformat(sample(1)["as_of"])
    assert market_fields({"data": sample(1)}, now)["up"] == 2500
    assert market_fields({"data": {"up": 1}}, now) is None


def test_tracking_and_decision_evidence():
    p = dict(symbol="600000.SH", volume=200, current_price=9, cost_price=10)
    snap = dict(
        as_of=sample(1)["as_of"],
        portfolio=dict(positions_known=True, positions=[p]),
        feeds=[],
        tools=[dict(ok=True, tool="mx_query_market", query="600000", id="T1")],
    )
    idea = dict(symbol="600000", stance="减弱", reason="A", invalidate="B")
    notes = dict(holdings=dict(ideas=[idea], evidence=["E1"]))
    prev = track_positions(snap, notes, {}, 1)
    p["current_price"] = 11
    snap["as_of"] = sample(2)["as_of"]
    cur = track_positions(snap, notes, prev, 2)["600000"]
    assert cur["peak"] == pytest.approx(0.1) and cur["trough"] == pytest.approx(-0.1)
    assert cur["days"] == 1 and len(cur["timeline"]) == 2
    assert (
        track_positions(
            {"as_of": snap["as_of"], "portfolio": {"positions_known": True}},
            notes,
            prev,
            2,
        )
        == {}
    )
    data = dict(
        snapshot=snap,
        plans=[dict(symbol="600000", action="SELL")],
        notes=notes,
        revisions=[dict(status="blocked")],
        plan_id="1-v2",
    )
    assert dossiers(data)[0]["evidence_ids"] == ["E1", "T1"]
    assert dossiers(data)[0]["status"] == "blocked"


def test_market_observation_uses_its_own_timestamp_and_rejects_stale_or_future():
    now = datetime.fromisoformat("2025-01-02T15:05:00+08:00")
    assert market_fields(sample(1), now) is None
    assert market_fields(sample(3), now) is None
    assert market_fields(sample(2), now)["as_of"] == sample(2)["as_of"]
    assert market_fields({**sample(2), "时间": "2025-01-02 08:00"}, now) is None
