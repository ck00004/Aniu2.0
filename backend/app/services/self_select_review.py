"""Bounded independent checks and evidence-only reconciliation of watchlist writes."""

import logging
import re
from datetime import UTC, datetime, timedelta

from sqlalchemy import select, text

from app.db.database import session_scope
from app.db.models import SelfSelectIntent as Intent
from app.services import mx_usage
from app.services.mx_usage import local_time
from app.services.service_values import _assume_utc

logger = logging.getLogger(__name__)
DELAYS = (1, 5, 15, 60)
MAX_AGE = timedelta(hours=24)
PENDING = ("submitted", "unknown")


def deadline(row):
    return _assume_utc(row.request_time) + MAX_AGE


def automatic_at(row, now, *, reschedule=False):
    if (
        row.status not in PENDING
        or not 0 <= row.auto_checks < len(DELAYS)
        or now >= deadline(row)
    ):
        return None
    due = None if reschedule else _assume_utc(row.next_check_at)
    if due is None:
        base = _assume_utc(row.last_check_at or row.request_time)
        due = base + timedelta(minutes=DELAYS[row.auto_checks])
    return due if due < deadline(row) else None


def _open():
    return select(Intent).where(Intent.status.in_(PENDING)).order_by(Intent.id)


def due(db, now):
    return [
        row
        for row in db.scalars(_open())
        if (at := automatic_at(row, now)) and at <= now
    ]


def _revision(row):
    return (
        row.symbol,
        row.operation,
        row.status,
        local_time(row.request_time),
        local_time(row.updated_at),
        row.auto_checks,
    )


def capture(db):
    return {row.id: _revision(row) for row in db.scalars(_open())}


def reserve(now):
    """Claim a whole batch before I/O. A crash consumes one attempt, never replays it."""
    with session_scope() as db:
        db.execute(text("BEGIN IMMEDIATE"))
        rows = due(db, now)
        if not rows or mx_usage.paused(db, mx_usage.WATCH, now):
            return {}
        for row in rows:
            row.last_check_at = row.updated_at = now
            row.auto_checks += 1
            row.next_check_at = automatic_at(row, now, reschedule=True)
        db.flush()
        return capture(db)


def _complete(payload, parsed):
    # Use the strict parser's rows only. Reject truncated pages even if all visible
    # rows have identities. Partial previews may accompany a genuine allResults.
    if parsed is None or not isinstance(payload, dict):
        return False
    data = payload.get("data")
    if not isinstance(data, dict):
        return False
    if str(payload.get("status", 0)) != "0" or payload.get("success") is False:
        return False
    full = data.get("allResults")
    if "partialResults" in data and not full:
        return False
    items = parsed[2]
    containers = [payload, data]
    if isinstance(full, dict):
        containers.extend((full, full.get("result")))
    counted = False
    for container in containers:
        if not isinstance(container, dict):
            return False
        if any(
            container.get(k) not in (None, False, 0, "0", "false")
            for k in ("hasMore", "hasNext", "hasNextPage", "truncated", "isPartial")
        ):
            return False
        for k in (
            "securityCount",
            "total",
            "totalRecordCount",
            "totalNum",
            "totalCount",
        ):
            if k in container:
                if str(container[k]).strip() != str(len(items)):
                    return False
                counted = True
    if not counted and not full:
        return False
    codes = [item["code"] for item in items if item["code"]]
    return len(codes) == len(set(codes)) and all(
        re.fullmatch(r"[0-9]{6}", code) for code in codes
    )


def _achieved(row, items):
    key = "code" if row.symbol.isdigit() else "name"
    values = [item[key].strip().upper() for item in items]
    target = row.symbol.strip().upper()
    if not target or (key == "code" and not re.fullmatch(r"[0-9]{6}", target)):
        return False
    if row.operation == "ADD":
        return values.count(target) == 1
    # An absent name cannot be proved by rows that only carry codes (or vice versa).
    return row.operation == "REMOVE" and all(values) and target not in values


