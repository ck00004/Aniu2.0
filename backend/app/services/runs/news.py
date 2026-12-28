"""按来源独立抓取、分块分析和回退，最后组装提示词上下文。"""

from __future__ import annotations

import logging
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from datetime import date, datetime
from time import monotonic
from typing import Any

from app.core.prompt_templates import render_prompt_template, resolve_prompt_template
from app.services.cls_news_service import cls_news_service
from app.services.jin10_news_service import jin10_news_service
from app.services.llm_service import llm_service
from app.services.research.budget import BudgetExceeded, scope, stage
from app.services.research.events import Feed, digest
from app.services.research.profiles import for_role

from . import news_context
from .sources import merge_prefetched_contexts

logger = logging.getLogger(__name__)


def prefetch_analysis_context(
    current_time: datetime,
    *,
    settings: Any,
    emit: Any,
) -> tuple[str | None, dict[str, Any] | None]:
    _emit = emit if callable(emit) else (lambda *_a, **_kw: None)
    providers = [
        ("jin10", "Jin10", jin10_news_service, build_jin10_analysis_context_text, 30),
        ("cls", "CLS", cls_news_service, build_cls_analysis_context_text, 200),
    ]

    def collect(provider):
        key, label, service, formatter, default_limit = provider
        with stage(key):
            try:
                return (
                    key,
                    *prefetch_news_source_context(
                        source_key=key,
                        source_label=label,
                        base_url=getattr(settings, f"{key}_api_base_url", None),
                        limit=int(
                            getattr(settings, f"{key}_news_limit", default_limit)
                            or default_limit
                        ),
                        timeout_seconds=float(
                            getattr(settings, f"{key}_api_timeout_seconds", 5) or 5
                        ),
                        fetch_items=service.fetch_news_items,
                        build_analysis_chunks=service.build_analysis_chunks,
                        build_raw_context_text=service.build_raw_context_text,
                        build_analysis_context_text=formatter,
                        target_day=current_time.date(),
                        current_time=current_time,
                        emit=_emit,
                        settings=for_role(settings,scope.get().options,key) if scope.get() else settings,
                    ),
                )
            except BudgetExceeded:
                raise
            except Exception as exc:
                logger.warning("%s news unavailable: %s", key, exc)
                return (
                    key,
                    None,
                    dict(
                        source_key=key,
                        source_label=label,
                        ok=False,
                        error="资讯处理失败",
                        analysis_meta={"status": "failed", "ok": False},
                    ),
                )

    budget = scope.get()
    def publish(provider):
        result = collect(provider)
        callback = getattr(budget, "publish_news", None)
        if callback and result[2] is not None:
            callback(result)
        return result

    if budget and budget.options.parallel:
        with ThreadPoolExecutor(max_workers=2, thread_name_prefix="news") as pool:
            jobs = [
                pool.submit(copy_context().run, publish, provider)
                for provider in providers
            ]
            source_results = [job.result() for job in jobs]
    else:
        source_results = [publish(p) for p in providers]

    return assemble_sources(source_results, current_time)


def assemble_sources(source_results, current_time):
    """Assemble only the lanes in this exact batch, in deterministic order."""
    used_texts: list[str] = []
    sources_meta: dict[str, Any] = {}
    configured_sources: list[str] = []
    used_sources: list[str] = []
    blocks = []

    for source_key, context_text, meta in source_results:
        if meta is None:
            continue
        configured_sources.append(source_key)
        sources_meta[source_key] = meta
        if context_text:
            text = context_text.strip()
            used_texts.append(text)
            used_sources.append(source_key)
            blocks.append(news_context.describe(source_key, text, meta, current_time))

    if not sources_meta:
        return None, None

    combined_meta = {
        "sources": sources_meta,
        "configured_sources": configured_sources,
        "used_sources": used_sources,
        "news_blocks": blocks,
    }
    return merge_prefetched_contexts(*used_texts), combined_meta


