"""Failure snapshots never become executable decisions."""

from sqlalchemy import select

from app.db.models import (
    ResearchRecord,
    SelfSelectIntent,
    StrategyRun,
    StrategyRunAction,
    TradeIntent,
)
from app.services.run_payload_service import run_payload_service
from app.services.runs.details import count_run_api_calls


def slot_identity(db, schedule_id, due, deadline, retry):
    if deadline is None:
        return None
    key = deadline.isoformat()
    if retry:
        previous = db.execute(
            select(ResearchRecord.run_id, ResearchRecord.payload["slot"])
            .join(StrategyRun, StrategyRun.id == ResearchRecord.run_id)
            .where(
                StrategyRun.schedule_id == schedule_id,
                StrategyRun.trigger_source == "schedule",
                StrategyRun.status == "failed",
            )
            .order_by(StrategyRun.id.desc())
            .limit(1)
        ).first()
        if (
            previous
            and isinstance(previous[1], dict)
            and previous[1].get("deadline") == key
        ):
            return {**previous[1], "prior_run": previous[0], "retry": retry}
    return dict(
        schedule_id=schedule_id,
        original_due=due.isoformat() if due else None,
        deadline=key,
        retry=retry,
    )


def facts(db, run_id):
    """Only facts at the time of failure. A missing row never proves non-submission."""
    return {
        "actions": [
            dict(id=r.id, action=r.action_type, status=r.status)
            for r in db.scalars(
                select(StrategyRunAction).where(StrategyRunAction.run_id == run_id)
            )
        ],
        "trade_intents": [
            dict(
                id=r.id,
                symbol=r.symbol,
                side=r.side,
                status=r.status,
                quantity=r.quantity,
            )
            for r in db.scalars(select(TradeIntent).where(TradeIntent.run_id == run_id))
        ],
        "self_select_intents": [
            dict(id=r.id, symbol=r.symbol, operation=r.operation, status=r.status)
            for r in db.scalars(
                select(SelfSelectIntent).where(SelfSelectIntent.run_id == run_id)
            )
        ],
    }


def archive(run_id, team):
    if team is None:
        return None
    stage = team.budget.report()["stages"].get("strategy")
    calls = team.budget.context.audit
    if not calls and not stage:
        return None
    payload = {"tool_calls": calls, "failed_strategy_usage": stage, "audit_only": True}
    cold = run_payload_service.store_run_payloads_isolated(
        run_id=run_id, payloads={"skill": payload}
    )
    return payload, cold


def apply(run, snapshot):
    if not snapshot:
        return
    payload, cold = snapshot
    if not cold:
        run.skill_payloads = payload
    run.payload_storage = "cold" if cold else "hot_fallback"
    run.metrics_status = "partial"
    from types import SimpleNamespace

    run.api_call_count = count_run_api_calls(
        SimpleNamespace(skill_payloads=payload, decision_payload=None)
    )
    usage = payload.get("failed_strategy_usage") or {}
    run.input_tokens = usage.get("input_tokens")
    run.output_tokens = usage.get("output_tokens")
    run.total_tokens = usage.get("tokens")
