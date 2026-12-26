"""长期交易记忆服务（移植自原版 Aniu business/memories + memory_repo）。

检索为 SQL contains 关键词匹配（无向量），写入带乐观锁版本控制，
每次读写同步落 activity 审计。
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from typing import Any

from sqlalchemy import and_, or_, select, update
from sqlalchemy import func as sa_func

from app.db.database import session_scope
from app.db.models import MemoryActivity, MemoryItem, ResearchRecord, StrategyRun
from app.services.memory_policy import (
    MEMORY_POLICY,
    Inventory,
    compact,
    fingerprint,
    local,
    references,
    repeated,
    source_day,
    violation,
)

_MAX_KEYWORDS = 8
_DEFAULT_LIMIT = 5
_MAX_LIMIT = 10


class MemoryVersionConflict(RuntimeError):
    """乐观锁版本冲突：记忆已被其他调用方修改。"""


def _now_utc() -> datetime:
    return datetime.now(UTC)


def _normalize_keywords(keywords: Any, maximum=_MAX_KEYWORDS) -> list[str]:
    if isinstance(keywords, str):
        parts = [keywords]
    elif isinstance(keywords, list):
        parts = keywords
    else:
        parts = []
    normalized: list[str] = []
    seen: set[str] = set()
    for part in parts:
        text = str(part or "").strip()
        if not text or text.lower() in seen:
            continue
        seen.add(text.lower())
        normalized.append(text)
        if len(normalized) >= maximum:
            break
    return normalized


def _trust_level(item):
    value = getattr(item, "trust_level", None)
    return value if value in {"L2", "L3", "L4"} else "L3"


def _review(level, evidence):
    level = level or "L3"
    evidence = str(evidence or "").strip() or None
    if level not in {"L2", "L3", "L4"}:
        raise ValueError(
            "记忆等级仅允许 L2/L3/L4；L0/L1 来自风控和用户配置，不是记忆条目。"
        )
    if level in {"L2", "L4"} and not evidence:
        raise ValueError("人工复核或标记失效必须填写独立证据或反例。")
    if evidence and len(evidence) > 1000:
        raise ValueError("复核依据过长（上限 1000 字符）。")
    return level, evidence if level != "L3" else None


def _item_to_dict(item: MemoryItem) -> dict[str, Any]:
    return {
        "id": item.id,
        "content": item.content,
        "reason": item.reason,
        "trust_level": _trust_level(item),
        "review_evidence": getattr(item, "review_evidence", None),
        "version": int(item.version or 1),
        "created_at": item.created_at.isoformat() if item.created_at else None,
        "updated_at": item.updated_at.isoformat() if item.updated_at else None,
    }


def _log_activity(
    db: Any,
    *,
    action: str,
    keywords: list[str] | None = None,
    result_count: int | None = None,
    memory_id: int | None = None,
) -> None:
    db.add(
        MemoryActivity(
            action=action,
            keywords=keywords or None,
            result_count=result_count,
            memory_id=memory_id,
        )
    )


def _projection(row, inventory, purpose):
    info = inventory.metadata(row.id)
    if purpose == "decision":
        # Only the bounded projection reaches a live model. Never echo raw reason/review text.
        return {
            "id": row.id,
            "version": row.version,
            "trust_level": _trust_level(row),
            "content": info["excerpt"] or compact(row.content, row.reason),
            "excerpt_only": bool(info["excerpt"]),
            "digest": fingerprint(row),
            "updated_at": row.updated_at.isoformat(),
            "category": info["category"],
            "support_days": len(info["support_days"]),
            "counter_days": len(info["counter_days"]),
        }
    if purpose == "dream":
        # An observation can be inspected for duplication, never validated by a dream.
        blocked = any(b != "上海当日观察期" for b in info["blocks"])
        return {
            "id": row.id,
            "version": row.version,
            "trust_level": _trust_level(row),
            "category": info["category"],
            "blocks": info["blocks"],
            "content": "（已隔离）"
            if blocked or info["category"] == "execution"
            else compact(row.content, row.reason),
        }
    return dict(_item_to_dict(row), **info)


def _lock_version(db, mid, version):
    # Take the SQLite writer slot before reading evidence, with a real version check.
    result = db.execute(
        update(MemoryItem)
        .where(
            MemoryItem.id == mid,
            MemoryItem.version == version,
            MemoryItem.deleted_at.is_(None),
        )
        .values(version=MemoryItem.version)
        .execution_options(synchronize_session=False)
    )
    if result.rowcount != 1:
        raise MemoryVersionConflict(f"记忆 {mid} 版本冲突，请刷新后重试。")


class MemoryService:
    # ------------------------------------------------------------------
    # Agent 工具路径
    # ------------------------------------------------------------------

    def search_for_agent(
        self,
        *,
        keywords: Any,
        match_mode: str = "any",
        limit: int = _DEFAULT_LIMIT,
        purpose: str = "inspect",
    ) -> dict[str, Any]:
        """按关键词检索记忆并记录读取活动（Agent 的 memory_read 工具）。"""
        if purpose not in {"inspect", "decision", "dream"}:
            raise ValueError("未知记忆用途")
        normalized = _normalize_keywords(
            keywords, 14 if purpose == "decision" else _MAX_KEYWORDS
        )
        if not normalized:
            return {
                "ok": True,
                "items": [],
                "result_count": 0,
                "keywords": [],
                "memory_policy": MEMORY_POLICY,
            }

        mode = "all" if str(match_mode or "").strip().lower() == "all" else "any"
        normalized_limit = max(
            1,
            min(
                int(limit or _DEFAULT_LIMIT),
                40 if purpose == "decision" else _MAX_LIMIT,
            ),
        )

        with session_scope() as db:
            # 关键词过滤下推到 SQL 全库匹配：旧实现只取最近更新的 50 条
            # 再在内存里匹配，记忆增长后较早的有效经验永远检索不到。
            # contains → LIKE '%kw%'（autoescape 处理 % _ 通配符；
            # SQLite LIKE 对 ASCII 默认不区分大小写，与旧实现一致）。
            conditions = [
                or_(
                    MemoryItem.content.contains(keyword, autoescape=True),
                    MemoryItem.reason.contains(keyword, autoescape=True),
                )
                for keyword in normalized
            ]
            combined = and_(*conditions) if mode == "all" else or_(*conditions)
            stmt = (
                select(MemoryItem.id)
                .where(MemoryItem.deleted_at.is_(None))
                .where(MemoryItem.trust_level != "L4")
                .where(combined)
                .order_by(MemoryItem.updated_at.desc(), MemoryItem.id.desc())
            )
            inventory = Inventory(db, _now_utc())
            matched = []
            for mid in db.scalars(stmt):
                if mid not in inventory.rows or (
                    purpose == "decision" and not inventory.eligible(mid)
                ):
                    continue
                projected = _projection(inventory.rows[mid], inventory, purpose)
                if projected.get("excerpt_only"):
                    matches = [
                        k.casefold() in projected["content"].casefold()
                        or k
                        in {
                            "【策略】",
                            "【错误】",
                            "【市场】",
                            "【短期】",
                            "[策略:",
                            "[策略：",
                        }
                        and k in inventory.rows[mid].content
                        for k in normalized
                    ]
                    if not (all(matches) if mode == "all" else any(matches)):
                        continue
                matched.append(projected)
                if len(matched) == normalized_limit:
                    break

            _log_activity(
                db,
                action="read",
                keywords=normalized,
                result_count=len(matched),
            )

            return {
                "ok": True,
                "items": matched,
                "result_count": len(matched),
                "keywords": normalized,
                "match_mode": mode,
                "memory_policy": MEMORY_POLICY,
            }

    def write_for_agent(
        self,
        *,
        action: str,
        memory_id: int | None = None,
        content: str | None = None,
        reason: str | None = None,
        expected_version: int | None = None,
        dream_date: date | None = None,
        live: bool = False,
    ) -> dict[str, Any]:
        """Agent 的 memory_write 工具：create/update/delete 三合一。"""
        normalized_action = str(action or "").strip().lower()
        if normalized_action not in {"create", "update", "delete"}:
            return {
                "ok": False,
                "error": "memory_write 的 action 只能是 create、update 或 delete。",
            }

        with session_scope() as db:
            try:
                current = None
                if normalized_action != "create":
                    if not memory_id or not expected_version:
                        return {
                            "ok": False,
                            "error": "修改必须提供 memory_id 和 expected_version。",
                        }
                    _lock_version(db, memory_id, expected_version)
                    current = db.get(MemoryItem, memory_id)
                    if _trust_level(current) != "L3" or dream_date or live:
                        return {
                            "ok": False,
                            "error": "历史记忆由用户管理，模型只能新建独立观察。",
                        }
                if normalized_action != "delete":
                    value = str(
                        content
                        if content is not None
                        else getattr(current, "content", "")
                    ).strip()
                    note = str(
                        reason
                        if reason is not None
                        else getattr(current, "reason", "") or ""
                    )
                    if not value or len(value) > 2000 or len(note) > 1000:
                        return {
                            "ok": False,
                            "error": "观察不能为空，正文限 2000 字，理由限 1000 字。",
                        }
                    text = value + "\n" + note
                    if problem := violation(text):
                        return {
                            "ok": False,
                            "error": problem + "，请只记录可核验的观察和反例。",
                        }
                    if normalized_action == "create":
                        # Serialize duplicate detection with the insert, including soft-deleted rows.
                        db.execute(
                            update(MemoryItem)
                            .where(MemoryItem.id.is_(None))
                            .values(version=1)
                        )
                    inventory = Inventory(db, _now_utc())
                    for ref in references(text):
                        if (
                            ref == memory_id
                            or ref not in inventory.rows
                            or inventory.blocks[ref]
                            or not inventory.eligible(ref)
                        ):
                            return {
                                "ok": False,
                                "error": f"引用 #{ref} 不可用，未写入。",
                            }
                    if normalized_action == "create":
                        if repeated(value, db.scalars(select(MemoryItem.content))):
                            return {
                                "ok": False,
                                "error": "与已有或历史记忆重复，未增加权重或刷新日期。",
                            }
                        item = self.create_memory(
                            db, content=value, reason=reason, dream_date=dream_date
                        )
                        receipt = {
                            "id": item.id,
                            "version": item.version,
                            "trust_level": item.trust_level,
                            "state": "proposal" if dream_date else "observing",
                        }
                        return {"ok": True, "action": "create", "item": receipt}

                if normalized_action == "update":
                    item = self.update_memory(
                        db,
                        memory_id=memory_id,
                        content=content,
                        reason=reason,
                        expected_version=expected_version,
                    )
                    return {"ok": True, "action": "update", "item": _item_to_dict(item)}

                self.delete_memory(
                    db,
                    memory_id=memory_id,
                    expected_version=expected_version,
                )
                return {"ok": True, "action": "delete", "memory_id": memory_id}
            except MemoryVersionConflict as exc:
                return {
                    "ok": False,
                    "error": str(exc),
                    "conflict": True,
                }

    # ------------------------------------------------------------------
    # 管理路径（API）
    # ------------------------------------------------------------------

    def create_memory(
        self,
        db: Any,
        *,
        content: str,
        reason: str | None = None,
        trust_level: str = "L3",
        review_evidence: str | None = None,
        dream_date: date | None = None,
    ) -> MemoryItem:
        normalized_content = str(content or "").strip()
        if not normalized_content:
            raise ValueError("记忆内容不能为空。")
        if len(normalized_content) > 2000:
            raise ValueError("记忆内容过长（上限 2000 字符）。")
        level, evidence = _review(trust_level, review_evidence)
        item = MemoryItem(
            content=normalized_content,
            trust_level=level,
            review_evidence=evidence,
            reason=str(reason or "").strip() or None,
            version=1,
        )
        db.add(item)
        db.flush()
        _log_activity(db, action="create", memory_id=item.id)
        if dream_date:
            _log_activity(
                db,
                action="dream_proposal",
                memory_id=item.id,
                keywords=[str(item.version), dream_date.isoformat()],
            )
        db.commit()
        db.refresh(item)
        return item

    def update_memory(
        self,
        db: Any,
        *,
        memory_id: int,
        content: str | None = None,
        reason: str | None = None,
        expected_version: int | None = None,
        trust_level: str | None = None,
        review_evidence: str | None = None,
    ) -> MemoryItem:
        item = db.get(MemoryItem, memory_id)
        if item is None or item.deleted_at is not None:
            raise LookupError(f"记忆 {memory_id} 不存在。")
        current_version = int(item.version or 1)
        if expected_version is None or int(expected_version) != current_version:
            raise MemoryVersionConflict(
                f"记忆 {memory_id} 版本冲突：当前版本 {current_version}，"
                f"请求携带 expected_version={expected_version}。请重新读取后重试。"
            )
        _lock_version(db, item.id, current_version)
        content_changed = content is not None and str(content).strip() != item.content
        reason_changed = (
            reason is not None and (str(reason).strip() or None) != item.reason
        )
        if trust_level is not None or review_evidence is not None:
            level, evidence = _review(
                trust_level or _trust_level(item), review_evidence
            )
            item.trust_level, item.review_evidence = level, evidence
        elif content_changed or reason_changed:
            item.trust_level, item.review_evidence = "L3", None
        if content is not None:
            normalized_content = str(content or "").strip()
            if not normalized_content:
                raise ValueError("记忆内容不能为空。")
            if len(normalized_content) > 2000:
                raise ValueError("记忆内容过长（上限 2000 字符）。")
            item.content = normalized_content
        if reason is not None:
            item.reason = str(reason or "").strip() or None
        item.version = current_version + 1
        item.updated_at = _now_utc()
        db.add(item)
        _log_activity(db, action="update", memory_id=item.id)
        db.commit()
        db.refresh(item)
        return item

    def delete_memory(
        self, db: Any, *, memory_id: int, expected_version: int | None = None
    ) -> None:
        item = db.get(MemoryItem, memory_id)
        if item is None or item.deleted_at is not None:
            raise LookupError(f"记忆 {memory_id} 不存在。")
        current_version = int(item.version or 1)
        if expected_version is None or int(expected_version) != current_version:
            raise MemoryVersionConflict(
                f"记忆 {memory_id} 版本冲突：当前版本 {current_version}，"
                f"请求携带 expected_version={expected_version}。请重新读取后重试。"
            )
        _lock_version(db, item.id, current_version)
        item.deleted_at = _now_utc()
        item.version = current_version + 1
        db.add(item)
        _log_activity(db, action="delete", memory_id=item.id)
        db.commit()

    def describe(self, db, item):
        return _projection(item, Inventory(db, _now_utc()), "inspect")

    def record_evidence(
        self, db, *, memory_id, expected_version, run_id, verdict, note
    ):
        note = note.strip()
        if verdict not in {"support", "counter"} or not note or len(note) > 500:
            raise ValueError("请选择支持或反例并填写独立核验依据（最多 500 字）。")
        _lock_version(db, memory_id, expected_version)
        now = local(_now_utc())
        inventory = Inventory(db, now)
        item = inventory.rows[memory_id]
        if inventory.blocks[memory_id] or not inventory.eligible(memory_id):
            raise ValueError("当前版本未进入策略研究，不能登记验证。")
        run = db.execute(
            select(
                StrategyRun.status,
                StrategyRun.run_type,
                StrategyRun.market_day_type,
                StrategyRun.started_at,
                StrategyRun.finished_at,
                StrategyRun.error_message,
                ResearchRecord.payload,
            )
            .join(ResearchRecord, ResearchRecord.run_id == StrategyRun.id)
            .where(StrategyRun.id == run_id)
        ).one_or_none()
        if (
            not run
            or run.status != "completed"
            or run.run_type != "trade"
            or run.market_day_type != "trading_day"
            or run.error_message
            or not run.finished_at
            or not run.started_at
        ):
            raise ValueError("需要完成且有研究快照的交易日交易任务。")
        start, finish = local(run.started_at), local(run.finished_at)
        day = start.date()
        if (
            day <= source_day(item)
            or day.weekday() >= 5
            or start > finish
            or finish > now
            or finish.date() != day
            or (day == now.date() and now.hour < 15)
        ):
            raise ValueError("只接受观察期结束后、已经收盘的独立交易日。")
        try:
            snapshot = run.payload["snapshot"]
            stamp = datetime.fromisoformat(snapshot["as_of"])
            if (
                stamp.tzinfo is None
                or local(stamp).date() != day
                or not start.replace(microsecond=0) <= local(stamp) <= finish
            ):
                raise ValueError
            if not any(
                isinstance(m, dict)
                and m.get("id") == memory_id
                and m.get("version") == expected_version
                and m.get("digest") == fingerprint(item)
                for m in snapshot["memory"]
            ):
                raise ValueError
        except (KeyError, TypeError, ValueError):
            raise ValueError("快照缺少本版本的记忆或行情时间不一致。") from None
        key = day.isoformat()
        previous = inventory.days[memory_id].get(key)
        if previous is None or (previous == "support" and verdict == "counter"):
            _log_activity(
                db,
                action=verdict,
                memory_id=memory_id,
                keywords=[str(expected_version), key, str(run_id), note],
            )
            db.commit()
        return Inventory(db, now).metadata(memory_id)

    def list_memories(
        self,
        db: Any,
        *,
        query: str | None = None,
        limit: int = 20,
        offset: int = 0,
        category: str | None = None,
        dream: bool = False,
    ) -> dict[str, Any]:
        limit = max(1, min(int(limit or 20), 100))
        offset = max(0, int(offset or 0))
        keyword = str(query or "").strip().casefold()
        inventory = Inventory(db, _now_utc())
        rows = [
            r
            for mid, r in inventory.rows.items()
            if (not category or inventory.kind[mid] == category)
            and (
                not keyword
                or keyword in r.content.casefold()
                or keyword in (r.reason or "").casefold()
            )
        ]
        # A dream can append new proposals while paging. Stable ID order avoids shifting older rows.
        rows.sort(
            key=lambda r: r.id if dream else (local(r.updated_at), r.id),
            reverse=not dream,
        )
        return {
            "total": len(rows),
            "items": [
                _projection(r, inventory, "dream" if dream else "inspect")
                for r in rows[offset : offset + limit]
            ],
        }

    def list_activities(
        self, db: Any, *, limit: int = 30, offset: int = 0
    ) -> dict[str, Any]:
        normalized_limit = max(1, min(int(limit or 30), 100))
        normalized_offset = max(0, int(offset or 0))
        total = int(db.scalar(select(sa_func.count(MemoryActivity.id))) or 0)
        rows = list(
            db.scalars(
                select(MemoryActivity)
                .order_by(MemoryActivity.id.desc())
                .limit(normalized_limit)
                .offset(normalized_offset)
            ).all()
        )
        return {
            "total": total,
            "items": [
                {
                    "id": row.id,
                    "action": row.action,
                    "keywords": row.keywords,
                    "result_count": row.result_count,
                    "memory_id": row.memory_id,
                    "created_at": row.created_at.isoformat()
                    if row.created_at
                    else None,
                }
                for row in rows
            ],
        }


memory_service = MemoryService()