def prefetch_news_source_context(
    *,
    source_key: str,
    source_label: str,
    base_url: str | None,
    limit: int,
    timeout_seconds: float,
    fetch_items: Any,
    build_analysis_chunks: Any,
    build_raw_context_text: Any,
    build_analysis_context_text: Any,
    target_day: date,
    current_time: datetime,
    emit: Any,
    settings: Any,
) -> tuple[str | None, dict[str, Any] | None]:
    _emit = emit if callable(emit) else (lambda *_a, **_kw: None)
    if not str(base_url or "").strip():
        return None, None

    _emit("stage", stage="news", message=f"正在获取 {source_label} 当天新闻")
    budget = scope.get()
    feed = (
        Feed(source_key, base_url, current_time, settings, budget.options.incremental)
        if budget
        else None
    )
    items, meta = fetch_items(
        **({"include_ids": True} if feed and source_key == "jin10" else {}),
        **({"start_time": feed.start} if feed and feed.start else {}),
        base_url=str(base_url),
        target_day=target_day,
        current_time=current_time,
        limit=limit,
        timeout_seconds=timeout_seconds,
    )
    if not meta or meta.get("ok") is False:
        if isinstance(meta, dict):
            meta = dict(meta)
            meta["source_key"] = source_key
            meta["source_label"] = source_label
            meta["analysis_meta"] = {
                "ok": False,
                "status": "fetch_failed",
                "item_count": 0,
                "chunk_count": 0,
                "fallback_used": False,
                "failure_reason": meta.get("error"),
            }
        return None, meta

    if feed:
        meta = dict(meta)
        items = feed.ingest(items, meta)
    analysis_text, analysis_meta = analyze_news_source(
        source_label=source_label,
        settings=settings,
        items=items,
        build_analysis_chunks=build_analysis_chunks,
        target_day=target_day,
        current_time=current_time,
        emit=emit,
    )
    carry_length = 0
    if feed:
        complete = not meta.get("has_more")
        if analysis_text or not items:
            if feed.previous:
                if analysis_text:
                    carry = feed.previous[-3500:]
                    carry_length = len(carry)
                    analysis_text = carry + "\n[本轮新增]\n" + analysis_text
                else:
                    analysis_text = feed.previous
                    analysis_meta.update(
                        status="cached", summary="没有新增资讯，复用当天诊断"
                    )
            feed.checkpoint(analysis_text or "", complete)
        if not complete:
            meta["incomplete"] = True
            if analysis_text:
                analysis_text = "[分页不完整，待核验]\n" + analysis_text
    # Keep invalidation visible in every subsequent snapshot, not just the
    # revision run. Old historical model conclusions are not active evidence.
    invalidated = meta.get("invalidated_ids") or []
    invalidation_notice = ""
    if invalidated:
        invalidation_notice = ("[" + source_label + " 旧版本证据已失效："
            + "、".join(f"E{event_id}" for event_id in invalidated)
            + f"；共 {meta.get('invalidated_total', len(invalidated))} 条。旧结论需根据当前有效版本重新核验。]\n")
    combined_meta = dict(meta)
    combined_meta["carry_length"] = carry_length if not meta.get("incomplete") else 0
    combined_meta["source_key"] = source_key
    combined_meta["source_label"] = source_label
    combined_meta["analysis_text"] = analysis_text
    combined_meta["analysis_meta"] = dict(analysis_meta or {})

    if analysis_text:
        if feed and not meta.get("incomplete"):
            combined_meta["diagnosis_version"] = digest((feed.revision, analysis_text))
        if analysis_meta.get("status") != "cached":
            combined_meta["analysis_meta"]["status"] = "ok"
        combined_meta["analysis_meta"]["fallback_used"] = False
        context_text = build_analysis_context_text(
            analysis_text=invalidation_notice + analysis_text,
            item_count=meta.get("item_count", len(items)),
            target_day=target_day,
            current_time=current_time,
        )
        _emit("stage", stage="news", message=f"已注入 {source_label} 新闻诊断")
        return context_text, combined_meta

    raw_context = build_raw_context_text(
        items,
        target_day=target_day,
        current_time=current_time,
    )
    combined_meta["analysis_meta"]["fallback_used"] = bool(raw_context)
    if raw_context and combined_meta["analysis_meta"].get("status") not in {
        "no_items",
        "fetch_failed",
    }:
        combined_meta["analysis_meta"]["status"] = "fallback_raw_context"
    if raw_context:
        _emit(
            "stage",
            stage="news",
            message=f"{source_label} 新闻诊断失败，已回退为原始新闻摘录",
        )
    if feed and feed.previous and raw_context:
        raw_context = "[已有诊断]\n" + feed.previous[-3000:] + "\n" + raw_context
    if raw_context and invalidation_notice:
        raw_context = invalidation_notice + raw_context
    return raw_context, combined_meta


