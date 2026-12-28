"""Offline tests for optional role guidance, market coverage and pre-review checks."""

import json
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from app.services.research import team
from app.services.runs import actions, revisions
from app.services.service_values import SHANGHAI_TZ

ROLES = ("market", "stocks", "holdings", "review", "shadow")
GUIDANCE = {f"agent_{role}_guidance": f"fixture-{role}" for role in ROLES}
NOW = datetime(2026, 1, 5, 9, 30, 10, tzinfo=SHANGHAI_TZ)


def test_settings_preserve_legacy_templates_and_optional_role_fields(api):
    url = "/api/aniu/settings"
    previous = {"manual_trade_task_prompt": "legacy-task"}
    for overrides in (previous, previous | GUIDANCE, previous):
        response = api.put(
            url, json={"system_prompt": "test-system", "prompt_templates": overrides}
        )
        assert response.status_code == 200, response.text
        saved = api.get(url).json()["prompt_templates"]
        assert saved["manual_trade_task_prompt"] == "legacy-task"
        assert all(saved[key] == overrides.get(key, "") for key in GUIDANCE)
        settings = SimpleNamespace(prompt_templates=saved)
        assert team.Team(1, settings, Mock(), None).custom_team == (
            overrides != previous
        )


@pytest.mark.parametrize("role", ROLES)
def test_only_selected_role_receives_guidance_and_no_tools(role):
    settings = SimpleNamespace(
        llm_model="test", llm_base_url=None, llm_api_key=None, prompt_templates=GUIDANCE
    )
    snapshot = {"watch": ["600000"], "plan_id": "1-v1"}
    answer = {"summary": "test", "risks": [], "evidence": ["watch"]}
    if role == "review":
        answer.update(verdict="BLOCK", plan_id="1-v1")
    with patch.object(
        team.llm_service, "generate_text", return_value=(json.dumps(answer), None, None)
    ) as llm:
        team.opinion(role, snapshot, settings, team.Options())
    request = llm.call_args.kwargs
    assert request["system_prompt"].startswith(team.PROMPTS[role])
    assert not request.get("tools")
    for r in ROLES:
        assert (f"fixture-{r}" in request["system_prompt"]) == (r == role)


def call(name, *, result=None, plan=None, **arguments):
    payload = {"ok": True, "result": result or {}}
    if plan:
        payload["planned_action"] = plan
    return {"name": name, "arguments": arguments, "result": payload}


def memory(symbol="600000"):
    return call("memory_read", keywords=[symbol])


def trade(side="BUY"):
    return call(
        "mx_moni_trade", plan={"action": side, "symbol": "600000", "quantity": 100}
    )


def cancel():
    return call(
        "mx_moni_cancel",
        plan={"action": "CANCEL", "cancel_type": "order", "order_id": "test"},
    )


def change():
    return call(
        "mx_manage_self_select",
        plan={"action": "MANAGE_SELF_SELECT", "query": "移除自选600000"},
    )


def check(*calls, coverage=True, age=0, symbol="600000", status="3", **options):
    config = {
        "run_type": "trade",
        "trade_enabled": True,
        "max_actions": 3,
        "prompt_templates": GUIDANCE,
        "research": {"collaborate": True},
    }
    settings = SimpleNamespace(**(config | options))
    obj = team.Team(1, settings, Mock(), None)
    obj.collected_at = team.monotonic()
    obj.snapshot["market"] = "test"
    if coverage is not None:
        obj.snapshot["overview"] = {
            "as_of": (NOW - timedelta(seconds=age)).isoformat(),
            "quotes": [{"symbol": symbol}],
            "complete": coverage,
            "missing": [],
            "issues": [],
        }
    watch = call("mx_get_self_selects", result={"total": 1, "codes": ["600000"]})
    order = {
        "id": "test",
        "stockCode": "600000",
        "orderDrt": "1",
        "orderStatus": status,
        "orderCount": 200,
        "dealCount": 100,
    }
    orders = call("mx_get_orders", result={"data": {"orders": [order], "totalNum": 1}})
    decision = revisions.current_revision(
        {"tool_calls": [watch, orders, *calls], "data_validation_passed": True}
    )
    with (
        patch.object(team, "datetime", wraps=datetime) as clock,
        patch.object(
            team,
            "opinion",
            return_value={"verdict": "PASS", "plan_id": "1-v1", "summary": "test"},
        ) as review,
    ):
        clock.now.return_value = NOW
        obj.validate(decision)
    if decision["data_validation_passed"]:
        review.assert_called_once()
        assert not decision.get("review_block")
        return set()
    review.assert_not_called()
    runner = Mock()
    actions.execute_decision(
        decision=decision,
        run_id=1,
        settings=settings,
        client=Mock(),
        runner=runner,
        reconciler=Mock(),
        check_aborted=lambda: None,
        cancel_event=None,
        emit=Mock(),
    )
    assert not runner.mock_calls
    return set(decision["missing_required_tools"])


