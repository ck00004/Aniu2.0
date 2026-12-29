"""Authenticated research projections. Shadow analysis never loads a trading client."""

from __future__ import annotations

from datetime import date, datetime
import csv
from app.services.research.simulator import Experiment, experiment
from app.db.models import ReplayRecord
from types import SimpleNamespace
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.core.auth import get_current_user
from app.db.database import get_db
from app.db.models import (
    AppSettings,
    NewsEvent,
    ResearchConfig,
    ResearchRecord,
    NewsPreparationRecord,
    ShadowRecord,
    StrategyRun,
    TradeIntent,
)
from app.services.research.budget import Budget, Options, live_reports, scope
from app.services.research.events import evidence
from app.services.research import (
    journal,
    lifecycle,
    variants,
    market_feed,
    breadth_feed,
)
from app.services.research.intelligence import Breadth, series, validation
from app.db.models import MarketObservation
from sqlalchemy.exc import IntegrityError
from app.services.research.team import opinion, options_for
from app.services.service_values import SHANGHAI_TZ, _assume_utc

router = APIRouter(prefix="/research", dependencies=[Depends(get_current_user)])


class ShadowRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    strategy: str = Field(min_length=2, max_length=2000)
    model: str = Field(default="", max_length=128)
    compare_memory: bool = False


@router.put("/options")
def update_options(payload: Options, db: Session = Depends(get_db)) -> Options:
    db.merge(ResearchConfig(id=1, options=payload.model_dump()))
    db.commit()
    return payload


@router.get("/live")
def live():
    return live_reports()


@router.get("/events")
def events(
    day: date | None = None,
    source: Literal["cls", "jin10"] | None = None,
    q: str = Query("", max_length=100),
    before: int | None = None,
    history: bool = False,
    db: Session = Depends(get_db),
):
    label = (day or datetime.now(SHANGHAI_TZ).date()).isoformat()
    E = NewsEvent
    filters = [E.day == label]
    if not history:
        filters.append(E.active.is_(True))
    if q.strip():
        filters.append(
            or_(
                E.title.contains(q.strip(), autoescape=True),
                E.content.contains(q.strip(), autoescape=True),
            )
        )
    counts = dict(
        db.execute(
            select(E.source, func.count()).where(*filters).group_by(E.source)
        ).all()
    )
    if source:
        filters.append(E.source == source)
    if before is not None:
        filters.append(E.id < before)
    rows = list(db.scalars(select(E).where(*filters).order_by(E.id.desc()).limit(81)))
    matched = {}
    if rows:
        for fingerprint, origin in db.execute(
            select(E.fingerprint, E.source).where(
                E.day == label,
                E.active.is_(True),
                E.fingerprint.in_([r.fingerprint for r in rows]),
            )
        ):
            matched.setdefault(fingerprint, set()).add(origin)
    return dict(
        day=label,
        counts=counts,
        before=rows[79].id if len(rows) > 80 else None,
        items=[
            dict(
                evidence(r),
                first_seen=r.first_seen,
                content=r.content,
                active=r.active,
                analyzed=r.analyzed,
                related=sorted(matched.get(r.fingerprint, set()) - {r.source}),
            )
            for r in rows[:80]
        ],
    )


