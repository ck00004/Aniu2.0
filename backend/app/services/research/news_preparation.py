"""Read-only news preparation ahead of enabled schedule slots.

Only the live scheduler enables this worker. No broker client, trade tools,
production order operations, or new recurring polling independent of slots.
Prepared text stays in-process; costs and failures are durable and counted once.
"""

from __future__ import annotations

import logging
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from threading import Event, Lock, Thread
from time import monotonic
from types import SimpleNamespace

from sqlalchemy import func, select, update
from sqlalchemy.exc import SQLAlchemyError

from app.core.config import get_settings
from app.db.database import session_scope
from app.db.models import (
    AppSettings,
    NewsEvent,
    NewsPreparationRecord,
    StrategySchedule,
)
from app.services.runs.sources import merge_prefetched_contexts
from app.services.service_values import SHANGHAI_TZ, _assume_utc

from .budget import Budget, BudgetExceeded, scope
from .events import digest
from .team import options_for

log = logging.getLogger(__name__)
LEAD_SECONDS = 120
RELEVANT = (
    "llm_base_url",
    "llm_model",
    "llm_thinking_enabled",
    "llm_reasoning_effort",
    "prompt_templates",
    "jin10_api_base_url",
    "cls_api_base_url",
    "jin10_news_limit",
    "cls_news_limit",
)


def profile(settings, options):
    return digest(
        (
            [getattr(settings, k, None) for k in RELEVANT],
            options.models,
            options.incremental,
            options.effort,
            options.max_age,
        )
    )


def configured(settings):
    return [
        key
        for key in ("jin10", "cls")
        if str(getattr(settings, f"{key}_api_base_url", "") or "").strip()
    ]


def slot_key(settings, options, sid, due):
    if sid is None or due is None or due.tzinfo is None:
        raise ValueError("定时资讯缺少可核验的时段")
    return profile(
        settings, options
    ), f"{sid}:{due.astimezone(timezone.utc).isoformat()}:slot"


def missing_meta(settings, state, *, age=None, preparation_id=None):
    sources = configured(settings)
    return dict(
        configured_sources=sources,
        used_sources=[],
        background_snapshot_state=state,
        background_age_seconds=age,
        preparation_id=preparation_id,
        sources={
            key: dict(
                source_key=key,
                source_label=key.upper(),
                ok=False,
                incomplete=True,
                analysis_meta={"status": "background_" + state, "ok": False},
                error={
                    "stale": "本时段资讯已过期，禁止使用旧证据",
                    "pending": "本时段正式批次尚未就绪，未使用其他时段的缓存",
                    "revised": "来源内容已修订，需重新核验",
                    "failed": "本时段预处理失败",
                }.get(state, "本时段来源不完整，不能作为有效证据"),
            )
            for key in sources
        },
    )


def _lane_complete(entry):
    status = (entry.get("analysis_meta") or {}).get("status")
    return (
        entry.get("ok") is True
        and not entry.get("incomplete")
        and not entry.get("has_more")
        and status in {"ok", "cached", "no_items"}
    )


def snapshot_complete(meta, settings):
    entries = (meta or {}).get("sources") or {}
    return all(_lane_complete(entries.get(key) or {}) for key in configured(settings))


def _read_only_subset(context, meta, valid):
    """Rebuild from server-sized sections only. Do not relabel a failed lane."""
    from app.services.runs.news_context import _digest

    parts, blocks, used = [], [], []
    offset = 0
    for block in meta.get("news_blocks", []):
        key, length = block["source"], block["length"]
        text = (context or "")[offset : offset + length]
        offset += length + 2
        if key in valid and text and _digest(text) == block["checksum"]:
            parts.append(text)
            blocks.append(block)
            used.append(key)
    for key, entry in list(meta["sources"].items()):
        if key not in valid:
            if (entry.get("analysis_meta") or {}).get("status") == "background_pending":
                continue
            meta["sources"][key] = dict(
                source_key=key,
                source_label=entry.get("source_label", key),
                ok=False,
                incomplete=True,
                analysis_meta={"status": "background_unavailable"},
                error="本路资讯缺失、不完整或已修订，不得用于交叉确认",
            )
    meta.update(
        used_sources=used, news_blocks=blocks, background_snapshot_state="partial"
    )
    return merge_prefetched_contexts(*parts), meta


