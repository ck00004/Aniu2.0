"""从工具结果提取计划并调用执行器。事务和远程写入仍由执行器负责。"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from app.services.execution_reconcile_service import ExecutionReconcileService
    from app.services.execution_runner_service import ExecutionRunnerService
    from app.services.mx_service import MXClient

logger = logging.getLogger(__name__)


def extract_action_records(
    tool_calls: Any,
    *,
    payload_key: str,
    default_status: str,
) -> list[dict[str, Any]]:
    if not isinstance(tool_calls, list):
        return []

    action_records: list[dict[str, Any]] = []
    for item in tool_calls:
        if not isinstance(item, dict):
            continue
        result = item.get("result")
        if not isinstance(result, dict) or not result.get("ok"):
            continue
        action_payload = result.get(payload_key)
        if not isinstance(action_payload, dict):
            continue
        action_name = str(action_payload.get("action") or "").upper()
        try:
            quantity = int(action_payload.get("quantity") or 0)
        except (TypeError, ValueError):
            # 防御性归零：planned/executed 两个生产者目前都归一化为 int，
            # 但未来新增生产者传入非数值时不应让整次运行崩溃。
            quantity = 0
        entry = {
            "symbol": str(
                action_payload.get("symbol") or action_payload.get("stock_code") or ""
            ).strip(),
            "name": str(action_payload.get("name") or "").strip() or None,
            "action": action_name,
            "quantity": quantity,
            "price_type": str(action_payload.get("price_type") or "MARKET"),
            "price": action_payload.get("price"),
            "reason": str(action_payload.get("reason") or "").strip(),
            "status": default_status,
            "response": result.get("result"),
        }
        if action_name == "CANCEL":
            entry["order_id"] = str(action_payload.get("order_id") or "").strip()
            entry["price_type"] = "CANCEL"
            entry["status"] = (
                "cancel_requested" if payload_key == "executed_action" else "planned"
            )
        if action_name == "MANAGE_SELF_SELECT":
            for key in ("target_symbol", "purpose", "trigger", "invalidate", "evidence"):
                if key in action_payload:
                    entry[key] = action_payload[key]
            entry["price_type"] = "SELF_SELECT"
            entry["status"] = (
                "completed" if payload_key == "executed_action" else "planned"
            )
            if payload_key == "executed_action":
                for flag in ("verified", "noop"):
                    entry[flag] = action_payload.get(flag) is True
            entry["query"] = str(action_payload.get("query") or "")
            entry["symbol"] = str(action_payload.get("query") or "")
        action_records.append(entry)
    return action_records


def planned_action_dedupe_key(action_payload: dict[str, Any]) -> tuple[str | int, ...]:
    """计划动作的幂等键：同一 run 内完全相同的动作只应执行一次。

    主循环草稿与一致性 followup 草稿（或模型多轮重复发起）可能对
    同一标的生成完全相同的计划，不去重会导致重复真实委托、敞口
    被动放大。合法的加仓/分批因数量或价格不同而键不同，不受影响。
    """
    action = str(action_payload.get("action") or "").upper()
    symbol = str(
        action_payload.get("symbol") or action_payload.get("stock_code") or ""
    ).strip()
    if action in {"BUY", "SELL"}:
        try:
            quantity = int(action_payload.get("quantity") or 0)
        except (TypeError, ValueError):
            quantity = 0
        return (
            action,
            symbol,
            quantity,
            str(action_payload.get("price_type") or "MARKET").upper(),
            str(action_payload.get("price") or ""),
        )
    if action == "CANCEL":
        return (
            action,
            str(action_payload.get("order_id") or "").strip(),
            symbol,
        )
    if action == "MANAGE_SELF_SELECT":
        return (action, str(action_payload.get("query") or "").strip())
    return (action, symbol)


def extract_planned_actions(tool_calls: Any) -> list[dict[str, Any]]:
    records = extract_action_records(
        tool_calls,
        payload_key="planned_action",
        default_status="planned",
    )
    seen: set[tuple[str | int, ...]] = set()
    deduped: list[dict[str, Any]] = []
    for entry in records:
        key = planned_action_dedupe_key(entry)
        if key in seen:
            logger.warning(
                "dropped duplicate planned action in same run: action=%s symbol=%s",
                entry.get("action"),
                entry.get("symbol"),
            )
            continue
        seen.add(key)
        deduped.append(entry)
    return deduped


def extract_planned_action_drafts(tool_calls: Any) -> list[dict[str, Any]]:
    if not isinstance(tool_calls, list):
        return []

    drafts: list[dict[str, Any]] = []
    seen_keys: set[tuple[str | int, ...]] = set()
    sequence_no = 0
    for item in tool_calls:
        if not isinstance(item, dict):
            continue
        result = item.get("result")
        if not isinstance(result, dict) or not result.get("ok"):
            continue
        planned_action = result.get("planned_action")
        if not isinstance(planned_action, dict):
            continue
        key = planned_action_dedupe_key(planned_action)
        if key in seen_keys:
            logger.warning(
                "dropped duplicate planned draft in same run: action=%s symbol=%s",
                planned_action.get("action"),
                planned_action.get("symbol"),
            )
            continue
        seen_keys.add(key)
        sequence_no += 1
        action_type = str(planned_action.get("action") or "").upper() or "UNKNOWN"
        drafts.append(
            {
                "sequence_no": sequence_no,
                "tool_name": str(item.get("name") or ""),
                "tool_call_id": str(item.get("id") or item.get("tool_call_id") or "")
                or None,
                "arguments": {"query": planned_action["query"]}
                if action_type == "MANAGE_SELF_SELECT" and planned_action.get("query")
                else (item.get("arguments") if isinstance(item.get("arguments"), dict) else {}),
                "action_type": action_type,
                "planned_action": planned_action,
                "result_summary": str(result.get("summary") or "").strip() or None,
            }
        )
    return drafts


def extract_executed_actions(tool_calls: Any) -> list[dict[str, Any]]:
    return extract_action_records(
        tool_calls,
        payload_key="executed_action",
        default_status="submitted",
    )


@dataclass(frozen=True)
class ActionOutcome:
    planned: list[dict[str, Any]]
    executed: list[dict[str, Any]]
    blocked: list[dict[str, Any]]
    tool_calls: list[dict[str, Any]]
    summary: dict[str, Any]


def execute_decision(
    *,
    decision: dict[str, Any],
    run_id: int,
    settings: Any,
    client: MXClient,
    runner: ExecutionRunnerService,
    reconciler: ExecutionReconcileService,
    check_aborted: Callable[[], None],
    cancel_event: Any,
    emit: Callable[..., None],
) -> ActionOutcome:
    """在写入计划前完成去重、数据检查及中止检查，兼容旧的已执行记录。"""
    tool_calls = decision.get("tool_calls")
    planned_actions = extract_planned_actions(tool_calls)
    planned_action_drafts = extract_planned_action_drafts(tool_calls)
    legacy_executed_actions = extract_executed_actions(tool_calls)

    # 补丁 E 写操作门禁：必需数据缺失时，本轮的全部写操作
    # 计划被拦截（不进入执行器），并记录拦截原因供审计。
    blocked_write_drafts: list[dict[str, Any]] = []
    block = decision.get("review_block")
    from ..research.budget import scope

    batch = getattr(scope.get(), "watch_batch", None)
    if batch or decision.get("watch_scoped"):
        allowed = []
        for item in planned_action_drafts:
            query = item["planned_action"].get("query")
            if (
                batch
                and batch.decision is decision
                and batch.team.run_id == run_id
                and getattr(settings, "run_type", None) == "analysis"
                and not block
                and decision.get("data_validation_passed")
                and batch.permits(item)
            ):
                allowed.append(item)
            else:
                check = batch.checks.get(query, {}) if batch else {}
                blocked_write_drafts.append(
                    dict(
                        item,
                        phase="blocked_not_sent",
                        write_attempts=0,
                        reason=check.get("reason")
                        or block
                        or "本轮自选授权缺失或不匹配",
                    )
                )
        planned_action_drafts = allowed
        if blocked_write_drafts:
            emit(
                "stage",
                stage="execution",
                message=f"按标的拦截 {len(blocked_write_drafts)} 项自选操作",
            )
    elif (
        block or not bool(decision.get("data_validation_passed", True))
    ) and planned_action_drafts:
        blocked_write_drafts = [
            {**item, "reason": block or "必需数据工具未成功调用，写操作被拦截"}
            for item in planned_action_drafts
        ]
        planned_action_drafts = []
        decision["blocked_actions_missing_required_tools"] = [
            {
                "tool_name": item.get("tool_name"),
                "action_type": item.get("action_type"),
                "reason": item["reason"],
            }
            for item in blocked_write_drafts
        ]
        emit(
            "stage",
            stage="execution",
            message=f"{block or '必需数据缺失'}，已拦截 {len(blocked_write_drafts)} 条写操作计划",
        )

    execution_summary = None
    executed_actions: list[dict[str, Any]] = []
    execution_tool_calls: list[dict[str, Any]] = []
    if planned_action_drafts:
        # 执行真实交易前最后确认中止状态：中止请求优先于下单。
        check_aborted()
        runner.replace_plan(
            run_id=run_id,
            planned_actions=planned_action_drafts,
        )
        emit(
            "stage",
            stage="execution",
            message=f"正在执行计划动作（{len(planned_action_drafts)} 条）",
        )
        execution_result = runner.execute_plan(
            run_id=run_id,
            client=client,
            app_settings=settings,
            emit=emit,
            cancel_event=cancel_event,
        )
        blocked_write_drafts.extend(getattr(execution_result, "blocked", []))
        if batch:
            decision["watch_dispatched"] = sorted(batch.sent)
            decision["watch_rejected"] = [
                call["arguments"]["query"]
                for call in execution_result.execution_tool_calls
                if (call.get("result") or {}).get("watch_rejected")
                and call.get("arguments", {}).get("query") in batch.sent
            ]
        executed_actions = list(execution_result.executed_actions)
        execution_tool_calls = list(execution_result.execution_tool_calls)
        execution_summary = reconciler.summarize(
            planned_actions=planned_actions,
            executed_actions=executed_actions,
            unresolved_count=execution_result.unresolved_count,
            action_status_counts=execution_result.action_status_counts,
            error_message=execution_result.error_message,
        )
    elif legacy_executed_actions:
        executed_actions = list(legacy_executed_actions)
        execution_summary = reconciler.summarize(
            planned_actions=legacy_executed_actions,
            executed_actions=legacy_executed_actions,
            unresolved_count=0,
            action_status_counts={"completed": len(legacy_executed_actions)},
            error_message=None,
        )
    else:
        execution_summary = reconciler.summarize(
            planned_actions=planned_actions,
            executed_actions=[],
            unresolved_count=0,
            action_status_counts={"planned": 0},
            error_message=None,
        )
    return ActionOutcome(
        planned=planned_actions,
        executed=executed_actions,
        blocked=blocked_write_drafts,
        tool_calls=execution_tool_calls,
        summary=execution_summary,
    )
