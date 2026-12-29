from __future__ import annotations

import inspect
import json
import logging
import queue
import re
import secrets
import time
import traceback
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from threading import Event, Lock, Thread
from types import SimpleNamespace
from typing import Any, Iterator

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session, selectinload

from app.core.auth import create_access_token
from app.core.config import get_settings
from app.core.constants import (
    DEFAULT_SYSTEM_PROMPT,
    default_task_prompt,
    normalize_schedule_task_prompt,
)
from app.core.prompt_templates import resolve_prompt_template
from app.db.database import session_scope
from app.db.models import (
    AppSettings,
    ChatMessageRecord,
    ChatSession,
    StrategyRun,
    StrategyRunAction,
    StrategySchedule,
    TradeIntent,
    TradeOrder,
)
from app.schemas.aniu import (
    AppSettingsUpdate,
    ChatMessageRead,
    ChatRequest,
    PersistentSessionRead,
    ScheduleUpdate,
)
from app.services import account_projection, mx_usage
from app.services.account_projection import _order_status_text as _order_status_text
from app.services.event_bus import make_emitter
from app.services.execution_plan_service import execution_plan_service
from app.services.execution_reconcile_service import (
    execution_reconcile_service,
)
from app.services.execution_runner_service import execution_runner_service
from app.services.llm_service import LLMStreamCancelled, llm_service
from app.services.mx_service import MXClient
from app.services.mx_skill_service import mx_skill_service
from app.services.research.budget import ContextBudgetExceeded, scope, track
from app.services.research.team import Team, options_for
from app.services.run_abort_service import run_abort_registry
from app.services.run_payload_service import (
    FIELD_TO_PAYLOAD_TYPE,
    run_payload_service,
)
from app.services.runs import (
    actions,
    details,
    failed,
    news,
    news_context,
    queries,
    reports,
    revisions,
    sources,
)
from app.services.runs.queries import ANALYSIS_TASK_NAMES
from app.services.runs.requirements import (
    _REQUIRED_TOOLS_BY_RUN_TYPE,
    missing_required_tools,
)
from app.services.runs.requirements import (
    _tool_result_has_valid_payload as _tool_result_has_valid_payload,
)
from app.services.service_values import SHANGHAI_TZ, _assume_utc, _parse_float
from app.services.token_estimator import (
    estimate_messages_tokens,
    estimate_text_tokens,
)
from app.services.trading_calendar_service import trading_calendar_service

logger = logging.getLogger(__name__)
_MX_SKILL_SERVICE_REF = mx_skill_service

TRADING_DAY_TYPE = "trading_day"
NON_TRADING_DAY_TYPE = "non_trading_day"
NON_TRADING_ANALYSIS_MAX_TASKS = 2


SCHEDULE_RETRY_DELAY = timedelta(minutes=5)
SCHEDULE_MAX_RETRIES = 3
ACCOUNT_PREFETCH_TOOL_NAMES = (
    "mx_get_balance",
    "mx_get_positions",
    "mx_get_orders",
)
ACCOUNT_OVERVIEW_CACHE_MAX_WORKERS = 3
AUTOMATION_SESSION_SLUG = "automation-default"
AUTOMATION_SESSION_TITLE = "自动化交易会话"
AUTOMATION_DEFAULT_CONTEXT_WINDOW_TOKENS = 131072
AUTOMATION_DEFAULT_TARGET_PROMPT_TOKENS = int(
    AUTOMATION_DEFAULT_CONTEXT_WINDOW_TOKENS * 0.85
)
AUTOMATION_DEFAULT_RECENT_MESSAGE_LIMIT = 24
AUTOMATION_DEFAULT_IDLE_SUMMARY_HOURS = 12
AUTOMATION_RESERVED_OUTPUT_TOKENS = 4000
AUTOMATION_SAFETY_BUFFER_TOKENS = 2000
SELF_SELECT_CONSISTENCY_WARNING = (
    "\n\n[系统一致性提示] 本轮最终结论提到了自选股变更，但系统未实际调用 "
    "mx_manage_self_select，因此未发生系统内自选股新增或移除。请以“本轮自选股变更”和工具执行记录为准。"
)
TRADE_CONSISTENCY_WARNING = (
    "\n\n[系统一致性提示] 本轮最终结论提到了交易执行，但系统未实际调用 "
    "mx_moni_trade 或 mx_moni_cancel，因此未发生系统内实际下单或撤单。请以交易执行记录和工具调用结果为准。"
)


@dataclass
class PersistentRunSessionContext:
    session_id: int
    prompt_message_id: int
    response_message_id: int | None
    summary_revision: int | None
    context_tokens_estimate: int | None
    messages: list[dict[str, Any]]


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def now_shanghai() -> datetime:
    return now_utc().astimezone(SHANGHAI_TZ)


def _normalize_market_day_type(value: Any) -> str:
    normalized = str(value or "").strip()
    if normalized == NON_TRADING_DAY_TYPE:
        return NON_TRADING_DAY_TYPE
    return TRADING_DAY_TYPE


def _extract_fixed_analysis_time(cron_expression: str | None) -> tuple[int, int] | None:
    if not cron_expression:
        return None

    parts = cron_expression.strip().split()
    if len(parts) != 5:
        return None

    try:
        minute = int(parts[0])
        hour = int(parts[1])
    except (TypeError, ValueError):
        return None

    if minute < 0 or minute > 59 or hour < 0 or hour > 23:
        return None

    return hour, minute


class RunFinalizationUncommitted(RuntimeError):
    """运行收尾（状态/结论/交易记录）最终提交失败。

    与"业务执行失败"严格区分：外部交易可能已经发生、冷表载荷可能已经独立
    提交，此时不能把运行标成 failed，也不能触发调度重试（会造成重复委托）。
    运行会被 park 成 `finalization_pending`，由启动恢复流程从冷表收敛。
    """