@router.get("")
def research(before: int | None = None, db: Session = Depends(get_db)):
    R, S = ResearchRecord, StrategyRun
    stmt = select(
        R.run_id,
        R.model,
        R.profile,
        S.status,
        S.run_type,
        S.started_at,
        func.json_extract(R.payload, "$.execution.overall_status").label("outcome"),
        func.json_extract(R.payload, "$.analysis_outcome.status").label("analysis_status"),
        func.json_extract(R.payload, "$.usage.tokens").label("tokens"),
        func.json_extract(R.payload, "$.options.collaborate").label("assisted"),
        func.json_extract(R.payload, "$.validation_passed").label("validated"),
        func.json_extract(R.payload, "$.news_preparation.background_snapshot_state").label("news_state"),
        func.json_extract(R.payload, "$.news_preparation.write_eligible").label("news_eligible"),
        func.json_array_length(R.payload, "$.execution.blocked_not_sent").label("unsent"),
        func.json_array_length(R.payload, "$.execution.unresolved_actions").label("unresolved"),
        func.json_array_length(R.payload, "$.research_degraded").label("degraded"),
    ).join(S, S.id == R.run_id)
    if before is not None:
        stmt = stmt.where(R.run_id < before)
    rows = db.execute(stmt.order_by(R.run_id.desc()).limit(51)).mappings().all()
    return dict(
        options=options_for(db),
        live=live_reports(),
        news_preparations=[dict(id=row.id, started_at=_assume_utc(row.started_at), finished_at=_assume_utc(row.finished_at),
            status=row.status, usage=row.usage, source_status=row.source_status)
            for row in db.scalars(select(NewsPreparationRecord).order_by(NewsPreparationRecord.id.desc()).limit(20)).all()],
        before=rows[49]["run_id"] if len(rows) > 50 else None,
        runs=[{**r, "started_at": _assume_utc(r["started_at"])} for r in rows[:50]],
    )


@router.get("/runs/{run_id}")
def snapshot(run_id: int, db: Session = Depends(get_db)):
    record = db.get(ResearchRecord, run_id)
    if not record:
        raise HTTPException(404, "没有该轮研究记录")
    intents = list(
        db.scalars(
            select(TradeIntent)
            .where(TradeIntent.run_id == run_id)
            .order_by(TradeIntent.id)
        )
    )
    shadows = list(
        db.scalars(
            select(ShadowRecord)
            .where(ShadowRecord.run_id == run_id)
            .order_by(ShadowRecord.id.desc())
            .limit(10)
        )
    )
    return dict(
        **record.payload,
        run_id=run_id,
        model=record.model,
        profile=record.profile,
        shadows=[
            dict(
                id=s.id,
                model=s.model,
                strategy=s.strategy,
                result=s.result,
                created_at=_assume_utc(s.created_at),
            )
            for s in shadows
        ],
        intents=[
            dict(
                symbol=t.symbol,
                side=t.side,
                status=t.status,
                quantity=t.quantity,
                order_id=t.symbol if t.side == "CANCEL" else t.provider_order_id,
                action_id=t.action_id,
                updated_at=_assume_utc(t.updated_at),
            )
            for t in intents
        ],
    )


@router.post("/runs/{run_id}/shadow")
def shadow(run_id: int, payload: ShadowRequest, db: Session = Depends(get_db)):
    rec = db.get(ResearchRecord, run_id)
    if not rec:
        raise HTTPException(404, "没有该轮研究记录")
    frozen = rec.payload.get("snapshot", {})
    if not frozen.get("as_of") or not rec.payload.get("options", {}).get("collaborate"):
        raise HTTPException(409, "请选择含独立研究快照的协作任务")
    # Only allow pre-decision fields.
    inputs = variants.frozen_inputs(frozen)
    if payload.compare_memory:
        control = variants.frozen_inputs(frozen, reviewed_only=True)
        if control == inputs:
            raise HTTPException(409, "快照中没有可对照的未验证记忆，本次未调用模型")
    cfg = db.scalar(select(AppSettings).limit(1))
    if not cfg or not cfg.llm_base_url or not cfg.llm_api_key:
        raise HTTPException(409, "尚未配置模型")
    settings = SimpleNamespace(
        **{
            k: getattr(cfg, k)
            for k in (
                "llm_model",
                "llm_base_url",
                "llm_api_key",
                "llm_thinking_enabled",
                "llm_reasoning_effort",
                "prompt_templates",
            )
        }
    )
    options = options_for(db)
    model = payload.model or settings.llm_model
    db.rollback()
    budget = Budget(options)
    token = scope.set(budget)
    try:
        result = opinion(
            "shadow",
            inputs,
            settings,
            options,
            model=model,
            instruction=payload.strategy,
        )
        budget.check()
        if payload.compare_memory:
            # No tool permissions, no history after this snapshot. Both arms
            # share a single budget and persist only as a complete pair.
            reviewed = opinion(
                "shadow", control, settings, options, model=model, instruction=payload.strategy
            )
            budget.check()
            result["memory_comparison"] = variants.compare_memory(inputs, result, reviewed)
    except Exception as exc:
        raise HTTPException(
            502, "影子研究未完成或输出未通过证据校验，未生成记录"
        ) from exc
    finally:
        scope.reset(token)
    result["usage"] = budget.report()
    row = ShadowRecord(
        run_id=run_id, model=model, strategy=payload.strategy, result=result
    )
    db.add(row)
    db.commit()
    return {"id": row.id, "result": result}