def test_empty_guidance_preserves_legacy_review_without_gateway():
    assert not check(trade(), coverage=None, prompt_templates={})


@pytest.mark.parametrize("plan", [trade(), trade("SELL"), cancel()])
def test_per_symbol_memory_must_succeed_before_plan(plan):
    assert not check(memory(), plan)
    for calls in ([memory("600001"), plan], [plan, memory()]):
        assert "memory_read:600000" in check(*calls)
    failed = memory()
    failed["result"]["ok"] = False
    assert "memory_read:600000" in check(failed, plan)


@pytest.mark.parametrize(
    "case",
    [
        {"coverage": False},
        {"coverage": None},
        {"age": 301},
        {"age": 20},  # 09:29:50 cannot be used at 09:30:10
        {"symbol": "600001"},
        {"age": -20},
    ],
)
def test_invalid_market_evidence_stops_review_and_execution(case):
    assert "gotdx_overview" in check(memory(), trade(), **case)
    assert "gotdx_overview" in check(memory(), cancel(), **case)
    assert "gotdx_overview" in check(change(), run_type="analysis", **case)


def test_scope_order_status_and_stricter_limits():
    assert not check(change(), run_type="analysis")
    assert "trade_scope" in check(change())
    assert "analysis_scope" in check(memory(), trade(), run_type="analysis")
    assert "trade_enabled" in check(memory(), trade(), trade_enabled=False)
    assert "max_actions" in check(memory(), trade(), max_actions=0)
    assert "max_actions" in check(memory(), cancel(), trade(), max_actions=1)
    assert "max_actions" in check(
        memory(), cancel(), trade(), research={"collaborate": True, "max_orders": 1}
    )
    assert "cancel_status" in check(memory(), cancel(), status="5")
    assert "cancel_target" in check(
        memory(),
        call("mx_moni_cancel", plan={"action": "CANCEL", "cancel_type": "all"}),
    )


def test_custom_trade_collects_entire_watch_even_with_partial_quotes(monkeypatch):
    # This case asserts the pre-open read set, regardless of the CI wall clock.
    clock = Mock(wraps=datetime)
    clock.now.return_value = NOW.replace(hour=9, minute=10)
    monkeypatch.setattr(team, "datetime", clock)
    settings = SimpleNamespace(run_type="trade", prompt_templates=GUIDANCE)
    obj = team.Team(1, settings, Mock(), None)
    cfg = SimpleNamespace(gotdx_url="http://test.invalid", mx_breadth=False)
    monkeypatch.setattr(team, "get_settings", lambda: cfg)
    watch = {"total": 2, "codes": ["600000", "600001"]}
    monkeypatch.setattr(obj, "read", Mock(return_value=watch))
    report = {
        "total": 2,
        "quotes": [{"symbol": "600000"}],
        "complete": False,
        "missing": ["600001"],
        "auction_missing": [],
        "issues": [],
    }
    monkeypatch.setattr(team.market_feed, "watch_report", Mock(return_value=report))
    context = obj.collect(None, {})
    obj.read.assert_called_once_with(None, "mx_get_self_selects")
    assert obj.snapshot["watch"] == watch["codes"]
    assert "600001" in context

def test_custom_trade_intraday_reads_positions_and_orders_for_partial_watch(monkeypatch):
    clock = Mock(wraps=datetime)
    clock.now.return_value = NOW
    monkeypatch.setattr(team, "datetime", clock)
    obj = team.Team(1, SimpleNamespace(run_type="trade", prompt_templates=GUIDANCE), Mock(), None)
    cfg = SimpleNamespace(gotdx_url="http://test.invalid", mx_breadth=False)
    monkeypatch.setattr(team, "get_settings", lambda: cfg)
    watch = {"total": 2, "codes": ["600000", "600001"]}
    monkeypatch.setattr(obj, "read", Mock(side_effect=[watch, {"data": []}, {"data": []}]))
    report = dict(total=2, quotes=[{"symbol": "600000"}], complete=False,
                  missing=["600001"], auction_missing=[], issues=[])
    monkeypatch.setattr(team.market_feed, "watch_report", Mock(return_value=report))
    detail = Mock(return_value={"complete": False})
    monkeypatch.setattr(team.market_feed, "detail_report", detail)
    context = obj.collect(None, {})
    assert [c.args[1] for c in obj.read.call_args_list] == [
        "mx_get_self_selects", "mx_get_positions", "mx_get_orders"
    ]
    detail.assert_called_once_with(watch["codes"], NOW)
    assert obj.snapshot["watch"] == watch["codes"] and "600001" in context
    assert not obj.data["market_data_state"]["write_eligible_market"]
