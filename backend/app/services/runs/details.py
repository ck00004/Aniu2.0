"""运行详情、工具预览、交易明细与用量快照。此处不查询数据库。"""

from __future__ import annotations

import json
from typing import Any

from app.db.models import StrategyRun
from app.services.service_values import _coalesce, _parse_float

from .sources import get_prefetched_source_labels

RAW_TOOL_PREVIEW_MAX_CHARS = 6000


def hydrate_run_summary_metrics(run: StrategyRun) -> None:
    if getattr(run, "status", None) == "failed" and getattr(run, "total_tokens", None) is not None:
        # No final answer on a failed run. Keep the durable transport counters.
        return
    token_usage = get_run_token_usage(run)
    run.api_call_count = count_run_api_calls(run)
    run.executed_trade_count = count_executed_actions(run)
    run.input_tokens = token_usage["input"]
    run.output_tokens = token_usage["output"]
    run.total_tokens = token_usage["total"]


def hydrate_run_display_fields(run: StrategyRun) -> None:
    run.output_markdown = (
        str(run.final_answer or run.analysis_summary or run.error_message or "").strip()
        or None
    )
    run.api_details = build_run_api_details(run)
    run.raw_tool_previews = build_raw_tool_previews(run)
    run.trade_details = build_run_trade_details(run)


def get_api_tool_text(name: str) -> dict[str, str]:
    mapping = {
        "mx_get_positions": {
            "name": "获取持仓",
            "summary": "读取当前账户持仓与仓位分布。",
        },
        "mx_get_balance": {
            "name": "获取资产",
            "summary": "读取账户总资产、现金和收益情况。",
        },
        "mx_get_orders": {
            "name": "获取委托",
            "summary": "读取近期委托和成交记录，用于判断交易状态。",
        },
        "mx_get_self_selects": {
            "name": "获取自选",
            "summary": "读取当前自选股列表，辅助观察候选标的。",
        },
        "mx_query_market": {
            "name": "查询行情",
            "summary": "获取目标股票的实时行情和基础市场数据。",
        },
        "mx_search_news": {
            "name": "搜索资讯",
            "summary": "查询相关新闻或公告，辅助判断市场事件影响。",
        },
        "mx_screen_stocks": {
            "name": "筛选股票",
            "summary": "按条件筛选候选标的，缩小分析范围。",
        },
        "mx_manage_self_select": {
            "name": "管理自选",
            "summary": "增删自选股，维护后续关注列表。",
        },
        "mx_moni_trade": {
            "name": "提交模拟交易",
            "summary": "向模拟交易系统提交买入或卖出指令。",
        },
        "mx_moni_cancel": {"name": "撤销委托", "summary": "撤销尚未完成的模拟委托单。"},
    }
    return mapping.get(
        name, {"name": name or "未命名调用", "summary": "执行一次系统或妙想工具调用。"}
    )


def build_run_api_details(run: StrategyRun) -> list[dict[str, Any]]:
    trade_tool_names = {"mx_moni_trade", "mx_moni_cancel"}
    results: list[dict[str, Any]] = []
    for idx, item in enumerate(get_detail_tool_calls(run)):
        tool_name = str(item.get("name") or "")
        if tool_name in trade_tool_names:
            continue
        tool_text = get_api_tool_text(tool_name)
        result = item.get("result")
        ok: bool | None = None
        status = "done"
        if isinstance(result, dict) and "ok" in result:
            ok = bool(result.get("ok"))
            status = "done" if ok else "failed"
        results.append(
            {
                "tool_name": tool_name,
                "name": tool_text["name"],
                "summary": tool_text["summary"],
                "preview_index": idx,
                "tool_call_id": str(item.get("id") or item.get("tool_call_id") or "")
                or None,
                "status": status,
                "ok": ok,
            }
        )
    return results


def build_raw_tool_previews(run: StrategyRun) -> list[dict[str, Any]]:
    previews: list[dict[str, Any]] = []
    for idx, item in enumerate(get_detail_tool_calls(run)):
        preview = build_raw_tool_preview_item(item, idx)
        if preview is not None:
            previews.append(preview)
    return previews