@router.get("/breadth")
def breadth(db: Session = Depends(get_db)):
    rows = series(db, datetime.now(SHANGHAI_TZ))
    return dict(rows=rows[-60:][::-1], validation=validation(rows))


@router.post("/breadth")
def import_breadth(items: list[Breadth], db: Session = Depends(get_db)):
    if not 1 <= len(items) <= 1500:
        raise HTTPException(422, "一次导入 1 至 1500 条观测")
    for x in items:
        db.add(
            MarketObservation(
                observed=int(x.as_of.timestamp()), fields=x.model_dump(mode="json")
            )
        )
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, "同一秒已有观测，整批未写入")
    return breadth(db)


@router.get("/attribution")
def attribution(
    fee: float = Query(0, ge=0, le=500),
    slippage: float = Query(0, ge=0, le=500),
    db: Session = Depends(get_db),
):
    return journal.attribution(db, fee, slippage)


@router.get("/events/{key}/reviews")
def event_reviews(key: int, db: Session = Depends(get_db)):
    return lifecycle.lifecycle(db, key)


@router.post("/events/{key}/reviews")
def review_event(key: int, payload: lifecycle.Judgment, db: Session = Depends(get_db)):
    return lifecycle.transition(db, key, payload)


@router.post("/runs/{run_id}/compare")
def compare_models(run_id: int, db: Session = Depends(get_db)):
    record = db.get(ResearchRecord, run_id)
    if (
        not record
        or not record.payload.get("options", {}).get("collaborate")
        or not record.payload.get("snapshot", {}).get("as_of")
    ):
        raise HTTPException(409, "需要包含冻结快照的协作任务")
    opts = options_for(db)
    if not opts.variants:
        raise HTTPException(422, "请先配置对照模型和策略")
    cfg = db.scalar(select(AppSettings).limit(1))
    if not cfg or not cfg.llm_api_key:
        raise HTTPException(409, "请先配置模型服务")
    settings = SimpleNamespace(
        **{
            k: getattr(cfg, k)
            for k in (
                "llm_api_key",
                "llm_base_url",
                "llm_model",
                "llm_thinking_enabled",
                "llm_reasoning_effort",
                "prompt_templates",
            )
        }
    )
    frozen = record.payload["snapshot"]
    db.rollback()
    results = variants.compare(db, run_id, frozen, settings, opts, opts.variants)
    db.commit()
    return results


@router.post("/runs/{run_id}/replay")
def run_portfolio(run_id: int, req: Experiment, db: Session = Depends(get_db)):
    record = db.get(ResearchRecord, run_id)
    if not record:
        raise HTTPException(404, "缺少研究记录")
    shadows = list(
        db.scalars(
            select(ShadowRecord)
            .where(ShadowRecord.id.in_(req.shadow_ids), ShadowRecord.run_id == run_id)
            .order_by(ShadowRecord.id)
        )
    )
    if len(shadows) != len(req.shadow_ids):
        raise HTTPException(422, "对照组必须是同一轮的不同影子研究")
    later = []
    if req.following:
        records = list(
            db.scalars(
                select(ResearchRecord)
                .where(ResearchRecord.run_id > run_id)
                .order_by(ResearchRecord.run_id)
                .limit(req.following)
            )
        )
        for rec in records:
            if not rec.payload.get("decision_at"):
                continue
            matching = (
                list(
                    db.scalars(
                        select(ShadowRecord)
                        .where(ShadowRecord.run_id == rec.run_id)
                        .order_by(ShadowRecord.id)
                        .limit(30)
                    )
                )
                if shadows
                else []
            )
            later.append((rec, matching))
    try:
        result = experiment(req, record, shadows, later)
    except (ValueError, OverflowError, csv.Error) as exc:
        raise HTTPException(
            422, "回放输入无效，请检查交易日、快照时间、价格及成交量"
        ) from exc
    row = ReplayRecord(
        run_id=run_id, settings=req.model_dump(exclude={"csv_text"}), result=result
    )
    db.add(row)
    db.commit()
    return dict(id=row.id, settings=row.settings, **result)