def analyze_news_source(
    *,
    source_label: str,
    settings: Any,
    items: list[dict[str, str]],
    build_analysis_chunks: Any,
    target_day: date,
    current_time: datetime,
    emit: Any,
) -> tuple[str | None, dict[str, Any] | None]:
    _emit = emit if callable(emit) else (lambda *_a, **_kw: None)
    if not items:
        return None, {
            "ok": True,
            "status": "no_items",
            "item_count": 0,
            "chunk_count": 0,
            "fallback_used": False,
            "failure_reason": None,
            "summary": f"当天暂无可用于诊断的 {source_label} 新闻。",
        }
    if not getattr(settings, "llm_base_url", None) or not getattr(
        settings, "llm_api_key", None
    ):
        return None, {
            "ok": False,
            "status": "llm_unavailable",
            "item_count": len(items),
            "chunk_count": 0,
            "fallback_used": False,
            "failure_reason": f"未配置大模型接口，无法生成 {source_label} 新闻诊断。",
            "error": f"未配置大模型接口，无法生成 {source_label} 新闻诊断。",
        }

    chunks = build_analysis_chunks(items)
    budget = scope.get()
    def measured(kind, index, **kwargs):
        if not budget:
            return llm_service.generate_text(**kwargs)
        budget.check()
        started = monotonic()
        outcome = "failed"
        try:
            response = llm_service.generate_text(**kwargs)
            budget.check()
            outcome = "done"
            return response
        finally:
            with budget.lock:
                budget.news_steps.append(dict(source=source_label.lower(), kind=kind, index=index,
                    chunks=len(chunks), ms=round((monotonic()-started)*1000), status=outcome))

    chunk_outputs: list[str] = []
    try:
        for index, chunk in enumerate(chunks, start=1):
            _emit(
                "stage",
                stage="news",
                message=f"正在分析 {source_label} 新闻（{index}/{len(chunks)}）",
            )
            chunk_text, _request_payload, _response_payload = measured("chunk", index,
                model=str(getattr(settings, "llm_model", "") or ""),
                base_url=str(getattr(settings, "llm_base_url", "") or ""),
                api_key=str(getattr(settings, "llm_api_key", "") or ""),
                system_prompt=build_news_analysis_system_prompt(
                    settings=settings,
                    source_name=source_label,
                ),
                prompt_templates=getattr(settings, "prompt_templates", None),
                messages=[
                    {
                        "role": "user",
                        "content": build_news_source_chunk_analysis_prompt(
                            settings=settings,
                            source_name=source_label,
                            chunk_text=chunk,
                            chunk_index=index,
                            chunk_total=len(chunks),
                            item_count=len(items),
                            target_day=target_day,
                            current_time=current_time,
                        ),
                    }
                ],
                timeout_seconds=int(getattr(settings, "timeout_seconds", 60) or 60),
                run_type=None,
                emit=None,
                thinking_enabled=getattr(settings, "llm_thinking_enabled", None),
                reasoning_effort=getattr(settings, "llm_reasoning_effort", None),
            )
            chunk_outputs.append(chunk_text)

        if len(chunk_outputs) == 1:
            final_text = chunk_outputs[0]
        else:
            _emit("stage", stage="news", message=f"正在汇总 {source_label} 新闻诊断")
            final_text, _request_payload, _response_payload = measured("merge", 0,
                model=str(getattr(settings, "llm_model", "") or ""),
                base_url=str(getattr(settings, "llm_base_url", "") or ""),
                api_key=str(getattr(settings, "llm_api_key", "") or ""),
                system_prompt=build_news_analysis_system_prompt(
                    settings=settings,
                    source_name=source_label,
                ),
                prompt_templates=getattr(settings, "prompt_templates", None),
                messages=[
                    {
                        "role": "user",
                        "content": build_news_source_merge_analysis_prompt(
                            settings=settings,
                            source_name=source_label,
                            chunk_outputs=chunk_outputs,
                            item_count=len(items),
                            target_day=target_day,
                            current_time=current_time,
                        ),
                    }
                ],
                timeout_seconds=int(getattr(settings, "timeout_seconds", 60) or 60),
                run_type=None,
                emit=None,
                thinking_enabled=getattr(settings, "llm_thinking_enabled", None),
                reasoning_effort=getattr(settings, "llm_reasoning_effort", None),
            )

        final_summary = summarize_news_source_analysis(final_text)
        return final_text, {
            "ok": True,
            "status": "ok",
            "item_count": len(items),
            "chunk_count": len(chunks),
            "fallback_used": False,
            "failure_reason": None,
            "summary": final_summary,
        }
    except BudgetExceeded:
        raise
    except Exception as exc:  # noqa: BLE001
        logger.warning("%s news analysis failed: %s", source_label.lower(), exc)
        return None, {
            "ok": False,
            "status": "failed",
            "item_count": len(items),
            "chunk_count": len(chunks),
            "fallback_used": False,
            "failure_reason": str(exc),
            "error": str(exc),
        }