class NewsPreparationService:
    def __init__(self):
        self.stop_event = Event()
        self.lock = Lock()
        self.collection = Lock()
        self.warm_thread = None
        self.warm_cancel = None
        self.warm_key = None
        self.partial = {}
        self.slot_started = None
        self.thread = None
        self.cache = None
        # Only completed formal slots can satisfy a scheduled request. The
        # global latest value is retained for revision checks and legacy callers.
        self.slots = {}
        self.samples = {}
        self.warm_samples = {}
        self.history_loaded = False
        self.attempted = {}
        self.recent_seconds = {}
        self.active = False
        self.inflight = None

    def start(self):
        if self.thread and self.thread.is_alive():
            return
        self.stop_event.clear()
        self.active = True
        self.thread = Thread(
            target=self._loop, name="aniu-news-preparation", daemon=True
        )
        self.thread.start()

    def stop(self):
        self.active = False
        self.stop_event.set()
        if self.warm_cancel:
            self.warm_cancel.set()
        if self.warm_thread and self.warm_thread.is_alive():
            self.warm_thread.join(timeout=2)
        if self.thread and self.thread.is_alive():
            self.thread.join(timeout=2)

    @staticmethod
    def _profile_for(db):
        env = get_settings()
        saved = db.scalar(select(AppSettings).limit(1))
        if saved is None:
            return None
        options = options_for(db)
        settings = SimpleNamespace(
            **{
                k: getattr(saved, k, None)
                for k in RELEVANT
                if not k.endswith("_news_limit")
            },
            llm_api_key=saved.llm_api_key,
            timeout_seconds=options.seconds,
            jin10_news_limit=env.jin10_news_limit,
            cls_news_limit=env.cls_news_limit,
            jin10_api_timeout_seconds=env.jin10_api_timeout_seconds,
            cls_api_timeout_seconds=env.cls_api_timeout_seconds,
        )
        settings.jin10_api_base_url = saved.jin10_api_base_url or env.jin10_api_base_url
        settings.cls_api_base_url = saved.cls_api_base_url or env.cls_api_base_url
        if not configured(settings):
            return None
        return settings, options

    def defer_retry(self, db, sid, due, deadline, now):
        """Yield a scheduler tick without reserving the run lock or shifting a slot."""
        if not self.active or self.stop_event.is_set() or now < due:
            return False
        info = self._profile_for(db)
        if not info:
            return False
        settings, options = info
        limit = min(
            due + timedelta(seconds=min(90, options.max_age // 2)),
            deadline - timedelta(seconds=15),
        )
        if (
            now >= limit
            or due.astimezone(SHANGHAI_TZ).date() != now.astimezone(SHANGHAI_TZ).date()
        ):
            return False
        key = slot_key(settings, options, sid, due)
        with self.lock:
            # A completed, failed or partial attempt is final for this slot.
            # Let the ordinary consume() and execution checks enforce freshness.
            if key in self.attempted and key != self.inflight:
                return False
            if self.inflight and key != self.inflight:
                return False
            saved = self.slots.get(key)
        if (
            saved
            and saved[0] == key[0]
            and saved[5] == "ready"
            and 0 <= (now - saved[1]).total_seconds() < options.max_age
        ):
            local = now.astimezone(SHANGHAI_TZ)
            if saved[1].astimezone(
                SHANGHAI_TZ
            ).date() == local.date() and self.current_lanes(saved[4], settings) == set(
                configured(settings)
            ):
                return False
        return True

    def _select_slot(self, now):
        with session_scope() as db:
            info = self._profile_for(db)
            if not info:
                return None
            settings, options = info
            candidates = []
            fingerprint = profile(settings, options)
            # Incremental sources can warm their checkpoint ahead of a slow slot.
            # Always perform a separate near-slot fetch with its own real cutoff.
            # A fast cache hit must not erase evidence of a slow provider.
            recent = self.samples.get(fingerprint, [])
            elapsed = max(
                recent, default=self.recent_seconds.get(fingerprint, LEAD_SECONDS)
            )
            lead = min(
                LEAD_SECONDS, max(5, options.max_age // 3), max(10, int(elapsed) + 5)
            )
            if not self.history_loaded:
                # Timing only. Never restore a previous process's source evidence.
                for row in db.scalars(
                    select(NewsPreparationRecord)
                    .order_by(NewsPreparationRecord.id.desc())
                    .limit(24)
                ):
                    recorded = row.usage or {}
                    if (
                        recorded.get("preparation_stage") == "warm"
                        and recorded.get("profile", fingerprint) == fingerprint
                        and row.status in ("ready", "superseded")
                    ):
                        seconds = recorded.get("preparation_seconds")
                        if isinstance(seconds, (float, int)) and seconds > 0:
                            self.warm_samples.setdefault(fingerprint, []).append(
                                seconds
                            )
                self.history_loaded = True
            slow = max([elapsed] + self.warm_samples.get(fingerprint, [])[:5])
            warm = min(options.seconds, max(LEAD_SECONDS, int(slow) + lead + 15))
            for row in db.scalars(
                select(StrategySchedule).where(StrategySchedule.enabled.is_(True))
            ).all():
                due = _assume_utc(row.next_run_at)
                retry = _assume_utc(row.retry_after_at)
                retry_deadline = _assume_utc(row.retry_deadline_at)
                if (
                    retry
                    and retry_deadline
                    and now < retry_deadline
                    and (due is None or retry < due)
                ):
                    due = retry
                if (
                    not due
                    or due.astimezone(SHANGHAI_TZ).date()
                    != now.astimezone(SHANGHAI_TZ).date()
                ):
                    continue
                delta = (due - now).total_seconds()
                slot_lead = (
                    min(LEAD_SECONDS, max(5, options.max_age // 3))
                    if due == retry
                    else lead
                )
                if -300 <= delta <= slot_lead:
                    candidates.append((due, row.id, "slot"))
                elif options.incremental and slot_lead < delta <= warm and slow >= lead:
                    candidates.append((due, row.id, "warm"))
            for due, sid, stage_name in sorted(
                candidates, key=lambda item: (item[2] == "warm", item[0], item[1])
            ):
                if (
                    stage_name == "warm"
                    and self.warm_thread
                    and self.warm_thread.is_alive()
                ):
                    continue
                key = (fingerprint, f"{sid}:{due.isoformat()}:{stage_name}")
                with self.lock:
                    if key not in self.attempted:
                        return key, settings, options
        return None

    def _loop(self):
        try:
            with session_scope() as db:
                # A previous process may have stopped mid-request; never claim
                # unknown provider usage is zero or replay it as a completed batch.
                db.execute(
                    update(NewsPreparationRecord)
                    .where(NewsPreparationRecord.status == "running")
                    .values(status="interrupted")
                )
        except Exception:
            log.exception("Could not reconcile interrupted news preparation")
        while not self.stop_event.is_set():
            try:
                selected = self._select_slot(datetime.now(timezone.utc))
                if selected:
                    key, settings, options = selected
                    self.dispatch(key, settings, options, datetime.now(SHANGHAI_TZ))
            except Exception:
                log.exception("Background news preparation failed")
            self.stop_event.wait(5)

    def dispatch(self, key, settings, options, at):
        """One speculative worker. The scheduler always remains available for formal work."""
        if key[1].endswith(":warm"):
            if self.warm_thread and self.warm_thread.is_alive():
                return
            self.warm_thread = Thread(
                target=self.prepare,
                args=(key, settings, options, at),
                daemon=True,
                name="aniu-news-warm",
            )
            self.warm_thread.start()
        else:
            self.prepare(key, settings, options, at)

    def _preempt(self):
        if self.warm_cancel is not None:
            self.warm_cancel.set()

    def _start(self, key, at, warm):
        with self.lock:
            if key in self.attempted:
                return None
            cancel = Event()
            if warm:
                formal = (key[0], key[1][:-4] + "slot")
                if self.warm_key or self.inflight or formal in self.attempted:
                    return None
                self.warm_key, self.warm_cancel = key, cancel
            else:
                self._preempt()
                self.inflight = key
                self.slot_started = at
            self.attempted = {
                k: v for k, v in self.attempted.items() if v >= at.timestamp() - 86400
            }
            self.attempted[key] = at.timestamp()
            return cancel

    def prepare(self, key, settings, options, at):
        """Only formal batches share the on-demand reservation. Warm never holds it."""
        warm = key[1].endswith(":warm")
        if not warm and not self.collection.acquire(blocking=False):
            return
        cancel = None
        try:
            cancel = self._start(key, at, warm)
            if cancel is None:
                return
            self._prepare(key, settings, options, at, warm, cancel)
        finally:
            if cancel is not None:
                with self.lock:
                    if warm:
                        self.warm_key = self.warm_cancel = None
                    else:
                        self.inflight = self.slot_started = None
                        self.partial.pop(key, None)
            if not warm:
                self.collection.release()

    def _prepare(self, key, settings, options, at, warm, cancel):
        from app.services.runs.news import assemble_sources, prefetch_analysis_context

        with session_scope() as db:
            row = NewsPreparationRecord(
                started_at=at.astimezone(timezone.utc),
                slot=key[1],
                status="running",
                usage={},
                source_status={},
            )
            db.add(row)
            db.flush()
            pid = row.id
        started = monotonic()
        budget = Budget(options, self.stop_event)
        if warm:
            budget.yield_warm = cancel
        else:
            budget.limit_seconds(options.max_age)
        lanes = {}
        lane_lock = Lock()

        def publish(result):
            if warm:
                return
            # A ready lane can aid research immediately. It can never confer
            # write eligibility while another configured source is outstanding.
            with lane_lock:
                lanes[result[0]] = result
                parts = []
                for name in configured(settings):
                    placeholder = missing_meta(settings, "pending")["sources"][name]
                    parts.append(lanes.get(name, (name, None, placeholder)))
                text, detail = assemble_sources(parts, at)
                with self.lock:
                    self.partial[key] = (
                        key[0],
                        at,
                        pid,
                        text,
                        deepcopy(detail),
                        "partial",
                        round(monotonic() - started, 3),
                    )

        budget.publish_news = publish
        token = scope.set(budget)
        context, meta, state = None, None, "failed"
        try:
            context, meta = prefetch_analysis_context(at, settings=settings, emit=None)
            budget.check()
            state = "ready" if snapshot_complete(meta, settings) else "partial"
        except BudgetExceeded:
            state = "superseded" if cancel.is_set() else "failed"
        except Exception:
            log.warning("Background news preparation %s incomplete", pid, exc_info=True)
        finally:
            scope.reset(token)
        finished = datetime.now(timezone.utc)
        usage = budget.report()
        duration = round(monotonic() - started, 3)
        usage.update(
            preparation_seconds=duration,
            preparation_stage="warm" if warm else "slot",
            profile=key[0],
        )
        if cancel.is_set():
            state = "superseded"
        if state == "failed" and not warm and lanes:
            with self.lock:
                partial = self.partial.get(key)
            if partial:
                context, meta, state = partial[3:6]
        statuses = {
            k: (v.get("analysis_meta") or {}).get("status", "unknown")
            for k, v in ((meta or {}).get("sources") or {}).items()
        }
        with session_scope() as db:
            row = db.get(NewsPreparationRecord, pid)
            row.finished_at, row.status, row.usage, row.source_status = (
                finished,
                state,
                usage,
                statuses,
            )
            db.add(row)
        with self.lock:
            if state == "ready":
                self.recent_seconds = {key[0]: duration}
                if not warm:
                    self.samples = {
                        key[0]: (self.samples.get(key[0], []) + [duration])[-5:]
                    }
            if warm:
                self.warm_samples[key[0]] = (
                    [duration] + self.warm_samples.get(key[0], [])
                )[:5]
                return
            self.cache = (key[0], at, pid, context, deepcopy(meta), state, duration)
            if key[1].endswith(":slot"):
                self.slots[key] = self.cache
                while len(self.slots) > 12:
                    del self.slots[next(iter(self.slots))]

    @staticmethod
    def current_lanes(meta, settings):
        valid = set()
        try:
            with session_scope() as db:
                for key in configured(settings):
                    entry = ((meta or {}).get("sources") or {}).get(key, {})
                    if not _lane_complete(entry):
                        continue
                    count, latest = db.execute(
                        select(func.count(), func.max(NewsEvent.id)).where(
                            NewsEvent.feed == entry["feed_id"],
                            NewsEvent.day == entry["feed_day"],
                            NewsEvent.active.is_(True),
                        )
                    ).one()
                    revision = digest(
                        (
                            entry["feed_id"],
                            entry["feed_day"],
                            entry["feed_profile"],
                            count,
                            latest,
                        )
                    )
                    if revision == entry["feed_revision"]:
                        valid.add(key)
        except (KeyError, TypeError, SQLAlchemyError):
            return set()
        return valid

    def still_current(self, meta, settings):
        if (meta or {}).get("background_snapshot_state") not in (None, "ready"):
            return False
        if self.current_lanes(meta, settings) != set(configured(settings)):
            return False
        with self.lock:
            latest = self.cache
            if (
                latest
                and latest[2] != meta.get("preparation_id")
                and (
                    meta.get("preparation_id")
                    or (
                        meta.get("background_cutoff")
                        and latest[1]
                        >= datetime.fromisoformat(meta["background_cutoff"])
                    )
                )
            ):
                if latest[5] != "ready":
                    return False
                for key in configured(settings):
                    newer = latest[4]["sources"].get(key, {})
                    if (
                        newer.get("feed_revision")
                        != meta["sources"][key]["feed_revision"]
                    ):
                        return False
        return True

    def consume(self, settings, options, now, *, key=None):
        """Never wait for inference. An incomplete batch is read-only."""
        with self.lock:
            saved = (
                (self.slots.get(key) or self.partial.get(key))
                if key is not None
                else self.cache
            )
        if (
            not saved
            or saved[0] != profile(settings, options)
            or (key and key[0] != saved[0])
        ):
            return None, missing_meta(settings, "pending")
        _, at, pid, context, meta, state, duration = saved
        age = (now - at).total_seconds()
        if now.date() != at.date() or not 0 <= age < options.max_age:
            return None, dict(
                missing_meta(settings, "stale", age=age, preparation_id=pid),
                background_cutoff=at.isoformat(),
            )
        if state == "failed" or not meta:
            return None, missing_meta(settings, "failed", age=age, preparation_id=pid)
        valid = self.current_lanes(meta, settings)
        # Any revision invalidates the entire formerly complete batch. A
        # partial fetch, by contrast, may contribute its current read-only lane.
        if state == "ready" and valid != set(configured(settings)):
            return None, missing_meta(settings, "revised", age=age, preparation_id=pid)
        if not valid:
            reason = "revised" if state == "ready" else "unavailable"
            return None, missing_meta(settings, reason, age=age, preparation_id=pid)
        result = deepcopy(meta)
        result.update(
            background_snapshot_state=state,
            background_age_seconds=round(age, 1),
            preparation_id=pid,
            preparation_seconds=duration,
            background_cutoff=at.isoformat(),
        )
        if state != "ready":
            return _read_only_subset(context, result, valid)
        return context, result

    def observation(self, key):
        with self.lock:
            return dict(
                producer=self.inflight == key and key is not None,
                warm_active=self.warm_key is not None,
                lock_busy=self.collection.locked(),
            )

    def wait_slot(self, key, seconds, budget):
        """Only wait for an actual producer, never sleep through a missing slot."""
        end = monotonic() + max(0, seconds)
        while not self.stop_event.is_set():
            budget.check()
            with self.lock:
                if key in self.slots or key in self.partial or self.inflight != key:
                    break
            left = min(end - monotonic(), budget.remaining() - 1)
            if left <= 0:
                break
            self.stop_event.wait(min(0.25, left))

    def manual_or_cached(self, settings, options, now, emit, *, key=None, renew=False):
        from app.services.runs.news import prefetch_analysis_context

        start = monotonic()
        acquired = self.collection.acquire(blocking=False)
        if not acquired:
            if key is None:
                return None, missing_meta(settings, "pending")
            text, meta = self.consume(settings, options, now, key=key)
            return text, dict(
                meta,
                lock_busy=True,
                lock_wait_ms=round((monotonic() - start) * 1000, 2),
            )
        try:
            with self.lock:
                self._preempt()
            if key is not None:
                # Claim a missed slot under the same single-flight lock. A
                # deferred worker may have just finished while we acquired it.
                with self.lock:
                    done = key in self.attempted
                    if not done:
                        self.attempted[key] = now.timestamp()
                if done and not renew:
                    with self.lock:
                        published = key in self.slots or self.inflight == key
                    if published:
                        return self.consume(settings, options, now, key=key)
            context, meta = prefetch_analysis_context(now, settings=settings, emit=emit)
            if not meta:
                return None, missing_meta(settings, "failed")
            state = "ready" if snapshot_complete(meta, settings) else "partial"
            meta.update(
                background_snapshot_state=state,
                background_cutoff=now.isoformat(),
                background_age_seconds=0,
            )
            if state == "partial":
                return _read_only_subset(
                    context, meta, self.current_lanes(meta, settings)
                )
            return context, meta
        finally:
            self.collection.release()


news_preparation = NewsPreparationService()
