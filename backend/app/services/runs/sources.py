"""兼容历史单源记录及多源记录，保留资讯来源顺序和独立诊断。"""

from __future__ import annotations

from typing import Any


def build_analysis_summary(
    final_answer: Any,
    source_meta: dict[str, Any] | None = None,
) -> str | None:
    text = str(final_answer or "").strip()
    compact = " ".join(text.split()) if text else ""
    source_labels = get_prefetched_source_labels(source_meta, used_only=True)
    source_prefix = f"资讯源：{'、'.join(source_labels)}" if source_labels else ""
    combined = "；".join(part for part in (source_prefix, compact) if part)
    if not combined:
        return None
    if len(combined) <= 120:
        return combined
    return combined[:117] + "..."


def merge_prefetched_contexts(*parts: str | None) -> str | None:
    normalized_parts = [
        str(part or "").strip() for part in parts if str(part or "").strip()
    ]
    if not normalized_parts:
        return None
    return "\n\n".join(normalized_parts)


def iter_prefetched_source_entries(
    meta: dict[str, Any] | None,
    *,
    used_only: bool = False,
) -> list[dict[str, Any]]:
    if not isinstance(meta, dict):
        return []
    sources = meta.get("sources")
    if isinstance(sources, dict):
        ordered_keys: list[str] = []
        preferred_keys = (
            meta.get("used_sources") if used_only else meta.get("configured_sources")
        )
        if isinstance(preferred_keys, list):
            ordered_keys.extend(
                str(item or "").strip()
                for item in preferred_keys
                if str(item or "").strip()
            )
        ordered_keys.extend(
            str(key or "").strip() for key in sources.keys() if str(key or "").strip()
        )

        entries: list[dict[str, Any]] = []
        seen: set[str] = set()
        for key in ordered_keys:
            if not key or key in seen:
                continue
            seen.add(key)
            value = sources.get(key)
            if isinstance(value, dict):
                entries.append(value)
        return entries

    if (
        str(meta.get("source_key") or "").strip()
        or str(meta.get("source_label") or "").strip()
    ):
        return [meta]
    return []


def get_prefetched_source_label(entry: dict[str, Any]) -> str | None:
    label = str(entry.get("source_label") or "").strip()
    if label:
        return label
    key = str(entry.get("source_key") or "").strip().lower()
    if key == "jin10":
        return "Jin10"
    if key == "cls":
        return "CLS"
    return key or None


def get_prefetched_source_labels(
    meta: dict[str, Any] | None,
    *,
    used_only: bool = False,
) -> list[str]:
    labels: list[str] = []
    for entry in iter_prefetched_source_entries(meta, used_only=used_only):
        label = get_prefetched_source_label(entry)
        if label and label not in labels:
            labels.append(label)
    return labels


def summarize_prefetched_source_entry(entry: dict[str, Any]) -> str | None:
    label = get_prefetched_source_label(entry)
    if not label:
        return None
    analysis_meta = (
        dict(entry.get("analysis_meta"))
        if isinstance(entry.get("analysis_meta"), dict)
        else {}
    )
    summary = str(analysis_meta.get("summary") or "").strip()
    failure_reason = str(
        analysis_meta.get("failure_reason")
        or analysis_meta.get("error")
        or entry.get("error")
        or ""
    ).strip()
    status = str(analysis_meta.get("status") or "").strip()
    item_count = analysis_meta.get("item_count")
    if not isinstance(item_count, int):
        item_count = entry.get("item_count")

    if summary:
        return f"{label}：{summary}"
    if failure_reason:
        return f"{label}：{failure_reason}"
    if status == "no_items":
        return f"{label}：当天暂无可用资讯"
    if isinstance(item_count, int) and item_count > 0:
        return f"{label}：已纳入 {item_count} 条资讯"
    return f"{label}：已纳入本轮分析"


def build_prefetched_source_overview(
    meta: dict[str, Any] | None,
    *,
    title: str = "本轮资讯来源",
    used_only: bool = True,
) -> str | None:
    items = [
        summarize_prefetched_source_entry(entry)
        for entry in iter_prefetched_source_entries(meta, used_only=used_only)
    ]
    lines = [item for item in items if item]
    if not lines:
        return None
    return "\n".join([title, *[f"- {line}" for line in lines]])


def select_primary_prefetched_context_meta(
    meta: dict[str, Any] | None,
) -> dict[str, Any] | None:
    if not isinstance(meta, dict):
        return meta
    sources = meta.get("sources")
    if not isinstance(sources, dict):
        return meta
    for key in ("jin10", "cls"):
        candidate = sources.get(key)
        if isinstance(candidate, dict):
            return candidate
    for candidate in sources.values():
        if isinstance(candidate, dict):
            return candidate
    return None


def decorate_final_answer_with_sources(
    final_answer: Any,
    source_meta: dict[str, Any] | None,
) -> str | None:
    answer = str(final_answer or "").strip()
    source_overview = build_prefetched_source_overview(source_meta)
    if not source_overview:
        return answer or None
    if answer.startswith(source_overview):
        return answer
    if not answer:
        return source_overview
    return f"{source_overview}\n\n{answer}"
