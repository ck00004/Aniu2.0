"""Independent feed watermarks and immutable news versions, using Shanghai days."""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime
from functools import wraps
from threading import RLock

from sqlalchemy import func, select, update

from app.db.database import session_scope
from app.db.models import NewsCheckpoint, NewsEvent

from .lifecycle import states

# Only serialize SQLite publication. Network and model calls hold no lock.
_feed_locks = {"jin10": RLock(), "cls": RLock()}
_other_lock = RLock()


def serialized(method):
    @wraps(method)
    def guarded(self, *args, **kwargs):
        with _feed_locks.get(self.source, _other_lock):
            return method(self, *args, **kwargs)

    return guarded


OVERLAP = 600
SWEEP = 3600


def digest(value):
    return hashlib.sha256(str(value).encode()).hexdigest()


def kind(text):
    for label, words in (
        ("澄清", ("辟谣", "澄清", "不属实", "更正")),
        ("待核实", ("据传", "传闻", "知情人士", "市场消息")),
        ("公告", ("公告", "披露", "财报")),
        ("政策", ("政策", "国务院", "证监会", "发改委", "央行")),
    ):
        if any(w in text for w in words):
            return label
    return "快讯"


def feed_key(source, url):
    return source + "-" + digest(str(url).strip().rstrip("/"))[:24]


def evidence(row):
    return dict(
        id=row.id,
        source=row.source,
        time=row.published,
        title=(row.title or row.content)[:120],
        kind=row.kind,
        version=row.version,
        important=row.important,
    )


