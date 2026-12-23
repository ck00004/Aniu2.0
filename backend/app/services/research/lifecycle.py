"""Human-reviewed event states. One immutable review per expected revision."""

from datetime import datetime, timezone
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from fastapi import HTTPException
from sqlalchemy.exc import IntegrityError
from app.db.models import EventReview, NewsEvent

MOVES = {
    "发现": ["验证", "证伪", "归档"],
    "验证": ["确认", "证伪", "衰减", "归档"],
    "确认": ["跟踪", "兑现", "衰减", "证伪", "归档"],
    "跟踪": ["兑现", "衰减", "证伪", "归档"],
    "兑现": ["归档"],
    "衰减": ["验证", "跟踪", "证伪", "归档"],
    "证伪": ["归档"],
    "归档": [],
    "旧版本": [],
    "撤回": [],
}


class Judgment(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    revision: int = Field(ge=0)
    stage: str = Field(max_length=8)
    reason: str = Field(min_length=2, max_length=500)
    evidence: list[int] = Field(default_factory=list, max_length=8)


def status(event, reviews, now):
    stage = reviews[-1].stage if reviews else "发现"
    if not event.active:
        stage = "旧版本"
    elif event.kind == "撤回":
        stage = "撤回"
    elif stage not in ("归档", "证伪", "兑现"):
        at = (
            reviews[-1].created_at.replace(tzinfo=timezone.utc).timestamp()
            if reviews
            else event.first_seen
        )
        if now - at > 30 * 86400:
            stage = "归档"
        elif now - at > 3 * 86400:
            stage = "衰减"
    return dict(stage=stage, revision=len(reviews), allowed=MOVES[stage])


def states(db, events, now):
    if not events:
        return {}
    rows = {event.id: [] for event in events}
    for review in db.scalars(
        select(EventReview)
        .where(EventReview.event_id.in_(rows.keys()))
        .order_by(EventReview.revision)
    ):
        rows[review.event_id].append(review)
    refs = {
        ref
        for group in rows.values()
        for r in group
        if r.stage == "确认"
        for ref in r.evidence
    }
    active = (
        set(
            db.scalars(
                select(NewsEvent.id).where(
                    NewsEvent.id.in_(refs),
                    NewsEvent.active.is_(True),
                    NewsEvent.kind != "撤回",
                )
            )
        )
        if refs
        else set()
    )
    result = {}
    for event in events:
        group = rows[event.id]
        state = status(event, group, now)
        if state["stage"] in ("确认", "跟踪"):
            last = next((r for r in reversed(group) if r.stage == "确认"), None)
            if not last or set(last.evidence) - active:
                state.update(stage="验证", allowed=MOVES["验证"])
        result[event.id] = state
    return result


def lifecycle(db, key):
    event = db.get(NewsEvent, key)
    if not event:
        raise HTTPException(404, "事件不存在")
    items = list(
        db.scalars(
            select(EventReview)
            .where(EventReview.event_id == key)
            .order_by(EventReview.revision)
        )
    )
    current = states(db, [event], datetime.now(timezone.utc).timestamp())[key]
    return dict(
        **current,
        history=[
            dict(
                stage=r.stage,
                reason=r.reason,
                evidence=r.evidence,
                at=r.created_at.isoformat() + "Z",
            )
            for r in items
        ],
    )


def transition(db, key, payload):
    current = lifecycle(db, key)
    event = db.get(NewsEvent, key)
    if (
        current["revision"] != payload.revision
        or payload.stage not in current["allowed"]
    ):
        raise HTTPException(409, "状态已变化或该转换不允许，请刷新")
    refs = [db.get(NewsEvent, k) for k in set(payload.evidence)]
    if any(not x or x.id == key or not x.active or x.kind == "撤回" for x in refs):
        raise HTTPException(422, "佐证事件不存在、已更正、撤回或与自身重复")
    if payload.stage == "确认" and not any(
        x.source != event.source and x.fingerprint != event.fingerprint for x in refs
    ):
        raise HTTPException(422, "确认需来自另一路且正文不同的有效佐证，并人工核实")
    db.add(
        EventReview(
            event_id=key,
            revision=payload.revision + 1,
            stage=payload.stage,
            reason=payload.reason,
            evidence=sorted(set(payload.evidence)),
        )
    )
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, "状态版本冲突")
    return lifecycle(db, key)
