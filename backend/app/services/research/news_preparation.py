"""Read-only news preparation ahead of enabled schedule slots.

Only the live scheduler enables this worker. No broker client, trade tools,
production order operations, or new recurring polling independent of slots.
Prepared text stays in-process; costs and failures are durable and counted once.
"""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timedelta, timezone
from threading import Event, Lock, Thread
from types import SimpleNamespace
import logging

from sqlalchemy import select, func, update
from sqlalchemy.exc import SQLAlchemyError

from app.core.config import get_settings
from app.db.database import session_scope
from app.db.models import AppSettings, NewsPreparationRecord, NewsEvent, StrategySchedule
from app.services.service_values import SHANGHAI_TZ, _assume_utc
from .budget import Budget, Options, scope
from .events import digest
from .team import options_for

log = logging.getLogger(__name__)
LEAD_SECONDS = 120
RELEVANT = ("llm_base_url", "llm_model", "llm_thinking_enabled", "llm_reasoning_effort",
            "prompt_templates", "jin10_api_base_url", "cls_api_base_url", "jin10_news_limit", "cls_news_limit")


def profile(settings, options):
    return digest(([getattr(settings,k,None) for k in RELEVANT], options.models, options.incremental))


def configured(settings):
    return [key for key in ("jin10", "cls") if str(getattr(settings, f"{key}_api_base_url", "") or "").strip()]


def missing_meta(settings, state, *, age=None, preparation_id=None):
    sources = configured(settings)
    return dict(configured_sources=sources, used_sources=[], background_snapshot_state=state,
                background_age_seconds=age, preparation_id=preparation_id,
                sources={key: dict(source_key=key, source_label=key.upper(), ok=False, incomplete=True,
                    analysis_meta={"status":"background_"+state,"ok":False},
                    error="后台资讯快照尚未就绪或已过期，不能当作当前有效证据") for key in sources})


def snapshot_complete(meta, settings):
    """Check each configured lane; no-events is valid only on successful fetch."""
    if not isinstance(meta, dict):
        return not configured(settings)
    entries = meta.get("sources") or {}
    for key in configured(settings):
        entry = entries.get(key) or {}
        status = (entry.get("analysis_meta") or {}).get("status")
        if entry.get("ok") is not True or entry.get("incomplete") or entry.get("has_more"):
            return False
        if status not in {"ok", "cached", "no_items"}:
            return False
    return True