class Feed:
    def __init__(
        self, source: str, url: str, now: datetime, settings, incremental=True
    ):
        self.source = source
        self.feed = feed_key(source, url)
        self.day = now.date().isoformat()
        self.cutoff = int(now.timestamp())
        self.profile = digest(
            json.dumps(
                [
                    getattr(settings, k, None)
                    for k in (
                        "llm_model",
                        "llm_thinking_enabled",
                        "llm_reasoning_effort",
                        "prompt_templates",
                    )
                ],
                sort_keys=True,
                default=str,
            )
        )
        self.start = None
        self.previous = ""
        self.full = True
        self.last_sweep = self.cutoff
        self.ids = []
        with session_scope() as db:
            cursor = db.get(NewsCheckpoint, self.feed)
            if cursor and incremental and cursor.profile == self.profile:
                last = datetime.fromtimestamp(cursor.cutoff, tz=now.tzinfo)
                if last.date() == now.date() and cursor.cutoff <= self.cutoff:
                    self.previous = cursor.summary
                    self.full = False
                    if self.cutoff - cursor.last_sweep < SWEEP:
                        midnight = now.replace(
                            hour=0, minute=0, second=0, microsecond=0
                        )
                        self.start = datetime.fromtimestamp(
                            max(midnight.timestamp(), cursor.cutoff - OVERLAP),
                            tz=now.tzinfo,
                        )
                        self.last_sweep = cursor.last_sweep

    @serialized
    def ingest(self, items, meta):
        from .budget import scope

        if (budget := scope.get()) is not None:
            budget.check()
        match = (
            NewsEvent.feed == self.feed,
            NewsEvent.day == self.day,
            NewsEvent.active.is_(True),
        )
        added = corrections = 0
        incoming = {}
        for item in items:
            title, text = (str(item.get(k) or "").strip() for k in ("title", "content"))
            if not title and not text:
                continue
            fingerprint = digest(re.sub(r"\s+", "", text or title))
            published = str(item.get("time") or "--")[:32]
            key = str(item.get("source_id") or digest((published, title, text)))[:128]
            if key not in incoming or item.get("withdrawn") == "true":
                incoming[key] = (
                    item,
                    title[:1000],
                    text[:4000],
                    fingerprint,
                    published,
                )
        with session_scope() as db:
            cursor = db.get(NewsCheckpoint, self.feed)
            if cursor and cursor.cutoff > self.cutoff:
                raise ValueError("新批次已发布，旧采集结果不可回写")
            keys = list(incoming)
            active = {}
            for offset in range(0, len(keys), 500):
                rows = db.scalars(
                    select(NewsEvent).where(
                        *match, NewsEvent.external_id.in_(keys[offset : offset + 500])
                    )
                )
                active.update((row.external_id, row) for row in rows)
            for key, (item, title, text, fingerprint, published) in incoming.items():
                old = active.get(key)
                withdrawn = item.get("withdrawn") == "true"
                if withdrawn:
                    if not old or old.kind == "撤回":
                        continue
                    fingerprint = digest((self.feed, key, "withdrawn"))
                    title += f"（原证据 E{old.id}）"
                elif old and old.kind == "撤回":
                    # Overlap pages can still contain a stale copy of a withdrawn item.
                    continue
                important = str(item.get("important")).lower() == "true"
                if old and (old.content, old.title, old.important) == (
                    text,
                    title,
                    important,
                ):
                    continue
                if old:
                    old.active = False
                    corrections += 1
                    self.full = True
                added += 1
                db.add(
                    NewsEvent(
                        feed=self.feed,
                        day=self.day,
                        source=self.source,
                        external_id=key,
                        fingerprint=fingerprint,
                        title=title[:1000],
                        content=text[:4000],
                        important=important,
                        version=old.version + 1 if old else 1,
                        published=published,
                        first_seen=self.cutoff,
                        kind="撤回" if withdrawn else kind(title + text),
                    )
                )
            db.flush()
            if self.full or db.scalar(
                select(NewsEvent.id)
                .where(*match, NewsEvent.version > 1, NewsEvent.analyzed.is_(False))
                .limit(1)
            ):
                self.previous = ""
                self.full = True
            stmt = select(NewsEvent).where(*match)
            if not self.full:
                stmt = stmt.where(NewsEvent.analyzed.is_(False))
            rows = db.scalars(
                stmt.order_by(NewsEvent.published.desc(), NewsEvent.id.desc())
            ).all()
            self.ids = [row.id for row in rows]
            # Every addition, correction or withdrawal creates a new immutable row.
            total, latest = db.execute(
                select(func.count(), func.max(NewsEvent.id)).where(*match)
            ).one()
            self.revision = digest((self.feed, self.day, self.profile, total, latest))
            recent = db.scalars(
                select(NewsEvent)
                .where(*match)
                .order_by(
                    NewsEvent.important.desc(),
                    NewsEvent.published.desc(),
                    NewsEvent.id.desc(),
                )
                .limit(12)
            ).all()
            reviews = states(db, recent, self.cutoff)
            inactive = (
                NewsEvent.feed == self.feed,
                NewsEvent.day == self.day,
                NewsEvent.active.is_(False),
            )
            invalidated = list(
                db.scalars(
                    select(NewsEvent.id)
                    .where(*inactive)
                    .order_by(NewsEvent.id.desc())
                    .limit(200)
                )
            )
            invalidated_total = int(
                db.scalar(select(func.count()).where(*inactive)) or 0
            )
            meta.update(
                invalidated_ids=invalidated,
                invalidated_total=invalidated_total,
                feed_revision=self.revision,
                last_event_id=latest,
                feed_id=self.feed,
                feed_profile=self.profile,
                feed_day=self.day,
                new_count=added - corrections,
                revised_count=corrections,
                analyzed_count=len(rows),
                item_count=total,
                cached_count=total - len(rows),
                cutoff=self.cutoff,
                events=[
                    dict(evidence(r), stage=reviews[r.id]["stage"]) for r in recent
                ],
                analysis_ids=self.ids[:200],
                incremental=self.start is not None,
            )
            return [
                dict(
                    title=f"[E{r.id}] {r.title or r.content[:90]}",
                    time=r.published,
                    important=str(r.important).lower(),
                    content=r.content,
                    source_id=r.external_id,
                )
                for r in rows
            ]

    @serialized
    def checkpoint(self, summary, complete):
        # No progress on incomplete pages or failed analysis. Pending versions are retried.
        if not complete:
            return
        with session_scope() as db:
            current = db.get(NewsCheckpoint, self.feed)
            if current and current.cutoff > self.cutoff:
                return
            from .budget import scope

            if (budget := scope.get()) is not None:
                budget.check()
            # A warm analysis finishing after the official fetch cannot commit
            # an old version or mark the replacement events as analysed.
            if hasattr(self, "revision"):
                count, latest = db.execute(
                    select(func.count(), func.max(NewsEvent.id)).where(
                        NewsEvent.feed == self.feed,
                        NewsEvent.day == self.day,
                        NewsEvent.active.is_(True),
                    )
                ).one()
                if (
                    digest((self.feed, self.day, self.profile, count, latest))
                    != self.revision
                ):
                    return
            for offset in range(0, len(self.ids), 500):
                db.execute(
                    update(NewsEvent)
                    .where(NewsEvent.id.in_(self.ids[offset : offset + 500]))
                    .values(analyzed=True)
                )
            db.merge(
                NewsCheckpoint(
                    feed=self.feed,
                    cutoff=self.cutoff,
                    last_sweep=self.last_sweep,
                    profile=self.profile,
                    summary=summary[-6000:],
                )
            )