def build_raw_tool_preview_by_index(
    run: StrategyRun, preview_index: int
) -> dict[str, Any] | None:
    for idx, item in enumerate(get_detail_tool_calls(run)):
        if idx != preview_index:
            continue
        return build_raw_tool_preview_item(item, idx, truncate=False)
    return None


def build_raw_tool_preview_item(
    item: dict[str, Any],
    preview_index: int,
    *,
    truncate: bool = True,
) -> dict[str, Any] | None:
    tool_name = str(item.get("name") or "")
    tool_text = get_api_tool_text(tool_name)
    result = item.get("result")
    if not isinstance(result, dict):
        return None
    raw_payload = result.get("result")
    preview_source = raw_payload if raw_payload is not None else result
    full_preview = format_tool_preview(preview_source, truncate=False)
    truncated = len(full_preview) > RAW_TOOL_PREVIEW_MAX_CHARS
    # 模型载荷可能达到数 MB。只序列化一次，再从同一份文本生成摘要。
    preview = (
        _truncate_preview(full_preview, RAW_TOOL_PREVIEW_MAX_CHARS)
        if truncate
        else full_preview
    )
    return {
        "preview_index": preview_index,
        "tool_name": tool_name,
        "display_name": tool_text["name"],
        "summary": str(result.get("summary") or tool_text["summary"]),
        "preview": preview,
        "truncated": truncated if truncate else False,
        "full_preview": full_preview,
    }


def format_tool_preview(
    payload: Any,
    max_chars: int = RAW_TOOL_PREVIEW_MAX_CHARS,
    *,
    truncate: bool = True,
) -> str:
    try:
        text = json.dumps(payload, ensure_ascii=False, indent=2)
    except (TypeError, ValueError):
        text = str(payload)
    text = text.strip()
    return _truncate_preview(text, max_chars) if truncate else text


def _truncate_preview(text: str, max_chars: int) -> str:
    if len(text) <= max_chars:
        return text
    return text[: max_chars - 16].rstrip() + "\n...\n<已截断>"


def extract_trade_name(payload: Any) -> str:
    if not isinstance(payload, dict):
        return ""

    candidates = [
        payload.get("name"),
        payload.get("stock_name"),
        payload.get("stockName"),
        payload.get("security_name"),
        payload.get("securityName"),
    ]
    for candidate in candidates:
        value = str(candidate or "").strip()
        if value:
            return value

    result = payload.get("result")
    if result is not payload:
        return extract_trade_name(result)
    return ""


def get_trade_summary(
    action: str,
    symbol: str,
    volume: int,
    source_labels: list[str] | None = None,
) -> str:
    action_text = "卖出" if action == "sell" else "买入"
    display_symbol = symbol or "--"
    summary = f"挂单{action_text}{display_symbol}共计{volume}股。"
    normalized_labels = [
        str(item or "").strip()
        for item in (source_labels or [])
        if str(item or "").strip()
    ]
    if normalized_labels:
        summary += f" 资讯依据：{' / '.join(normalized_labels)}。"
    return summary


def resolve_trade_detail_status(raw_status: Any) -> tuple[str, bool | None]:
    text = str(raw_status or "").strip().lower()
    if text and any(flag in text for flag in ("fail", "error", "reject")):
        return "failed", False
    return "done", True