@router.get("/runs/{run_id}/replays")
def replays(run_id: int, db: Session = Depends(get_db)):
    return [
        dict(id=r.id, settings=r.settings, **r.result)
        for r in db.scalars(
            select(ReplayRecord)
            .where(ReplayRecord.run_id == run_id)
            .order_by(ReplayRecord.id.desc())
            .limit(5)
        )
    ]


@router.post("/order-audit")
def order_audit(db: Session = Depends(get_db)):
    from skills.mx_core.client import MXClient
    from skills.mx_core.history_audit import audit_history

    key = db.scalar(select(AppSettings.mx_api_key).limit(1))
    if not key:
        raise HTTPException(409, "请先配置妙想接口")
    db.rollback()
    try:
        with MXClient(api_key=key) as client:
            return audit_history(client.get_orders(), client.get_filled_orders())
    except Exception as exc:
        raise HTTPException(502, "妙想只读委托核验失败，未改变委托状态") from exc


@router.post("/breadth/preview")
def preview_breadth(db: Session = Depends(get_db)):
    from skills.mx_core.client import MXClient

    key = db.scalar(select(AppSettings.mx_api_key).limit(1))
    if not key:
        raise HTTPException(409, "请先配置妙想接口")
    db.rollback()
    with MXClient(api_key=key) as client:
        return breadth_feed.collect(client, datetime.now(SHANGHAI_TZ))


class Lookup(BaseModel):
    model_config = ConfigDict(extra="forbid")
    symbols: list[str] = Field(min_length=1, max_length=40)
    auction: bool = True


@router.post("/market/overview")
def lookup(payload: Lookup):
    if any(not market_feed.VALID.fullmatch(c) for c in payload.symbols):
        raise HTTPException(422, "请使用支持的六位 A 股代码")
    try:
        with market_feed.gateway() as client:
            return market_feed.overview(
                client,
                payload.symbols,
                datetime.now(SHANGHAI_TZ),
                auction=payload.auction,
                indices=True,
            )
    except market_feed.FeedError as exc:
        raise HTTPException(409, str(exc)) from exc


@router.post("/runs/{run_id}/historical")
def historical_bars(
    run_id: int, db: Session = Depends(get_db), source: Literal["gotdx", "mx"] = "mx"
):
    from skills.mx_core.client import MXClient
    from app.services.research.history import history

    record = db.get(ResearchRecord, run_id)
    if not record:
        raise HTTPException(404, "缺少研究快照")
    frozen = SimpleNamespace(payload=record.payload)
    if source == "gotdx":
        db.rollback()
        try:
            with market_feed.gateway() as client:
                return market_feed.history(client, frozen)
        except market_feed.FeedError as exc:
            raise HTTPException(422, str(exc)) from exc
        except (ValueError, TypeError, KeyError, OverflowError) as exc:
            raise HTTPException(
                422, "没有可核验的 gotdx 分钟线，请检查标的、日期和数据覆盖"
            ) from exc
    key = db.scalar(select(AppSettings.mx_api_key).limit(1))
    if not key:
        raise HTTPException(409, "请先配置妙想接口")
    db.rollback()
    try:
        with MXClient(api_key=key) as client:
            result = history(client, frozen)
    except Exception as exc:
        raise HTTPException(
            422, "没有可识别的结构化分钟行情，请检查接口支持范围或导入 CSV"
        ) from exc
    return dict(csv_text=result)
