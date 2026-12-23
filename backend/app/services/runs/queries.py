"""列表分页和运行统计只查询窄列，避免加载模型请求和响应正文。"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any

from sqlalchemy import and_, or_, select
from sqlalchemy.orm import Session

from app.db.models import StrategyRun
from app.services.service_values import SHANGHAI_TZ, _assume_utc

ANALYSIS_TASK_NAMES = {"盘前分析", "午间复盘", "收盘分析", "夜间分析"}


def resolve_run_type_from_columns(
    run_type: str | None, schedule_name: str | None
) -> str:
    """不使用大 JSON 的 run_type 判定（列表/概览路径专用）。

    `_infer_run_type` 会回落到 trade_orders / 工具调用名，必须加载
    llm/skill payload；列表路径不允许付这个代价，改为只看列与任务名。
    """
    normalized = str(run_type or "").strip().lower()
    if normalized in {"analysis", "trade"}:
        return normalized
    name = str(schedule_name or "").strip()
    if name in ANALYSIS_TASK_NAMES:
        return "analysis"
    if name.startswith("上午运行") or name.startswith("下午运行"):
        return "trade"
    return "analysis"


def run_summary_columns() -> tuple[Any, ...]:
    """列表/概览可安全读取的窄列集合（绝不包含四个大 JSON 字段）。"""
    return (
        StrategyRun.id,
        StrategyRun.trigger_source,
        StrategyRun.run_type,
        StrategyRun.schedule_id,
        StrategyRun.schedule_name,
        StrategyRun.chat_session_id,
        StrategyRun.prompt_message_id,
        StrategyRun.response_message_id,
        StrategyRun.context_summary_version,
        StrategyRun.context_tokens_estimate,
        StrategyRun.status,
        StrategyRun.analysis_summary,
        StrategyRun.error_message,
        StrategyRun.input_tokens,
        StrategyRun.output_tokens,
        StrategyRun.total_tokens,
        StrategyRun.api_call_count,
        StrategyRun.executed_trade_count,
        StrategyRun.payload_storage,
        StrategyRun.metrics_status,
        StrategyRun.started_at,
        StrategyRun.finished_at,
    )


def to_naive_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value
    return value.astimezone(timezone.utc).replace(tzinfo=None)


def run_summary_from_row(row: Any) -> dict[str, Any]:
    return {
        "id": int(row["id"]),
        "trigger_source": str(row["trigger_source"] or "manual"),
        "run_type": resolve_run_type_from_columns(
            row["run_type"], row["schedule_name"]
        ),
        "schedule_id": row["schedule_id"],
        "schedule_name": row["schedule_name"],
        "chat_session_id": row["chat_session_id"],
        "prompt_message_id": row["prompt_message_id"],
        "response_message_id": row["response_message_id"],
        "context_summary_version": row["context_summary_version"],
        "context_tokens_estimate": row["context_tokens_estimate"],
        "status": str(row["status"] or ""),
        "analysis_summary": row["analysis_summary"],
        "error_message": row["error_message"],
        # 历史行尚未回填时保持 0/None，绝不在请求内运行时补算。
        "api_call_count": int(row["api_call_count"] or 0),
        "executed_trade_count": int(row["executed_trade_count"] or 0),
        "input_tokens": row["input_tokens"],
        "output_tokens": row["output_tokens"],
        "total_tokens": row["total_tokens"],
        "payload_storage": row["payload_storage"],
        "metrics_status": row["metrics_status"],
        "started_at": _assume_utc(row["started_at"]),
        "finished_at": _assume_utc(row["finished_at"]),
    }


def apply_run_filters(
    stmt: Any,
    *,
    run_date: date | None = None,
    status: str | None = None,
    before_id: int | None = None,
    cursor_started_at: datetime | None = None,
    cursor_id: int | None = None,
) -> Any:
    if run_date is not None:
        # run_date 是用户选择的上海日历日；started_at 存储为 naive UTC，
        # 因此先把上海日界换算成 UTC 再比较，避免凌晨 0-8 点的运行归错日期。
        start_of_day = (
            datetime.combine(run_date, datetime.min.time(), tzinfo=SHANGHAI_TZ)
            .astimezone(timezone.utc)
            .replace(tzinfo=None)
        )
        end_of_day = start_of_day + timedelta(days=1)
        stmt = stmt.where(
            StrategyRun.started_at >= start_of_day,
            StrategyRun.started_at < end_of_day,
        )

    normalized_status = str(status or "").strip().lower()
    if normalized_status:
        stmt = stmt.where(StrategyRun.status == normalized_status)

    # 游标分页：排序键 (started_at DESC, id DESC)，游标必须同键比较，
    # 否则时间戳与 id 顺序不一致时会漏行/重复（旧实现只按 id < before_id）。
    if cursor_started_at is not None and cursor_id is not None:
        cursor_naive = to_naive_utc(cursor_started_at)
        stmt = stmt.where(
            or_(
                StrategyRun.started_at < cursor_naive,
                and_(
                    StrategyRun.started_at == cursor_naive,
                    StrategyRun.id < int(cursor_id),
                ),
            )
        )
    elif before_id is not None:
        stmt = stmt.where(StrategyRun.id < before_id)

    return stmt


def list_run_summaries(
    db: Session,
    limit: int = 20,
    run_date: date | None = None,
    status: str | None = None,
    before_id: int | None = None,
    cursor_started_at: datetime | None = None,
    cursor_id: int | None = None,
) -> list[dict[str, Any]]:
    """运行列表的轻量查询：只读窄列，不加载任何原始载荷字段。"""
    stmt = apply_run_filters(
        select(*run_summary_columns()),
        run_date=run_date,
        status=status,
        before_id=before_id,
        cursor_started_at=cursor_started_at,
        cursor_id=cursor_id,
    )
    stmt = stmt.order_by(StrategyRun.started_at.desc(), StrategyRun.id.desc()).limit(
        max(1, int(limit))
    )
    rows = db.execute(stmt).mappings().all()
    return [run_summary_from_row(row) for row in rows]


def list_runs(
    db: Session,
    limit: int = 20,
    run_date: date | None = None,
    status: str | None = None,
    before_id: int | None = None,
    cursor_started_at: datetime | None = None,
    cursor_id: int | None = None,
) -> list[dict[str, Any]]:
    """兼容旧调用名：等同 list_run_summaries（不再返回重量级 ORM 对象）。

    需要完整载荷的调用方必须显式走 get_run() / 专用查询。
    """
    return list_run_summaries(
        db,
        limit=limit,
        run_date=run_date,
        status=status,
        before_id=before_id,
        cursor_started_at=cursor_started_at,
        cursor_id=cursor_id,
    )


def list_runs_page(
    db: Session,
    limit: int = 20,
    run_date: date | None = None,
    status: str | None = None,
    before_id: int | None = None,
    cursor_started_at: datetime | None = None,
    cursor_id: int | None = None,
) -> dict[str, Any]:
    page_size = max(1, limit)
    items = list_run_summaries(
        db,
        limit=page_size + 1,
        run_date=run_date,
        status=status,
        before_id=before_id,
        cursor_started_at=cursor_started_at,
        cursor_id=cursor_id,
    )
    has_more = len(items) > page_size
    items = items[:page_size]
    next_item = items[-1] if has_more and items else None
    return {
        "items": items,
        "next_before_id": int(next_item["id"]) if next_item else None,
        "next_cursor_started_at": next_item["started_at"] if next_item else None,
        "next_cursor_id": int(next_item["id"]) if next_item else None,
        "has_more": has_more,
    }


def get_runtime_overview(db: Session, *, now: datetime) -> dict[str, Any]:
    # 按时间窗口查询而非"最近 100 条"：默认调度密度（交易日每 30 分钟）
    # 下 3 个交易日即可超过 100 条，内存子集过滤会让近 3/7 天统计
    # 系统性偏低。
    #
    # 这里只取窄列（状态/时间/统计快照列），不再加载四个大 JSON：
    # 旧实现一次请求最多物化 1000 条完整 StrategyRun。
    window_start = (now - timedelta(days=7)).replace(tzinfo=None)
    stmt = (
        select(
            StrategyRun.id,
            StrategyRun.status,
            StrategyRun.run_type,
            StrategyRun.schedule_name,
            StrategyRun.started_at,
            StrategyRun.finished_at,
            StrategyRun.input_tokens,
            StrategyRun.output_tokens,
            StrategyRun.total_tokens,
            StrategyRun.api_call_count,
            StrategyRun.executed_trade_count,
        )
        .where(StrategyRun.started_at >= window_start)
        .order_by(StrategyRun.started_at.desc(), StrategyRun.id.desc())
        .limit(1000)
    )
    runs = [
        SimpleNamespace(
            id=int(row["id"]),
            status=str(row["status"] or ""),
            run_type=resolve_run_type_from_columns(
                row["run_type"], row["schedule_name"]
            ),
            started_at=_assume_utc(row["started_at"]),
            finished_at=_assume_utc(row["finished_at"]),
            input_tokens=row["input_tokens"],
            output_tokens=row["output_tokens"],
            total_tokens=row["total_tokens"],
            api_call_count=row["api_call_count"],
            executed_trade_count=row["executed_trade_count"],
        )
        for row in db.execute(stmt).mappings().all()
    ]
    latest_run = runs[0] if runs else None
    return {
        "last_run": build_runtime_last_run(latest_run),
        "today": build_runtime_summary_section(
            [
                run
                for run in runs
                if is_within_days(run.started_at, 1, now=now, same_day_only=True)
            ]
        ),
        "recent_3_days": build_runtime_summary_section(
            [run for run in runs if is_within_days(run.started_at, 3, now=now)]
        ),
        "recent_7_days": build_runtime_summary_section(
            [run for run in runs if is_within_days(run.started_at, 7, now=now)]
        ),
    }


def format_token_count(value: int) -> str:
    if not isinstance(value, int) or value <= 0:
        return "--"
    if value >= 1000:
        return f"{value / 1000:.1f}k"
    return str(value)


def get_duration_text(started_at: datetime | None, finished_at: datetime | None) -> str:
    if started_at is None or finished_at is None:
        return "进行中" if started_at is not None and finished_at is None else "--"
    start = _assume_utc(started_at)
    end = _assume_utc(finished_at)
    if start is None or end is None or end <= start:
        return "--"
    total_seconds = int((end - start).total_seconds())
    minutes = total_seconds // 60
    seconds = total_seconds % 60
    return f"{minutes}分{seconds:02d}秒"


def get_runtime_status_text(status: str | None) -> str:
    if status == "completed":
        return "正常"
    if status == "failed":
        return "失败"
    if status == "running":
        return "进行中"
    return "暂无记录"


def is_within_days(
    started_at: datetime | None,
    days: int,
    *,
    now: datetime,
    same_day_only: bool = False,
) -> bool:
    timestamp = _assume_utc(started_at)
    if timestamp is None:
        return False
    if same_day_only:
        local_started = timestamp.astimezone(SHANGHAI_TZ)
        local_now = now.astimezone(SHANGHAI_TZ)
        return local_started.date() == local_now.date()
    return now - timestamp <= timedelta(days=days)


def build_runtime_last_run(run: Any) -> dict[str, Any]:
    if run is None:
        return {
            "start_time": "--",
            "end_time": "--",
            "status": "idle",
            "status_text": "暂无记录",
            "duration": "--",
            "input_tokens": "--",
            "output_tokens": "--",
            "total_tokens": "--",
        }

    return {
        "start_time": run.started_at.isoformat() if run.started_at else "--",
        "end_time": run.finished_at.isoformat() if run.finished_at else "--",
        "status": run.status,
        "status_text": get_runtime_status_text(run.status),
        "duration": get_duration_text(run.started_at, run.finished_at),
        "input_tokens": format_token_count(int(run.input_tokens or 0)),
        "output_tokens": format_token_count(int(run.output_tokens or 0)),
        "total_tokens": format_token_count(int(run.total_tokens or 0)),
    }


def build_runtime_summary_section(runs: list[Any]) -> dict[str, Any]:
    analysis_count = len(runs)
    success_count = sum(1 for run in runs if run.status == "completed")
    api_calls = sum(int(run.api_call_count or 0) for run in runs)
    trades = sum(int(run.executed_trade_count or 0) for run in runs)
    input_tokens = sum(int(run.input_tokens or 0) for run in runs)
    output_tokens = sum(int(run.output_tokens or 0) for run in runs)
    total_tokens = sum(int(run.total_tokens or 0) for run in runs)
    return {
        "analysis_count": analysis_count,
        "api_calls": api_calls,
        "trades": trades,
        "success_rate": round((success_count / analysis_count) * 100, 1)
        if analysis_count > 0
        else 0.0,
        "input_tokens": format_token_count(input_tokens),
        "output_tokens": format_token_count(output_tokens),
        "total_tokens": format_token_count(total_tokens),
    }
