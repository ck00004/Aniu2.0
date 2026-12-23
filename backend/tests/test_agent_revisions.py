"""Use a spy instead of an order gateway, and intercept HTTP before transport."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.services.aniu_service import aniu_service
from app.services.llm_service import LLMService
from app.services.runs import actions


def buy(n):
    args = {"action": "BUY", "symbol": "600001", "quantity": n, "price_type": "MARKET"}
    return {
        "id": f"buy-{n}",
        "name": "mx_moni_trade",
        "arguments": args,
        "result": {"ok": True, "planned_action": args},
    }


def read(name):
    return {"name": name, "result": {"ok": True, "result": {"data": {"rows": []}}}}


@pytest.mark.parametrize("revised,expected", [(None, []), (200, [200]), (100, [100])])
def test_recheck_replaces_previous_plan(monkeypatch, revised, expected):
    first = [
        read(k) for k in ("mx_get_positions", "mx_get_balance", "mx_get_self_selects")
    ]
    first += [
        {
            "name": "memory_read",
            "arguments": {"keywords": ["600001"]},
            "result": {"ok": True},
        },
        buy(100),
    ]
    calls = [read("mx_get_orders")] + ([buy(revised)] if revised else [])
    next_decision = {
        "tool_calls": calls,
        "final_answer": "更新计划" if revised else "本轮不交易",
    }
    monkeypatch.setattr(
        aniu_service,
        "_run_agent_with_optional_tool_executor",
        Mock(return_value=(next_decision, {}, {}, {})),
    )
    settings = SimpleNamespace(run_type="trade")
    decision, *_ = aniu_service._enforce_required_tools(
        settings=settings,
        client=None,
        decision={"tool_calls": first},
        llm_request={},
        llm_response={},
        runtime_trace={"messages": [{"role": "user", "content": "fixture"}]},
    )
    assert decision["data_validation_passed"]
    runner = Mock()
    runner.execute_plan.return_value = SimpleNamespace(
        executed_actions=[],
        execution_tool_calls=[],
        unresolved_count=0,
        action_status_counts={},
        error_message=None,
    )
    actions.execute_decision(
        decision=decision,
        client=None,
        settings=settings,
        runner=runner,
        run_id=7,
        reconciler=Mock(),
        emit=Mock(),
        check_aborted=Mock(),
        cancel_event=None,
    )
    drafts = (
        runner.replace_plan.call_args.kwargs["planned_actions"]
        if runner.replace_plan.called
        else []
    )
    assert [d["planned_action"]["quantity"] for d in drafts] == expected
    assert runner.execute_plan.call_count == bool(expected)
    assert len(decision["tool_calls"]) == len(first) + len(calls)
    assert decision["plan_revisions"][0]["status"] == (
        "superseded" if revised else "withdrawn"
    )


@pytest.mark.parametrize("mode", ["analysis", "trade"])
def test_reasoning_reaches_each_transport_request(monkeypatch, mode):
    svc = LLMService()
    settings = SimpleNamespace(
        run_type=mode,
        llm_base_url="https://test.invalid",
        llm_api_key="fixture",
        llm_model="cn:deepseek-v4-pro",
        system_prompt="test",
        llm_thinking_enabled=True,
        llm_reasoning_effort="max",
    )
    transport = Mock(
        side_effect=[
            {
                "choices": [
                    {
                        "message": {
                            "tool_calls": [
                                {
                                    "id": "x",
                                    "function": {
                                        "name": "mx_get_balance",
                                        "arguments": "{}",
                                    },
                                }
                            ]
                        }
                    }
                ]
            },
            {"choices": [{"message": {"content": "done"}}]},
        ]
    )
    monkeypatch.setattr(svc, "_consume_llm_stream", transport)
    svc.run_agent_with_messages(
        app_settings=settings,
        client=None,
        messages=[{"role": "user", "content": "demo"}],
        tool_executor=Mock(return_value={"ok": True}),
    )
    assert transport.call_count == 2
    for call in transport.call_args_list:
        body = call.kwargs["payload"]
        assert body.get("thinking") == {"type": "enabled"}
        assert body.get("reasoning_effort") == "max"