def apply_snapshot(candidates, payload, parsed, now, *, actor=None):
    if not _complete(payload, parsed):
        return None
    confirmed = []
    if not candidates:
        return confirmed
    with session_scope() as db:
        db.execute(text("BEGIN IMMEDIATE"))
        for row in db.scalars(_open()):
            if candidates.get(row.id) != _revision(row) or not _achieved(
                row, parsed[2]
            ):
                continue
            if actor:
                row.review = audit(
                    row, now, actor, "verified", "人工查询完整清单，已核实目标状态"
                )
            row.status = "verified"
            row.updated_at = row.verified_at = now
            row.next_check_at = None
            row.note = "完整自选清单确认目标状态已达成"
            confirmed.append(row.id)
    return confirmed


def ordinary_read(client, parse):
    """Observe the normal model call, with no additional remote read or stale reuse."""
    from skills.mx_core.execution import _SELF_SELECT_OP_LOCK

    candidates = {}
    # A submitted write may still be inside its own post-write verification.
    # Never race that verifier, nor hold the operation lock across this HTTP call.
    if _SELF_SELECT_OP_LOCK.acquire(blocking=False):
        try:
            with session_scope() as db:
                candidates = capture(db)
        except Exception:
            logger.warning(
                "Watchlist read: could not capture intent versions", exc_info=True
            )
        finally:
            _SELF_SELECT_OP_LOCK.release()
    payload = client.get_self_selects()
    parsed = parse(payload, strict_total=True)
    if candidates and _SELF_SELECT_OP_LOCK.acquire(blocking=False):
        try:
            apply_snapshot(candidates, payload, parsed, datetime.now(UTC))
        except Exception:
            logger.warning(
                "Watchlist read: could not reconcile snapshot", exc_info=True
            )
        finally:
            _SELF_SELECT_OP_LOCK.release()
    return payload, parsed


def check_once(client, candidates, *, actor=None):
    from skills.mx_core.execution import mx_execution_service

    payload = client.get_self_selects()
    parsed = mx_execution_service._parse_state(payload, strict_total=True)
    return apply_snapshot(candidates, payload, parsed, datetime.now(UTC), actor=actor)


def idle_check(client, now):
    from skills.mx_core.execution import _SELF_SELECT_OP_LOCK

    if not _SELF_SELECT_OP_LOCK.acquire(blocking=False):
        return None
    try:
        candidates = reserve(now)
        if not candidates:
            return None
        with mx_usage.calling("idle_watch"):
            try:
                return len(check_once(client, candidates) or ())
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "Independent watchlist check failed (%s)", type(exc).__name__
                )
                return 0
    finally:
        _SELF_SELECT_OP_LOCK.release()


def audit(row, now, actor, outcome, evidence):
    return {
        "user": actor,
        "at": local_time(now),
        "outcome": outcome,
        "previous": row.status,
        "evidence": evidence,
    }


def describe(row, now):
    due_at = automatic_at(row, now)
    return {
        "id": row.id,
        "symbol": row.symbol,
        "operation": row.operation,
        "status": row.status,
        "run_id": row.run_id,
        "request_time": local_time(row.request_time),
        "updated_at": local_time(row.updated_at),
        "auto_checks": row.auto_checks,
        "last_check_at": local_time(row.last_check_at),
        "next_check_at": local_time(due_at),
        "manual": row.status in PENDING and due_at is None,
        "review": row.review,
    }


def overview(db, now):
    history = (
        select(Intent)
        .where(Intent.review.is_not(None))
        .order_by(Intent.updated_at.desc(), Intent.id.desc())
        .limit(50)
    )
    return {
        **mx_usage.usage(db, now),
        "max_checks": len(DELAYS),
        "pending": [describe(r, now) for r in db.scalars(_open())],
        "history": [describe(r, now) for r in db.scalars(history) if r.review],
    }
