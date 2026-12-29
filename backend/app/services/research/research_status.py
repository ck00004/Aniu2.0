"""Keep research coverage, execution eligibility and actual actions distinct."""

PHASES = dict(
    pre="盘前",
    auction="集合竞价",
    morning="上午交易",
    lunch="午休",
    afternoon="下午交易",
    closed="盘后",
    non_trading="非交易日",
    unknown="日历未确认",
)


def outcome(team, decision, *, reasons, left, news_state):
    """Summarise only. This function never changes a tool or grant."""
    if getattr(team.settings, "run_type", None) != "analysis":
        return None
    live = team.snapshot.get("overview") or {}
    hist = team.snapshot.get("historical_close") or {}
    phase = live.get("phase")
    plans = team.data.get("plans") or []
    blocked = bool(
        plans
        and (
            reasons
            or decision.get("review_block")
            or not decision.get("data_validation_passed")
        )
    )
    stale = [name for name in ("research", "market", "phase") if left.get(name, 1) <= 0]
    if news_state == "stale":
        stale.append("news")
    expected_history = bool(live.get("research_only"))
    history_ok = bool(hist.get("complete") and hist.get("quotes"))
    missing = decision.get("missing_required_tools") or []
    other = [name for name in missing if name != "gotdx_overview"]
    degraded = bool(
        other
        or team.data.get("analysis_gaps")
        or team.data.get("research_degraded")
        or (expected_history and not history_ok)
        or (hist and not history_ok)
        or (
            not expected_history
            and ("gotdx_overview" in missing or (live and not live.get("complete")))
        )
        or news_state not in (None, "ready")
        or (not decision.get("data_validation_passed") and not missing)
    )
    status = (
        "blocked"
        if blocked
        else "expired"
        if stale
        else "degraded"
        if degraded
        else "completed"
    )
    notes = []
    if team.data.get("analysis_gaps"):
        notes.append("分析资料缺失 " + "、".join(team.data["analysis_gaps"]))
    if hist or expected_history:
        desc = PHASES.get(phase, "研究")
        if hist.get("date") and hist.get("quotes"):
            notes.append(
                f"{desc}研究采用 {hist['date']} {hist['end']} 已收盘数据，核验 {len(hist.get('quotes', []))}/{hist.get('total', 0)} 只，仅供研究。"
            )
        else:
            notes.append(f"{desc}未能确认已收盘行情，不作实时推断。")
        if hist and not history_ok:
            notes.append(
                f"已收盘分钟线要求每只 {hist.get('expected', 0)} 根，缺失 {len(hist.get('missing', []))} 只，未请求 {len(hist.get('not_requested', []))} 只。"
            )
    if expected_history:
        notes.append(
            "历史快照不能授权买卖或撤单。"
            if decision.get("watch_scoped")
            else "实时行情未取得写入资格。历史快照不能授权操作。"
        )
    elif "gotdx_overview" in missing:
        notes.append("实时行情未通过核验，缺失部分不可推断。")
    if stale:
        labels = dict(
            news="资讯", market="实时行情", research="研究快照", phase="交易阶段"
        )
        notes.append("、".join(labels[s] for s in stale) + "已过期或时间无效。")
    if news_state not in (None, "ready", "stale"):
        notes.append(
            "后台资讯批次有变化，自选按直接引用逐项核验。"
            if news_state == "revised" and decision.get("watch_scoped")
            else "本时段资讯未完整核验。"
        )
    if other:
        notes.append("其他必需数据未通过核验 " + "、".join(other))
    if not plans:
        notes.append("本轮未生成操作计划。")
    return dict(
        status=status,
        phase=phase,
        notes=notes,
        plans=len(plans),
        expired=stale,
        degraded=degraded,
        history_verified=history_ok,
        research_only=expected_history,
        news_state=news_state,
    )