class AniuService:
    # 兼容旧入口，具体逻辑按职责放在 runs 包中。
    _extract_planned_actions = staticmethod(actions.extract_planned_actions)
    _extract_planned_action_drafts = staticmethod(actions.extract_planned_action_drafts)
    _extract_executed_actions = staticmethod(actions.extract_executed_actions)
    _hydrate_run_summary_metrics = staticmethod(details.hydrate_run_summary_metrics)
    _build_run_trade_details = staticmethod(details.build_run_trade_details)
    _extract_usage = staticmethod(details.extract_usage)
    _build_jin10_chunk_analysis_prompt = staticmethod(news.build_jin10_chunk_analysis_prompt)
    _build_jin10_merge_analysis_prompt = staticmethod(news.build_jin10_merge_analysis_prompt)
    _build_cls_chunk_analysis_prompt = staticmethod(news.build_cls_chunk_analysis_prompt)
    _build_cls_merge_analysis_prompt = staticmethod(news.build_cls_merge_analysis_prompt)
    _analyze_jin10_news = staticmethod(news.analyze_jin10_news)
    _build_backend_execution_report = staticmethod(reports.build_backend_execution_report)
    _build_execution_report_payload = staticmethod(reports.build_execution_report_payload)
    _select_primary_prefetched_context_meta = staticmethod(sources.select_primary_prefetched_context_meta)
    _build_analysis_summary = staticmethod(sources.build_analysis_summary)
    _decorate_final_answer_with_sources = staticmethod(sources.decorate_final_answer_with_sources)

    def __init__(self) -> None:
        self._run_lock = Lock()
        self._account_cache_lock = Lock()
        self._account_overview_cache: dict[str, Any] | None = None
        self._account_overview_cache_expires_at: datetime | None = None

    def _resolve_run_type(self, schedule: StrategySchedule | None) -> str:
        if schedule is None:
            return "analysis"

        run_type = str(schedule.run_type or "").strip()
        if run_type in {"analysis", "trade"}:
            return run_type

        name = str(schedule.name or "").strip()
        if name.startswith("上午运行") or name.startswith("下午运行"):
            return "trade"
        return "analysis"

    def _resolve_schedule_market_day_type(
        self, schedule: StrategySchedule | None
    ) -> str:
        if schedule is None:
            return TRADING_DAY_TYPE
        return _normalize_market_day_type(getattr(schedule, "market_day_type", None))

    def _market_day_matches(self, *, market_day_type: str, current_day: date) -> bool:
        is_trading_day = trading_calendar_service.is_trading_day(current_day)
        if _normalize_market_day_type(market_day_type) == NON_TRADING_DAY_TYPE:
            return not is_trading_day
        return is_trading_day

    def _validate_schedule_payloads(self, payloads: list[ScheduleUpdate]) -> None:
        non_trading_schedules = [
            payload
            for payload in payloads
            if _normalize_market_day_type(payload.market_day_type)
            == NON_TRADING_DAY_TYPE
        ]
        if len(non_trading_schedules) > NON_TRADING_ANALYSIS_MAX_TASKS:
            raise RuntimeError("非交易日最多只能配置两条分析定时任务。")

        for payload in non_trading_schedules:
            if str(payload.run_type or "analysis") != "analysis":
                raise RuntimeError("非交易日定时任务只能配置分析任务。")

    def _resolve_manual_run_profile(
        self,
        *,
        settings: AppSettings | Any,
        manual_run_type: str | None,
    ) -> tuple[str, str]:
        normalized = str(manual_run_type or "").strip().lower()
        if normalized == "trade":
            return (
                "trade",
                resolve_prompt_template(
                    getattr(settings, "prompt_templates", None),
                    "manual_trade_task_prompt",
                ),
            )
        task_prompt = str(getattr(settings, "task_prompt", "") or "").strip()
        if task_prompt:
            return ("analysis", task_prompt)
        return (
            "analysis",
            resolve_prompt_template(
                getattr(settings, "prompt_templates", None),
                "manual_analysis_task_prompt",
            ),
        )

    def _run_agent_supports_emit(self, run_agent: Any) -> bool:
        try:
            signature = inspect.signature(run_agent)
        except (TypeError, ValueError):
            return True

        for parameter in signature.parameters.values():
            if parameter.kind is inspect.Parameter.VAR_KEYWORD:
                return True
            if parameter.name == "emit":
                return True
        return False

    def _infer_run_type(self, run: StrategyRun) -> str:
        schedule_name = str(run.schedule_name or "").strip()
        if schedule_name in ANALYSIS_TASK_NAMES:
            return "analysis"
        if schedule_name.startswith("上午运行") or schedule_name.startswith("下午运行"):
            return "trade"

        if run.trade_orders:
            return "trade"

        executed_actions = run.executed_actions if isinstance(run.executed_actions, list) else []
        trade_actions = {"BUY", "SELL", "CANCEL"}
        if any(str(item.get("action") or "").upper() in trade_actions for item in executed_actions if isinstance(item, dict)):
            return "trade"

        tool_calls = details.get_run_tool_calls(run)
        trade_tool_names = {"mx_moni_trade", "mx_moni_cancel"}
        if any(str(item.get("name") or "") in trade_tool_names for item in tool_calls):
            return "trade"

        stored_run_type = str(run.run_type or "").strip()
        if stored_run_type in {"trade", "analysis"}:
            return stored_run_type

        return "analysis"

    def authenticate_login(self, password: str) -> dict[str, Any]:
        settings = get_settings()
        expected_password = settings.app_login_password

        if not expected_password:
            raise RuntimeError("未配置登录密码，请先设置 APP_LOGIN_PASSWORD。")

        if not secrets.compare_digest(password, expected_password):
            raise RuntimeError("密码错误。")

        token = create_access_token("single-user")
        return {
            "authenticated": True,
            "token": token,
        }

    def get_or_create_settings(self, db: Session) -> AppSettings:
        instance = db.scalar(select(AppSettings).limit(1))
        if instance is None:
            env = get_settings()
            instance = AppSettings(
                provider_name="openai-compatible",
                mx_api_key=env.mx_apikey,
                jin10_api_base_url=env.jin10_api_base_url,
                cls_api_base_url=env.cls_api_base_url,
                llm_base_url=env.openai_base_url,
                llm_api_key=env.openai_api_key,
                llm_model=env.openai_model,
                system_prompt=DEFAULT_SYSTEM_PROMPT,
            )
            db.add(instance)
            db.commit()
            db.refresh(instance)
        return instance

    def list_schedules(self, db: Session) -> list[StrategySchedule]:
        stmt = select(StrategySchedule).order_by(StrategySchedule.id.asc())
        schedules = list(db.scalars(stmt).all())
        mutated = False
        for schedule in schedules:
            if not schedule.name:
                schedule.name = "默认任务"
                mutated = True
            if str(schedule.run_type or "").strip() not in {"analysis", "trade"}:
                schedule.run_type = self._resolve_run_type(schedule)
                mutated = True
            normalized_market_day_type = self._resolve_schedule_market_day_type(schedule)
            if str(schedule.market_day_type or "").strip() != normalized_market_day_type:
                schedule.market_day_type = normalized_market_day_type
                mutated = True
            if not schedule.cron_expression:
                schedule.cron_expression = "*/30 * * * *"
                mutated = True
            normalized_task_prompt = normalize_schedule_task_prompt(
                schedule.run_type,
                schedule.task_prompt,
            )
            if schedule.task_prompt != normalized_task_prompt:
                schedule.task_prompt = normalized_task_prompt
                mutated = True
            if not schedule.timeout_seconds or schedule.timeout_seconds <= 0:
                schedule.timeout_seconds = 1800
                mutated = True
            if schedule.retry_count < 0:
                schedule.retry_count = 0
                mutated = True
            if schedule.enabled and schedule.next_run_at is None:
                schedule.next_run_at = self._compute_next_run_at(
                    schedule.cron_expression,
                    market_day_type=schedule.market_day_type,
                )
                mutated = True
        if mutated:
            db.commit()
            for schedule in schedules:
                db.refresh(schedule)
        if not schedules:
            instance = StrategySchedule(
                name="默认任务",
                run_type="analysis",
                market_day_type=TRADING_DAY_TYPE,
                cron_expression="*/30 * * * *",
                task_prompt=default_task_prompt("analysis"),
                timeout_seconds=1800,
                enabled=False,
            )
            db.add(instance)
            db.commit()
            db.refresh(instance)
            schedules = [instance]
        for schedule in schedules:
            schedule.retry_count = max(int(schedule.retry_count or 0), 0)
            schedule.last_run_at = _assume_utc(schedule.last_run_at)
            schedule.next_run_at = _assume_utc(schedule.next_run_at)
            schedule.retry_after_at = _assume_utc(schedule.retry_after_at)
            schedule.retry_deadline_at = _assume_utc(schedule.retry_deadline_at)
            schedule.created_at = _assume_utc(schedule.created_at)
            schedule.updated_at = _assume_utc(schedule.updated_at)
        return schedules

    def update_settings(self, db: Session, payload: AppSettingsUpdate) -> AppSettings:
        instance = self.get_or_create_settings(db)
        sensitive_fields = {"mx_api_key", "llm_api_key"}
        changed_fields: list[str] = []
        # exclude_unset：只更新请求中显式提供的字段。否则 Pydantic 会为
        # 未提交的字段填入 schema 默认值并整体写回，把后端自行维护的
        # automation_* 配置静默重置。
        for field, value in payload.model_dump(exclude_unset=True).items():
            if field in sensitive_fields:
                if isinstance(value, str) and "****" in value:
                    continue
            old_value = getattr(instance, field, None)
            if old_value != value:
                changed_fields.append(field)
            setattr(instance, field, value)
        db.add(instance)
        db.commit()
        db.refresh(instance)
        instance.created_at = _assume_utc(instance.created_at)
        instance.updated_at = _assume_utc(instance.updated_at)
        logger.info("settings updated: changed_fields=%s", changed_fields)
        return instance

    def replace_schedules(
        self, db: Session, payloads: list[ScheduleUpdate]
    ) -> list[StrategySchedule]:
        self._validate_schedule_payloads(payloads)
        existing = {item.id: item for item in self.list_schedules(db)}
        keep_ids: set[int] = set()

        for payload in payloads:
            data = payload.model_dump()
            schedule_id = data.pop("id", None)
            if schedule_id is not None and schedule_id in existing:
                instance = existing[schedule_id]
            else:
                instance = StrategySchedule()
                db.add(instance)
                db.flush()

            for field, value in data.items():
                setattr(instance, field, value)

            instance.task_prompt = normalize_schedule_task_prompt(
                instance.run_type,
                instance.task_prompt,
            )
            instance.market_day_type = _normalize_market_day_type(
                instance.market_day_type
            )

            if (
                instance.run_type == "analysis"
                and instance.market_day_type == TRADING_DAY_TYPE
                and instance.name in ANALYSIS_TASK_NAMES
            ):
                parsed_time = _extract_fixed_analysis_time(instance.cron_expression)
                if parsed_time is not None:
                    hour, minute = parsed_time
                    instance.cron_expression = f"{minute} {hour} * * 1-5"

            instance.next_run_at = self._compute_next_run_at(
                instance.cron_expression,
                market_day_type=instance.market_day_type,
            )
            db.add(instance)
            db.flush()
            keep_ids.add(instance.id)

        for schedule_id, instance in existing.items():
            if schedule_id not in keep_ids:
                db.delete(instance)

        db.commit()
        logger.info(
            "schedules replaced: kept=%s, deleted=%s",
            keep_ids,
            set(existing.keys()) - keep_ids,
        )
        return self.list_schedules(db)

    # 保留路由、技能及现有调用方使用的服务入口。
    list_run_summaries = staticmethod(queries.list_run_summaries)
    list_runs = staticmethod(queries.list_runs)
    list_runs_page = staticmethod(queries.list_runs_page)

    def get_runtime_overview(self, db: Session) -> dict[str, Any]:
        return queries.get_runtime_overview(db, now=now_utc())

    def fail_stale_running_runs(self, db: Session) -> int:
        """启动时把遗留的 running 状态运行标记为失败。

        进程在运行中被杀死/重启时，run 行会永远停留在 "running"（调度
        线程是 daemon 线程，shutdown 的 join 超时后直接被硬杀）。这些
        僵尸记录会阻塞删除并让前端事件流永久挂起，必须在启动时收敛。

        同时把受影响调度的 next_run_at 推进到下一个 cron 槽位：被杀的
        run 可能已执行部分真实交易但未持久化会话上下文，若调度仍指向
        过去的时间，重启后会立即重跑同一槽位，模型不知道已执行的交易
        而重新下单——这是重复委托/敞口放大的真实路径。
        """
        stale_runs = list(
            db.scalars(
                select(StrategyRun).where(StrategyRun.status == "running")
            ).all()
        )
        affected_schedule_ids: set[int] = set()
        for run in stale_runs:
            run.status = "failed"
            run.error_message = "运行中断：服务重启，任务未完成。"
            run.finished_at = now_utc()
            db.add(run)
            if run.schedule_id and run.trigger_source == "schedule":
                affected_schedule_ids.add(int(run.schedule_id))
        for schedule_id in affected_schedule_ids:
            schedule = db.get(StrategySchedule, schedule_id)
            if schedule is None or not schedule.enabled:
                continue
            try:
                schedule.next_run_at = self._compute_next_run_at(
                    schedule.cron_expression,
                    from_time=now_shanghai(),
                    market_day_type=schedule.market_day_type,
                )
            except Exception as exc:
                # 日历等依赖失败时退到保守间隔：宁可推迟也不允许立即
                # 重触发同一槽位。
                schedule.next_run_at = now_utc() + timedelta(minutes=30)
                logger.warning(
                    "advance next_run_at after stale run failed for schedule_id=%s, "
                    "fallback to +30min: %s",
                    schedule_id,
                    exc,
                )
            schedule.retry_count = 0
            schedule.retry_after_at = None
            schedule.retry_deadline_at = None
            db.add(schedule)
        if stale_runs:
            db.commit()
            logger.warning(
                "marked %s stale running run(s) as failed at startup "
                "(advanced %s affected schedule(s))",
                len(stale_runs),
                len(affected_schedule_ids),
            )
        return len(stale_runs)

    def get_run(self, db: Session, run_id: int) -> StrategyRun | None:
        stmt = (
            select(StrategyRun)
            .where(StrategyRun.id == run_id)
            .options(
                selectinload(StrategyRun.trade_orders),
                selectinload(StrategyRun.actions).selectinload(StrategyRunAction.results),
            )
        )
        run = db.scalar(stmt)
        if run is not None:
            # 阶段 C：热表旧字段可能已被清空，用冷表补齐后再做展示字段派生。
            # 冷表也拿不到时保持 None（前端显示"无原始载荷"），不阻断详情。
            try:
                run_payload_service.hydrate_run(db, run)
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "hydrate_run payloads failed: run_id=%s err=%s", run_id, exc
                )
            self._hydrate_run_datetimes(run, include_display_fields=True)
        return run

    def get_run_raw_tool_preview(
        self, db: Session, run_id: int, preview_index: int
    ) -> dict[str, Any]:
        run = self.get_run(db, run_id)
        if run is None:
            raise LookupError("运行记录不存在。")

        preview = details.build_raw_tool_preview_by_index(run, preview_index)
        if preview is None:
            raise LookupError("原始工具预览不存在。")
        return preview

    def get_persistent_session(self, db: Session) -> PersistentSessionRead:
        session = self._get_or_create_persistent_session(db)
        total_count = db.execute(
            select(func.count(ChatMessageRecord.id)).where(
                ChatMessageRecord.session_id == session.id
            )
        ).scalar_one()
        return self._build_persistent_session_read(session, total_count=total_count)

    def reset_persistent_session(self, db: Session) -> PersistentSessionRead:
        settings = self.get_or_create_settings(db)
        previous_session = self._get_or_create_persistent_session(db)
        archived_slug = self._build_archived_automation_session_slug(previous_session.id)
        previous_session.slug = archived_slug

        archived_title = str(previous_session.title or AUTOMATION_SESSION_TITLE).strip()
        if archived_title == AUTOMATION_SESSION_TITLE:
            previous_session.title = f"{AUTOMATION_SESSION_TITLE}（已清空）"

        new_session = ChatSession(
            title=AUTOMATION_SESSION_TITLE,
            kind="automation",
            slug=AUTOMATION_SESSION_SLUG,
        )
        db.add(new_session)
        db.flush()

        settings.automation_session_id = new_session.id
        db.add(settings)
        db.commit()
        db.refresh(new_session)

        return self._build_persistent_session_read(new_session, total_count=0)

    def list_persistent_session_messages(
        self,
        db: Session,
        *,
        limit: int = 50,
        before_id: int | None = None,
    ) -> tuple[PersistentSessionRead, list[ChatMessageRead], int | None, bool]:
        session = self._get_or_create_persistent_session(db)
        page_size = max(1, int(limit))
        total_count = db.execute(
            select(func.count(ChatMessageRecord.id)).where(
                ChatMessageRecord.session_id == session.id
            )
        ).scalar_one()

        stmt = (
            select(ChatMessageRecord)
            .where(ChatMessageRecord.session_id == session.id)
            .order_by(ChatMessageRecord.id.desc())
        )
        if before_id is not None:
            stmt = stmt.where(ChatMessageRecord.id < before_id)

        records = (
            db.execute(stmt.limit(page_size + 1)).scalars().all()
        )
        has_more = len(records) > page_size
        if has_more:
            records = records[:page_size]
        records.reverse()
        next_before_id = records[0].id if has_more and records else None

        session_read = self._build_persistent_session_read(
            session,
            total_count=total_count,
        )
        return (
            session_read,
            [
                ChatMessageRead(
                    id=record.id,
                    role=record.role,
                    content=record.content,
                    tool_calls=record.tool_calls,
                    attachments=None,
                    created_at=_assume_utc(record.created_at),
                )
                for record in records
            ],
            next_before_id,
            has_more,
        )

    def _build_persistent_session_read(
        self,
        session: ChatSession,
        *,
        total_count: int,
    ) -> PersistentSessionRead:
        return PersistentSessionRead(
            id=session.id,
            title=session.title,
            kind=str(session.kind or "automation"),
            slug=session.slug,
            created_at=_assume_utc(session.created_at),
            updated_at=_assume_utc(session.updated_at),
            last_message_at=_assume_utc(session.last_message_at),
            message_count=int(total_count),
            archived_summary=session.archived_summary,
            summary_revision=int(session.summary_revision or 0),
            last_compacted_message_id=session.last_compacted_message_id,
            last_compacted_run_id=session.last_compacted_run_id,
        )

    def _build_archived_automation_session_slug(self, session_id: int) -> str:
        timestamp = now_utc().strftime("%Y%m%d%H%M%S")
        return f"{AUTOMATION_SESSION_SLUG}-archived-{session_id}-{timestamp}"

    def delete_run(self, db: Session, run_id: int, *, force: bool = False) -> None:
        run = db.get(StrategyRun, run_id)
        if run is None:
            raise LookupError("运行记录不存在。")
        if str(run.status or "").strip().lower() in {"running", "pending"}:
            if not force:
                raise RuntimeError("运行中的任务不可删除，请等待任务结束后重试。")
            if self._run_lock.locked():
                raise RuntimeError("当前仍有任务正在执行，暂不能强制删除，请稍后重试。")

        # 阶段 D：交易意图是审计记录，删除运行会解除它与意图的关联。
        # 不静默处理——除非调用方显式 force，否则要求人工确认。
        intent_count = int(
            db.scalar(
                select(func.count(TradeIntent.id)).where(TradeIntent.run_id == run_id)
            )
            or 0
        )
        if intent_count > 0 and not force:
            raise RuntimeError(
                f"该运行存在 {intent_count} 条交易意图（交易审计记录），"
                "默认不允许删除。确认要删除请传 force=true，"
                "届时意图记录会保留，但与本次运行/动作的关联会被解除。"
            )

        related_session_id = run.chat_session_id
        db.execute(delete(ChatMessageRecord).where(ChatMessageRecord.run_id == run_id))
        if intent_count > 0:
            # 显式解除关联（外键 ON DELETE SET NULL 的等价语义，且留痕）
            db.execute(
                TradeIntent.__table__.update()
                .where(TradeIntent.run_id == run_id)
                .values(run_id=None, action_id=None)
            )
            logger.warning(
                "run deleted with %s trade intents (linkage cleared): run_id=%s",
                intent_count,
                run_id,
            )
        db.delete(run)

        if related_session_id is not None:
            session = db.get(ChatSession, related_session_id)
            if session is not None:
                last_message = db.scalar(
                    select(ChatMessageRecord)
                    .where(ChatMessageRecord.session_id == related_session_id)
                    .order_by(ChatMessageRecord.id.desc())
                    .limit(1)
                )
                session.last_message_at = (
                    _assume_utc(last_message.created_at) if last_message is not None else None
                )
                db.add(session)

        db.commit()

    def _hydrate_run_datetimes(
        self, run: StrategyRun, *, include_display_fields: bool
    ) -> None:
        run.started_at = _assume_utc(run.started_at)
        run.finished_at = _assume_utc(run.finished_at)
        run.run_type = self._infer_run_type(run)
        self._hydrate_run_summary_metrics(run)
        if include_display_fields:
            details.hydrate_run_display_fields(run)
            for order in run.trade_orders:
                order.created_at = _assume_utc(order.created_at)
            for action in run.actions:
                action.created_at = _assume_utc(action.created_at)
                action.updated_at = _assume_utc(action.updated_at)
                action.executed_at = _assume_utc(action.executed_at)
                for result in action.results:
                    result.created_at = _assume_utc(result.created_at)
                    result.finished_at = _assume_utc(result.finished_at)

    @contextmanager
    def _finalization_guard(self, run_id: int) -> Iterator[None]:
        """收尾事务的兜底护栏：失败时 park，不冒充业务失败。

        用法：`with self._finalization_guard(run_id), session_scope() as db:`
        —— 内层 session_scope 提交失败时异常会冒泡到这里，此处把运行标记成
        `finalization_pending`（独立小事务，best effort），并抛
        `RunFinalizationUncommitted` 让外层异常处理器跳过"标 failed + 调度重试"。
        """
        try:
            yield
        except RunFinalizationUncommitted:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.error(
                "run finalization commit failed, parking as finalization_pending: "
                "run_id=%s err=%s",
                run_id,
                exc,
            )
            self._park_finalization_pending(run_id, exc)
            raise RunFinalizationUncommitted(str(exc)) from exc

    def _persist_archive_markers(
        self,
        *,
        run_id: int,
        payload_storage: str,
        metrics_status: str,
        metrics: dict[str, Any],
        executed_actions: Any,
    ) -> None:
        """在独立小事务里落"归档标记 + 统计快照 + 已执行动作"。

        这些字段是恢复 `finalization_pending` 运行的依据：即使随后的收尾事务
        整体失败，也能从冷表 + 这些标记还原指标与交易事实。
        """
        try:
            with session_scope() as db:
                run = db.get(StrategyRun, run_id)
                if run is None:
                    return
                run.payload_storage = payload_storage
                run.metrics_status = metrics_status
                run.api_call_count = metrics.get("api_call_count")
                run.executed_trade_count = metrics.get("executed_trade_count")
                run.input_tokens = metrics.get("input_tokens")
                run.output_tokens = metrics.get("output_tokens")
                run.total_tokens = metrics.get("total_tokens")
                if executed_actions is not None:
                    run.executed_actions = executed_actions
                db.add(run)
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "persist archive markers failed: run_id=%s err=%s", run_id, exc
            )

    def _park_finalization_pending(self, run_id: int, exc: Exception) -> None:
        """把运行标记为 `finalization_pending`（独立事务、尽力而为）。"""
        try:
            with session_scope() as db:
                run = db.get(StrategyRun, run_id)
                if run is None:
                    return
                run.status = "finalization_pending"
                run.error_message = (
                    "运行收尾提交失败（外部交易与原始载荷可能已保存）："
                    f"{type(exc).__name__}: {exc}"
                )
                db.add(run)
        except Exception as park_exc:  # noqa: BLE001
            logger.error(
                "park finalization_pending failed: run_id=%s err=%s",
                run_id,
                park_exc,
            )

    def recover_finalization_pending_runs(self, db: Session) -> int:
        """启动恢复：收敛 `finalization_pending` 运行。

        规则：
        * 指标缺失 → 从冷表解压载荷重算（绝不按"空热表"算成 0）；
        * `executed_actions` 存在但 `trade_orders` 缺失 → 补齐交易事实；
        * 运行状态按"是否有执行动作/是否有错误"收敛为 completed 或 failed；
        * 不改动 `payload_storage`（冷表已提交就保持 cold）。
        """
        pending = list(
            db.scalars(
                select(StrategyRun).where(StrategyRun.status == "finalization_pending")
            ).all()
        )
        if not pending:
            return 0
        recovered = 0
        for run in pending:
            try:
                # 载荷优先从冷表恢复（此时热表字段多半是 NULL）
                try:
                    run_payload_service.hydrate_run(db, run)
                except Exception as exc:  # noqa: BLE001
                    logger.warning(
                        "recover: hydrate failed run_id=%s err=%s", run.id, exc
                    )
                if any(
                    getattr(run, field, None) is None
                    for field in (
                        "api_call_count",
                        "input_tokens",
                        "output_tokens",
                        "total_tokens",
                    )
                ):
                    self._hydrate_run_summary_metrics(run)
                    if run.metrics_status in {None, "unavailable"}:
                        run.metrics_status = self._resolve_metrics_status(
                            llm_request=run.llm_request_payload,
                            llm_response=run.llm_response_payload,
                            skill_payloads=run.skill_payloads,
                            decision=run.decision_payload,
                        )
                    # 恢复就是要落库，这里必须保持 dirty（不能用 set_committed_value）
                    run.api_call_count = int(run.api_call_count or 0)
                    run.total_tokens = run.total_tokens

                # 补齐交易事实（trade_orders 只在收尾事务里写过，可能缺失）
                existing_orders = {
                    (o.symbol, o.action, int(o.quantity or 0))
                    for o in (run.trade_orders or [])
                }
                actions = (
                    run.executed_actions
                    if isinstance(run.executed_actions, list)
                    else []
                )
                for action in actions:
                    if not isinstance(action, dict):
                        continue
                    action_name = str(action.get("action") or "")
                    if action_name not in {"BUY", "SELL"}:
                        continue
                    key = (
                        str(action.get("symbol") or ""),
                        action_name,
                        int(action.get("quantity") or 0),
                    )
                    if key in existing_orders:
                        continue
                    db.add(
                        TradeOrder(
                            run_id=run.id,
                            symbol=key[0],
                            action=action_name,
                            quantity=key[2],
                            price_type=str(action.get("price_type") or "MARKET"),
                            price=_parse_float(action.get("price")),
                            status=str(action.get("status") or "submitted"),
                            response_payload=action.get("response"),
                        )
                    )
                    existing_orders.add(key)

                has_error_note = "提交失败" in str(run.error_message or "")
                run.status = "completed" if actions or not has_error_note else "failed"
                run.finished_at = run.finished_at or now_utc()
                run.error_message = (
                    f"{run.error_message}（已由启动恢复收敛）"
                    if run.error_message
                    else "收尾提交失败，已由启动恢复收敛。"
                )
                db.add(run)
                recovered += 1
            except Exception as exc:  # noqa: BLE001
                logger.error(
                    "recover finalization_pending failed: run_id=%s err=%s",
                    getattr(run, "id", None),
                    exc,
                )
        if recovered:
            db.commit()
            logger.warning(
                "recovered %d finalization_pending runs at startup", recovered
            )
        return recovered

    def _apply_run_payload_storage(
        self,
        run: StrategyRun,
        *,
        cold_stored: bool,
        llm_request: Any,
        llm_response: Any,
        skill_payloads: Any,
        decision: Any,
    ) -> None:
        """根据冷表是否真正落盘，决定"不写热表"还是"热表兜底"。

        `cold_stored=True` 时**不**给 run 赋载荷字段（热表保持 SQL NULL）；
        False 时把载荷挂回 run，随本次收尾事务写入热表兜底，并标记
        `payload_storage=hot_fallback` 供后续重新迁移。
        """
        if not cold_stored:
            run.llm_request_payload = llm_request
            run.llm_response_payload = llm_response
            run.skill_payloads = skill_payloads
            run.decision_payload = decision
            logger.error(
                "run payloads kept in hot table (cold store failed): run_id=%s",
                getattr(run, "id", None),
            )
        run.payload_storage = "cold" if cold_stored else "hot_fallback"
        run.metrics_status = self._resolve_metrics_status(
            llm_request=llm_request,
            llm_response=llm_response,
            skill_payloads=skill_payloads,
            decision=decision,
        )

    def _resolve_metrics_status(
        self,
        *,
        llm_request: Any,
        llm_response: Any,
        skill_payloads: Any,
        decision: Any,
    ) -> str:
        """统计快照的完整度口径（避免把"算不出来"当成真实的 0）。

        * complete：skill 载荷 + 至少一份 LLM 载荷在手，Token 与调用次数可信；
        * partial ：只有部分载荷，指标可能偏小；
        * unavailable：完全没有载荷（通常是启动即失败的运行）。
        """
        has_skill = skill_payloads is not None
        has_llm = llm_request is not None or llm_response is not None
        has_decision = decision is not None
        if has_skill and has_llm:
            return "complete"
        if has_skill or has_llm or has_decision:
            return "partial"
        return "unavailable"

    def _warn_on_unregistered_trade_intents(
        self, db: Session, *, run_id: int, executed_actions: Any
    ) -> None:
        """安全网：真实买卖动作必须有对应的 trade_intents 记录。

        交易意图挡板挂在 `skills/mx_core/execution.py::_handle_moni_trade`
        上（真实下单的唯一出口）。一旦出现"执行了买卖却没有意图行"，
        说明该路径绕过了挡板（例如未来新增的执行入口），必须立刻可见。
        这里是只读检查 + 告警，不改变运行状态。
        """
        actions = executed_actions if isinstance(executed_actions, list) else []
        trade_actions = [
            item
            for item in actions
            if isinstance(item, dict)
            and str(item.get("action") or "").upper() in {"BUY", "SELL", "CANCEL"}
        ]
        if not trade_actions:
            return
        try:
            registered = int(
                db.scalar(
                    select(func.count(TradeIntent.id)).where(
                        TradeIntent.run_id == run_id
                    )
                )
                or 0
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "trade intent safety-net check failed: run_id=%s err=%s", run_id, exc
            )
            return
        if registered >= len(trade_actions):
            return
        logger.warning(
            "trade executed without registered intent: run_id=%s trades=%s intents=%s "
            "actions=%s",
            run_id,
            len(trade_actions),
            registered,
            [
                {
                    "action": item.get("action"),
                    "symbol": item.get("symbol"),
                    "intent_id": item.get("intent_id"),
                }
                for item in trade_actions
            ],
        )

    def _build_account_overview(
        self, balance_payload: dict[str, Any] | None, positions_payload: dict[str, Any] | None
    ) -> dict[str, Any]:
        return account_projection.build_account_overview(
            now_shanghai().date(), balance_payload, positions_payload
        )

    def _get_cached_account_overview(self) -> dict[str, Any] | None:
        with self._account_cache_lock:
            if (
                self._account_overview_cache is None
                or self._account_overview_cache_expires_at is None
                or self._account_overview_cache_expires_at <= now_utc()
            ):
                self._account_overview_cache = None
                self._account_overview_cache_expires_at = None
                return None

            return dict(self._account_overview_cache)

    def _set_cached_account_overview(self, overview: dict[str, Any]) -> None:
        ttl_seconds = max(0, int(get_settings().account_overview_cache_ttl_seconds))
        if ttl_seconds <= 0:
            with self._account_cache_lock:
                self._account_overview_cache = None
                self._account_overview_cache_expires_at = None
            return

        # Keep debug-only upstream payloads out of the process cache to reduce
        # steady-state RSS while preserving the normalized account summary.
        cached_overview = dict(overview)
        cached_overview.pop("raw_balance", None)
        cached_overview.pop("raw_positions", None)
        cached_overview.pop("raw_orders", None)

        with self._account_cache_lock:
            self._account_overview_cache = cached_overview
            self._account_overview_cache_expires_at = now_utc() + timedelta(
                seconds=ttl_seconds
            )

    def _fetch_live_account_payloads(
        self, client: MXClient
    ) -> dict[str, dict[str, Any]]:
        return {
            "balance": self._safe_call(client.get_balance),
            "positions": self._safe_call(client.get_positions),
            "orders": self._safe_call(client.get_orders),
        }

    def _extract_tool_result(
        self, tool_calls: list[dict[str, Any]], tool_name: str
    ) -> dict[str, Any] | None:
        for item in reversed(tool_calls):
            if item.get("name") != tool_name:
                continue
            result = item.get("result")
            if not isinstance(result, dict) or not result.get("ok"):
                continue
            payload = result.get("result")
            if isinstance(payload, dict):
                return payload
        return None

    def get_account_overview(
        self,
        *,
        include_raw: bool = False,
        force_refresh: bool = False,
    ) -> dict[str, Any]:
        if not force_refresh and not include_raw:
            cached_overview = self._get_cached_account_overview()
            if cached_overview is not None:
                return cached_overview

        with session_scope() as db:
            settings = self.get_or_create_settings(db)

        # 远端账户查询失败时才加载一次历史任务快照。
        cached_snapshot: dict[str, Any] = {}

        def _load_cached_snapshot() -> tuple[
            dict[str, Any] | None, dict[str, Any] | None, dict[str, Any] | None
        ]:
            if not cached_snapshot:
                with session_scope() as snap_db:
                    balance, positions, orders = self._get_recent_account_snapshot(
                        snap_db
                    )
                cached_snapshot["balance"] = balance
                cached_snapshot["positions"] = positions
                cached_snapshot["orders"] = orders
            return (
                cached_snapshot.get("balance"),
                cached_snapshot.get("positions"),
                cached_snapshot.get("orders"),
            )

        errors: list[str] = []
        balance_result: dict[str, Any] | None = None
        positions_result: dict[str, Any] | None = None
        orders_result: dict[str, Any] | None = None
        client: MXClient | None = None

        if settings.mx_api_key:
            try:
                client = MXClient(api_key=settings.mx_api_key)
            except Exception as exc:
                cached_balance_result, cached_positions_result, cached_orders_result = (
                    _load_cached_snapshot()
                )
                if (
                    cached_balance_result is None
                    and cached_positions_result is None
                    and cached_orders_result is None
                ):
                    return account_projection.build_account_response(
                        today=now_shanghai().date(),
                        balance_result=None,
                        positions_result=None,
                        orders_result=None,
                        errors=[str(exc)],
                        include_raw=include_raw,
                    )

                errors.append(f"{str(exc)}，当前展示最近一次任务缓存的账户数据。")
                overview = account_projection.build_account_response(
                    today=now_shanghai().date(),
                    balance_result=cached_balance_result,
                    positions_result=cached_positions_result,
                    orders_result=cached_orders_result,
                    errors=errors,
                    include_raw=include_raw,
                )
                return overview

        try:
            if client is not None:
                with mx_usage.calling("manual" if force_refresh else "account"):
                    live_payloads = self._fetch_live_account_payloads(client)

                balance_payload = live_payloads["balance"]
                if not balance_payload.get("ok"):
                    cached_balance_result, cached_positions_result, cached_orders_result = (
                        _load_cached_snapshot()
                    )
                    if cached_balance_result is not None:
                        balance_result = cached_balance_result
                        errors.append(
                            f"{str(balance_payload.get('error') or '资金接口失败')}，当前展示最近一次任务缓存的账户资金。"
                        )
                    else:
                        balance_result = None
                        errors.append(
                            str(balance_payload.get("error") or "资金接口失败")
                        )
                else:
                    balance_result = balance_payload.get("result")

                positions_payload = live_payloads["positions"]
                if not positions_payload.get("ok"):
                    cached_balance_result, cached_positions_result, cached_orders_result = (
                        _load_cached_snapshot()
                    )
                    if cached_positions_result is not None:
                        positions_result = cached_positions_result
                        errors.append(
                            f"{str(positions_payload.get('error') or '持仓接口失败')}，当前展示最近一次任务缓存的持仓数据。"
                        )
                    else:
                        positions_result = None
                        errors.append(
                            str(positions_payload.get("error") or "持仓接口失败")
                        )
                else:
                    positions_result = positions_payload.get("result")

                orders_payload = live_payloads["orders"]
                if not orders_payload.get("ok"):
                    cached_balance_result, cached_positions_result, cached_orders_result = (
                        _load_cached_snapshot()
                    )
                    if cached_orders_result is not None:
                        orders_result = cached_orders_result
                        errors.append(
                            f"{str(orders_payload.get('error') or '委托接口失败')}，当前展示最近一次任务缓存的委托数据。"
                        )
                    else:
                        orders_result = None
                        errors.append(
                            str(orders_payload.get("error") or "委托接口失败")
                        )
                else:
                    orders_result = orders_payload.get("result")
            else:
                # 没有 MX API Key：只能退回最近一次任务缓存。
                (
                    balance_result,
                    positions_result,
                    orders_result,
                ) = _load_cached_snapshot()
                if (
                    balance_result is None
                    and positions_result is None
                    and orders_result is None
                ):
                    return account_projection.build_account_response(
                        today=now_shanghai().date(),
                        balance_result=None,
                        positions_result=None,
                        orders_result=None,
                        errors=errors
                        or ["未配置 MX API Key，且没有可用缓存账户数据。"],
                        include_raw=include_raw,
                    )
        finally:
            if client is not None:
                client.close()

        overview = account_projection.build_account_response(
            today=now_shanghai().date(),
            balance_result=balance_result,
            positions_result=positions_result,
            orders_result=orders_result,
            errors=errors,
            include_raw=include_raw,
        )
        self._set_cached_account_overview(
            account_projection.build_account_response(
                today=now_shanghai().date(),
                balance_result=balance_result,
                positions_result=positions_result,
                orders_result=orders_result,
                errors=errors,
                include_raw=True,
            )
        )
        return overview

    def chat(self, payload: ChatRequest) -> dict[str, Any]:
        with session_scope() as db:
            settings = self.get_or_create_settings(db)

        if not settings.llm_base_url or not settings.llm_api_key:
            raise RuntimeError("未配置大模型接口，无法执行 AI 聊天。")

        messages = [
            {"role": item.role, "content": item.content} for item in payload.messages
        ]

        content = llm_service.chat(
            model=settings.llm_model,
            base_url=str(settings.llm_base_url),
            api_key=str(settings.llm_api_key),
            system_prompt=settings.system_prompt,
            prompt_templates=getattr(settings, "prompt_templates", None),
            messages=messages,
            timeout_seconds=1800,
            tool_context={"app_settings": settings},
            # 思考开关是全局设置，聊天与调度运行共用同一份配置
            thinking_enabled=getattr(settings, "llm_thinking_enabled", None),
            reasoning_effort=getattr(settings, "llm_reasoning_effort", None),
        )

        return {
            "message": {
                "role": "assistant",
                "content": content,
            },
            "context": {
                "system_prompt_included": True,
                "tool_access_account_summary": True,
                "tool_access_positions": True,
                "tool_access_orders": True,
                "tool_access_runs": True,
            },
        }

    def chat_stream(self, payload: ChatRequest) -> Iterator[dict[str, Any]]:
        """Yield SSE-style events from the chat agent loop in real time.

        Runs the LLM agent loop on a worker thread and forwards emitted events
        to subscribers via an in-process queue. No StrategyRun is created."""
        with session_scope() as db:
            settings = self.get_or_create_settings(db)

        if not settings.llm_base_url or not settings.llm_api_key:
            raise RuntimeError("未配置大模型接口，无法执行 AI 聊天。")

        messages = [
            {"role": item.role, "content": item.content} for item in payload.messages
        ]
        settings_snapshot = SimpleNamespace(
            mx_api_key=settings.mx_api_key,
            system_prompt=settings.system_prompt,
            prompt_templates=getattr(settings, "prompt_templates", {}),
            llm_model=settings.llm_model,
            llm_base_url=str(settings.llm_base_url),
            llm_api_key=str(settings.llm_api_key),
        )

        event_queue: queue.Queue[dict[str, Any] | None] = queue.Queue()
        cancel_event = Event()

        def _emit(event_type: str, **data: Any) -> None:
            event_queue.put(
                {"type": event_type, "ts": time.time(), **data}
            )

        def _worker() -> None:
            try:
                content = llm_service.chat(
                    model=settings_snapshot.llm_model,
                    base_url=settings_snapshot.llm_base_url,
                    api_key=settings_snapshot.llm_api_key,
                    system_prompt=settings_snapshot.system_prompt,
                    prompt_templates=settings_snapshot.prompt_templates,
                    messages=messages,
                    timeout_seconds=180,
                    tool_context={"app_settings": settings_snapshot},
                    emit=_emit,
                    cancel_event=cancel_event,
                    thinking_enabled=getattr(
                        settings_snapshot, "llm_thinking_enabled", None
                    ),
                    reasoning_effort=getattr(
                        settings_snapshot, "llm_reasoning_effort", None
                    ),
                )
                _emit("completed", message=content)
            except LLMStreamCancelled:
                logger.info("chat_stream worker cancelled")
            except Exception as exc:  # noqa: BLE001
                logger.exception("chat_stream worker failed")
                _emit(
                    "failed",
                    message=str(exc),
                    traceback=traceback.format_exc(limit=4),
                )
            finally:
                event_queue.put(None)

        worker = Thread(target=_worker, daemon=True, name="aniu-chat-stream")
        worker.start()

        terminal_event_seen = False
        try:
            while True:
                try:
                    event = event_queue.get(timeout=15.0)
                except queue.Empty:
                    yield {"type": "heartbeat", "ts": time.time()}
                    continue
                if event is None:
                    return
                if event.get("type") in {"completed", "failed"}:
                    terminal_event_seen = True
                yield event
                if terminal_event_seen:
                    # Drain any trailing events until sentinel so the thread exits cleanly.
                    while True:
                        trailing = event_queue.get()
                        if trailing is None:
                            return
        finally:
            cancel_event.set()
            worker.join(timeout=1.0)

    def _prepare_run(
        self,
        trigger_source: str,
        schedule_id: int | None,
        manual_run_type: str | None = None,
    ) -> tuple[int, dict[str, Any]]:
        with session_scope() as db:
            settings = self.get_or_create_settings(db)
            env_settings = get_settings()
            schedule = (
                db.get(StrategySchedule, schedule_id) if schedule_id else None
            )
            if schedule_id is not None and schedule is None:
                raise RuntimeError("指定的定时任务不存在。")
            manual_resolved_run_type, manual_task_prompt = self._resolve_manual_run_profile(
                settings=settings,
                manual_run_type=manual_run_type,
            )
            slot_deadline = due = None
            retry_number = 0
            if schedule is not None and trigger_source == "schedule":
                now = now_utc()
                retry_at = _assume_utc(schedule.retry_after_at)
                if retry_at is not None and retry_at <= now:
                    slot_deadline = _assume_utc(schedule.retry_deadline_at)
                    retry_number = schedule.retry_count or 1
                else:
                    due = _assume_utc(schedule.next_run_at)
                    if due is None or due > now:
                        due = now
                    slot_deadline = self._schedule_slot_deadline(db, schedule, due)
            current_market_day_type = (
                TRADING_DAY_TYPE
                if trading_calendar_service.is_trading_day(now_shanghai().date())
                else NON_TRADING_DAY_TYPE
            )
            run = StrategyRun(
                trigger_source=trigger_source,
                run_type=schedule.run_type if schedule else manual_resolved_run_type,
                market_day_type=current_market_day_type,
                schedule_id=schedule.id if schedule else None,
                schedule_name=schedule.name if schedule else None,
                status="running",
            )
            db.add(run)
            db.flush()
            run_id = run.id
            settings_snapshot = {
                "id": settings.id,
                "mx_api_key": settings.mx_api_key,
                "jin10_api_base_url": (
                    settings.jin10_api_base_url
                    or env_settings.jin10_api_base_url
                ),
                "cls_api_base_url": (
                    settings.cls_api_base_url
                    or env_settings.cls_api_base_url
                ),
                "llm_base_url": settings.llm_base_url,
                "llm_api_key": settings.llm_api_key,
                "llm_model": settings.llm_model,
                "research": options_for(db).model_dump(),
                "max_actions": getattr(settings, "max_actions", 0),
                "trade_enabled": getattr(settings, "trade_enabled", False),
                "llm_thinking_enabled": getattr(settings, "llm_thinking_enabled", False),
                "llm_reasoning_effort": getattr(settings, "llm_reasoning_effort", None),
                "run_type": schedule.run_type if schedule else manual_resolved_run_type,
                "market_day_type": current_market_day_type,
                "schedule_market_day_type": (
                    self._resolve_schedule_market_day_type(schedule)
                    if schedule is not None
                    else current_market_day_type
                ),
                "prompt_templates": getattr(settings, "prompt_templates", {}),
                "schedule_id": schedule.id if schedule else None,
                "schedule_name": schedule.name if schedule else None,
                "slot_deadline": slot_deadline,
                "evidence_due": retry_at if retry_number else due,
                "slot": failed.slot_identity(db, schedule_id, due, slot_deadline, retry_number),
                "system_prompt": settings.system_prompt,
                "task_prompt": schedule.task_prompt if schedule else manual_task_prompt,
                "timeout_seconds": int(
                    schedule.timeout_seconds if schedule else 1800
                ),
                "automation_session_id": getattr(
                    settings, "automation_session_id", None
                ),
                "automation_context_window_tokens": getattr(
                    settings,
                    "automation_context_window_tokens",
                    AUTOMATION_DEFAULT_CONTEXT_WINDOW_TOKENS,
                ),
                "automation_target_prompt_tokens": getattr(
                    settings,
                    "automation_target_prompt_tokens",
                    AUTOMATION_DEFAULT_TARGET_PROMPT_TOKENS,
                ),
                "automation_recent_message_limit": getattr(
                    settings,
                    "automation_recent_message_limit",
                    AUTOMATION_DEFAULT_RECENT_MESSAGE_LIMIT,
                ),
                "automation_enable_auto_compaction": getattr(
                    settings, "automation_enable_auto_compaction", True
                ),
                "automation_idle_summary_hours": getattr(
                    settings,
                    "automation_idle_summary_hours",
                    AUTOMATION_DEFAULT_IDLE_SUMMARY_HOURS,
                ),
                "automation_context_source": getattr(
                    settings, "automation_context_source", "default"
                ),
                "jin10_api_timeout_seconds": env_settings.jin10_api_timeout_seconds,
                "jin10_news_limit": env_settings.jin10_news_limit,
                "cls_api_timeout_seconds": env_settings.cls_api_timeout_seconds,
                "cls_news_limit": env_settings.cls_news_limit,
            }
        return run_id, settings_snapshot

    def _prefetch_analysis_context(
        self, *, settings: Any, emit: Any
    ) -> tuple[str | None, dict[str, Any] | None]:
        return news.prefetch_analysis_context(now_shanghai(), settings=settings, emit=emit)

    def _run_agent_with_optional_tool_executor(
        self,
        *,
        app_settings: Any,
        client: MXClient,
        messages: list[dict[str, Any]],
        emit: Any = None,
        tool_executor: Any = None,
        cancel_event: Any = None,
    ) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], dict[str, Any]]:
        kwargs = {
            "app_settings": app_settings,
            "client": client,
            "messages": messages,
            "emit": emit,
        }
        optional_fields: list[tuple[str, Any]] = [("tool_executor", tool_executor)]
        if cancel_event is not None:
            optional_fields.append(("cancel_event", cancel_event))
        for field_name, value in optional_fields:
            if value is None:
                continue
            try:
                signature = inspect.signature(llm_service.run_agent_with_messages)
            except (TypeError, ValueError):
                signature = None
            if signature is None or field_name in signature.parameters:
                kwargs[field_name] = value
        return llm_service.run_agent_with_messages(**kwargs)

    def _build_planning_tool_executor(
        self,
        *,
        settings: Any,
        client: MXClient,
        run_id: int | None = None,
    ) -> Any:
        """构建"变更工具只生成计划、不直接执行"的工具执行器。

        一致性 followup 等二次 LLM 调用必须使用该执行器：否则模型在
        followup 中调用的交易/自选股工具会被默认执行器直接真实执行，
        绕过计划落库与 execution_runner 的状态跟踪。
        """
        planning_sequence = {"value": 0}
        run_type = str(getattr(settings, "run_type", "analysis") or "analysis")

        def _planning_tool_executor(
            tool_name: str,
            arguments: dict[str, Any],
            tool_call_id: str | None,
        ) -> dict[str, Any]:
            is_mutation = execution_plan_service.is_mutation_tool(tool_name)
            next_sequence = planning_sequence["value"] + 1 if is_mutation else planning_sequence["value"]
            tool_result, _draft = execution_plan_service.execute_tool(
                tool_name=tool_name,
                arguments=arguments,
                tool_call_id=tool_call_id,
                context={
                    "client": client,
                    "app_settings": settings,
                    "run_type": run_type,
                    # 透传 run_id：交易意图与执行动作回填都依赖它建立追溯链。
                    "run_id": run_id,
                },
                sequence_no=next_sequence,
            )
            if is_mutation and bool(tool_result.get("ok")):
                planning_sequence["value"] = next_sequence
            return tool_result

        return _planning_tool_executor

    @mx_usage.track_run
    def _run_body(
        self,
        *,
        run_id: int,
        settings_snapshot: dict[str, Any],
        trigger_source: str,
        schedule_id: int | None,
        emit: Any = None,
        return_full_run: bool = True,
        cancel_event: Any = None,
    ) -> StrategyRun | None:
        team = None
        token = None
        session_context: PersistentRunSessionContext | None = None
        automation_phase = "llm"
        cold_stored = None
        runtime_trace: dict[str, Any] | None = None
        _emit = emit if callable(emit) else (lambda *_a, **_kw: None)

        def _check_aborted() -> None:
            if cancel_event is not None and cancel_event.is_set():
                raise LLMStreamCancelled("运行已被用户中止。")

        try:
            logger.info(
                "execute_run started: run_id=%s, trigger=%s, schedule_id=%s",
                run_id,
                trigger_source,
                schedule_id,
            )
            _emit(
                "stage",
                stage="started",
                message="任务已启动",
                trigger_source=trigger_source,
                schedule_id=schedule_id,
            )

            settings = SimpleNamespace(**settings_snapshot)
            team = Team(run_id, settings, _emit, cancel_event)
            team.budget.limit_seconds(int(getattr(settings, "timeout_seconds", team.options.seconds)))
            if settings_snapshot.get("slot_deadline") is not None:
                team.budget.limit_seconds((settings_snapshot["slot_deadline"] - now_utc()).total_seconds())
            team.budget.check()
            team.data["strategy"] = f"schedule-{schedule_id}" if schedule_id else "manual-" + str(getattr(settings,"run_type","analysis"))
            if settings_snapshot.get("slot"):
                team.data["slot"] = settings_snapshot["slot"]
            token = scope.set(team.budget)
            track(run_id, team.budget)
            from app.services.research.news_preparation import news_preparation, configured, slot_key, missing_meta
            from app.services.research.freshness import EvidenceCycle, RenewDecision
            key = None
            if news_preparation.active and configured(settings):
                if trigger_source == "schedule":
                    if schedule_id is not None and settings_snapshot.get("evidence_due") is not None:
                        key = slot_key(settings, team.options, schedule_id, settings.evidence_due)
                        prefetched_context, prefetched_context_meta = news_preparation.consume(
                            settings, team.options, now_shanghai(), key=key)
                    else:
                        prefetched_context, prefetched_context_meta = None, missing_meta(settings, "pending")
                else:
                    prefetched_context, prefetched_context_meta = news_preparation.manual_or_cached(settings, team.options, now_shanghai(), _emit)
            else:
                prefetched_context, prefetched_context_meta = self._prefetch_analysis_context(settings=settings, emit=_emit)
            cycle = EvidenceCycle(team, news_preparation, key, prefetched_context, prefetched_context_meta, now_shanghai)
            _check_aborted()
            if not settings.mx_api_key:
                raise RuntimeError("未配置 MX API Key，请先在设置页保存后再运行。")
            client = MXClient(api_key=settings.mx_api_key)
            # P0-3（2026-10 复审）：交易任务开始前同步全部在途交易意图
            # （SUBMITTED/PARTIALLY_FILLED/UNKNOWN → 远端真实状态），
            # 让成交冷却与分批规则基于真实订单状态判定。
            if str(getattr(settings, "run_type", "analysis") or "analysis") == "trade":
                try:
                    from app.services.trade_intent_service import (
                        trade_intent_service,
                    )

                    with mx_usage.calling("pre_trade"):
                        trade_intent_service.reconcile_all_open_intents(client)
                except Exception as exc:  # noqa: BLE001
                    logger.warning(
                        "pre-run trade intent reconcile failed: %s", exc
                    )
            try:
                research_context = team.collect(client, prefetched_context_meta or {})
                if cycle.managed or (team.options.collaborate and team.snapshot.get("overview")):
                    cycle.load_review_times()
                while True:
                    prefetched_context, prefetched_context_meta, research_context = cycle.handover(client, research_context)
                    primary_prefetched_context_meta = self._select_primary_prefetched_context_meta(prefetched_context_meta)
                    settings.research_memory = team.snapshot.get("memory", [])
                    if research_context:
                        prefetched_context = sources.merge_prefetched_contexts(prefetched_context, research_context)
                    _emit("stage", stage="llm", message="正在调用大模型")
                    session_context = self._prepare_persistent_session_context(
                        run_id=run_id,
                        settings=settings,
                        trigger_source=trigger_source,
                        schedule_id=schedule_id,
                        prefetched_context=prefetched_context,
                        prefetched_context_meta=prefetched_context_meta,
                    )
                    _planning_tool_executor = self._build_planning_tool_executor(
                        settings=settings,
                        client=client,
                        run_id=run_id,
                    )

                    decision = llm_request = llm_response = None
                    try:
                        decision, llm_request, llm_response, runtime_trace = (
                            self._run_agent_with_optional_tool_executor(
                                app_settings=settings,
                                client=client,
                                messages=session_context.messages,
                                emit=_emit,
                                tool_executor=_planning_tool_executor,
                                cancel_event=cancel_event,
                            )
                        )
                        _check_aborted()
                        team.budget.round_reason = "self_select"
                        (
                            decision,
                            llm_request,
                            llm_response,
                            runtime_trace,
                            _,
                        ) = self._enforce_self_select_consistency(
                            settings=settings,
                            client=client,
                            decision=decision,
                            llm_request=llm_request,
                            llm_response=llm_response,
                            runtime_trace=runtime_trace,
                            emit=_emit,
                            tool_executor=_planning_tool_executor,
                        )
                        team.budget.round_reason = "trade"
                        (
                            decision,
                            llm_request,
                            llm_response,
                            runtime_trace,
                            _,
                        ) = self._enforce_trade_consistency(
                            settings=settings,
                            client=client,
                            decision=decision,
                            llm_request=llm_request,
                            llm_response=llm_response,
                            runtime_trace=runtime_trace,
                            emit=_emit,
                            tool_executor=_planning_tool_executor,
                        )

                        # 补丁 E：必需读取工具检查（覆盖全部轮次的合并 tool_calls，
                        # 含一致性 followup 的调用）。缺失时先给模型一次补充调用
                        # 机会，仍缺失则禁止依赖缺失数据的写操作。
                        team.budget.round_reason = "required_tools"
                        (
                            decision,
                            llm_request,
                            llm_response,
                            runtime_trace,
                        ) = self._enforce_required_tools(
                            settings=settings,
                            client=client,
                            decision=decision,
                            llm_request=llm_request,
                            llm_response=llm_response,
                            runtime_trace=runtime_trace,
                            emit=_emit,
                            tool_executor=_planning_tool_executor,
                        )

                        if getattr(settings, "run_type", "analysis") == "analysis":
                            team.budget.context.searches.required_verified = (
                                "mx_search_news" not in missing_required_tools("analysis", decision)
                            )
                    except RenewDecision as restart:
                        previous = dict(decision or {}, tool_calls=list(team.budget.context.audit))
                        cycle.retire(str(restart), previous, {"messages": restart.messages} if restart.messages else llm_request,
                                     self._merge_llm_response_payloads(llm_response, {"responses": restart.responses}),
                                     session_context.prompt_message_id)
                        continue
                    decision = cycle.number(decision)
                    reason = cycle.reason(decision, final=True)
                    if not reason:
                        team.validate(decision)
                        team.recheck_watch(client, decision)
                        reason = cycle.reason(decision, final=True)
                    if reason:
                        cycle.retire(reason, decision, llm_request, llm_response, session_context.prompt_message_id)
                        continue
                    cycle.finish(decision)
                    if cycle.retired:
                        llm_response = self._merge_llm_response_payloads(cycle.responses, llm_response)
                    break
                if (team.options.collaborate or cycle.watch_batch) and team.data[
                    "plans"
                ]:
                    team.save()
                    team.budget.check()
                automation_phase = "execution"
                team.budget.context.write_started = True
                outcome = actions.execute_decision(
                    decision=decision,
                    run_id=run_id,
                    settings=settings,
                    client=client,
                    runner=execution_runner_service,
                    reconciler=execution_reconcile_service,
                    check_aborted=_check_aborted,
                    cancel_event=cancel_event,
                    emit=_emit,
                )
                executed_actions = outcome.executed
                execution_summary = outcome.summary
                finalized_answer = self._finalize_self_select_consistency(
                    decision.get("final_answer"),
                    executed_actions,
                )
                finalized_answer = self._finalize_trade_consistency(
                    finalized_answer,
                    executed_actions,
                )
                # 补丁 D：后端权威执行结果追加到最终结论——模型负责解释
                # 为什么操作，后端负责证明操作究竟有没有发生。
                backend_execution_report = self._build_backend_execution_report(
                    decision=decision,
                    executed_actions=executed_actions,
                    blocked_write_drafts=outcome.blocked,
                    execution_summary=execution_summary,
                )
                execution_report_payload = self._build_execution_report_payload(
                    decision=decision,
                    executed_actions=executed_actions,
                    blocked_write_drafts=outcome.blocked,
                    execution_summary=execution_summary,
                    planned_actions=outcome.planned,
                )
                team.data["execution"] = execution_report_payload
                finalized_answer = (
                    f"{finalized_answer}\n\n{backend_execution_report}".strip()
                )
                if team.snapshot.get("overview") is not None and not (
                    (decision.get("analysis_outcome") or {}).get("research_only")
                    and (not outcome.planned or cycle.watch_batch)
                ):
                    from app.services.research.market_feed import summary as market_summary
                    finalized_answer += "\n\n" + market_summary(team.snapshot["overview"])
                decorated_final_answer = self._decorate_final_answer_with_sources(
                    finalized_answer,
                    prefetched_context_meta,
                )
                decision = dict(decision)
                decision["final_answer"] = decorated_final_answer
                decision["execution_summary"] = execution_summary
                decision["backend_execution_report"] = backend_execution_report
                decision["execution_report"] = execution_report_payload
            finally:
                client.close()

            tool_calls = decision.get("tool_calls")
            skill_payloads = {
                "tool_calls": tool_calls,
                "execution_tool_calls": outcome.tool_calls,
                "runtime_trace": runtime_trace,
                "prefetched_context": primary_prefetched_context_meta,
                "prefetched_context_sources": prefetched_context_meta,
                "execution_summary": execution_summary,
                "execution_report": execution_report_payload,
            }
            if cycle.retired:
                skill_payloads["retired_decision"] = cycle.retired
            persisted_trade_orders = [
                {
                    "symbol": action.get("symbol"),
                    "action": action.get("action"),
                    "quantity": action.get("quantity"),
                    "price": action.get("price"),
                    "status": action.get("status") or "submitted",
                }
                for action in executed_actions
                if str(action.get("action") or "") in {"BUY", "SELL"}
            ]
            run_error_message = execution_reconcile_service.build_run_error_message(
                execution_summary
            )
            completed_at = now_utc()
            completed_at_shanghai = completed_at.astimezone(SHANGHAI_TZ)

            if persisted_trade_orders:
                _emit(
                    "stage",
                    stage="trade",
                    message=f"正在写入交易执行记录（{len(persisted_trade_orders)} 条）",
                )

            # 阶段 C（DB-07）：原始载荷先在**独立事务**里写冷表并提交，
            # 只有确认真正落盘后才允许不写热表；失败则退回热表兜底。
            payloads = {
                FIELD_TO_PAYLOAD_TYPE[field]: value
                for field, value in (
                    ("llm_request_payload", llm_request),
                    ("llm_response_payload", llm_response),
                    ("skill_payloads", skill_payloads),
                    ("decision_payload", decision),
                )
                if value is not None
            }
            metrics_source = SimpleNamespace(
                llm_request_payload=llm_request,
                llm_response_payload=llm_response,
                skill_payloads=skill_payloads,
                decision_payload=decision,
                executed_actions=executed_actions,
            )
            self._hydrate_run_summary_metrics(metrics_source)
            cold_stored = run_payload_service.store_run_payloads_isolated(
                run_id=run_id, payloads=payloads
            )
            # 与收尾事务解耦：先把归档标记、统计快照、已执行动作独立提交。
            # 万一下面的收尾事务提交失败，恢复流程仍能从冷表 + 这些字段还原。
            self._persist_archive_markers(
                run_id=run_id,
                payload_storage="cold" if cold_stored else "hot_fallback",
                metrics_status=self._resolve_metrics_status(
                    llm_request=llm_request,
                    llm_response=llm_response,
                    skill_payloads=skill_payloads,
                    decision=decision,
                ),
                metrics={
                    "api_call_count": metrics_source.api_call_count,
                    "executed_trade_count": metrics_source.executed_trade_count,
                    "input_tokens": metrics_source.input_tokens,
                    "output_tokens": metrics_source.output_tokens,
                    "total_tokens": metrics_source.total_tokens,
                },
                executed_actions=executed_actions,
            )

            with self._finalization_guard(run_id), session_scope() as db:
                run = db.get(StrategyRun, run_id)
                if run is None:
                    raise RuntimeError("运行记录不存在。")
                run.chat_session_id = session_context.session_id if session_context else None
                run.prompt_message_id = (
                    session_context.prompt_message_id if session_context else None
                )
                run.context_summary_version = (
                    session_context.summary_revision if session_context else None
                )
                run.context_tokens_estimate = (
                    session_context.context_tokens_estimate if session_context else None
                )
                self._apply_run_payload_storage(
                    run,
                    cold_stored=cold_stored,
                    llm_request=llm_request,
                    llm_response=llm_response,
                    skill_payloads=skill_payloads,
                    decision=decision,
                )
                run.analysis_summary = self._build_analysis_summary(
                    finalized_answer,
                    prefetched_context_meta,
                )
                run.final_answer = (
                    str(decision.get("final_answer") or "").strip() or None
                )
                run.error_message = run_error_message
                run.executed_actions = executed_actions
                # 统计快照写入窄列：列表/概览接口后续只读这些列，
                # 不再为了算 Token 与调用次数去解析大 JSON。
                run.api_call_count = metrics_source.api_call_count
                run.executed_trade_count = metrics_source.executed_trade_count
                run.input_tokens = metrics_source.input_tokens
                run.output_tokens = metrics_source.output_tokens
                run.total_tokens = metrics_source.total_tokens
                run.status = "completed" if not run_error_message else "failed"
                run.finished_at = completed_at
                db.add(run)

                self._warn_on_unregistered_trade_intents(
                    db, run_id=run_id, executed_actions=executed_actions
                )

                for action in executed_actions:
                    if str(action.get("action") or "") not in {"BUY", "SELL"}:
                        continue
                    db.add(
                        TradeOrder(
                            run_id=run_id,
                            symbol=str(action.get("symbol") or ""),
                            action=str(action.get("action") or ""),
                            quantity=int(action.get("quantity") or 0),
                            price_type=str(action.get("price_type") or "MARKET"),
                            price=_parse_float(action.get("price")),
                            status=str(action.get("status") or "submitted"),
                            response_payload=action.get("response"),
                        )
                    )

                if schedule_id and trigger_source == "schedule":
                    schedule = db.get(StrategySchedule, schedule_id)
                    if schedule is not None:
                        schedule.last_run_at = completed_at
                        schedule.retry_count = 0
                        schedule.retry_after_at = None
                        schedule.retry_deadline_at = None
                        schedule.next_run_at = self._safe_compute_next_run_at(
                            schedule,
                            from_time=completed_at_shanghai,
                        )
                        db.add(schedule)

                if session_context is not None:
                    session = db.get(ChatSession, session_context.session_id)
                    if session is not None:
                        assistant_content = self._build_persistent_session_assistant_content(
                            run_id=run_id,
                            run_type=str(getattr(settings, "run_type", "analysis") or "analysis"),
                            status=str(run.status or "completed"),
                            final_answer=str(decision.get("final_answer") or "").strip()
                            or None,
                            tool_calls=tool_calls if isinstance(tool_calls, list) else None,
                            executed_actions=executed_actions,
                        )
                        response_message = self._persist_persistent_session_assistant_message(
                            db=db,
                            session=session,
                            run_id=run_id,
                            content=assistant_content,
                            tool_calls=tool_calls if isinstance(tool_calls, list) else None,
                            status=str(run.status or "completed"),
                            meta_payload={
                                "run_type": str(
                                    getattr(settings, "run_type", "analysis") or "analysis"
                                ),
                                "executed_action_count": len(executed_actions),
                                "execution_report": execution_report_payload,
                                "replay_messages": llm_service.extract_turn_replay_messages(
                                    runtime_trace.get("messages") if isinstance(runtime_trace, dict) else None,
                                    initial_message_count=int(
                                        (runtime_trace.get("initial_message_count") or 0)
                                        if isinstance(runtime_trace, dict)
                                        else 0
                                    ),
                                ),
                            },
                        )
                        session_context.response_message_id = response_message.id
                        run.response_message_id = response_message.id
                        archived_summary, summary_version = (
                            self._maybe_compact_persistent_session(
                                db=db,
                                session=session,
                                settings=settings,
                                estimated_tokens=int(
                                    session_context.context_tokens_estimate or 0
                                ),
                            )
                        )
                        del archived_summary
                        run.context_summary_version = (
                            int(summary_version)
                            if summary_version is not None
                            else run.context_summary_version
                        )
                        db.add(run)

            for action in persisted_trade_orders:
                _emit(
                    "trade_order",
                    symbol=action.get("symbol"),
                    action=action.get("action"),
                    quantity=action.get("quantity"),
                    price=action.get("price"),
                    status=action.get("status") or "submitted",
                )

            if not return_full_run:
                logger.info(
                    "execute_run completed: run_id=%s, actions=%d",
                    run_id,
                    len(executed_actions),
                )
                _emit(
                    "completed",
                    message="任务完成",
                    actions=len(executed_actions),
                )
                return None

            with session_scope() as db:
                run = self.get_run(db, run_id)
                if run is None:
                    raise RuntimeError("运行记录不存在。")
                logger.info(
                    "execute_run completed: run_id=%s, actions=%d",
                    run_id,
                    len(executed_actions),
                )
                _emit(
                    "completed",
                    message="任务完成",
                    actions=len(executed_actions),
                )
                return run
        except LLMStreamCancelled as exc:
            # 用户主动中止：与普通失败区分，给出明确的中止语义。
            abort_message = "运行已被用户中止。" if "中止" in str(exc) else str(exc)
            logger.info("execute_run aborted: run_id=%s", run_id)
            audit = failed.archive(run_id, team) if cold_stored is None else None
            with session_scope() as db:
                run = db.get(StrategyRun, run_id)
                if run is not None:
                    run.status = "failed"
                    run.error_message = abort_message
                    run.final_answer = None
                    self._hydrate_run_summary_metrics(run)
                    failed.apply(run, audit)
                    run.finished_at = now_utc()
                    db.add(run)
                    if schedule_id and trigger_source == "schedule":
                        schedule = db.get(StrategySchedule, schedule_id)
                        if schedule is not None:
                            schedule.last_run_at = now_utc()
                            schedule.next_run_at = self._safe_compute_next_run_at(
                                schedule,
                                from_time=now_shanghai(),
                            )
                            schedule.retry_count = 0
                            schedule.retry_after_at = None
                            schedule.retry_deadline_at = None
                            db.add(schedule)
            _emit("failed", message=abort_message)
            raise
        except RunFinalizationUncommitted as exc:
            # 收尾提交失败 ≠ 业务执行失败：外部交易可能已完成、冷表载荷已提交。
            # 因此不标 failed、不增加调度 retry（避免重复委托），只推进调度时间。
            logger.error(
                "run finalization uncommitted (parked, no retry): run_id=%s err=%s",
                run_id,
                exc,
            )
            with session_scope() as db:
                if schedule_id and trigger_source == "schedule":
                    schedule = db.get(StrategySchedule, schedule_id)
                    if schedule is not None:
                        schedule.last_run_at = now_utc()
                        schedule.next_run_at = self._safe_compute_next_run_at(
                            schedule,
                            from_time=now_shanghai(),
                        )
                        schedule.retry_count = max(int(schedule.retry_count or 0), 0)
                        schedule.retry_after_at = None
                        schedule.retry_deadline_at = None
                        db.add(schedule)
            _emit(
                "failed",
                message=(
                    "运行收尾写入失败，结果已归档为待恢复状态；"
                    "不会自动重试以避免重复委托。"
                ),
            )
            raise
        except Exception as exc:
            logger.error(
                "execute_run failed: run_id=%s, error=%s",
                run_id,
                exc,
            )
            audit = failed.archive(run_id, team) if cold_stored is None else None
            with session_scope() as db:
                run = db.get(StrategyRun, run_id)
                if run is not None:
                    run.chat_session_id = (
                        session_context.session_id if session_context else None
                    )
                    run.prompt_message_id = (
                        session_context.prompt_message_id if session_context else None
                    )
                    run.response_message_id = (
                        session_context.response_message_id if session_context else None
                    )
                    run.context_summary_version = (
                        session_context.summary_revision if session_context else None
                    )
                    run.context_tokens_estimate = (
                        session_context.context_tokens_estimate
                        if session_context
                        else None
                    )
                    run.status = "failed"
                    run.error_message = str(exc)
                    run.final_answer = None
                    self._hydrate_run_summary_metrics(run)
                    failed.apply(run, audit)
                    run.finished_at = now_utc()
                    db.add(run)
                    if session_context is not None:
                        session = db.get(ChatSession, session_context.session_id)
                        if session is not None:
                            assistant_content = self._build_persistent_session_assistant_content(
                                run_id=run_id,
                                run_type=str(settings_snapshot.get("run_type") or "analysis"),
                                status="failed",
                                final_answer=None,
                                tool_calls=None,
                                executed_actions=None,
                                error_message=str(exc),
                                phase=automation_phase,
                            )
                            response_message = self._persist_persistent_session_assistant_message(
                                db=db,
                                session=session,
                                run_id=run_id,
                                content=assistant_content,
                                tool_calls=None,
                                status="failed",
                                meta_payload={
                                    "phase": automation_phase,
                                    "failure_facts": failed.facts(db, run_id),
                                    "slot": settings_snapshot.get("slot"),
                                    "execution_report": team.data.get("execution") if team else None,
                                    "run_type": str(
                                        settings_snapshot.get("run_type") or "analysis"
                                    ),
                                    "replay_messages": llm_service.extract_turn_replay_messages(
                                        runtime_trace.get("messages") if isinstance(runtime_trace, dict) else None,
                                        initial_message_count=int(
                                            (runtime_trace.get("initial_message_count") or 0)
                                            if isinstance(runtime_trace, dict)
                                            else 0
                                        ),
                                    ),
                                },
                            )
                            run.response_message_id = response_message.id
                            session_context.response_message_id = response_message.id
                            db.add(run)
                if schedule_id and trigger_source == "schedule":
                    schedule = db.get(StrategySchedule, schedule_id)
                    if schedule is not None:
                        schedule.last_run_at = now_utc()
                        schedule.next_run_at = self._safe_compute_next_run_at(
                            schedule,
                            from_time=now_shanghai(),
                        )
                        retry_count = max(int(schedule.retry_count or 0), 0)
                        retry_at = now_utc() + SCHEDULE_RETRY_DELAY
                        deadline = settings_snapshot.get("slot_deadline")
                        # Once any action has left the planning state, do not
                        # auto-repeat this task. Reconciliation is separate.
                        external_attempt = db.scalar(select(StrategyRunAction.id).where(
                            StrategyRunAction.run_id == run_id,
                            StrategyRunAction.status != "planned",
                        ).limit(1)) is not None
                        external_attempt |= db.scalar(select(TradeIntent.id).where(TradeIntent.run_id == run_id).limit(1)) is not None
                        from app.db.models import SelfSelectIntent
                        external_attempt |= db.scalar(select(SelfSelectIntent.id).where(SelfSelectIntent.run_id == run_id).limit(1)) is not None
                        external_attempt |= bool(getattr(locals().get("outcome"), "executed", []))
                        external_attempt |= bool(getattr(run, "executed_actions", None))
                        deterministic = isinstance(exc, ContextBudgetExceeded) or getattr(exc, "error_code", None) == "context_overflow"
                        if team and (team.budget.context.searches.deterministic or getattr(team.budget.evidence_cycle, "retired", None)):
                            deterministic = True
                        if (not deterministic and automation_phase != "execution"
                                and not external_attempt and deadline is not None and retry_at < deadline
                                and retry_count < SCHEDULE_MAX_RETRIES):
                            schedule.retry_count = retry_count + 1
                            schedule.retry_after_at = retry_at
                            schedule.retry_deadline_at = deadline
                        else:
                            schedule.retry_count = 0
                            schedule.retry_after_at = None
                            schedule.retry_deadline_at = None
                        db.add(schedule)
            _emit("failed", message=str(exc))
            raise
        finally:
            if token is not None:
                scope.reset(token)
                track(run_id, None)
            if team is not None:
                try:
                    team.save()
                    if (team.options.collaborate and team.options.auto_shadow and team.options.variants
                            and team.data.get("plan_id") and team.data.get("execution")
                            and not (cancel_event and cancel_event.is_set())):
                        from app.services.research.variants import compare
                        from app.db.database import session_scope as shadow_session

                        with shadow_session() as shadow_db:
                            compare(shadow_db,run_id,team.snapshot,team.settings,team.options,team.options.variants)
                except Exception:
                    # A journal failure after submission must never re-run the trade.
                    logger.exception("Research trace unavailable for run %s", run_id)

    def execute_run(
        self,
        trigger_source: str = "manual",
        schedule_id: int | None = None,
        manual_run_type: str | None = None,
    ) -> StrategyRun:
        if not self._run_lock.acquire(blocking=False):
            raise RuntimeError("已有运行中的任务，请稍后再试。")
        try:
            run_id, settings_snapshot = self._prepare_run(
                trigger_source,
                schedule_id,
                manual_run_type,
            )
            cancel_event = run_abort_registry.register(run_id)
            try:
                return self._run_body(
                    run_id=run_id,
                    settings_snapshot=settings_snapshot,
                    trigger_source=trigger_source,
                    schedule_id=schedule_id,
                    cancel_event=cancel_event,
                )
            finally:
                run_abort_registry.unregister(run_id)
        finally:
            self._run_lock.release()

    def start_run_async(
        self,
        trigger_source: str = "manual",
        schedule_id: int | None = None,
        manual_run_type: str | None = None,
    ) -> int:
        """Launch a run on a background thread and return its run_id immediately.

        Event stream: subscribe via ``event_bus`` using the returned run_id.
        """
        if not self._run_lock.acquire(blocking=False):
            raise RuntimeError("已有运行中的任务，请稍后再试。")

        run_id: int | None = None
        try:
            run_id, settings_snapshot = self._prepare_run(
                trigger_source,
                schedule_id,
                manual_run_type,
            )
        except Exception:
            self._run_lock.release()
            raise

        emit = make_emitter(run_id)
        cancel_event = run_abort_registry.register(run_id)

        def _worker() -> None:
            try:
                self._run_body(
                    run_id=run_id,
                    settings_snapshot=settings_snapshot,
                    trigger_source=trigger_source,
                    schedule_id=schedule_id,
                    emit=emit,
                    return_full_run=False,
                    cancel_event=cancel_event,
                )
            except Exception:
                logger.exception("async run worker failed: run_id=%s", run_id)
            finally:
                run_abort_registry.unregister(run_id)
                self._run_lock.release()

        Thread(
            target=_worker,
            name=f"run-{run_id}",
            daemon=True,
        ).start()
        return run_id

    def reconcile_idle_intents(self) -> dict:
        """Separate read-only reconciliation; do not compete with a due decision or manual run."""
        if not self._run_lock.acquire(blocking=False):
            return {}
        client = None
        try:
            from app.services import self_select_review
            from app.services.trade_intent_service import trade_intent_service

            with session_scope() as db:
                schedules = list(db.scalars(select(StrategySchedule).where(StrategySchedule.enabled.is_(True))).all())
                now = now_utc()
                if not schedules or any(
                    _assume_utc(s.next_run_at) is None or _assume_utc(s.next_run_at) <= now+timedelta(seconds=90)
                    or (s.retry_after_at and _assume_utc(s.retry_after_at) <= now+timedelta(seconds=90))
                    for s in schedules):
                    return {}
                trade_open = db.scalar(select(TradeIntent.id).where(TradeIntent.status.in_(
                    ("submitted","submitted_untracked","partially_filled","unknown"))).limit(1)) is not None
                trade_open = trade_open and not mx_usage.paused(db, mx_usage.ORDERS, now)
                watch_open = bool(self_select_review.due(db, now)) and not mx_usage.paused(db, mx_usage.WATCH, now)
                if not trade_open and not watch_open:
                    return {}
                saved = db.scalar(select(AppSettings).limit(1))
                key = getattr(saved,"mx_api_key",None)
                if not key:
                    return {}
            client = MXClient(api_key=key)
            with mx_usage.calling("idle_trade"):
                result = trade_intent_service.reconcile_all_open_intents(client) if trade_open else {}
            if watch_open:
                confirmed = self_select_review.idle_check(client, now_utc())
                if confirmed is not None:
                    result["self_select_confirmed"] = confirmed
            return result
        finally:
            try:
                if client is not None:
                    client.close()
            finally:
                self._run_lock.release()

    def _schedule_slot_deadline(self, db, schedule, due):
        deadline = due + timedelta(seconds=max(1, schedule.timeout_seconds or 1800))
        # Never let an older slot overrun an already configured later slot.
        for other in db.scalars(select(StrategySchedule)).all():
            upcoming = _assume_utc(other.next_run_at)
            if other.enabled and upcoming is not None and due < upcoming < deadline:
                deadline = upcoming
        return deadline

    def process_due_schedule(self) -> None:
        due_schedule_id = None
        with session_scope() as db:
            schedules = self.list_schedules(db)
            now = now_shanghai()
            current = now.astimezone(timezone.utc)
            due = []
            for schedule in schedules:
                if not schedule.enabled:
                    continue
                market_day = self._resolve_schedule_market_day_type(schedule)
                if not self._market_day_matches(market_day_type=market_day, current_day=now.date()):
                    schedule.next_run_at = self._safe_compute_next_run_at(schedule, from_time=now)
                    schedule.retry_count = 0
                    schedule.retry_after_at = schedule.retry_deadline_at = None
                    db.add(schedule)
                    continue
                if schedule.next_run_at is None:
                    schedule.next_run_at = self._safe_compute_next_run_at(schedule, from_time=now)
                    db.add(schedule)
                    continue
                retry = _assume_utc(schedule.retry_after_at)
                deadline = _assume_utc(schedule.retry_deadline_at)
                regular = _assume_utc(schedule.next_run_at)
                if retry is not None and (deadline is None or deadline <= current or (regular and regular <= current)):
                    db.add(StrategyRun(trigger_source="schedule", run_type=schedule.run_type,
                        market_day_type=schedule.market_day_type, schedule_id=schedule.id, schedule_name=schedule.name,
                        status="failed", error_message="已跳过：重试有效期未知、已过期或被新时段覆盖",
                        started_at=current, finished_at=current, total_tokens=0, input_tokens=0,
                        output_tokens=0, api_call_count=0, executed_trade_count=0))
                    schedule.retry_count = 0
                    schedule.retry_after_at = schedule.retry_deadline_at = None
                    db.add(schedule)
                    retry = None
                if retry is not None and retry <= current:
                    due.append((retry, deadline, schedule, True))
                elif regular is not None and regular <= current:
                    due.append((regular, self._schedule_slot_deadline(db, schedule, regular), schedule, False))
            # Newest valid slot wins; older overdue work is explicitly skipped,
            # and a retry never jumps ahead of a newer normal slot.
            normal_times = [at for at, end, _, retry in due if not retry and current < end]
            latest_normal = max(normal_times, default=None)
            valid = [entry for entry in due if current < entry[1] and
                     (latest_normal is None or not entry[3])]
            chosen = max(valid, key=lambda entry: (entry[0], not entry[3], -entry[2].id), default=None)
            for entry in sorted(due, key=lambda e: e[0]):
                at, end, schedule, retry = entry
                if entry is chosen:
                    if retry:
                        from app.services.research.news_preparation import news_preparation
                        if news_preparation.defer_retry(db, schedule.id, at, end, current):
                            continue
                    due_schedule_id = schedule.id
                    continue
                if chosen is not None and not retry and not chosen[3] and at == chosen[0] and current < end:
                    # Same timestamp is a valid peer, not older/out-of-order work.
                    continue
                # No write action occurred. Record a terminal skipped run, with
                # explicit reason, so operators can distinguish it from a crash.
                reason = "已跳过：定时任务超过有效期" if current >= end else "已跳过：已有更新的任务时段"
                db.add(StrategyRun(trigger_source="schedule", run_type=schedule.run_type,
                    market_day_type=schedule.market_day_type, schedule_id=schedule.id, schedule_name=schedule.name,
                    status="failed", error_message=reason, started_at=current, finished_at=current,
                    total_tokens=0, input_tokens=0, output_tokens=0, api_call_count=0, executed_trade_count=0))
                if not retry:
                    schedule.next_run_at = self._safe_compute_next_run_at(schedule, from_time=now)
                schedule.retry_count = 0
                schedule.retry_after_at = schedule.retry_deadline_at = None
                db.add(schedule)
        if due_schedule_id is not None:
            try:
                self.execute_run(trigger_source="schedule", schedule_id=due_schedule_id)
            except RuntimeError as exc:
                if "已有运行中的任务" in str(exc):
                    logger.info("process_due_schedule skipped because another run is active: schedule_id=%s", due_schedule_id)
                    return
                raise

    def _safe_call(self, func: Any) -> dict[str, Any]:
        try:
            return {"ok": True, "result": func()}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def _get_recent_account_snapshot(
        self, db: Session
    ) -> tuple[
        dict[str, Any] | None,
        dict[str, Any] | None,
        dict[str, Any] | None,
    ]:
        # 只取 id 列先定位候选运行（不整行物化），再逐条按需取载荷：
        # 原始载荷优先从冷表解压（阶段 C），未回填的历史行回退热表旧字段。
        stmt = (
            select(StrategyRun.id)
            .order_by(StrategyRun.started_at.desc(), StrategyRun.id.desc())
            .limit(12)
        )

        balance_result: dict[str, Any] | None = None
        positions_result: dict[str, Any] | None = None
        orders_result: dict[str, Any] | None = None

        for candidate in db.execute(stmt).mappings().all():
            run_id = int(candidate["id"])
            legacy = db.execute(
                select(
                    StrategyRun.skill_payloads,
                    StrategyRun.decision_payload,
                ).where(StrategyRun.id == run_id)
            ).mappings().first()
            skill_payloads = legacy["skill_payloads"] if legacy is not None else None
            decision_payload = (
                legacy["decision_payload"] if legacy is not None else None
            )
            if skill_payloads is None:
                cold = run_payload_service.load_run_payloads(
                    db, run_id, payload_types=("skill", "decision")
                )
                skill_payloads = cold.get("skill")
                decision_payload = cold.get("decision")
            run = SimpleNamespace(
                id=run_id,
                skill_payloads=skill_payloads,
                decision_payload=decision_payload,
            )
            tool_calls = details.get_run_tool_calls(run)
            if not tool_calls:
                continue

            if balance_result is None:
                balance_result = self._extract_tool_result(tool_calls, "mx_get_balance")
            if positions_result is None:
                positions_result = self._extract_tool_result(
                    tool_calls, "mx_get_positions"
                )
            if orders_result is None:
                orders_result = self._extract_tool_result(tool_calls, "mx_get_orders")

            if (
                balance_result is not None
                and positions_result is not None
                and orders_result is not None
            ):
                break

        return balance_result, positions_result, orders_result

    def _merge_consistency_analysis(
        self,
        decision: dict[str, Any],
        *,
        check_name: str,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        normalized_decision = dict(decision)
        consistency_analysis = (
            dict(normalized_decision.get("consistency_analysis"))
            if isinstance(normalized_decision.get("consistency_analysis"), dict)
            else {}
        )
        consistency_analysis[check_name] = payload
        normalized_decision["consistency_analysis"] = consistency_analysis
        return normalized_decision

    def _build_trade_action_key(
        self,
        *,
        action: Any,
        symbol: Any,
        quantity: Any,
        price_type: Any,
        price: Any,
    ) -> tuple[str, str, int, str, str | None]:
        try:
            normalized_quantity = int(quantity or 0)
        except (TypeError, ValueError):
            normalized_quantity = 0
        normalized_price_type = str(price_type or "MARKET").upper()
        normalized_price: str | None = None
        if price not in {None, ""}:
            try:
                normalized_price = f"{float(price):.6f}".rstrip("0").rstrip(".")
            except (TypeError, ValueError):
                normalized_price = str(price)
        return (
            str(action or "").upper(),
            str(symbol or "").strip(),
            normalized_quantity,
            normalized_price_type,
            normalized_price,
        )

    def _clean_self_select_target(self, raw_target: Any) -> str:
        text = str(raw_target or "").strip()
        if not text:
            return ""
        text = re.sub(r"^(把|将)", "", text)
        text = re.sub(r"(加入|添加到?|放入|纳入|移除|移出|删除|去掉).+$", "", text)
        text = re.sub(r"^(从)", "", text)
        text = re.sub(r"(我的)?自选(股|列表)?(中)?", "", text)
        text = re.sub(r"[，。,；;:：]+$", "", text)
        return text.strip()

    def _parse_self_select_query_change(self, query: Any) -> dict[str, str] | None:
        raw_query = str(query or "").strip()
        if not raw_query:
            return None

        normalized = re.sub(r"\s+", "", raw_query)
        removal_keywords = ("移除", "移出", "删除", "去掉")
        addition_keywords = ("加入", "添加", "放入", "纳入")
        action: str | None
        if any(keyword in normalized for keyword in removal_keywords):
            action = "remove"
        elif any(keyword in normalized for keyword in addition_keywords):
            action = "add"
        else:
            action = None

        if action is None:
            return None

        patterns: list[tuple[str, re.Pattern[str]]] = [
            ("add", re.compile(r"(?:把|将)(.+?)(?:加入|添加到?|放入|纳入)(?:我的)?自选(?:股|列表)?")),
            (
                "remove",
                re.compile(r"(?:把|将)(.+?)(?:从)?(?:我的)?自选(?:股|列表)?(?:中)?(?:删除|移除|移出|去掉)"),
            ),
            (
                "remove",
                re.compile(r"(?:把|将)(.+?)(?:删除|移除|移出|去掉)(?:出)?(?:我的)?自选(?:股|列表)?"),
            ),
            ("add", re.compile(r"(.+?)(?:加入|添加到?|放入|纳入)(?:我的)?自选(?:股|列表)?")),
            (
                "remove",
                re.compile(r"(.+?)(?:从)?(?:我的)?自选(?:股|列表)?(?:中)?(?:删除|移除|移出|去掉)"),
            ),
        ]

        capture = ""
        for pattern_action, pattern in patterns:
            if pattern_action != action:
                continue
            matched = pattern.search(raw_query)
            if matched:
                capture = matched.group(1)
                break

        target = self._clean_self_select_target(capture) or raw_query
        return {
            "action": action,
            "target": target,
            "raw_query": raw_query,
        }

    _SELF_SELECT_STOPWORDS = frozenset(
        {
            "新增",
            "移除",
            "新增自选股",
            "移除自选股",
            "本轮新增",
            "本轮移除",
            "自选新增",
            "自选移除",
            "自选股",
            "自选",
            "本轮",
            "新增了",
            "移除了",
            "只自选股",
            "股票",
            "个股",
            "标的",
            "标的物",
            "关注",
            "跟踪",
            "观察",
            "理由",
            "逻辑",
            "风险",
            "提示",
            "备注",
            "原因",
            "结论",
            "总结",
            "建议",
            "操作",
            "信号",
            "业绩",
            "估值",
            "仓位",
            "板块",
            "市场",
            "大盘",
            "指数",
            "今日",
            "昨日",
            "明日",
            "以下",
            "如下",
            "如下所示",
            "暂无",
            "无",
            "估值偏低",
            "估值偏高",
            "估值合理",
            "业绩增长",
            "涨幅居前",
            "跌幅居前",
            "逢低布局",
            "持续跟踪",
            "重点关注",
        }
    )

    def _extract_stock_mentions(self, text: Any) -> set[str]:
        content = str(text or "")
        mentions: set[str] = set()
        stopwords = self._SELF_SELECT_STOPWORDS
        for matched in re.findall(r"([A-Za-z\u4e00-\u9fa5\-*]{2,20})\s*[（(]\s*(\d{6})\s*[)）]", content):
            name, code = matched
            clean_name = self._clean_self_select_target(name)
            if clean_name and clean_name not in stopwords:
                mentions.add(clean_name)
            mentions.add(code)

        for code in re.findall(r"\b\d{6}\b", content):
            mentions.add(code)

        # 裸名称模式只接受"像股票名"的 token：纯中文限 2-4 字（A 股名称
        # 长度），含拉丁字母的混合名（如 TCL科技）放宽到 8 字。更长的
        # 中文短语（"业绩超预期"等理由文本）不当作自选股目标。
        for name in re.findall(r"[\u4e00-\u9fa5A-Za-z]{2,8}", content):
            clean_name = self._clean_self_select_target(name)
            if not clean_name or clean_name in stopwords:
                continue
            has_latin = any(
                character.isascii() and character.isalpha()
                for character in clean_name
            )
            if has_latin or 2 <= len(clean_name) <= 4:
                mentions.add(clean_name)
        return mentions

    def _extract_claimed_self_select_changes(self, final_answer: Any) -> list[dict[str, str]]:
        text = str(final_answer or "").strip()
        if not text:
            return []

        changes: list[dict[str, str]] = []
        seen: set[tuple[str, str]] = set()
        list_item_pattern = re.compile(r"^(?:[-*•]\s*|\d+[.、]\s*|[一二三四五六七八九十]+[.、]\s*)")
        ignored_item_prefixes = (
            "理由",
            "跟踪理由",
            "后续观察信号",
            "观察信号",
            "逻辑",
            "风险提示",
            "备注",
            "原因",
        )

        def _push(action: str, target: str, raw: str) -> None:
            normalized_target = self._clean_self_select_target(target)
            if not normalized_target:
                return
            key = (action, normalized_target)
            if key in seen:
                return
            seen.add(key)
            changes.append({"action": action, "target": normalized_target, "raw_query": raw})

        def _matches_section_marker(prefixes: tuple[str, ...]) -> bool:
            normalized_line = list_item_pattern.sub("", line).strip()
            return any(normalized_line.startswith(prefix) for prefix in prefixes)

        def _name_segment(source: str) -> str:
            # 条目/标题形如 "名称(600519)：理由" 时只取冒号前的名称部分，
            # 避免把理由里的普通中文词（"业绩超预期"等）当成自选股目标。
            parts = re.split(r"[:：]", source, maxsplit=1)
            segment = parts[1].strip() if len(parts) > 1 else source
            return segment or source

        current_action: str | None = None
        for raw_line in text.splitlines():
            line = str(raw_line or "").strip()
            if not line:
                current_action = None
                continue

            if _matches_section_marker(("新增自选股", "本轮新增", "自选新增")):
                current_action = "add"
                mentions = self._extract_stock_mentions(_name_segment(line))
                for target in mentions:
                    _push("add", target, line)
                continue
            if _matches_section_marker(("移除自选股", "本轮移除", "自选移除")):
                current_action = "remove"
                mentions = self._extract_stock_mentions(_name_segment(line))
                for target in mentions:
                    _push("remove", target, line)
                continue
            if current_action and list_item_pattern.match(line):
                normalized_item = list_item_pattern.sub("", line).strip()
                prefix = re.split(r"[:：]", normalized_item, maxsplit=1)[0].strip()
                if any(prefix.startswith(token) for token in ignored_item_prefixes):
                    continue
                mentions = self._extract_stock_mentions(prefix)
                for target in mentions:
                    _push(current_action, target, normalized_item)
                continue

            if current_action:
                current_action = None

        sentence_patterns: list[tuple[str, re.Pattern[str]]] = [
            (
                "add",
                re.compile(
                    # 冒号后的空白不允许跨行（\s 会吞掉换行符，把下一行
                    # 的列表项连同理由文本一起捕获成名称段）。
                    r"^[ \t]*(?:[-*•][ \t]*)?(?:自选新增|新增自选股|本轮新增)[ \t]*[:：][ \t]*([^。；;\n]+)",
                    re.MULTILINE,
                ),
            ),
            (
                "remove",
                re.compile(
                    r"^[ \t]*(?:[-*•][ \t]*)?(?:自选移除|移除自选股|本轮移除)[ \t]*[:：][ \t]*([^。；;\n]+)",
                    re.MULTILINE,
                ),
            ),
        ]
        for action, pattern in sentence_patterns:
            for matched in pattern.finditer(text):
                segment = matched.group(1)
                for target in self._extract_stock_mentions(segment):
                    _push(action, target, segment)


        return changes

    _TRADE_CONDITIONAL_MARKERS: tuple[str, ...] = (
        "若",
        "如果",
        "如",
        "观察",
        "计划",
        "预案",
        "等待",
        "可能",
        "考虑",
    )

    @classmethod
    def _line_has_conditional_marker(cls, line: str) -> bool:
        # "如下"是列举引导词而非条件词（"执行情况如下：买入…"），
        # 不能因单字"如"把整行当作条件表述跳过。
        for marker in cls._TRADE_CONDITIONAL_MARKERS:
            if marker == "如":
                if "如" in line.replace("如下", ""):
                    return True
            elif marker in line:
                return True
        return False

    def _extract_claimed_trade_changes(self, final_answer: Any) -> list[dict[str, str]]:
        text = str(final_answer or "").strip()
        if not text:
            return []

        changes: list[dict[str, str]] = []
        seen: set[tuple[str, str]] = set()

        def _push(action: str, target: str, raw: str) -> None:
            normalized_target = self._clean_self_select_target(target)
            if not normalized_target:
                return
            key = (action, normalized_target)
            if key in seen:
                return
            seen.add(key)
            changes.append({"action": action, "target": normalized_target, "raw_query": raw})

        patterns: list[tuple[str, re.Pattern[str]]] = [
            ("BUY", re.compile(r"(?:^|[：:\-\s]|执行[：:]?)((?:直接)?买入|加仓)\s*([A-Za-z\u4e00-\u9fa5]{2,20})(?:\s*[（(]\s*(\d{6})\s*[)）])?")),
            ("SELL", re.compile(r"(?:^|[：:\-\s]|执行[：:]?)((?:直接)?卖出|先卖|优先卖|减仓)\s*([A-Za-z\u4e00-\u9fa5]{2,20})(?:\s*[（(]\s*(\d{6})\s*[)）])?")),
            ("CANCEL", re.compile(r"(?:^|[：:\-\s]|执行[：:]?)((?:直接)?撤单|撤销)\s*([A-Za-z\u4e00-\u9fa5]{2,20})?(?:\s*[（(]\s*(\d{6})\s*[)）])?")),
        ]

        for raw_line in text.splitlines():
            line = str(raw_line or "").strip()
            if not line:
                continue
            if self._line_has_conditional_marker(line):
                continue
            for action, pattern in patterns:
                match = pattern.search(line)
                if not match:
                    continue
                # 各模式分组数可能不同（CANCEL 的目标与代码均为可选），
                # 必须按 groups 元组安全取值：对不存在的分组调用
                # group(3) 会抛 IndexError "no such group"，让整次运行
                # 在一致性校验阶段失败。
                groups = match.groups()
                target = (groups[1] if len(groups) > 1 else None) or "委托"
                _push(action, target, line)
                code = groups[2] if len(groups) > 2 else None
                if code:
                    _push(action, code, line)

        return changes

    def _extract_executable_trade_claims(
        self, final_answer: Any
    ) -> list[dict[str, Any]]:
        text = str(final_answer or "").strip()
        if not text:
            return []

        claims: list[dict[str, Any]] = []
        seen: set[tuple[str, str, int, str, str | None]] = set()
        patterns: list[tuple[str, re.Pattern[str]]] = [
            (
                "BUY",
                re.compile(
                    r"(?:^|[：:\-\s]|执行[：:]?)"
                    r"(?:(?:直接)?买入|加仓)\s*"
                    r"(?:(?P<name>[A-Za-z\u4e00-\u9fa5]{2,20})\s*[（(]\s*(?P<code>\d{6})\s*[)）]|(?P<code_only>\d{6}))"
                    r"\s*(?P<quantity>\d{1,7})\s*股",
                ),
            ),
            (
                "SELL",
                re.compile(
                    r"(?:^|[：:\-\s]|执行[：:]?)"
                    r"(?:(?:直接)?卖出|先卖|优先卖|减仓)\s*"
                    r"(?:(?P<name>[A-Za-z\u4e00-\u9fa5]{2,20})\s*[（(]\s*(?P<code>\d{6})\s*[)）]|(?P<code_only>\d{6}))"
                    r"\s*(?P<quantity>\d{1,7})\s*股",
                ),
            ),
        ]

        for raw_line in text.splitlines():
            line = str(raw_line or "").strip()
            if not line:
                continue
            if self._line_has_conditional_marker(line):
                continue

            upper_line = line.upper()
            price_type = "MARKET"
            price: float | None = None
            if "LIMIT" in upper_line or "限价" in line:
                price_match = re.search(
                    r"(?:LIMIT|限价|价格)\s*[:：]?\s*(\d+(?:\.\d+)?)",
                    line,
                    re.IGNORECASE,
                )
                if price_match is None:
                    continue
                price_type = "LIMIT"
                price = float(price_match.group(1))

            for action, pattern in patterns:
                match = pattern.search(line)
                if not match:
                    continue
                symbol = str(match.group("code") or match.group("code_only") or "").strip()
                if not symbol:
                    continue
                try:
                    quantity = int(match.group("quantity") or 0)
                except ValueError:
                    continue
                if quantity <= 0:
                    continue
                name = self._clean_self_select_target(match.group("name") or "") or None
                key = (action, symbol, quantity, price_type, str(price) if price is not None else None)
                if key in seen:
                    continue
                seen.add(key)
                claims.append(
                    {
                        "action": action,
                        "symbol": symbol,
                        "name": name,
                        "quantity": quantity,
                        "price_type": price_type,
                        "price": price,
                        "raw_query": line,
                    }
                )
                break

        return claims

    def _analyze_trade_consistency(
        self,
        *,
        final_answer: Any,
        tool_calls: Any,
        run_type: str,
        gap_detected: bool | None = None,
    ) -> dict[str, Any]:
        existing_tool_calls = tool_calls if isinstance(tool_calls, list) else []
        existing_actions = self._extract_planned_actions(existing_tool_calls)
        if not existing_actions:
            existing_actions = self._extract_executed_actions(existing_tool_calls)

        existing_trade_keys: set[tuple[str, str, int, str, str | None]] = set()
        existing_trade_targets: set[tuple[str, str]] = set()
        for item in existing_actions:
            if not isinstance(item, dict):
                continue
            action = str(item.get("action") or "").upper()
            symbol = str(item.get("symbol") or "").strip()
            if action not in {"BUY", "SELL"} or not symbol:
                continue
            existing_trade_keys.add(
                self._build_trade_action_key(
                    action=action,
                    symbol=symbol,
                    quantity=item.get("quantity"),
                    price_type=item.get("price_type"),
                    price=item.get("price"),
                )
            )
            existing_trade_targets.add((action, symbol))
            item_name = str(item.get("name") or "").strip()
            if item_name:
                existing_trade_targets.add((action, item_name))

        sequence_no = len(existing_actions)
        operations: list[dict[str, Any]] = []
        for claim in self._extract_executable_trade_claims(final_answer):
            action = str(claim.get("action") or "").upper()
            symbol = str(claim.get("symbol") or "").strip()
            if action not in {"BUY", "SELL"} or not symbol:
                continue

            # 名称级查重（与 gap 判定同粒度）：模型已对该标的执行过同向
            # 操作时，数量/价格不一致属于模型表述问题而非执行缺口，不再
            # 自动补单，避免在另一缺口触发 autofill 时产生重复真实委托。
            claim_name = str(claim.get("name") or "").strip()
            if (action, symbol) in existing_trade_targets:
                continue
            if claim_name and (action, claim_name) in existing_trade_targets:
                continue

            operation_key = self._build_trade_action_key(
                action=action,
                symbol=symbol,
                quantity=claim.get("quantity"),
                price_type=claim.get("price_type"),
                price=claim.get("price"),
            )
            if operation_key in existing_trade_keys:
                continue

            arguments: dict[str, Any] = {
                "action": action,
                "symbol": symbol,
                "quantity": int(claim.get("quantity") or 0),
                "price_type": str(claim.get("price_type") or "MARKET"),
                "reason": "交易一致性自动补执行",
            }
            if claim.get("name"):
                arguments["name"] = str(claim.get("name") or "")
            if claim.get("price") is not None:
                arguments["price"] = claim.get("price")

            sequence_no += 1
            operations.append(
                {
                    "sequence_no": sequence_no,
                    "tool_call_id": f"consistency-trade-{sequence_no}",
                    "tool_name": "mx_moni_trade",
                    "action_type": action,
                    "operation_key": ":".join(
                        str(part) for part in operation_key if part not in {None, ""}
                    ),
                    "claim": claim,
                    "arguments": arguments,
                }
            )
            existing_trade_keys.add(operation_key)
            existing_trade_targets.add((action, symbol))
            if claim_name:
                existing_trade_targets.add((action, claim_name))

        return {
            "schema": "consistency_operation_v1",
            "check_name": "trade",
            "run_type": str(run_type or "trade"),
            "gap_detected": (
                bool(gap_detected)
                if gap_detected is not None
                else self._has_trade_consistency_gap(final_answer, existing_actions)
            ),
            "claimed_changes": self._extract_claimed_trade_changes(final_answer),
            "executable_claims": self._extract_executable_trade_claims(final_answer),
            "existing_actions": existing_actions,
            "operations": operations,
            "autofill_ready": bool(operations),
        }

    def _extract_actual_trade_changes(
        self, executed_actions: list[dict[str, Any]] | Any
    ) -> list[dict[str, str]]:
        if not isinstance(executed_actions, list):
            return []
        changes: list[dict[str, str]] = []
        for item in executed_actions:
            if not isinstance(item, dict):
                continue
            action = str(item.get("action") or "").upper()
            if action not in {"BUY", "SELL", "CANCEL"}:
                continue
            symbol = str(item.get("symbol") or item.get("stock_code") or "").strip()
            name = str(item.get("name") or "").strip()
            if symbol:
                changes.append({"action": action, "target": symbol, "raw_query": symbol})
            if name:
                changes.append({"action": action, "target": name, "raw_query": name})
            if action == "CANCEL" and not symbol and not name:
                # 撤单记录可能只带 order_id；仍需产生条目，否则已执行的
                # 撤单会被一致性校验误判为缺口。
                order_id = str(item.get("order_id") or "").strip()
                fallback = order_id or "委托"
                changes.append(
                    {"action": action, "target": fallback, "raw_query": fallback}
                )
        return changes

    def _has_trade_consistency_gap(
        self, final_answer: Any, executed_actions: list[dict[str, Any]] | Any
    ) -> bool:
        claimed_changes = self._extract_claimed_trade_changes(final_answer)
        if not claimed_changes:
            return False

        actual_changes = self._extract_actual_trade_changes(executed_actions)
        if not actual_changes:
            return True

        actual_targets_by_action: dict[str, set[str]] = {
            "BUY": set(),
            "SELL": set(),
            "CANCEL": set(),
        }
        for item in actual_changes:
            action = item.get("action")
            target = self._clean_self_select_target(item.get("target"))
            if action in actual_targets_by_action and target:
                actual_targets_by_action[action].add(target)
                actual_targets_by_action[action].update(self._extract_stock_mentions(target))

        for item in claimed_changes:
            action = item.get("action")
            target = self._clean_self_select_target(item.get("target"))
            if action not in actual_targets_by_action:
                continue
            if action == "CANCEL":
                # 声称的撤单目标通常是"委托"等普通名词，与实际撤单记录的
                # 股票名/单号天然无法对应；只要本轮存在实际撤单即视为一致。
                if not actual_targets_by_action["CANCEL"]:
                    return True
                continue
            claimed_tokens = {target}
            claimed_tokens.update(self._extract_stock_mentions(target))
            if claimed_tokens.isdisjoint(actual_targets_by_action[action]):
                return True
        return False

    def _has_trade_negative_claim(
        self, final_answer: Any, executed_actions: list[dict[str, Any]] | Any
    ) -> bool:
        actual_changes = self._extract_actual_trade_changes(executed_actions)
        if not actual_changes:
            return False

        normalized = re.sub(r"\s+", "", str(final_answer or ""))
        if not normalized:
            return False

        actual_actions = {
            str(item.get("action") or "").upper() for item in actual_changes if item.get("action")
        }

        universal_negative_markers = (
            "本轮未实际交易",
            "没有实际交易",
            "未发生任何实际交易",
            "本轮没有实际买入卖出或撤单",
        )
        buy_negative_markers = (
            "未实际买入",
            "没有实际买入",
            "本轮未实际买入",
            "本轮没有实际买入",
        )
        sell_negative_markers = (
            "未实际卖出",
            "没有实际卖出",
            "本轮未实际卖出",
            "本轮没有实际卖出",
        )
        cancel_negative_markers = (
            "未实际撤单",
            "没有实际撤单",
            "本轮未实际撤单",
            "本轮没有实际撤单",
        )

        if any(marker in normalized for marker in universal_negative_markers):
            return True
        if "BUY" in actual_actions and any(marker in normalized for marker in buy_negative_markers):
            return True
        if "SELL" in actual_actions and any(marker in normalized for marker in sell_negative_markers):
            return True
        if "CANCEL" in actual_actions and any(marker in normalized for marker in cancel_negative_markers):
            return True
        return False

    def _build_trade_execution_correction(
        self, executed_actions: list[dict[str, Any]] | Any
    ) -> str:
        if not isinstance(executed_actions, list):
            return ""

        lines = ["", "[系统一致性修正] 后端工具实际已执行以下交易动作，请以工具执行记录为准："]
        seen_lines: set[str] = set()
        for item in executed_actions:
            if not isinstance(item, dict):
                continue
            action = str(item.get("action") or "").upper()
            if action not in {"BUY", "SELL", "CANCEL"}:
                continue

            symbol = str(item.get("symbol") or "").strip()
            name = str(item.get("name") or "").strip()
            quantity = int(item.get("quantity") or 0)
            display_target = ""
            if name and symbol:
                display_target = f"{name}({symbol})"
            else:
                display_target = name or symbol or "委托"

            if action == "BUY":
                detail = f"- 实际买入：{display_target}"
                if quantity > 0:
                    detail += f" {quantity}股"
            elif action == "SELL":
                detail = f"- 实际卖出：{display_target}"
                if quantity > 0:
                    detail += f" {quantity}股"
            else:
                detail = f"- 实际撤单：{display_target}"

            if detail not in seen_lines:
                seen_lines.add(detail)
                lines.append(detail)

        if len(lines) == 2:
            return ""
        return "\n".join(lines)

    def _extract_actual_self_select_changes(
        self, executed_actions: list[dict[str, Any]] | Any
    ) -> list[dict[str, str]]:
        if not isinstance(executed_actions, list):
            return []
        changes: list[dict[str, str]] = []
        for item in executed_actions:
            if not isinstance(item, dict):
                continue
            if str(item.get("action") or "").upper() != "MANAGE_SELF_SELECT":
                continue
            parsed = self._parse_self_select_query_change(item.get("query") or item.get("symbol"))
            if parsed is not None:
                changes.append(parsed)
        return changes

    def _has_self_select_consistency_gap(
        self, final_answer: Any, executed_actions: list[dict[str, Any]] | Any
    ) -> bool:
        claimed_changes = self._extract_claimed_self_select_changes(final_answer)
        if not claimed_changes:
            return False

        actual_changes = self._extract_actual_self_select_changes(executed_actions)
        if not actual_changes:
            return True

        actual_targets_by_action: dict[str, set[str]] = {"add": set(), "remove": set()}
        for item in actual_changes:
            action = item.get("action")
            target = self._clean_self_select_target(item.get("target"))
            if action in actual_targets_by_action and target:
                actual_targets_by_action[action].add(target)
                actual_targets_by_action[action].update(self._extract_stock_mentions(target))

        for item in claimed_changes:
            action = item.get("action")
            target = self._clean_self_select_target(item.get("target"))
            if action not in actual_targets_by_action:
                continue
            claimed_tokens = {target}
            claimed_tokens.update(self._extract_stock_mentions(target))
            if claimed_tokens.isdisjoint(actual_targets_by_action[action]):
                return True
        return False

    def _has_self_select_negative_claim(
        self, final_answer: Any, executed_actions: list[dict[str, Any]] | Any
    ) -> bool:
        actual_changes = self._extract_actual_self_select_changes(executed_actions)
        if not actual_changes:
            return False

        normalized = re.sub(r"\s+", "", str(final_answer or ""))
        if not normalized:
            return False

        has_add = any(str(item.get("action") or "") == "add" for item in actual_changes)
        has_remove = any(str(item.get("action") or "") == "remove" for item in actual_changes)

        universal_negative_markers = (
            "没有实际新增或移除任何自选股",
            "没有实际新增任何自选股也没有实际移除任何自选股",
            "未发生任何自选股新增或移除",
            "本轮未发生任何自选股新增或移除",
        )
        add_negative_markers = (
            "没有实际新增任何自选股",
            "本轮没有实际新增任何自选股",
            "未实际新增任何自选股",
            "本轮未实际新增任何自选股",
        )
        remove_negative_markers = (
            "没有实际移除任何自选股",
            "本轮没有实际移除任何自选股",
            "未实际移除任何自选股",
            "本轮未实际移除任何自选股",
        )

        if any(marker in normalized for marker in universal_negative_markers):
            return True
        if has_add and any(marker in normalized for marker in add_negative_markers):
            return True
        if has_remove and any(marker in normalized for marker in remove_negative_markers):
            return True
        return False

    def _build_self_select_execution_correction(
        self, executed_actions: list[dict[str, Any]] | Any
    ) -> str:
        actual_changes = self._extract_actual_self_select_changes(executed_actions)
        if not actual_changes:
            return ""

        additions: list[str] = []
        removals: list[str] = []
        seen_additions: set[str] = set()
        seen_removals: set[str] = set()
        for item in actual_changes:
            action = str(item.get("action") or "")
            target = self._clean_self_select_target(item.get("target"))
            if not target:
                continue
            if action == "add" and target not in seen_additions:
                seen_additions.add(target)
                additions.append(target)
            if action == "remove" and target not in seen_removals:
                seen_removals.add(target)
                removals.append(target)

        if not additions and not removals:
            return ""

        lines = ["", "[系统一致性修正] 后端工具实际已执行以下自选股操作，请以工具执行记录为准："]
        if additions:
            lines.append(f"- 实际新增自选股：{'、'.join(additions)}")
        if removals:
            lines.append(f"- 实际移除自选股：{'、'.join(removals)}")
        return "\n".join(lines)

    def _finalize_self_select_consistency(
        self, final_answer: Any, executed_actions: list[dict[str, Any]] | Any
    ) -> str:
        answer = str(final_answer or "").strip()
        if not answer:
            return answer

        has_gap = self._has_self_select_consistency_gap(answer, executed_actions)
        if has_gap and SELF_SELECT_CONSISTENCY_WARNING.strip() not in answer:
            answer += SELF_SELECT_CONSISTENCY_WARNING

        correction = ""
        if self._has_self_select_negative_claim(answer, executed_actions):
            correction = self._build_self_select_execution_correction(executed_actions)
        if correction and correction.strip() not in answer:
            answer += correction

        return answer

    def _finalize_trade_consistency(
        self, final_answer: Any, executed_actions: list[dict[str, Any]] | Any
    ) -> str:
        answer = str(final_answer or "").strip()
        if not answer:
            return answer

        has_gap = self._has_trade_consistency_gap(answer, executed_actions)
        if has_gap and TRADE_CONSISTENCY_WARNING.strip() not in answer:
            answer += TRADE_CONSISTENCY_WARNING

        correction = ""
        if self._has_trade_negative_claim(answer, executed_actions):
            correction = self._build_trade_execution_correction(executed_actions)
        if correction and correction.strip() not in answer:
            answer += correction

        return answer

    def _merge_consistency_followup_final_answer(
        self,
        original_final_answer: Any,
        revised_final_answer: Any,
    ) -> str:
        original = str(original_final_answer or "").strip()
        revised = str(revised_final_answer or "").strip()
        if not original:
            return revised
        if not revised:
            return original
        if original == revised:
            return revised
        if original in revised:
            return revised
        return "[一致性检查修正说明]\n以下为复核后的结论，执行事实以后端记录为准。\n\n" + revised

    def _merge_llm_response_payloads(
        self, first_payload: Any, second_payload: Any
    ) -> dict[str, Any]:
        first = first_payload if isinstance(first_payload, dict) else {}
        second = second_payload if isinstance(second_payload, dict) else {}
        merged = dict(first)
        responses: list[Any] = []
        first_responses = first.get("responses")
        second_responses = second.get("responses")
        if isinstance(first_responses, list):
            responses.extend(first_responses)
        if isinstance(second_responses, list):
            responses.extend(second_responses)
        if responses:
            merged["responses"] = responses
        if "final_message" in second:
            merged["final_message"] = second.get("final_message")
        return merged

    def _enforce_required_tools(
        self,
        *,
        settings: Any,
        client: MXClient,
        decision: dict[str, Any],
        llm_request: dict[str, Any],
        llm_response: dict[str, Any],
        runtime_trace: dict[str, Any],
        emit: Any = None,
        tool_executor: Any = None,
    ) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], dict[str, Any]]:
        """补丁 E：必需读取工具调用检查（覆盖全部轮次的合并 tool_calls）。

        缺失时给模型一次补充调用机会；仍缺失则标记
        data_validation_passed=False，由调用方禁止依赖缺失数据的写操作。
        """
        run_type = str(getattr(settings, "run_type", "analysis") or "analysis")
        required = _REQUIRED_TOOLS_BY_RUN_TYPE.get(run_type)
        if not required:
            return decision, llm_request, llm_response, runtime_trace
        _emit = emit if callable(emit) else (lambda *_a, **_kw: None)

        def required_for_plan(candidate):
            from app.services.research.watch_gate import applicable

            missing = missing_required_tools(run_type, candidate)
            budget = scope.get()
            if run_type == "analysis" and budget and budget.evidence_cycle:
                team = budget.evidence_cycle.team
                if applicable(team, candidate):
                    # Preserve research gaps even when a plan only depends on
                    # the watchlist and its own individually verified sources.
                    team.data["analysis_gaps"] = sorted(missing)
                    return missing.intersection({"mx_get_self_selects"})
                team.data.pop("analysis_gaps", None)
            return missing

        missing = required_for_plan(decision)
        if not missing:
            decision["data_validation_passed"] = True
            return decision, llm_request, llm_response, runtime_trace

        messages = (
            runtime_trace.get("messages")
            if isinstance(runtime_trace, dict)
            else None
        )
        budget = scope.get()
        known_news_failure = (missing == {"mx_search_news"} and budget
                              and budget.context.searches.deterministic)
        if (isinstance(messages, list) and messages and not known_news_failure
                and not (budget and budget.evidence_cycle and budget.evidence_cycle.skip_followup(decision))):
            _emit(
                "stage",
                stage="llm",
                message=(
                    f"检测到必需数据工具未成功调用（{', '.join(sorted(missing))}），"
                    "正在请求模型补充调用"
                ),
            )
            followup_messages = [dict(item) for item in messages]
            followup_messages.append(
                {
                    "role": "user",
                    "content": (
                        "本轮任务要求先完成以下数据读取工具调用，但当前尚未成功"
                        f"调用：{', '.join(sorted(missing))}。请立即调用这些工具"
                        "获取真实数据后再给出最终结论；不得凭记忆或推测替代，"
                        "也不得在数据缺失的情况下声称已完成核验。"
                    ) + revisions.REVISION_INSTRUCTION,
                }
            )
            (
                followup_decision,
                followup_request,
                followup_response,
                followup_runtime_trace,
            ) = self._run_agent_with_optional_tool_executor(
                app_settings=settings,
                client=client,
                messages=followup_messages,
                emit=emit,
                tool_executor=tool_executor,
            )
            merged_decision = revisions.replace_decision(decision, followup_decision, "required_tools")
            merged_llm_request = {
                "initial_request": llm_request,
                "required_tools_followup_request": followup_request,
            }
            merged_llm_response = self._merge_llm_response_payloads(
                llm_response, followup_response
            )
            decision = merged_decision
            llm_request = merged_llm_request
            llm_response = merged_llm_response
            runtime_trace = followup_runtime_trace
            # 第三轮复审 P0：followup 后重新执行完整覆盖校验
            # （含逐标的 memory_read），不得只重查静态工具。
            missing = required_for_plan(decision)
            if not decision["plan_revisions"][-1]["actions"]:
                # Even a withdrawn draft must not erase an incomplete evidence audit.
                missing |= missing_required_tools(run_type, {"tool_calls": [
                    *decision["tool_calls"], *[{"result": {"ok": True, "planned_action": plan}}
                        for plan in decision["plan_revisions"][-2]["actions"]]
                ]})

        if missing:
            decision["missing_required_tools"] = sorted(missing)
            decision["data_validation_passed"] = False
            _emit(
                "stage",
                stage="llm",
                message=(
                    f"必需数据工具仍未成功调用：{', '.join(sorted(missing))}；"
                    "本轮已禁止依赖缺失数据的写操作"
                ),
            )
        else:
            decision["data_validation_passed"] = True
        return decision, llm_request, llm_response, runtime_trace

    def _enforce_self_select_consistency(
        self,
        *,
        settings: Any,
        client: MXClient,
        decision: dict[str, Any],
        llm_request: dict[str, Any],
        llm_response: dict[str, Any],
        runtime_trace: dict[str, Any],
        emit: Any = None,
        tool_executor: Any = None,
    ) -> tuple[
        dict[str, Any],
        dict[str, Any],
        dict[str, Any],
        dict[str, Any],
        list[dict[str, Any]],
    ]:
        if str(getattr(settings, "run_type", "analysis") or "analysis").strip() == "trade":
            tool_calls = decision.get("tool_calls")
            action_records = self._extract_planned_actions(tool_calls)
            if not action_records:
                action_records = self._extract_executed_actions(tool_calls)
            return dict(decision), llm_request, llm_response, runtime_trace, action_records

        _emit = emit if callable(emit) else (lambda *_a, **_kw: None)
        tool_calls = decision.get("tool_calls")
        planned_actions = self._extract_planned_actions(tool_calls)
        if not planned_actions:
            planned_actions = self._extract_executed_actions(tool_calls)
        final_answer = decision.get("final_answer")
        has_gap = self._has_self_select_consistency_gap(final_answer, planned_actions)
        # 纯分析（不执行任何操作）：一致性检查只允许发现问题，
        # 不允许由自然语言声明生成真实自选股写操作。
        consistency_analysis = {
            "schema": "consistency_operation_v1",
            "check_name": "self_select",
            "run_type": str(getattr(settings, "run_type", "analysis") or "analysis"),
            "gap_detected": has_gap,
            "claimed_changes": self._extract_claimed_self_select_changes(final_answer),
            "existing_actions": planned_actions,
            "operations": [],
            "autofill_ready": False,
        }
        normalized_decision = self._merge_consistency_analysis(
            dict(decision),
            check_name="self_select",
            payload=consistency_analysis,
        )

        if not has_gap:
            normalized_decision["final_answer"] = self._finalize_self_select_consistency(
                final_answer,
                planned_actions,
            )
            return (
                normalized_decision,
                llm_request,
                llm_response,
                runtime_trace,
                planned_actions,
            )

        # 检测到自选股声明与计划不一致时，不再由自然语言自动生成写操作
        # （原 autofill 路径会让"文字里写移除X"被后端补成真实自选股变更，
        # 且执行失败时原文仍保留"已移除"表述——2026-10 外部审计判定为
        # 高风险）。修正只能由 followup 中模型自己重新调用工具完成。
        normalized_decision["consistency_gap"] = True
        normalized_decision["original_final_answer"] = (
            str(final_answer or "").strip() or None
        )
        _emit(
            "stage",
            stage="llm",
            message="检测到自选股声明与工具计划不一致，正在请求模型纠正表述或补齐工具调用",
        )

        messages = runtime_trace.get("messages") if isinstance(runtime_trace, dict) else None
        budget = scope.get()
        if (not isinstance(messages, list) or not messages or
                (budget and budget.evidence_cycle and budget.evidence_cycle.skip_followup(decision))):
            normalized_decision["final_answer"] = self._finalize_self_select_consistency(
                final_answer,
                planned_actions,
            )
            return normalized_decision, llm_request, llm_response, runtime_trace, planned_actions

        _emit(
            "stage",
            stage="llm",
            message="检测到自选股结论与实际执行不一致，正在请求模型纠正",
        )
        followup_messages = [dict(item) for item in messages]
        followup_messages.append(
            {
                "role": "user",
                "content": resolve_prompt_template(
                    getattr(settings, "prompt_templates", None),
                    "self_select_consistency_followup_prompt",
                ) + revisions.REVISION_INSTRUCTION,
            }
        )
        followup_decision, followup_request, followup_response, followup_runtime_trace = (
            self._run_agent_with_optional_tool_executor(
                app_settings=settings,
                client=client,
                messages=followup_messages,
                emit=emit,
                tool_executor=tool_executor,
            )
        )

        merged_decision = revisions.replace_decision(decision, followup_decision, "self_select_consistency")
        combined_tool_calls = merged_decision["tool_calls"]
        merged_planned_actions = self._extract_planned_actions(combined_tool_calls)
        if not merged_planned_actions:
            merged_planned_actions = self._extract_executed_actions(combined_tool_calls)
        merged_decision["original_final_answer"] = str(final_answer or "").strip() or None
        merged_decision["consistency_gap"] = True
        revised_final_answer = self._finalize_self_select_consistency(
            followup_decision.get("final_answer"),
            merged_planned_actions,
        )
        merged_decision.setdefault("superseded_answers", []).append(final_answer)
        merged_final_answer = self._merge_consistency_followup_final_answer(
            final_answer,
            revised_final_answer,
        )
        merged_decision["final_answer"] = self._finalize_self_select_consistency(
            merged_final_answer,
            merged_planned_actions,
        )

        merged_runtime_trace = (
            dict(followup_runtime_trace) if isinstance(followup_runtime_trace, dict) else {}
        )
        merged_runtime_trace["messages"] = (
            followup_runtime_trace.get("messages")
            if isinstance(followup_runtime_trace, dict)
            else followup_messages
        )

        merged_llm_request = {
            "initial_request": llm_request,
            "consistency_followup_request": followup_request,
        }
        merged_llm_response = self._merge_llm_response_payloads(llm_response, followup_response)
        return (
            merged_decision,
            merged_llm_request,
            merged_llm_response,
            merged_runtime_trace,
            merged_planned_actions,
        )

    def _enforce_trade_consistency(
        self,
        *,
        settings: Any,
        client: MXClient,
        decision: dict[str, Any],
        llm_request: dict[str, Any],
        llm_response: dict[str, Any],
        runtime_trace: dict[str, Any],
        emit: Any = None,
        tool_executor: Any = None,
    ) -> tuple[
        dict[str, Any],
        dict[str, Any],
        dict[str, Any],
        dict[str, Any],
        list[dict[str, Any]],
    ]:
        _emit = emit if callable(emit) else (lambda *_a, **_kw: None)
        # 交易一致性 autofill 只允许在交易任务中生效：分析任务的最终答案
        # 常包含"建议买入"等表述，若不门控，autofill 会在用户未开启
        # 交易的分析任务里自动下达真实模拟委托。
        if str(getattr(settings, "run_type", "trade") or "trade").strip() != "trade":
            tool_calls = decision.get("tool_calls")
            action_records = self._extract_planned_actions(tool_calls)
            if not action_records:
                action_records = self._extract_executed_actions(tool_calls)
            return dict(decision), llm_request, llm_response, runtime_trace, action_records
        tool_calls = decision.get("tool_calls")
        planned_actions = self._extract_planned_actions(tool_calls)
        if not planned_actions:
            planned_actions = self._extract_executed_actions(tool_calls)
        final_answer = decision.get("final_answer")
        has_gap = self._has_trade_consistency_gap(final_answer, planned_actions)
        consistency_analysis = self._analyze_trade_consistency(
            final_answer=final_answer,
            tool_calls=tool_calls,
            run_type=str(getattr(settings, "run_type", "trade") or "trade"),
            gap_detected=has_gap,
        )
        normalized_decision = self._merge_consistency_analysis(
            dict(decision),
            check_name="trade",
            payload=consistency_analysis,
        )

        if not has_gap:
            normalized_decision["final_answer"] = self._finalize_trade_consistency(
                final_answer,
                planned_actions,
            )
            return (
                normalized_decision,
                llm_request,
                llm_response,
                runtime_trace,
                planned_actions,
            )

        # 检测到声明与计划不一致时，不再由自然语言自动生成交易委托
        # （原 autofill 路径：模型只在文字里写"买入X"也会被后端补成真实
        # 委托——2026-10 外部审计判定为高风险，一致性检查只允许发现
        # 问题与请求模型纠正，不允许代替模型发起写操作）。修正只能由
        # followup 中模型自己重新调用工具完成，且走全部交易挡板。
        normalized_decision["consistency_gap"] = True
        normalized_decision["original_final_answer"] = (
            str(final_answer or "").strip() or None
        )
        _emit(
            "stage",
            stage="llm",
            message="检测到交易声明与工具计划不一致，正在请求模型纠正表述或补齐工具调用",
        )

        messages = runtime_trace.get("messages") if isinstance(runtime_trace, dict) else None
        budget = scope.get()
        if (not isinstance(messages, list) or not messages or
                (budget and budget.evidence_cycle and budget.evidence_cycle.skip_followup(decision))):
            normalized_decision["final_answer"] = self._finalize_trade_consistency(
                final_answer,
                planned_actions,
            )
            return normalized_decision, llm_request, llm_response, runtime_trace, planned_actions

        _emit(
            "stage",
            stage="llm",
            message="检测到交易结论与实际执行不一致，正在请求模型纠正",
        )
        followup_messages = [dict(item) for item in messages]
        followup_messages.append(
            {
                "role": "user",
                "content": resolve_prompt_template(
                    getattr(settings, "prompt_templates", None),
                    "trade_consistency_followup_prompt",
                ) + revisions.REVISION_INSTRUCTION,
            }
        )
        followup_decision, followup_request, followup_response, followup_runtime_trace = (
            self._run_agent_with_optional_tool_executor(
                app_settings=settings,
                client=client,
                messages=followup_messages,
                emit=emit,
                tool_executor=tool_executor,
            )
        )

        merged_decision = revisions.replace_decision(decision, followup_decision, "trade_consistency")
        combined_tool_calls = merged_decision["tool_calls"]
        merged_planned_actions = self._extract_planned_actions(combined_tool_calls)
        if not merged_planned_actions:
            merged_planned_actions = self._extract_executed_actions(combined_tool_calls)
        merged_decision["original_final_answer"] = str(final_answer or "").strip() or None
        merged_decision["consistency_gap"] = True
        revised_final_answer = self._finalize_trade_consistency(
            followup_decision.get("final_answer"),
            merged_planned_actions,
        )
        merged_decision.setdefault("superseded_answers", []).append(final_answer)
        merged_final_answer = self._merge_consistency_followup_final_answer(
            final_answer,
            revised_final_answer,
        )
        merged_decision["final_answer"] = self._finalize_trade_consistency(
            merged_final_answer,
            merged_planned_actions,
        )

        merged_runtime_trace = (
            dict(followup_runtime_trace) if isinstance(followup_runtime_trace, dict) else {}
        )
        merged_runtime_trace["messages"] = (
            followup_runtime_trace.get("messages")
            if isinstance(followup_runtime_trace, dict)
            else followup_messages
        )

        merged_llm_request = {
            "initial_request": llm_request,
            "consistency_followup_request": followup_request,
        }
        merged_llm_response = self._merge_llm_response_payloads(llm_response, followup_response)
        return (
            merged_decision,
            merged_llm_request,
            merged_llm_response,
            merged_runtime_trace,
            merged_planned_actions,
        )

    def _prepare_persistent_session_context(
        self,
        *,
        run_id: int,
        settings: Any,
        trigger_source: str,
        schedule_id: int | None,
        prefetched_context: str | None,
        prefetched_context_meta: dict[str, Any] | None = None,
    ) -> PersistentRunSessionContext:
        with session_scope() as db:
            session = self._get_or_create_persistent_session(db)
            runtime_context = self._build_daily_run_context(
                db=db,
                run_id=run_id,
                current_time=now_shanghai(),
                run_type=str(getattr(settings, "run_type", "analysis") or "analysis"),
                market_day_type=str(
                    getattr(settings, "market_day_type", TRADING_DAY_TYPE)
                    or TRADING_DAY_TYPE
                ),
            )
            handoff_context = self._build_non_trading_analysis_handoff_context(
                db=db,
                current_time=runtime_context["current_time"],
                run_type=str(getattr(settings, "run_type", "analysis") or "analysis"),
                market_day_type=str(
                    getattr(settings, "market_day_type", TRADING_DAY_TYPE)
                    or TRADING_DAY_TYPE
                ),
                analysis_call_index=int(runtime_context["analysis_call_index"]),
            )
            user_content = self._build_persistent_session_user_content(
                settings=settings,
                trigger_source=trigger_source,
                schedule_id=schedule_id,
                schedule_name=getattr(settings, "schedule_name", None),
                run_type=str(getattr(settings, "run_type", "analysis") or "analysis"),
                task_prompt=str(getattr(settings, "task_prompt", "") or ""),
                prefetched_context=sources.merge_prefetched_contexts(
                    handoff_context,
                    prefetched_context,
                ),
                prefetched_context_meta=prefetched_context_meta,
                runtime_context=runtime_context,
            )
            user_message = self._persist_persistent_session_user_message(
                db=db,
                session=session,
                run_id=run_id,
                content=user_content,
                news_blocks=news_context.locate(
                    user_content, prefetched_context, prefetched_context_meta
                ),
                schedule_id=schedule_id,
                schedule_name=getattr(settings, "schedule_name", None),
                run_type=str(getattr(settings, "run_type", "analysis") or "analysis"),
                trigger_source=trigger_source,
            )
            history_records = self._list_persistent_session_history_records(
                db=db,
                session_id=session.id,
                recent_limit=int(
                    getattr(settings, "automation_recent_message_limit", 0)
                    or AUTOMATION_DEFAULT_RECENT_MESSAGE_LIMIT
                ),
            )
            budget = scope.get()
            memories = self._retrieve_persistent_session_memory_messages(
                session=session, settings=settings,
                run_type=str(getattr(settings, "run_type", "analysis") or "analysis"),
                task_prompt=str(getattr(settings, "task_prompt", "") or ""),
            )
            messages, context_tokens_estimate = self._fit_automation_prompt(
                session=session, settings=settings, records=history_records, memories=memories,
                news_meter=budget.news if budget else None,
            )
            if budget:
                budget.prompt_limit = self._automation_prompt_limit(settings)
            with db.no_autoflush:
                run = db.get(StrategyRun, run_id)
                if run is not None:
                    run.chat_session_id = session.id
                    run.prompt_message_id = user_message.id
                    run.context_tokens_estimate = context_tokens_estimate
                    run.context_summary_version = int(session.summary_revision or 0)
                    db.add(run)

            return PersistentRunSessionContext(
                session_id=session.id,
                prompt_message_id=user_message.id,
                response_message_id=None,
                summary_revision=int(session.summary_revision or 0),
                context_tokens_estimate=context_tokens_estimate,
                messages=messages,
            )

    def _build_daily_run_context(
        self,
        *,
        db: Session,
        run_id: int,
        current_time: datetime,
        run_type: str,
        market_day_type: str,
    ) -> dict[str, Any]:
        day_start = datetime.combine(
            current_time.date(),
            datetime.min.time(),
            tzinfo=SHANGHAI_TZ,
        )
        day_end = day_start + timedelta(days=1)
        day_start_utc = day_start.astimezone(timezone.utc)
        day_end_utc = day_end.astimezone(timezone.utc)
        prior_total = db.scalar(
            select(func.count(StrategyRun.id)).where(
                StrategyRun.id != run_id,
                StrategyRun.started_at >= day_start_utc,
                StrategyRun.started_at < day_end_utc,
            )
        )
        prior_analysis = db.scalar(
            select(func.count(StrategyRun.id)).where(
                StrategyRun.id != run_id,
                StrategyRun.run_type == "analysis",
                StrategyRun.status == "completed",
                StrategyRun.started_at >= day_start_utc,
                StrategyRun.started_at < day_end_utc,
            )
        )
        normalized_market_day_type = _normalize_market_day_type(market_day_type)
        return {
            "current_time": current_time,
            "is_trading_day": normalized_market_day_type == TRADING_DAY_TYPE,
            "market_day_type": normalized_market_day_type,
            "call_index": int(prior_total or 0) + 1,
            "analysis_call_index": (
                int(prior_analysis or 0) + 1
                if str(run_type or "analysis") == "analysis"
                else int(prior_analysis or 0)
            ),
        }

    def _previous_trading_day(self, current: date) -> date | None:
        probe = current - timedelta(days=1)
        for _ in range(30):
            if trading_calendar_service.is_trading_day(probe):
                return probe
            probe -= timedelta(days=1)
        return None

    def _build_non_trading_analysis_handoff_context(
        self,
        *,
        db: Session,
        current_time: datetime,
        run_type: str,
        market_day_type: str,
        analysis_call_index: int,
    ) -> str | None:
        if str(run_type or "") != "analysis":
            return None
        if _normalize_market_day_type(market_day_type) != TRADING_DAY_TYPE:
            return None
        if int(analysis_call_index or 0) != 1:
            return None

        previous_trading_day = self._previous_trading_day(current_time.date())
        if previous_trading_day is None:
            return None

        window_start = datetime.combine(
            previous_trading_day + timedelta(days=1),
            datetime.min.time(),
            tzinfo=SHANGHAI_TZ,
        ).astimezone(timezone.utc)
        window_end = datetime.combine(
            current_time.date(),
            datetime.min.time(),
            tzinfo=SHANGHAI_TZ,
        ).astimezone(timezone.utc)
        stmt = (
            select(StrategyRun)
            .where(
                StrategyRun.run_type == "analysis",
                StrategyRun.market_day_type == NON_TRADING_DAY_TYPE,
                StrategyRun.status == "completed",
                StrategyRun.started_at >= window_start,
                StrategyRun.started_at < window_end,
            )
            .order_by(StrategyRun.started_at.asc(), StrategyRun.id.asc())
            .limit(6)
        )
        runs = list(db.scalars(stmt).all())
        if not runs:
            return None

        lines = [
            "[最近非交易日分析结论]",
            "以下为最近非交易日的分析结果，请在今天第一次交易日分析中继承其结论，并结合最新行情与资讯重新验证：",
            "",
        ]
        for index, run in enumerate(runs, start=1):
            started_at = _assume_utc(run.started_at)
            started_text = (
                started_at.astimezone(SHANGHAI_TZ).strftime("%Y-%m-%d %H:%M:%S")
                if started_at is not None
                else "--"
            )
            summary = self._build_analysis_summary(
                run.final_answer or run.analysis_summary or run.error_message
            ) or "--"
            lines.append(
                f"{index}. {started_text} {str(run.schedule_name or '非交易日分析')}：{summary}"
            )
        return "\n".join(lines).strip()

    def _get_or_create_persistent_session(self, db: Session) -> ChatSession:
        settings = self.get_or_create_settings(db)
        session_id = int(getattr(settings, "automation_session_id", 0) or 0)
        if session_id > 0:
            existing = db.get(ChatSession, session_id)
            if existing is not None and str(existing.kind or "") == "automation":
                return existing

        session = db.scalar(
            select(ChatSession).where(
                ChatSession.kind == "automation",
                ChatSession.slug == AUTOMATION_SESSION_SLUG,
            )
        )
        if session is None:
            session = ChatSession(
                title=AUTOMATION_SESSION_TITLE,
                kind="automation",
                slug=AUTOMATION_SESSION_SLUG,
            )
            db.add(session)
            db.flush()

        settings.automation_session_id = session.id
        settings.automation_context_window_tokens = int(
            getattr(settings, "automation_context_window_tokens", None)
            or AUTOMATION_DEFAULT_CONTEXT_WINDOW_TOKENS
        )
        settings.automation_target_prompt_tokens = int(
            getattr(settings, "automation_target_prompt_tokens", None)
            or AUTOMATION_DEFAULT_TARGET_PROMPT_TOKENS
        )
        settings.automation_recent_message_limit = int(
            getattr(settings, "automation_recent_message_limit", None)
            or AUTOMATION_DEFAULT_RECENT_MESSAGE_LIMIT
        )
        settings.automation_idle_summary_hours = int(
            getattr(settings, "automation_idle_summary_hours", None)
            or AUTOMATION_DEFAULT_IDLE_SUMMARY_HOURS
        )
        settings.automation_context_source = (
            str(getattr(settings, "automation_context_source", "") or "").strip()
            or "default"
        )
        settings.automation_context_detected_at = now_utc()
        if hasattr(settings, "_sa_instance_state"):
            db.add(settings)
        return session

    def _build_persistent_session_user_content(
        self,
        *,
        settings: Any,
        trigger_source: str,
        schedule_id: int | None,
        schedule_name: str | None,
        run_type: str,
        task_prompt: str,
        prefetched_context: str | None,
        prefetched_context_meta: dict[str, Any] | None = None,
        runtime_context: dict[str, Any] | None,
    ) -> str:
        current_time = (
            runtime_context.get("current_time")
            if isinstance(runtime_context, dict)
            else None
        )
        if not isinstance(current_time, datetime):
            current_time = now_shanghai()
        run_time = (
            f"{current_time.year}年{current_time.month}月{current_time.day}日 "
            f"{current_time.strftime('%H:%M:%S')}"
        )
        trigger_source_text = (
            "定时触发" if str(trigger_source or "").strip() == "schedule" else "手动触发"
        )
        task_type_text = (
            "交易任务" if str(run_type or "").strip() == "trade" else "分析任务"
        )
        lines = [
            f"北京时间：{run_time}",
            f"来源: {trigger_source_text}",
            f"任务类型: {task_type_text}",
            (
                "今日类型: 交易日"
                if bool((runtime_context or {}).get("is_trading_day", False))
                else "今日类型: 非交易日"
            ),
            f"今日第 {(runtime_context or {}).get('call_index', 1)} 次调用",
            f"今日第 {(runtime_context or {}).get('analysis_call_index', 1)} 次分析调用",
            "",
            "本轮任务:",
            str(task_prompt or "").strip() or "--",
        ]
        if schedule_name:
            lines.insert(3, f"定时任务: {schedule_name}")
        source_overview = sources.build_prefetched_source_overview(
            prefetched_context_meta,
            title=news_context.OVERVIEW_TITLE,
        )
        if source_overview:
            lines.extend(["", source_overview])
        extra_context = str(prefetched_context or "").strip()
        if extra_context:
            lines.extend(["", extra_context])
        run_type_guidance = self._build_run_type_guidance(
            settings=settings,
            run_type=run_type,
        )
        if run_type_guidance:
            lines.extend(["", run_type_guidance])
        del settings
        return "\n".join(lines).strip()

    def _build_run_type_guidance(self, *, settings: Any, run_type: str) -> str:
        normalized = str(run_type or "").strip()
        if normalized == "analysis":
            return resolve_prompt_template(
                getattr(settings, "prompt_templates", None),
                "analysis_self_select_guidance",
            )
        if normalized == "trade":
            return resolve_prompt_template(
                getattr(settings, "prompt_templates", None),
                "trade_execution_guidance",
            )
        return ""

    def _build_persistent_session_assistant_content(
        self,
        *,
        run_id: int,
        run_type: str,
        status: str,
        final_answer: str | None,
        tool_calls: list[dict[str, Any]] | None,
        executed_actions: list[dict[str, Any]] | None,
        error_message: str | None = None,
        phase: str | None = None,
    ) -> str:
        content = str(final_answer or "").strip()

        if status == "completed":
            del executed_actions, tool_calls, run_id, run_type
            return content or "本轮已完成，但未生成额外说明。"

        del executed_actions, tool_calls, run_id, run_type, phase
        return f"执行失败：{str(error_message or '未知错误').strip() or '未知错误'}"

    def _persist_persistent_session_user_message(
        self,
        *,
        db: Session,
        session: ChatSession,
        run_id: int,
        content: str,
        schedule_id: int | None,
        schedule_name: str | None,
        run_type: str,
        trigger_source: str,
        news_blocks: list[dict[str, Any]] | None = None,
    ) -> ChatMessageRecord:
        record = ChatMessageRecord(
            session_id=session.id,
            role="user",
            content=content,
            source="automation_run",
            run_id=run_id,
            message_kind="live_turn",
            meta_payload={
                "trigger_source": trigger_source,
                "schedule_id": schedule_id,
                "schedule_name": schedule_name,
                "run_type": run_type,
                **({"news_blocks": news_blocks} if news_blocks else {}),
            },
        )
        budget = scope.get()
        previous_id = getattr(budget.evidence_cycle, "prompt_id", None) if budget else None
        if previous_id is not None:
            previous = db.get(ChatMessageRecord, previous_id)
            if (previous is None or previous.session_id != session.id or previous.run_id != run_id
                    or previous.role != "user" or previous.source != "automation_run"):
                raise RuntimeError("重新决策的会话归属无法核验")
            previous.content = record.content
            previous.meta_payload = record.meta_payload
            record = previous
        db.add(record)
        db.flush()
        session.last_message_at = now_utc()
        db.add(session)
        return record

    def _slim_automation_tool_calls(
        self, tool_calls: list[dict[str, Any]] | None
    ) -> list[dict[str, Any]] | None:
        if not isinstance(tool_calls, list):
            return None
        slimmed: list[dict[str, Any]] = []
        for item in tool_calls:
            if not isinstance(item, dict):
                continue
            result = item.get("result") if isinstance(item.get("result"), dict) else {}
            entry = {
                "name": item.get("name"),
                "tool_call_id": item.get("id") or item.get("tool_call_id"),
                "arguments": item.get("arguments"),
                "ok": result.get("ok"),
                "summary": result.get("summary") or result.get("error"),
            }
            executed_action = result.get("executed_action")
            if isinstance(executed_action, dict):
                entry["executed_action"] = executed_action
            slimmed.append(entry)
        return slimmed or None

    def _persist_persistent_session_assistant_message(
        self,
        *,
        db: Session,
        session: ChatSession,
        run_id: int,
        content: str,
        tool_calls: list[dict[str, Any]] | None,
        status: str,
        meta_payload: dict[str, Any] | None,
    ) -> ChatMessageRecord:
        record = ChatMessageRecord(
            session_id=session.id,
            role="assistant",
            content=content,
            source="automation_run",
            run_id=run_id,
            message_kind="live_turn",
            tool_calls=self._slim_automation_tool_calls(tool_calls),
            meta_payload={"status": status, **(meta_payload or {})} or None,
        )
        db.add(record)
        db.flush()
        session.last_message_at = now_utc()
        db.add(session)
        return record

    def _list_persistent_session_history_records(
        self,
        *,
        db: Session,
        session_id: int,
        recent_limit: int,
    ) -> list[ChatMessageRecord]:
        limit = max(4, int(recent_limit or AUTOMATION_DEFAULT_RECENT_MESSAGE_LIMIT))
        # 直接下推 LIMIT：旧实现先取全部未归档消息再在 Python 里切片，
        # 最坏会话有近 2000 条 live_turn，每次构建上下文都全量读取。
        return self._list_unarchived_persistent_session_records(
            db=db,
            session_id=session_id,
            limit=limit,
        )

    def _recover_legacy_blocked_authority(self, db, records):
        """Recover only positively identified unsent historical drafts from backend records.

        Never turn a raw model replay or missing action row alone into execution proof.
        Cache the reconstruction in message metadata so cold payload reads are one-off.
        """
        from app.db.models import SelfSelectIntent
        for record in records:
            meta = dict(record.meta_payload or {}) if isinstance(record.meta_payload, dict) else {}
            if (record.role != "assistant" or record.source != "automation_run" or not record.run_id
                    or meta.get("execution_report") or meta.get("legacy_authority_checked")
                    or "系统执行结果（后端权威记录）" not in str(record.content or "")
                    or not any(mark in str(record.content or "") for mark in ("计划已拦截，未发送写请求", "BLOCKED_MISSING_DATA"))):
                continue
            run_id = record.run_id
            report = None
            try:
                row = db.execute(select(StrategyRun.decision_payload, StrategyRun.executed_actions).where(StrategyRun.id == run_id)).first()
                if row is not None and not row.executed_actions:
                    decision = run_payload_service.load_run_payloads(db, run_id, ("decision",)).get("decision") or row.decision_payload
                    if isinstance(decision, dict):
                        previous = decision.get("execution_report") or {}
                        blocked = previous.get("blocked_actions") or []
                        drafts = actions.extract_planned_action_drafts(decision.get("tool_calls"))
                        planned = actions.extract_planned_actions(decision.get("tool_calls"))
                        no_exec = not actions.extract_executed_actions(decision.get("tool_calls"))
                        no_rows = all(db.scalar(select(model.id).where(model.run_id == run_id).limit(1)) is None
                                      for model in (StrategyRunAction, TradeIntent, SelfSelectIntent, TradeOrder))
                        matched = bool(drafts) and len(drafts) == len(blocked) and all(
                            draft.get("tool_name") == fact.get("tool_name") and draft.get("action_type") == fact.get("action_type")
                            for draft,fact in zip(drafts,blocked))
                        if matched and no_exec and no_rows and (decision.get("review_block") or decision.get("data_validation_passed") is False):
                            report = reports.build_execution_report_payload(decision=decision, executed_actions=[],
                                blocked_write_drafts=[dict(draft,reason=fact.get("reason")) for draft,fact in zip(drafts,blocked)],
                                execution_summary=decision.get("execution_summary"), planned_actions=planned)
            except (TypeError, ValueError, KeyError):
                logger.warning("Legacy execution authority incomplete for run %s",run_id)
            meta["legacy_authority_checked"] = True
            if report is not None:
                meta["execution_report"] = report
            record.meta_payload = meta
            db.add(record)

    def _list_unarchived_persistent_session_records(
        self,
        *,
        db: Session,
        session_id: int,
        limit: int | None = None,
        oldest_first: bool = False,
    ) -> list[ChatMessageRecord]:
        session = db.get(ChatSession, session_id)
        last_compacted_message_id = int(
            getattr(session, "last_compacted_message_id", 0) or 0
        )
        stmt = (
            select(ChatMessageRecord)
            .where(
                ChatMessageRecord.session_id == session_id,
                ChatMessageRecord.message_kind == "live_turn",
            )
            .order_by(
                ChatMessageRecord.id.asc() if oldest_first else ChatMessageRecord.id.desc()
            )
        )
        if last_compacted_message_id > 0:
            stmt = stmt.where(ChatMessageRecord.id > last_compacted_message_id)
        if limit is not None:
            stmt = stmt.limit(max(0, int(limit)))
        records = list(db.execute(stmt).scalars().all())
        self._recover_legacy_blocked_authority(db, records)
        if oldest_first:
            return records
        records.reverse()
        return records

    def _count_unarchived_persistent_session_records(
        self,
        *,
        db: Session,
        session_id: int,
    ) -> int:
        session = db.get(ChatSession, session_id)
        last_compacted_message_id = int(
            getattr(session, "last_compacted_message_id", 0) or 0
        )
        stmt = select(func.count(ChatMessageRecord.id)).where(
            ChatMessageRecord.session_id == session_id,
            ChatMessageRecord.message_kind == "live_turn",
        )
        if last_compacted_message_id > 0:
            stmt = stmt.where(ChatMessageRecord.id > last_compacted_message_id)
        return int(db.scalar(stmt) or 0)

    def _build_persistent_session_history_messages(
        self,
        records: list[ChatMessageRecord],
        *,
        news_meter: news_context.NewsContext | None = None,
        old_inputs: set[str] | None = None,
    ) -> list[dict[str, Any]]:
        messages: list[dict[str, Any]] = []
        previous_inputs = []
        indexed = []
        failed_ids = {
            r.run_id for r in records if getattr(r, "run_id", None) is not None
            and r.role == "assistant" and getattr(r, "source", None) == "automation_run"
            and isinstance(r.meta_payload, dict) and r.meta_payload.get("status") == "failed"
        }
        for record in records:
            if record.role not in {"user", "assistant", "system"}:
                continue
            meta_payload = (
                dict(record.meta_payload)
                if isinstance(record.meta_payload, dict)
                else {}
            )
            if (record.role == "user" and getattr(record, "source", None) == "automation_run"
                    and record is not records[-1] and getattr(record, "run_id", None) in failed_ids):
                messages.append({"role":"user", "content":f"[run_id={record.run_id} 计划={meta_payload.get('schedule_id')} 失败尝试，已省略旧输入，不作为有效分析或新指令]"})
                continue
            if record.role == "assistant" and getattr(record, "source", None) == "automation_run":
                # The stored final body is produced after execution/reconciliation;
                # raw model traces contain drafts and pre-execution claims. Keep the
                # traces on disk for audit, never replay them as authoritative facts.
                content = str(record.content or "").strip()
                if meta_payload.get("status") == "failed":
                    if len(content) > 420 and "系统执行结果（后端权威记录）" not in content:
                        content = content[:320] + "…[完整失败记录留档]…" + content[-80:]
                    if meta_payload.get("failure_facts"):
                        content += "\n[失败时持久化记录，须重新对账] " + json.dumps(meta_payload["failure_facts"],ensure_ascii=False)
                report = meta_payload.get("execution_report")
                if isinstance(report, dict):
                    content += f"\n\n[run_id={getattr(record,'run_id',None)} 后端执行权威事实；旧计划不得据此补发]\n" + json.dumps(
                        report, ensure_ascii=False, separators=(",", ":")
                    )
                elif meta_payload.get("status") != "completed":
                    content += "\n[无权威执行报告；不能推断是否发送写请求。仅按持久化执行记录对账，禁止盲目重试。]"
                elif "系统执行结果（后端权威记录）" not in content:
                    content += "\n[旧记录无独立后端执行报告；模型陈述不能证明写请求已发送或确认。]"
                messages.append({"role": "assistant", "content": content.strip()})
                continue
            replay_messages = llm_service.normalize_replay_messages(
                meta_payload.get("replay_messages")
            )
            if replay_messages:
                messages.extend(replay_messages)
                continue
            content = str(record.content or "").strip()
            if not content:
                continue
            messages.append({"role": record.role, "content": content})
            if (record is not records[-1] and record.role == "user"
                    and getattr(record, "source", None) == "automation_run"):
                previous_inputs.append(messages[-1])
            if (
                record.role == "user"
                and getattr(record, "source", None) == "automation_run"
                and meta_payload.get("news_blocks")
            ):
                indexed.append((messages[-1], meta_payload["news_blocks"]))
        (news_meter or news_context.NewsContext()).compact(indexed)
        if old_inputs is not None and messages:
            old_inputs.update(m["content"] for m in previous_inputs if m["content"] != messages[-1]["content"])
        return messages

    def _retrieve_persistent_session_memory_messages(
        self,
        *,
        session: ChatSession,
        settings: Any,
        run_type: str,
        task_prompt: str,
    ) -> list[dict[str, Any]]:
        # Loaded before opening the session transaction. Memory is never an order.
        items = getattr(settings, "research_memory", [])
        if not items:
            return []
        from app.services.memory_policy import MEMORY_POLICY, safe_snapshot
        lines = [
            f"M{row['id']} · {row.get('trust_level', 'L3')} · "
            f"人工核验支持 {row.get('support_days', 0)} 日，反例 {row.get('counter_days', 0)} 日 · "
            f"{row['content']}"
            for row in items if safe_snapshot(row)
        ]
        return [{"role":"user", "content":"[关联经验，仅供回顾，必须重验，禁止照此执行]\n" + MEMORY_POLICY + "\n" + "\n".join(lines)}] if lines else []

    def _automation_prompt_limit(self, settings: Any) -> int:
        target = int(getattr(settings, "automation_target_prompt_tokens", 0) or AUTOMATION_DEFAULT_TARGET_PROMPT_TOKENS)
        return min(target, self._safe_prompt_budget(settings))

    def _fit_automation_prompt(self, *, session, settings, records, memories, news_meter=None):
        """Trim complete oldest turns before rebinding news anchors. Never trim current rules."""
        limit = self._automation_prompt_limit(settings)
        reserve = min(16000, max(256, limit // 8))
        target = limit - reserve
        records = list(records)
        if not records or records[-1].role != "user":
            raise ContextBudgetExceeded("自动化当前任务消息缺失，未发送模型请求")
        summary = self._build_persistent_session_context_system_message(session=session)
        memories = list(memories)
        dropped = 0
        summary_dropped = memory_dropped = False

        def assemble(meter=None, old_inputs=None):
            history = self._build_persistent_session_history_messages(records, news_meter=meter, old_inputs=old_inputs)
            result = ([summary] if summary else []) + memories
            if dropped or summary_dropped or memory_dropped:
                result.append({"role":"system", "content":
                    "[上下文预算] 已省略部分旧回合或归档/经验；完整审计记录仍在数据库。不要把缺失历史解释为操作未发生；本轮保留完整任务规则，执行状态依后端记录及必需实时工具核验。"})
            return result + history

        def estimate(messages):
            body = llm_service.build_request_payload_from_messages(app_settings=settings, messages=messages)
            return estimate_messages_tokens(body["messages"]) + estimate_text_tokens(json.dumps(body.get("tools") or [], ensure_ascii=False))

        while True:
            current = assemble()
            count = estimate(current)
            if count <= target:
                budget = scope.get()
                final = assemble(news_meter, budget.context.history if budget else None)
                return final, estimate(final)
            if summary is not None:
                summary = None
                summary_dropped = True
                continue
            if len(records) > 1:
                # Keep same-run user/assistant together, not an orphaned tool replay.
                first = records.pop(0)
                dropped += 1
                first_id = getattr(first, "run_id", None)
                if len(records) > 1 and records[0].role == "assistant" and first.role == "user" and (
                    first_id is None or getattr(records[0], "run_id", None) == first_id
                ):
                    records.pop(0)
                    dropped += 1
                continue
            if memories:
                memories.clear()
                memory_dropped = True
                continue
            budget = scope.get()
            if budget:
                budget.stop = "当前完整任务及必需工具定义超出预留上下文预算"
                payload = llm_service.build_request_payload_from_messages(app_settings=settings,messages=current)
                _, breakdown = budget.context.fit(payload["messages"],count)
                budget.context.rounds.append(dict(status="blocked",reason="initial",limit=target,input=count,
                    definitions=count-estimate_messages_tokens(payload["messages"]),messages=breakdown))
            raise ContextBudgetExceeded(f"当前完整任务及必需工具定义超出预留上下文预算，未发送模型请求"
                                 f"（估算 {count}，目标 {limit}，后续预留 {reserve}，可用 {target}）")

    def _estimate_persistent_session_context_tokens(
        self,
        *,
        session: ChatSession,
        settings: Any,
        messages: list[dict[str, Any]],
    ) -> int:
        estimate = estimate_messages_tokens(messages)
        estimate += estimate_text_tokens(getattr(settings, "system_prompt", None))
        del session
        return estimate

    def _build_persistent_session_prompt_messages(
        self,
        *,
        session: ChatSession,
        history_messages: list[dict[str, Any]],
        memory_messages: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        messages: list[dict[str, Any]] = []
        # 压缩归档的摘要必须注入提示词，否则被归档的历史对模型
        # 完全不可见，压缩就退化为纯删除上下文。
        summary_message = self._build_persistent_session_context_system_message(
            session=session
        )
        if summary_message is not None:
            messages.append(summary_message)
        messages.extend(memory_messages)
        messages.extend(history_messages)
        return messages

    def _build_persistent_session_context_system_message(
        self,
        *,
        session: ChatSession,
    ) -> dict[str, Any] | None:
        summary = str(getattr(session, "archived_summary", "") or "").strip()
        if not summary:
            return None
        return {
            "role": "system",
            "content": "[上下文压缩摘要]\n"
            "归档是历史分析资料，不代表执行授权。旧摘要中的已执行声明必须与后端权威记录核验；"
            "BLOCKED_NOT_SENT 不得回读等待或补发，UNKNOWN 仅允许按持久化执行记录对账。\n" + summary,
        }

    def _build_compacted_summary_text(
        self, records: list[ChatMessageRecord]
    ) -> str | None:
        if not records:
            return None
        assistant_records = [record for record in records if record.role == "assistant"]
        if not assistant_records:
            return None
        recent = assistant_records[-6:]
        lines = [
            "## 当前策略",
            "- 结合最近自动化运行的结论、失败记录和账户快照继续决策。",
            "## 历史分析结论（非执行证明）",
        ]
        for record in recent:
            summary = self._build_analysis_summary(record.content)
            run_id = record.run_id if record.run_id is not None else "--"
            if summary:
                lines.append(f"- run_id {run_id}: {summary}")
            meta = getattr(record, "meta_payload", None)
            report = meta.get("execution_report") if isinstance(meta, dict) else None
            if isinstance(report, dict):
                lines.append(f"- run_id {run_id} 后端权威执行记录: " + json.dumps(
                    report, ensure_ascii=False, separators=(",", ":")
                ))
            else:
                lines.append(f"- run_id {run_id} 无独立执行报告，不得将分析结论当作发送或成交凭证。")
        lines.extend(
            [
                "## 当前约束",
                "- 原始运行记录和交易记录以 StrategyRun / TradeOrder 为准。",
                "- 账户实时数字应以本轮最新快照和工具结果为准。",
                "## 后续计划",
                "- 下一轮结合最新账户快照，延续、调整或推翻之前计划。",
            ]
        )
        return "\n".join(lines)

    def _merge_compacted_summary(
        self,
        *,
        existing_summary: str | None,
        incremental_summary: str | None,
    ) -> str | None:
        previous = str(existing_summary or "").strip()
        current = str(incremental_summary or "").strip()
        if not previous:
            return current or None
        if not current:
            return previous
        return previous + "\n\n[增量归档]\n" + current

    def _safe_prompt_budget(self, settings: Any) -> int:
        context_window = int(
            getattr(settings, "automation_context_window_tokens", 0)
            or AUTOMATION_DEFAULT_CONTEXT_WINDOW_TOKENS
        )
        return max(2048, int(context_window * 0.85))

    def _persist_persistent_session_compaction_message(
        self,
        *,
        db: Session,
        session: ChatSession,
        content: str,
    ) -> ChatMessageRecord:
        record = ChatMessageRecord(
            session_id=session.id,
            role="system",
            content=content,
            source="automation_compaction",
            message_kind="context_compaction_summary",
        )
        db.add(record)
        db.flush()
        return record

    def _should_compact_automation_session(
        self,
        *,
        session: ChatSession,
        active_count: int,
        settings: Any,
        estimated_tokens: int,
    ) -> bool:
        if not bool(getattr(settings, "automation_enable_auto_compaction", True)):
            return False
        recent_limit = int(
            getattr(settings, "automation_recent_message_limit", 0)
            or AUTOMATION_DEFAULT_RECENT_MESSAGE_LIMIT
        )
        if active_count > recent_limit:
            return True
        if estimated_tokens > self._safe_prompt_budget(settings):
            return True
        last_message_at = _assume_utc(session.last_message_at)
        idle_hours = int(
            getattr(settings, "automation_idle_summary_hours", 0)
            or AUTOMATION_DEFAULT_IDLE_SUMMARY_HOURS
        )
        if last_message_at is not None and idle_hours > 0:
            if now_utc() - last_message_at >= timedelta(hours=idle_hours):
                return True
        return False

    def _maybe_compact_persistent_session(
        self,
        *,
        db: Session,
        session: ChatSession,
        settings: Any,
        estimated_tokens: int,
    ) -> tuple[str | None, int | None]:
        # 只取计数做判定：旧实现为了判断"是否超限"先全量加载未归档消息。
        active_count = self._count_unarchived_persistent_session_records(
            db=db,
            session_id=session.id,
        )
        if not self._should_compact_automation_session(
            session=session,
            active_count=active_count,
            settings=settings,
            estimated_tokens=estimated_tokens,
        ):
            return session.archived_summary, session.summary_revision

        recent_limit = max(
            8,
            int(
                getattr(settings, "automation_recent_message_limit", 0)
                or AUTOMATION_DEFAULT_RECENT_MESSAGE_LIMIT
            )
            // 2,
        )
        compact_cutoff = max(0, active_count - recent_limit)
        if compact_cutoff < 2:
            return session.archived_summary, session.summary_revision
        if compact_cutoff % 2 == 1:
            # 保持成对压缩（user/assistant 一轮两条），避免切在半个回合上。
            compact_cutoff -= 1
        if compact_cutoff < 2:
            return session.archived_summary, session.summary_revision
        # 只取要压缩的最旧一批（升序），不再先全量加载再切片。
        compact_candidates = self._list_unarchived_persistent_session_records(
            db=db,
            session_id=session.id,
            limit=compact_cutoff,
            oldest_first=True,
        )
        if len(compact_candidates) < 2:
            return session.archived_summary, session.summary_revision

        incremental_summary = self._build_compacted_summary_text(compact_candidates)
        summary = self._merge_compacted_summary(
            existing_summary=session.archived_summary,
            incremental_summary=incremental_summary,
        )
        if not summary:
            return session.archived_summary, session.summary_revision

        session.archived_summary = summary
        session.summary_updated_at = now_utc()
        session.last_compacted_message_id = compact_candidates[-1].id
        last_run_id = compact_candidates[-1].run_id
        session.last_compacted_run_id = int(last_run_id) if last_run_id else None
        session.summary_revision = int(session.summary_revision or 0) + 1
        db.add(session)
        if incremental_summary:
            self._persist_persistent_session_compaction_message(
                db=db,
                session=session,
                content="[上下文压缩摘要]\n" + incremental_summary,
            )
        return session.archived_summary, session.summary_revision

    def _safe_compute_next_run_at(
        self,
        schedule: StrategySchedule,
        *,
        from_time: datetime | None = None,
    ) -> datetime:
        """run 收尾路径专用的 next_run_at 计算：绝不允许抛异常。

        成功路径里交易已执行、run 已标 completed；失败路径本身已在
        except 块内。若此处因日历拉取失败等抛出异常，成功 run 会被
        翻转成 failed（触发调度重试重跑），失败 run 则卡在 running 且
        next_run_at 不推进（重启后反复重触发）——两者都会导致重复
        委托。计算失败时退到保守间隔：宁可推迟也不允许立即重触发。
        """
        try:
            next_run_at = self._compute_next_run_at(
                schedule.cron_expression,
                from_time=from_time,
                market_day_type=schedule.market_day_type,
            )
        except Exception as exc:
            logger.warning(
                "compute next_run_at failed for schedule_id=%s, fallback +30min: %s",
                schedule.id,
                exc,
            )
            next_run_at = None
        if next_run_at is None:
            next_run_at = now_utc() + timedelta(minutes=30)
        return next_run_at

    def _compute_next_run_at(
        self,
        cron_expression: str | None,
        from_time: datetime | None = None,
        market_day_type: str = TRADING_DAY_TYPE,
    ) -> datetime | None:
        if not cron_expression:
            return None

        parts = cron_expression.strip().split()
        if len(parts) != 5:
            return None

        minute_expr, hour_expr, day_of_month_expr, month_expr, day_of_week_expr = parts
        try:
            minute_values = self._parse_cron_values(minute_expr, 0, 59)
            hour_values = self._parse_cron_values(hour_expr, 0, 23)
            day_of_month_values = self._parse_cron_values(day_of_month_expr, 1, 31)
            month_values = self._parse_cron_values(month_expr, 1, 12)
            day_of_week_values = self._parse_cron_values(
                day_of_week_expr,
                0,
                6,
                allow_seven_as_zero=True,
            )
        except ValueError:
            return None

        current_base = from_time or now_shanghai()
        if current_base.tzinfo is None:
            current_base = current_base.replace(tzinfo=SHANGHAI_TZ)
        else:
            current_base = current_base.astimezone(SHANGHAI_TZ)
        resolved_market_day_type = _normalize_market_day_type(market_day_type)

        current = current_base.replace(second=0, microsecond=0) + timedelta(minutes=1)

        for _ in range(60 * 24 * 366 * 2):
            if not self._market_day_matches(
                market_day_type=resolved_market_day_type,
                current_day=current.date(),
            ):
                current = datetime.combine(
                    current.date() + timedelta(days=1),
                    datetime.min.time(),
                    tzinfo=SHANGHAI_TZ,
                )
                continue

            if (
                current.minute in minute_values
                and current.hour in hour_values
                and current.month in month_values
                and self._matches_cron_day(
                    current,
                    day_of_month_values=day_of_month_values,
                    day_of_week_values=day_of_week_values,
                    day_of_month_expr=day_of_month_expr,
                    day_of_week_expr=day_of_week_expr,
                )
            ):
                return current.astimezone(timezone.utc)
            current += timedelta(minutes=1)
        return None

    def _parse_cron_values(
        self,
        expression: str,
        minimum: int,
        maximum: int,
        *,
        allow_seven_as_zero: bool = False,
    ) -> set[int]:
        expr = expression.strip()
        allowed: set[int] = set()
        for part in expr.split(","):
            part = part.strip()
            if not part:
                raise ValueError("invalid cron expression")

            range_part = part
            step = 1
            if "/" in part:
                range_part, step_text = part.split("/", 1)
                step = int(step_text)
                if step <= 0:
                    raise ValueError("invalid cron step")

            if range_part == "*":
                start = minimum
                end = maximum
            elif "-" in range_part:
                start_text, end_text = range_part.split("-", 1)
                start = self._normalize_cron_value(
                    int(start_text),
                    minimum=minimum,
                    maximum=maximum,
                    allow_seven_as_zero=allow_seven_as_zero,
                )
                end = self._normalize_cron_value(
                    int(end_text),
                    minimum=minimum,
                    maximum=maximum,
                    allow_seven_as_zero=allow_seven_as_zero,
                )
                if start > end:
                    raise ValueError("invalid cron range")
            else:
                numeric = self._normalize_cron_value(
                    int(range_part),
                    minimum=minimum,
                    maximum=maximum,
                    allow_seven_as_zero=allow_seven_as_zero,
                )
                start = numeric
                end = numeric

            allowed.update(range(start, end + 1, step))

        return allowed

    def _normalize_cron_value(
        self,
        value: int,
        *,
        minimum: int,
        maximum: int,
        allow_seven_as_zero: bool = False,
    ) -> int:
        if allow_seven_as_zero and value == 7:
            value = 0
        if value < minimum or value > maximum:
            raise ValueError("cron value out of range")
        return value

    def _matches_cron_day(
        self,
        current: datetime,
        *,
        day_of_month_values: set[int],
        day_of_week_values: set[int],
        day_of_month_expr: str,
        day_of_week_expr: str,
    ) -> bool:
        day_of_month_matches = current.day in day_of_month_values
        current_day_of_week = (current.weekday() + 1) % 7
        day_of_week_matches = current_day_of_week in day_of_week_values

        day_of_month_is_wildcard = day_of_month_expr.strip() == "*"
        day_of_week_is_wildcard = day_of_week_expr.strip() == "*"

        if day_of_month_is_wildcard and day_of_week_is_wildcard:
            return True
        if day_of_month_is_wildcard:
            return day_of_week_matches
        if day_of_week_is_wildcard:
            return day_of_month_matches
        return day_of_month_matches or day_of_week_matches

aniu_service = AniuService()