def analyze_jin10_news(
    *,
    settings: Any,
    items: list[dict[str, str]],
    target_day: date,
    current_time: datetime,
    emit: Any,
) -> tuple[str | None, dict[str, Any] | None]:
    return analyze_news_source(
        source_label="Jin10",
        settings=settings,
        items=items,
        build_analysis_chunks=jin10_news_service.build_analysis_chunks,
        target_day=target_day,
        current_time=current_time,
        emit=emit,
    )


def build_news_analysis_system_prompt(
    *,
    settings: Any,
    source_name: str,
) -> str:
    return render_prompt_template(
        getattr(settings, "prompt_templates", None),
        "jin10_news_analysis_system_prompt",
        source_name=source_name,
    )


def build_news_source_chunk_analysis_prompt(
    *,
    settings: Any,
    source_name: str,
    chunk_text: str,
    chunk_index: int,
    chunk_total: int,
    item_count: int,
    target_day: date,
    current_time: datetime,
) -> str:
    return render_prompt_template(
        getattr(settings, "prompt_templates", None),
        "jin10_chunk_analysis_prompt_template",
        header=(
            f"以下是 {target_day.isoformat()} 截至 {current_time.strftime('%H:%M:%S')} 的 {source_name} 新闻原文"
            f"（第 {chunk_index}/{chunk_total} 批，共 {item_count} 条新闻的一部分）。"
        ),
        chunk_text=chunk_text,
        output_format=resolve_prompt_template(
            getattr(settings, "prompt_templates", None),
            "jin10_news_analysis_output_format",
        ),
    )


def build_news_source_merge_analysis_prompt(
    *,
    settings: Any,
    source_name: str,
    chunk_outputs: list[str],
    item_count: int,
    target_day: date,
    current_time: datetime,
) -> str:
    parts = []
    for index, output in enumerate(chunk_outputs, start=1):
        parts.append(f"第 {index} 批诊断：\n{output}")
    joined = "\n\n".join(parts)
    return render_prompt_template(
        getattr(settings, "prompt_templates", None),
        "jin10_merge_analysis_prompt_template",
        header=(
            f"以下是 {target_day.isoformat()} 截至 {current_time.strftime('%H:%M:%S')} 的 {source_name} 新闻分批诊断结果。"
            f"请合并为一份最终结论，共对应 {item_count} 条新闻。"
        ),
        chunk_outputs=joined,
        output_format=resolve_prompt_template(
            getattr(settings, "prompt_templates", None),
            "jin10_news_analysis_output_format",
        ),
    )