def build_run_trade_details(run: StrategyRun) -> list[dict[str, Any]]:
    tool_calls = get_detail_tool_calls(run)
    skill_payloads = run.skill_payloads if isinstance(run.skill_payloads, dict) else {}
    source_labels = get_prefetched_source_labels(
        skill_payloads.get("prefetched_context_sources")
        if isinstance(skill_payloads.get("prefetched_context_sources"), dict)
        else None,
        used_only=True,
    )
    if run.trade_orders:
        details: list[dict[str, Any]] = []
        for order in run.trade_orders:
            action_name = str(order.action).upper()
            trade_action = "sell" if action_name == "SELL" else "buy"
            tool_name = match_trade_tool_name(tool_calls, order.symbol, action_name)
            detail_status, detail_ok = resolve_trade_detail_status(order.status)
            details.append(
                {
                    "action": trade_action,
                    "action_text": "模拟卖出" if action_name == "SELL" else "模拟买入",
                    "symbol": order.symbol,
                    "name": extract_trade_name(order.response_payload) or order.symbol,
                    "volume": int(order.quantity),
                    "price": order.price,
                    "amount": round(float(order.price or 0) * int(order.quantity), 2)
                    if order.price is not None
                    else None,
                    "summary": get_trade_summary(
                        trade_action,
                        order.symbol,
                        int(order.quantity),
                        source_labels,
                    ),
                    "source_labels": list(source_labels),
                    "tool_name": tool_name,
                    "preview_index": find_tool_call_index(
                        tool_calls, tool_name, order.symbol
                    ),
                    "status": detail_status,
                    "ok": detail_ok,
                }
            )
        return details

    executed_actions = (
        run.executed_actions if isinstance(run.executed_actions, list) else []
    )
    details: list[dict[str, Any]] = []
    for action in executed_actions:
        if not isinstance(action, dict):
            continue
        action_name = str(action.get("action") or "").upper()
        if action_name not in {"BUY", "SELL"}:
            continue
        trade_action = "sell" if action_name == "SELL" else "buy"
        price = _parse_float(action.get("price"))
        volume = int(action.get("quantity") or 0)
        symbol = str(action.get("symbol") or "--")
        tool_name = match_trade_tool_name(tool_calls, symbol, action_name)
        detail_status, detail_ok = resolve_trade_detail_status(action.get("status"))
        details.append(
            {
                "action": trade_action,
                "action_text": "模拟卖出" if action_name == "SELL" else "模拟买入",
                "symbol": symbol,
                "name": str(action.get("name") or "").strip() or symbol,
                "volume": volume,
                "price": price,
                "amount": round((price or 0) * volume, 2)
                if price is not None
                else None,
                "summary": get_trade_summary(
                    trade_action,
                    symbol,
                    volume,
                    source_labels,
                ),
                "source_labels": list(source_labels),
                "tool_name": tool_name,
                "preview_index": find_tool_call_index(tool_calls, tool_name, symbol),
                "status": detail_status,
                "ok": detail_ok,
            }
        )
    return details


def match_trade_tool_name(
    tool_calls: list[dict[str, Any]], symbol: str, action_name: str
) -> str | None:
    desired_name = "mx_moni_trade"
    target_symbol = str(symbol or "").strip()
    target_action = str(action_name or "").upper()
    for item in reversed(tool_calls):
        tool_name = str(item.get("name") or "")
        if tool_name != desired_name:
            continue
        result = item.get("result")
        if not isinstance(result, dict):
            continue
        executed_action = result.get("executed_action")
        if not isinstance(executed_action, dict):
            continue
        if str(executed_action.get("symbol") or "").strip() != target_symbol:
            continue
        if str(executed_action.get("action") or "").upper() != target_action:
            continue
        return tool_name
    return None


def find_tool_call_index(
    tool_calls: list[dict[str, Any]],
    tool_name: str | None,
    symbol: str | None = None,
) -> int | None:
    if not tool_name:
        return None
    target_symbol = str(symbol or "").strip()
    for idx in range(len(tool_calls) - 1, -1, -1):
        item = tool_calls[idx]
        if str(item.get("name") or "") != tool_name:
            continue
        if not target_symbol:
            return idx
        result = item.get("result")
        if not isinstance(result, dict):
            continue
        executed_action = result.get("executed_action")
        if (
            isinstance(executed_action, dict)
            and str(executed_action.get("symbol") or "").strip() == target_symbol
        ):
            return idx
    return None


def get_run_token_usage(run: StrategyRun) -> dict[str, int | None]:
    response_usage = extract_usage(run.llm_response_payload)
    request_usage = extract_usage(run.llm_request_payload)

    prompt_tokens = coerce_token_value(
        _coalesce(
            response_usage.get("prompt_tokens") if response_usage is not None else None,
            request_usage.get("prompt_tokens") if request_usage is not None else None,
        )
    )
    completion_tokens = coerce_token_value(
        _coalesce(
            response_usage.get("completion_tokens")
            if response_usage is not None
            else None,
            request_usage.get("completion_tokens")
            if request_usage is not None
            else None,
        )
    )
    total_tokens = coerce_token_value(
        _coalesce(
            response_usage.get("total_tokens") if response_usage is not None else None,
            request_usage.get("total_tokens") if request_usage is not None else None,
        )
    )

    if total_tokens is None and (
        prompt_tokens is not None or completion_tokens is not None
    ):
        total_tokens = (prompt_tokens or 0) + (completion_tokens or 0)

    return {
        "input": prompt_tokens,
        "output": completion_tokens,
        "total": total_tokens,
    }


