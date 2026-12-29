"""从后端动作记录生成机器可读报告和最终答复中的执行说明。"""

from __future__ import annotations

from typing import Any

from app.services.runs.actions import planned_action_dedupe_key


def build_execution_report_payload(
    *,
    decision: dict[str, Any],
    executed_actions: list[dict[str, Any]],
    blocked_write_drafts: list[dict[str, Any]],
    execution_summary: dict[str, Any] | None,
    planned_actions: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """补丁 D：结构化执行报告（机器可读，供前端执行卡片渲染）。

    与 _build_backend_execution_report（文本版）同源同口径；状态枚举：
    SUBMITTED / VERIFIED / NOOP / UNKNOWN / NOT_CALLED / BLOCKED_MISSING_DATA。
    """
    trades: list[dict[str, Any]] = []
    cancels: list[dict[str, Any]] = []
    self_selects: list[dict[str, Any]] = []
    for item in executed_actions:
        action = str(item.get("action") or "").upper()
        if action in {"BUY", "SELL"}:
            trades.append(
                {
                    "symbol": str(item.get("symbol") or ""),
                    "action": action,
                    "quantity": int(item.get("quantity") or 0),
                    "status": "SUBMITTED",
                }
            )
        elif action == "CANCEL":
            cancels.append(
                {
                    "order_id": str(item.get("order_id") or ""),
                    "stock_code": item.get("stock_code"),
                    "status": "SUBMITTED",
                }
            )
        elif action == "MANAGE_SELF_SELECT":
            if bool(item.get("noop")):
                status = "NOOP"
            elif bool(item.get("verified")):
                status = "VERIFIED"
            else:
                status = "UNKNOWN"
            self_selects.append(
                {
                    "query": str(item.get("query") or ""),
                    "status": status,
                }
            )

    not_called_claims: list[dict[str, Any]] = []
    consistency = decision.get("consistency_analysis")
    if isinstance(consistency, dict):
        for check in ("trade", "self_select"):
            payload = consistency.get(check)
            if not isinstance(payload, dict) or not bool(payload.get("gap_detected")):
                continue
            for item in payload.get("claimed_changes") or []:
                if isinstance(item, dict):
                    not_called_claims.append(
                        {
                            "action": str(item.get("action") or ""),
                            "target": str(item.get("target") or ""),
                        }
                    )

    blocked_actions = [
        {
            "tool_name": str(item.get("tool_name") or ""),
            "action_type": str(item.get("action_type") or ""),
            "reason": str(item.get("reason") or "必需数据工具未成功调用，写操作被拦截"),
        }
        for item in blocked_write_drafts
        if isinstance(item, dict)
    ]

    # Preserve the former UI fields. The executor was never called for these
    # drafts, which is different from a lost response after a send.
    blocked_payloads = [
        item["planned_action"] for item in blocked_write_drafts
        if isinstance(item, dict) and isinstance(item.get("planned_action"), dict)
    ]
    blocked_keys = {planned_action_dedupe_key(item) for item in blocked_payloads}
    blocked_not_sent = [
        {
            "action": str(item.get("action") or "").upper(),
            "symbol": str(item.get("symbol") or item.get("stock_code") or ""),
            "query": item.get("query"),
            "order_id": item.get("order_id"),
            "quantity": item.get("quantity"),
            "status": "BLOCKED_NOT_SENT",
            "write_attempts": 0,
        }
        for item in blocked_payloads
    ]
    unresolved_count = int((execution_summary or {}).get("unresolved_count") or 0)
    missing_tools = [
        str(item) for item in (decision.get("missing_required_tools") or [])
    ]
    data_validation_passed = bool(decision.get("data_validation_passed", True))

    # 逐笔未落地动作详情（P2，2026-10 复审：不只给数量，还给
    # 哪只股票、什么动作、为什么没完成）。
    def target(item):
        if str(item.get("action") or "").upper() == "CANCEL":
            return str(item.get("order_id") or item.get("symbol") or "")
        return str(item.get("symbol") or item.get("order_id") or "")

    executed_keys: set[tuple[str, str, int]] = set()
    for item in executed_actions:
        if isinstance(item, dict):
            executed_keys.add(
                (
                    target(item),
                    str(item.get("action") or "").upper(),
                    int(item.get("quantity") or 0),
                )
            )
    unresolved_actions: list[dict[str, Any]] = []
    for item in planned_actions or []:
        if not isinstance(item, dict):
            continue
        action_name = str(item.get("action") or "").upper()
        if action_name not in {"BUY", "SELL", "CANCEL", "MANAGE_SELF_SELECT"}:
            continue
        key = (
            target(item),
            action_name,
            int(item.get("quantity") or 0),
        )
        if key in executed_keys or planned_action_dedupe_key(item) in blocked_keys:
            continue
        unresolved_actions.append(
            {
                "symbol": target(item),
                "action": action_name,
                "quantity": int(item.get("quantity") or 0),
                "status": "UNKNOWN",
                "reason": str(
                    (execution_summary or {}).get("error_message")
                    or "计划动作未确认执行"
                ),
            }
        )

    watch_results = []
    if decision.get("watch_scoped"):
        verified = {entry["query"]: entry["status"] for entry in self_selects}
        rejected = set(decision.get("watch_rejected") or [])
        blocked_by_query = {
            b["planned_action"]["query"]: b.get("reason")
            for b in blocked_write_drafts
            if (b.get("planned_action") or {}).get("action") == "MANAGE_SELF_SELECT"
        }
        for check in decision.get("watch_checks", []):
            q = check["query"]
            status = verified.get(q, "UNKNOWN")
            reason = ""
            if q in blocked_by_query:
                status, reason = "BLOCKED_NOT_SENT", blocked_by_query[q]
            elif q in rejected:
                status, reason = "REJECTED", "上游明确拒绝"
            elif status == "UNKNOWN":
                reason = "需先核对远端状态"
            watch_results.append(
                dict(
                    symbol=check["symbol"],
                    query=q,
                    operation=check.get("operation"),
                    evidence_roles=check.get("evidence_roles", {}),
                    resolved_refs=check.get("resolved_refs", {}),
                    invalid_refs=check.get("invalid_refs", []),
                    original_invalid_refs=check.get("original_invalid_refs", []),
                    correction=check.get("correction"),
                    verdict=check.get("verdict"),
                    status=status,
                    reason=reason,
                    write_attempts=0
                    if status in {"BLOCKED_NOT_SENT", "NOOP"}
                    else 1
                    if q in decision.get("watch_dispatched", [])
                    else None,
                )
            )
        unresolved_actions = [
            r for r in unresolved_actions if r.get("symbol") not in rejected
        ]
        unresolved_count = max(
            len(unresolved_actions), unresolved_count - len(rejected)
        )

    # 总体状态（前端徽章）：按最严重的事实降序取值
    if watch_results and (
        unresolved_count or any(r["status"] == "UNKNOWN" for r in watch_results)
    ):
        overall = "UNKNOWN"
    elif (
        watch_results
        and self_selects
        and (blocked_actions or any(r["status"] == "REJECTED" for r in watch_results))
    ):
        overall = "PARTIAL"
    elif watch_results and any(r["status"] == "REJECTED" for r in watch_results):
        overall = "REJECTED"
    elif blocked_actions or not_called_claims:
        overall = "NOT_CALLED"
    elif unresolved_count > 0 or unresolved_actions or any(
        item["status"] == "UNKNOWN" for item in self_selects
    ):
        overall = "UNKNOWN"
    elif trades or cancels:
        overall = "SUBMITTED"
    elif watch_results and all(r["status"] == "NOOP" for r in watch_results):
        overall = "NOOP"
    elif self_selects:
        overall = "VERIFIED"
    elif (decision.get("analysis_outcome") or {}).get("plans")==0 and not planned_actions:
        overall = "NO_ACTION"
    elif not data_validation_passed:
        overall = "INCOMPLETE"
    else:
        overall = "NO_ACTION"

    return {
        "schema": "backend_execution_report_v1",
        "overall_status": overall,
        "verified": overall == "VERIFIED",
        "trades": trades,
        "cancels": cancels,
        "self_selects": self_selects,
        "not_called_claims": not_called_claims,
        "blocked_actions": blocked_actions,
        "blocked_not_sent": blocked_not_sent,
        "unresolved_count": unresolved_count,
        "unresolved_actions": unresolved_actions,
        "missing_required_tools": missing_tools,
        "market_reason": decision.get("market_reason"),
        "block_reasons": decision.get("block_reasons") or [],
        "analysis_outcome": decision.get("analysis_outcome"),
        **({"watch_results": watch_results} if watch_results else {}),
        "data_validation_passed": data_validation_passed,
    }


def build_backend_execution_report(
    *,
    decision: dict[str, Any],
    executed_actions: list[dict[str, Any]],
    blocked_write_drafts: list[dict[str, Any]],
    execution_summary: dict[str, Any] | None,
) -> str:
    """补丁 D：后端权威执行结果报告（追加到最终结论之后）。

    模型负责解释为什么操作，后端负责证明操作究竟有没有发生。
    状态口径：NOT_CALLED / PLANNED / SUBMITTED / VERIFIED / NOOP /
    FAILED / UNKNOWN / BLOCKED_MISSING_DATA。
    """
    lines: list[str] = [
        "## 系统执行结果（后端权威记录）",
        "以下内容由后端根据工具计划、执行记录与回查状态生成，"
        "操作是否发生以后端记录为准。",
    ]

    trade_actions = [
        item
        for item in executed_actions
        if str(item.get("action") or "") in {"BUY", "SELL"}
    ]
    cancel_actions = [
        item for item in executed_actions if str(item.get("action") or "") == "CANCEL"
    ]
    self_select_actions = [
        item
        for item in executed_actions
        if str(item.get("action") or "") == "MANAGE_SELF_SELECT"
    ]

    trade_desc = (
        "、".join(
            f"{item.get('action')} {item.get('symbol')} {item.get('quantity')}股"
            for item in trade_actions
        )
        or "无"
    )
    lines.append(f"- 交易执行（SUBMITTED）：{trade_desc}")
    cancel_desc = (
        "、".join(f"撤单 {item.get('order_id')}" for item in cancel_actions) or "无"
    )
    lines.append(f"- 撤单请求（SUBMITTED）：{cancel_desc}")

    if self_select_actions:
        verified = [item for item in self_select_actions if item.get("verified") and not item.get("noop")]
        noop = [item for item in self_select_actions if item.get("noop")]
        other = [
            item
            for item in self_select_actions
            if not item.get("verified") and not item.get("noop")
        ]
        parts = []
        if verified:
            parts.append(
                "已回查确认（VERIFIED）："
                + "、".join(str(item.get("query") or "") for item in verified)
            )
        if noop:
            parts.append(
                "目标状态已满足、未发送写请求（NOOP）："
                + "、".join(str(item.get("query") or "") for item in noop)
            )
        if other:
            parts.append(
                "状态未确认（UNKNOWN）："
                + "、".join(str(item.get("query") or "") for item in other)
            )
        lines.append(
            "- 自选股变更：" + "；".join(parts) if parts else "- 自选股变更：无"
        )
    else:
        lines.append("- 自选股变更：无")

    # 声明了但未获执行确认（NOT_CALLED）
    consistency = decision.get("consistency_analysis")
    claimed_not_executed: list[str] = []
    if isinstance(consistency, dict):
        for check in ("trade", "self_select"):
            payload = consistency.get(check)
            if not isinstance(payload, dict):
                continue
            if not bool(payload.get("gap_detected")):
                continue
            for item in payload.get("claimed_changes") or []:
                if isinstance(item, dict):
                    claimed_not_executed.append(
                        f"{check}:{item.get('action')} {item.get('target')}"
                    )
    if claimed_not_executed:
        lines.append(
            "- 声明未获执行确认（NOT_CALLED，最终结论中不得表述为已执行）："
            + "；".join(claimed_not_executed)
        )

    if decision.get("watch_scoped"):
        for row in decision.get("watch_checks", []):
            if row.get("reason"):
                lines.append(f"- {row['symbol']} 自选未发送，{row['reason']}")
        for query in decision.get("watch_rejected", []):
            lines.append(f"- 自选操作已被上游拒绝，{query}")
    elif blocked_write_drafts and decision.get("review_block"):
        lines.append("- 计划已拦截，未发送写请求。" + str(decision["review_block"]))
        for issue in decision.get("block_reasons") or []:
            if issue not in decision["review_block"]:
                lines.append("- " + issue)
    elif any(d.get("phase") == "blocked_not_sent" for d in blocked_write_drafts):
        reasons = dict.fromkeys(str(d.get("reason") or "写入条件变化") for d in blocked_write_drafts)
        lines.append("- 以下动作发送前拦截。" + "。".join(reasons))
    elif blocked_write_drafts:
        lines.append(
            "- 已拦截的写操作（BLOCKED_MISSING_DATA，必需数据工具未调用）："
            + "、".join(
                str(item.get("tool_name") or "") for item in blocked_write_drafts
            )
        )

    for draft in blocked_write_drafts:
        item = draft.get("planned_action") if isinstance(draft, dict) else None
        if isinstance(item, dict):
            target = item.get("query") or item.get("order_id") or item.get("symbol") or item.get("stock_code")
            lines.append(f"- BLOCKED_NOT_SENT：{item.get('action')} {target}；写请求次数 0，不存在待回读或自动补发。")

    unresolved = int((execution_summary or {}).get("unresolved_count") or 0)
    if decision.get("watch_scoped"):
        unresolved = max(0, unresolved - len(decision.get("watch_rejected", [])))
    if unresolved > 0:
        lines.append(
            f"- 未落地计划动作（FAILED/UNKNOWN）：{unresolved} 条，"
            "相关操作不得表述为已执行。"
        )

    analysis=decision.get("analysis_outcome")
    if analysis and not analysis.get("plans") and not blocked_write_drafts and not executed_actions:
        lines.extend("- "+text for text in analysis["notes"])
        return "\n".join(lines)
    missing_tools = decision.get("missing_required_tools")
    reason = decision.get("market_reason")
    if reason:
        issues = {
            "expired":"行情已采集，但已过期",
            "invalid_time":"行情时间无法核验",
            "phase":"任务已跨交易阶段",
            "upstream":"行情上游没有可核验报价",
            "non_trading":"非已知交易日，实时行情不可用",
            "pre_open":"盘前历史资料仅供研究",
            "calendar_unknown":"交易日历未确认",
            "server_day":"行情服务器日期缺失或不匹配",
            "watch_changed":"自选清单已变化",
            "incomplete":"行情覆盖不完整",
        }
        lines.append(f"- gotdx_overview · {issues.get(reason,'行情未通过核验')}，本轮分析不完整。")
        missing_tools=[name for name in missing_tools or [] if name!="gotdx_overview"]
    if missing_tools:
        lines.append(
            f"- 数据完整性：必需工具缺失（{', '.join(missing_tools)}），"
            "本轮分析不完整。"
        )

    return "\n".join(lines)