def build_jin10_chunk_analysis_prompt(
    *,
    settings: Any,
    chunk_text: str,
    chunk_index: int,
    chunk_total: int,
    item_count: int,
    target_day: date,
    current_time: datetime,
) -> str:
    return build_news_source_chunk_analysis_prompt(
        settings=settings,
        source_name="Jin10",
        chunk_text=chunk_text,
        chunk_index=chunk_index,
        chunk_total=chunk_total,
        item_count=item_count,
        target_day=target_day,
        current_time=current_time,
    )


def build_jin10_merge_analysis_prompt(
    *,
    settings: Any,
    chunk_outputs: list[str],
    item_count: int,
    target_day: date,
    current_time: datetime,
) -> str:
    return build_news_source_merge_analysis_prompt(
        settings=settings,
        source_name="Jin10",
        chunk_outputs=chunk_outputs,
        item_count=item_count,
        target_day=target_day,
        current_time=current_time,
    )


def build_cls_chunk_analysis_prompt(
    *,
    settings: Any,
    chunk_text: str,
    chunk_index: int,
    chunk_total: int,
    item_count: int,
    target_day: date,
    current_time: datetime,
) -> str:
    return build_news_source_chunk_analysis_prompt(
        settings=settings,
        source_name="CLS",
        chunk_text=chunk_text,
        chunk_index=chunk_index,
        chunk_total=chunk_total,
        item_count=item_count,
        target_day=target_day,
        current_time=current_time,
    )


def build_cls_merge_analysis_prompt(
    *,
    settings: Any,
    chunk_outputs: list[str],
    item_count: int,
    target_day: date,
    current_time: datetime,
) -> str:
    return build_news_source_merge_analysis_prompt(
        settings=settings,
        source_name="CLS",
        chunk_outputs=chunk_outputs,
        item_count=item_count,
        target_day=target_day,
        current_time=current_time,
    )


def build_jin10_analysis_context_text(
    *,
    analysis_text: str,
    item_count: int,
    target_day: date,
    current_time: datetime,
) -> str:
    return (
        "[Jin10 新闻诊断]\n"
        f"日期：{target_day.isoformat()}，截至 {current_time.strftime('%H:%M:%S')}，"
        f"系统已全量扫描 {item_count} 条 Jin10 新闻原文（time/title/content）并完成预分析。\n"
        "以下诊断优先从 A股市场与金融市场角度提炼影响，请继续结合行情、盘口、公告、持仓和工具结果交叉验证：\n\n"
        f"{str(analysis_text or '').strip()}"
    ).strip()


def build_cls_analysis_context_text(
    *,
    analysis_text: str,
    item_count: int,
    target_day: date,
    current_time: datetime,
) -> str:
    return (
        "[CLS 新闻诊断]\n"
        f"日期：{target_day.isoformat()}，截至 {current_time.strftime('%H:%M:%S')}，"
        f"系统已全量扫描 {item_count} 条 CLS 电报原文（time/title/content）并完成预分析。\n"
        "以下诊断优先从 A股市场与金融市场角度提炼影响，请继续结合行情、盘口、公告、持仓和工具结果交叉验证：\n\n"
        f"{str(analysis_text or '').strip()}"
    ).strip()


def summarize_jin10_analysis(analysis_text: Any) -> str | None:
    return summarize_news_source_analysis(analysis_text)


def summarize_news_source_analysis(analysis_text: Any) -> str | None:
    text = str(analysis_text or "").strip()
    if not text:
        return None
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines:
        return None
    summary = "；".join(lines[:2])
    if len(summary) <= 160:
        return summary
    return summary[:157].rstrip() + "..."
