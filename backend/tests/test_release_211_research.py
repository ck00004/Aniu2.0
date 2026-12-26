import json
from app.services.research.team import bounded_research_notes, empty_holdings_opinion


def test_bounded_notes_preserves_role_evidence_risk_and_counterexamples():
    item = {"summary":"长摘要" * 230, "risks":["风险" * 180] * 8,
            "evidence":["market", "E123"], "ideas":[{"symbol":"600000", "reason":"观察" * 100,
            "invalidate":"反例" * 70, "stance":"观察"}] * 20}
    notes = {"market": item, "stocks": item, "holdings": {"error":"角色失败"}}
    raw = bounded_research_notes(notes)
    assert len(raw) <= 7500
    result = json.loads(raw)
    assert set(result) == set(notes) and result["holdings"]["degraded"]
    for key in ("market", "stocks"):
        note = result[key]
        assert note["evidence"] == item["evidence"] and len(note["risks"]) == 8
        assert note["risk_excerpted"] and note["omitted_ideas"] > 0
        assert all("invalidate" in idea for idea in note["ideas"])
        assert note["ideas"]
    assert len(item["ideas"]) == 20


def test_empty_account_requires_confirmed_positions_and_orders():
    p = {"positions_known":True,"position_count":0}
    assert empty_holdings_opinion(p, {"mx_get_orders":{"data":{"rows":[]}}})["mode"] == "verified_empty_account"
    assert empty_holdings_opinion(p,{}) is None
    assert empty_holdings_opinion({"positions_known":False,"position_count":0},{"mx_get_orders":{"data":{"rows":[]}}}) is None


def test_confirmed_empty_holdings_snapshot_excludes_unrelated_candidates():
    from app.services.research.team import holdings_only_snapshot
    p = {"positions_known":True,"position_count":0}
    snapshot = {"portfolio":p, "watch":["600000","600001"], "stocks":"unrelated", "as_of":"now"}
    order = {"orderId":"x", "stockCode":"600001", "orderDrt":"1", "orderCount":100, "dealCount":0, "orderStatus":"2"}
    result = holdings_only_snapshot(snapshot, {"mx_get_orders":{"data":{"rows":[order]}}})
    assert result["watch"] == ["600001"] and "stocks" not in result
    assert result["pending_orders"]["rows"][0]["status"] == "submitted"
