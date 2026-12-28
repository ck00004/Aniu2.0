"""检查必需读取工具及逐标的记忆检索，初次决策和补充调用共用相同规则。"""

from __future__ import annotations

from typing import Any

# 补丁 E（2026-10 外部审计）：任务完成前的必需读取工具清单（代码级
# 强制，不依赖提示词自觉）。写工具是条件性的（本轮不写就不调用），
# 不在此列。动态技能（tdx-stock-api 等）的工具名由部署环境决定，
# 暂不纳入强制清单，后续可通过设置扩展。
_REQUIRED_TOOLS_BY_RUN_TYPE: dict[str, frozenset[str]] = {
    "analysis": frozenset(
        {"mx_get_self_selects", "mx_search_news", "mx_screen_stocks"}
    ),
    "trade": frozenset(
        {"mx_get_balance", "mx_get_positions", "mx_get_orders", "mx_get_self_selects"}
    ),
}

# 必需读取工具的数据完整性校验（P1，2026-10 复审）：工具 ok=True 但
# 载荷结构无法识别时视为"未拿到有效数据"，等同缺失。
_READ_TOOL_PAYLOAD_KEYS: dict[str, tuple[str, ...]] = {
    "mx_get_balance": ("data",),
    "mx_get_positions": ("data", "posList", "rows", "list"),
    "mx_get_orders": ("data", "orders", "orderList", "rows", "list"),
    # 自选清单有两种合法形态：
    #  * 旧的原始妙想载荷：{"data": {...}}；
    #  * 新的紧凑清单：{"total": 89, "items": [...], "codes": [...]}。
    # `total` 是整数（0 也代表"空列表"这一有效结果），必须纳入白名单，
    # 否则工具明明调用成功却会被判成"未拿到有效数据"→ 本轮分析被判不完整。
    "mx_get_self_selects": ("total", "items", "data", "rows", "list"),
    "mx_search_news": ("data", "rows", "list"),
    "mx_screen_stocks": ("data", "rows", "list"),
}


def _tool_result_has_valid_payload(call: dict[str, Any]) -> bool:
    """必需读取工具的数据完整性：result 载荷可识别且非空结构。"""
    name = str(call.get("name") or "")
    keys = _READ_TOOL_PAYLOAD_KEYS.get(name)
    if not keys:
        return True
    result = call.get("result")
    if not isinstance(result, dict) or not bool(result.get("ok")):
        return False
    payload = result.get("result")
    if not isinstance(payload, dict):
        return False
    if call.get("projection_empty") or (
        name == "mx_search_news" and call.get("news_status", "SUCCESS") != "SUCCESS"
    ):
        return False
    for key in keys:
        value = payload.get(key)
        if isinstance(value, dict) and value:
            return True
        if isinstance(value, list) and value:
            return True
        if value is not None and not isinstance(value, (dict, list)):
            return True
    return False


def extract_planned_trade_symbols(decision: dict[str, Any]) -> list[tuple[str, str]]:
    """从合并 tool_calls 提取拟交易标的 → [(代码, 名称)]。"""
    symbols: list[tuple[str, str]] = []
    seen: set[str] = set()
    for call in decision.get("tool_calls") or []:
        if not isinstance(call, dict):
            continue
        result = call.get("result")
        if not isinstance(result, dict) or not bool(result.get("ok")):
            continue
        planned = result.get("planned_action")
        if not isinstance(planned, dict):
            continue
        action = str(planned.get("action") or "").upper()
        if action not in {"BUY", "SELL"}:
            continue
        symbol = str(planned.get("symbol") or "").strip()
        if not symbol or symbol in seen:
            continue
        seen.add(symbol)
        symbols.append((symbol, str(planned.get("name") or "").strip()))
    return symbols


def extract_memory_read_targets(decision: dict[str, Any]) -> set[str]:
    """收集全部成功 memory_read 调用的检索关键词（小写）。"""
    targets: set[str] = set()
    for call in decision.get("tool_calls") or []:
        if not isinstance(call, dict):
            continue
        if str(call.get("name") or "") != "memory_read":
            continue
        result = call.get("result")
        if not isinstance(result, dict) or not bool(result.get("ok")):
            continue
        arguments = call.get("arguments")
        keywords = None
        if isinstance(arguments, dict):
            keywords = arguments.get("keywords")
        if keywords is None and isinstance(result, dict):
            keywords = result.get("keywords")
        if isinstance(keywords, str):
            keywords = [keywords]
        if isinstance(keywords, list):
            for item in keywords:
                text = str(item or "").strip().lower()
                if text:
                    targets.add(text)
    return targets


def missing_required_tools(run_type: str, payload: dict[str, Any]) -> set[str]:
    """完整覆盖校验：静态必需工具 + 逐标的 memory_read。

    第三轮复审 P0：followup 合并后必须重新执行**全部**检查，
    不能只重查静态工具——否则模型补充了静态工具却仍跳过
    memory_read 时，门禁会被绕过。
    """
    required = _REQUIRED_TOOLS_BY_RUN_TYPE.get(run_type, frozenset())
    missing = set(required) - _successful_tool_names_static(payload)

    # P1（2026-10 复审）：交易任务对每个拟操作标的做逐标的记忆
    # 检索检查——拟买入/卖出的标的必须在 memory_read 的关键词
    # 里出现过（检索结果为空是有效结果，但完全没检索不算完成）。
    if run_type == "trade":
        planned_symbols = extract_planned_trade_symbols(payload)
        if planned_symbols:
            searched_targets = extract_memory_read_targets(payload)
            for symbol, name in planned_symbols:
                covered = symbol in searched_targets or (
                    bool(name) and name in searched_targets
                )
                if not covered:
                    missing.add(f"memory_read:{symbol}")
    return missing


def _successful_tool_names_static(payload: dict[str, Any]) -> set[str]:
    names: set[str] = set()
    for call in payload.get("tool_calls") or []:
        if not isinstance(call, dict):
            continue
        if _tool_result_has_valid_payload(call):
            names.add(str(call.get("name") or ""))
    return names
