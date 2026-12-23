"""Separate immutable evidence from the one executable revision of a run."""

from __future__ import annotations

from typing import Any

from .actions import extract_planned_action_drafts

REVISION_INSTRUCTION = (
    "\n本次补查会使上一轮全部未执行草案失效。务必先完成数据核验，再用规划工具重新提交"
    "本轮保留的完整动作集合（包括仍保留的旧动作）。无新动作即撤回所有旧草案。"
    "规划成功只表示产生草案，不能声称已下单。"
)


def current_revision(
    decision: dict[str, Any], source: str = "initial"
) -> dict[str, Any]:
    if decision.get("plan_revisions"):
        return decision
    plans = extract_planned_action_drafts(decision.get("tool_calls"))
    return {**decision, "plan_revisions": [_entry(plans, 1, source)]}


def _entry(plans: list, version: int, source: str) -> dict:
    return {
        "revision": version,
        "supersedes": version - 1 or None,
        "stage": source,
        "status": "current" if plans else "empty",
        "actions": [item["planned_action"] for item in plans],
    }


def replace_decision(previous: dict, updated: dict, stage: str) -> dict:
    history = list(current_revision(previous)["plan_revisions"])
    calls = list(updated.get("tool_calls") or [])
    plans = extract_planned_action_drafts(calls)
    state = "superseded" if plans else "withdrawn"
    history[-1] = {**history[-1], "status": state}
    audit = []
    for call in previous.get("tool_calls") or []:
        if not isinstance(call, dict):
            continue
        result = call.get("result")
        if isinstance(result, dict) and "planned_action" in result:
            # Keep the original draft inspectable, outside the executable namespace.
            archived = dict(result)
            archived["retired_plan"] = archived.pop("planned_action")
            call = {**call, "result": archived, "retired_revision": len(history)}
        audit.append(call)
    history.append(_entry(plans, len(history) + 1, stage))
    return {
        **{
            k: previous[k]
            for k in (
                "original_final_answer",
                "consistency_gap",
                "consistency_analysis",
            )
            if k in previous
        },
        **updated,
        "tool_calls": audit + calls,
        "plan_revisions": history,
    }