def extract_usage(payload: Any) -> dict[str, Any] | None:
    """从 LLM 请求/响应 payload 提取 usage，多轮工具调用按轮累计。

    旧实现只取最后一个含 usage 的响应——多轮 agent 每轮 prompt 都在
    增长，真实消耗是各轮之和，只记最后一轮会系统性少记。
    """
    if not isinstance(payload, dict):
        return None

    direct_usage = payload.get("usage")
    if isinstance(direct_usage, dict):
        return direct_usage

    responses = payload.get("responses")
    if not isinstance(responses, list):
        return None

    def _usage_int(usage: dict[str, Any], key: str) -> int:
        value = usage.get(key)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return 0
        return max(0, int(value))

    totals: dict[str, int] = {
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "total_tokens": 0,
    }
    found_any = False
    for item in responses:
        if not isinstance(item, dict):
            continue
        usage = item.get("usage")
        if not isinstance(usage, dict):
            continue
        found_any = True
        totals["prompt_tokens"] += _usage_int(usage, "prompt_tokens")
        totals["completion_tokens"] += _usage_int(usage, "completion_tokens")
        totals["total_tokens"] += _usage_int(usage, "total_tokens")

    if not found_any:
        return None
    if totals["total_tokens"] == 0:
        totals["total_tokens"] = totals["prompt_tokens"] + totals["completion_tokens"]
    return totals


def coerce_token_value(value: Any) -> int | None:
    numeric = _parse_float(value)
    if numeric is None or numeric <= 0:
        return None
    return int(numeric)


def count_run_api_calls(run: StrategyRun) -> int:
    trade_tool_names = {"mx_moni_trade", "mx_moni_cancel"}
    return sum(
        1
        for item in get_detail_tool_calls(run)
        if str(item.get("name") or "") not in trade_tool_names
        and not (
            isinstance(item.get("result"), dict)
            and isinstance(item.get("result", {}).get("planned_action"), dict)
        )
    )


def count_executed_actions(run: StrategyRun) -> int:
    executed_actions = (
        run.executed_actions if isinstance(run.executed_actions, list) else []
    )
    trade_actions = {"BUY", "SELL"}
    return sum(
        1
        for item in executed_actions
        if isinstance(item, dict)
        and str(item.get("action") or "").upper() in trade_actions
    )


def get_detail_tool_calls(run: StrategyRun) -> list[dict[str, Any]]:
    skill_payloads = run.skill_payloads if isinstance(run.skill_payloads, dict) else {}
    decision_payload = (
        run.decision_payload if isinstance(run.decision_payload, dict) else {}
    )

    planning_tool_calls = skill_payloads.get("tool_calls")
    if not isinstance(planning_tool_calls, list):
        planning_tool_calls = decision_payload.get("tool_calls")

    execution_tool_calls = skill_payloads.get("execution_tool_calls")

    combined: list[dict[str, Any]] = []
    if isinstance(planning_tool_calls, list):
        combined.extend(item for item in planning_tool_calls if isinstance(item, dict))
    if isinstance(execution_tool_calls, list):
        combined.extend(item for item in execution_tool_calls if isinstance(item, dict))
    return combined


def get_run_tool_calls(run: StrategyRun) -> list[dict[str, Any]]:
    skill_payloads = run.skill_payloads if isinstance(run.skill_payloads, dict) else {}
    combined_tool_calls: list[dict[str, Any]] = []
    prefetched_tool_calls = skill_payloads.get("prefetched_tool_calls")
    if isinstance(prefetched_tool_calls, list):
        combined_tool_calls.extend(
            item for item in prefetched_tool_calls if isinstance(item, dict)
        )

    tool_calls = get_detail_tool_calls(run)
    if tool_calls:
        combined_tool_calls.extend(tool_calls)
    return combined_tool_calls
