"""运行模块契约测试。所有执行器和远程输入都由本地样例提供。"""

from __future__ import annotations

from datetime import date, datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.services import account_projection
from app.services.execution_reconcile_service import execution_reconcile_service
from app.services.runs import actions, details, queries, reports, requirements


def planned(symbol="600001"):
    return {
        "id": "sample",
        "name": "mx_moni_trade",
        "result": {
            "ok": True,
            "planned_action": {"symbol": symbol, "quantity": 100, "action": "BUY"},
        },
    }


def run_decision(runner, decision, check=lambda: None):
    return actions.execute_decision(
        decision=decision,
        client=Mock(),
        settings=Mock(),
        runner=runner,
        run_id=42,
        reconciler=execution_reconcile_service,
        emit=Mock(),
        check_aborted=check,
        cancel_event=None,
    )


def test_missing_data_is_reported_without_touching_runner():
    runner = Mock()
    decision = {
        "tool_calls": [planned(), planned()],
        "data_validation_passed": False,
        "missing_required_tools": ["mx_get_orders"],
    }
    result = run_decision(runner, decision)
    assert not runner.mock_calls
    assert len(result.blocked) == 1 and not result.executed
    payload = reports.build_execution_report_payload(
        decision=decision,
        executed_actions=result.executed,
        blocked_write_drafts=result.blocked,
        execution_summary=result.summary,
        planned_actions=result.planned,
    )
    assert payload["overall_status"] == "NOT_CALLED"
    assert not payload["data_validation_passed"]
    assert (
        payload["blocked_actions"] == decision["blocked_actions_missing_required_tools"]
    )
    assert not payload["trades"]


def test_cancellation_precedes_plan_replacement():
    runner = Mock()
    check = Mock(side_effect=RuntimeError("cancelled"))
    with pytest.raises(RuntimeError, match="cancelled"):
        run_decision(
            runner, {"tool_calls": [planned()], "data_validation_passed": True}, check
        )
    assert not runner.mock_calls


def test_plan_dedup_keeps_sequence_and_run_id():
    runner = Mock()
    runner.execute_plan.return_value = SimpleNamespace(
        executed_actions=[],
        execution_tool_calls=[],
        unresolved_count=2,
        action_status_counts={"unknown": 2},
        error_message="unknown",
    )
    decision = {
        "tool_calls": [planned(), planned(), planned("600002")],
        "data_validation_passed": True,
    }
    result = run_decision(runner, decision)
    runner.replace_plan.assert_called_once()
    runner.execute_plan.assert_called_once()
    assert (
        runner.execute_plan.call_args.kwargs["run_id"]
        == runner.replace_plan.call_args.kwargs["run_id"]
        == 42
    )
    drafts = runner.replace_plan.call_args.kwargs["planned_actions"]
    assert [(d["sequence_no"], d["planned_action"]["symbol"]) for d in drafts] == [
        (1, "600001"),
        (2, "600002"),
    ]
    assert (
        result.summary["unresolved_count"] == 2 and not result.summary["fully_executed"]
    )


def test_followup_rechecks_each_planned_symbol():
    calls = [
        {"name": name, "result": {"ok": True, "result": {"data": {"rows": []}}}}
        for name in ("mx_get_orders", "mx_get_balance", "mx_get_positions")
    ]
    calls += [
        {"name": "mx_get_self_selects", "result": {"ok": True, "result": {"total": 0}}},
        planned(),
        {
            "name": "memory_read",
            "arguments": {"keywords": ["600001"]},
            "result": {"ok": True},
        },
    ]
    assert not requirements.missing_required_tools("trade", {"tool_calls": calls})
    calls.append(planned("600002"))
    assert requirements.missing_required_tools("trade", {"tool_calls": calls}) == {
        "memory_read:600002"
    }


def test_preview_serializes_once_and_keeps_full_payload(monkeypatch):
    serializer = Mock(wraps=details.json.dumps)
    monkeypatch.setattr(details.json, "dumps", serializer)
    item = {"name": "sample", "result": {"result": {"data": "甲" * 7000}}}
    preview = details.build_raw_tool_preview_item(item, 0)
    serializer.assert_called_once()
    assert preview["truncated"] and preview["preview"].endswith("<已截断>")
    assert len(preview["preview"]) <= details.RAW_TOOL_PREVIEW_MAX_CHARS
    assert details.json.loads(preview["full_preview"]) == item["result"]["result"]


def test_runtime_uses_shanghai_midnight():
    now = datetime(2026, 5, 11, 16, 1, tzinfo=timezone.utc)
    assert queries.is_within_days(
        datetime(2026, 5, 11, 16, 0), 1, now=now, same_day_only=True
    )
    assert not queries.is_within_days(
        datetime(2026, 5, 11, 15, 59), 1, now=now, same_day_only=True
    )


def test_account_projection_stays_independent_of_raw_payloads():
    balance = {"data": {"tradeDate": "20260511", "totalAsset": 25000, "totalPosPct": 0}}
    kwargs = dict(
        today=date(2026, 5, 12),
        balance_result=balance,
        positions_result=None,
        orders_result=None,
        errors=[],
    )
    overview = account_projection.build_account_response(**kwargs, include_raw=False)
    assert "raw_balance" not in overview
    assert overview["daily_profit_trade_date"] == "2026-05-11"
    assert overview["total_position_ratio"] == 0
    assert (
        account_projection.build_account_response(**kwargs, include_raw=True)[
            "raw_balance"
        ]
        == balance
    )
