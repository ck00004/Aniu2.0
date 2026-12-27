"""Authenticated watchlist review. Neither action sends a write to MX."""

from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, StrictBool
from sqlalchemy import select, text

from app.core.auth import get_current_user
from app.db.database import session_scope
from app.db.models import AppSettings, SelfSelectIntent
from app.services import mx_usage
from app.services import self_select_review as review
from app.services.aniu_service import aniu_service
from app.services.mx_service import MXClient
from skills.mx_core.execution import _SELF_SELECT_OP_LOCK

router = APIRouter(prefix="/mx")


class Version(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    symbol: str
    operation: Literal["ADD", "REMOVE"]
    updated_at: str


class Disposition(Version):
    outcome: Literal["verified", "failed"]
    evidence: str = Field(min_length=6, max_length=500)
    confirmed: StrictBool


@contextmanager
def _exclusive():
    busy = HTTPException(409, "有任务或自选操作正在执行，请稍后再核对。")
    if not aniu_service._run_lock.acquire(blocking=False):
        raise busy
    try:
        if not _SELF_SELECT_OP_LOCK.acquire(blocking=False):
            raise busy
        try:
            yield
        finally:
            _SELF_SELECT_OP_LOCK.release()
    finally:
        aniu_service._run_lock.release()


def _target(db, intent_id, body, now):
    row = db.get(SelfSelectIntent, intent_id)
    if (
        row is None
        or row.status not in review.PENDING
        or row.symbol != body.symbol
        or row.operation != body.operation
        or mx_usage.local_time(row.updated_at) != body.updated_at
        or review.automatic_at(row, now) is not None
    ):
        raise HTTPException(409, "该意图已变化或尚未转入人工复核，请刷新。")
    return row


@router.get("/usage", dependencies=[Depends(get_current_user)])
def usage():
    with session_scope() as db:
        return review.overview(db, datetime.now(UTC))


@router.post("/watch/{intent_id}/check")
def check(intent_id: int, body: Version, user: str = Depends(get_current_user)):
    with _exclusive():
        with session_scope() as db:
            now = datetime.now(UTC)
            row = _target(db, intent_id, body, now)
            if mx_usage.paused(db, mx_usage.WATCH, now):
                raise HTTPException(429, "自选股额度已耗尽，上海时间次日零点恢复。")
            key = db.scalar(select(AppSettings.mx_api_key).limit(1))
            if not key:
                raise HTTPException(409, "尚未配置妙想密钥。")
            candidates = {intent_id: review.capture(db)[intent_id]}
            run_id = row.run_id
        with mx_usage.calling("manual_review", run_id=run_id):
            try:
                with MXClient(api_key=key) as client:
                    ids = review.check_once(client, candidates, actor=user)
            except Exception as exc:
                raise HTTPException(
                    502, "查询失败，未解除阻塞，请核对额度和接口状态。"
                ) from exc
        if ids is None:
            raise HTTPException(502, "自选清单不完整，未解除阻塞。")
        return {"verified": intent_id in ids}


@router.post("/watch/{intent_id}/resolve")
def resolve(intent_id: int, body: Disposition, user: str = Depends(get_current_user)):
    if not body.confirmed:
        raise HTTPException(422, "请先在妙想独立核实并确认结果。")
    with _exclusive(), session_scope() as db:
        db.execute(text("BEGIN IMMEDIATE"))
        now = datetime.now(UTC)
        row = _target(db, intent_id, body, now)
        row.review = review.audit(row, now, user, body.outcome, body.evidence)
        row.status = body.outcome
        row.next_check_at = None
        row.updated_at = now
        if row.status == "verified":
            row.verified_at = now
        return review.describe(row, now)