class NewsPreparationService:
    def __init__(self):
        self.stop_event = Event()
        self.lock = Lock()
        self.collection = Lock()
        self.thread = None
        self.cache = None
        self.attempted = {}
        self.active = False

    def start(self):
        if self.thread and self.thread.is_alive():
            return
        self.stop_event.clear()
        self.active = True
        self.thread = Thread(target=self._loop, name="aniu-news-preparation", daemon=True)
        self.thread.start()

    def stop(self):
        self.active = False
        self.stop_event.set()
        if self.thread and self.thread.is_alive():
            self.thread.join(timeout=2)

    def _select_slot(self, now):
        env = get_settings()
        with session_scope() as db:
            saved = db.scalar(select(AppSettings).limit(1))
            if saved is None:
                return None
            options = options_for(db)
            settings = SimpleNamespace(**{k:getattr(saved,k,None) for k in RELEVANT if not k.endswith("_news_limit")},
                llm_api_key=saved.llm_api_key, timeout_seconds=options.seconds,
                jin10_news_limit=env.jin10_news_limit, cls_news_limit=env.cls_news_limit,
                jin10_api_timeout_seconds=env.jin10_api_timeout_seconds, cls_api_timeout_seconds=env.cls_api_timeout_seconds)
            settings.jin10_api_base_url = saved.jin10_api_base_url or env.jin10_api_base_url
            settings.cls_api_base_url = saved.cls_api_base_url or env.cls_api_base_url
            if not configured(settings):
                return None
            candidates = []
            for row in db.scalars(select(StrategySchedule).where(StrategySchedule.enabled.is_(True))).all():
                due = _assume_utc(row.next_run_at)
                retry = _assume_utc(row.retry_after_at)
                retry_deadline = _assume_utc(row.retry_deadline_at)
                if retry and retry_deadline and now < retry_deadline and (due is None or retry < due):
                    due = retry
                if due and due.astimezone(SHANGHAI_TZ).date() == now.astimezone(SHANGHAI_TZ).date() and -300 <= (due-now).total_seconds() <= LEAD_SECONDS:
                    candidates.append((due, row.id))
            for due, sid in sorted(candidates):
                key = (profile(settings, options), f"{sid}:{due.isoformat()}")
                if key not in self.attempted:
                    return key, settings, options
        return None

    def _loop(self):
        try:
            with session_scope() as db:
                # A previous process may have stopped mid-request; never claim
                # unknown provider usage is zero or replay it as a completed batch.
                db.execute(update(NewsPreparationRecord).where(NewsPreparationRecord.status == "running").values(status="interrupted"))
        except Exception:
            log.exception("Could not reconcile interrupted news preparation")
        while not self.stop_event.is_set():
            try:
                selected = self._select_slot(datetime.now(timezone.utc))
                if selected:
                    key, settings, options = selected
                    self.prepare(key, settings, options, datetime.now(SHANGHAI_TZ))
            except Exception:
                log.exception("Background news preparation failed")
            self.stop_event.wait(5)

    def prepare(self, key, settings, options, at):
        """No communication with brokerage. One independently budgeted source batch."""
        from app.services.runs.news import prefetch_analysis_context
        if not self.collection.acquire(blocking=False):
            return
        try:
            if key in self.attempted:
                return
            # Keep bounded in-process slot deduplication. DB records persist cost.
            cutoff = at.timestamp() - 86400
            self.attempted = {item:stamp for item,stamp in self.attempted.items() if stamp >= cutoff}
            self.attempted[key] = at.timestamp()
            with session_scope() as db:
                row = NewsPreparationRecord(started_at=at.astimezone(timezone.utc),slot=key[1],status="running",usage={},source_status={})
                db.add(row); db.flush(); pid=row.id
            budget = Budget(options, self.stop_event)
            token = scope.set(budget)
            context, meta, state = None, None, "failed"
            try:
                context, meta = prefetch_analysis_context(at, settings=settings, emit=None)
                budget.check()
                state = "ready" if snapshot_complete(meta, settings) else "partial"
            except Exception:
                log.warning("Background news preparation %s incomplete", pid, exc_info=True)
            finally:
                scope.reset(token)
            finished = datetime.now(timezone.utc)
            usage = budget.report()
            statuses = {k:(v.get("analysis_meta") or {}).get("status", "unknown") for k,v in ((meta or {}).get("sources") or {}).items()}
            with session_scope() as db:
                row = db.get(NewsPreparationRecord,pid)
                row.finished_at, row.status, row.usage, row.source_status = finished,state,usage,statuses
                db.add(row)
            # Do not replace a still-valid complete snapshot with a failed one.
            if state == "ready" and meta is not None:
                with self.lock:
                    self.cache = (key[0], at, pid, context, deepcopy(meta))
        finally:
            self.collection.release()

    @staticmethod
    def still_current(meta, settings):
        """A corrected/withdrawn event invalidates prior prepared text at once."""
        try:
            with session_scope() as db:
                for key in configured(settings):
                    entry = meta["sources"][key]
                    count, latest = db.execute(select(func.count(), func.max(NewsEvent.id)).where(
                        NewsEvent.feed == entry["feed_id"], NewsEvent.day == entry["feed_day"], NewsEvent.active.is_(True)
                    )).one()
                    revision = digest((entry["feed_id"], entry["feed_day"], entry["feed_profile"], count, latest))
                    if revision != entry["feed_revision"]:
                        return False
            return True
        except (KeyError, TypeError, SQLAlchemyError):
            return False

    def consume(self, settings, options, now):
        """No wait on background model or network; never relabel stale as live."""
        with self.lock:
            saved = self.cache
        if not saved or saved[0] != profile(settings, options):
            return None, missing_meta(settings,"pending")
        _, at, pid, context, meta = saved
        age = (now-at).total_seconds()
        if now.date() != at.date() or age < 0 or age > options.max_age:
            return None, missing_meta(settings,"stale",age=age,preparation_id=pid)
        if not self.still_current(meta,settings):
            return None, missing_meta(settings,"revised",age=age,preparation_id=pid)
        result = deepcopy(meta)
        result.update(background_snapshot_state="ready",background_age_seconds=round(age,1),preparation_id=pid,
                      background_cutoff=at.isoformat())
        return context,result

    def manual_or_cached(self, settings, options, now, emit):
        from app.services.runs.news import prefetch_analysis_context
        if not self.collection.acquire(blocking=False):
            return self.consume(settings,options,now)
        try:
            return prefetch_analysis_context(now,settings=settings,emit=emit)
        finally:
            self.collection.release()


news_preparation = NewsPreparationService()
