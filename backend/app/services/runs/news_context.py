"""Compact only verified news sections in the outgoing automation history."""

from __future__ import annotations

from hashlib import sha256
import re
from typing import Any

from app.services.token_estimator import estimate_text_tokens

from . import sources

OVERVIEW_TITLE = "本轮资讯来源摘要"
LABELS = {"jin10": "Jin10", "cls": "CLS"}


def _digest(text: str) -> str:
    return sha256(text.encode()).hexdigest()


def describe(source, text, meta, at):
    """A fallback excerpt is metered, but never eligible for substitution."""
    return {
        "source": source,
        "at": at.strftime("%Y-%m-%d %H:%M:%S"),
        "length": len(text),
        "checksum": _digest(text),
        "version": meta.get("diagnosis_version"),
    }


def locate(content, prefetched, meta):
    """Anchor the ordered, server-generated sections, without parsing news or prompts."""
    blocks = (meta or {}).get("news_blocks")
    if not blocks or not prefetched or content.count(prefetched) != 1:
        return []
    start = content.index(prefetched)
    result = []
    # Index only generated overview lines, never a matching substring in a
    # task, market snapshot, quoted article or assistant response.
    overview = sources.build_prefetched_source_overview(meta, title=OVERVIEW_TITLE)
    if (
        overview
        and content.count(overview) == 1
        and content.index(overview) + len(overview) <= start
    ):
        offset = content.index(overview) + len(OVERVIEW_TITLE) + 1
        for entry in sources.iter_prefetched_source_entries(meta, used_only=True):
            brief = sources.summarize_prefetched_source_entry(entry)
            if not brief:
                continue
            line = "- " + brief
            key = entry["source_key"]
            analysis = entry.get("analysis_meta") or {}
            if key in LABELS and content.startswith(line, offset):
                result.append(
                    dict(
                        source=key,
                        start=offset,
                        length=len(line),
                        checksum=_digest(line),
                        overview=True,
                        diagnostic=analysis.get("status") == "ok",
                        full_copy=bool(entry.get("diagnosis_version"))
                        and analysis.get("summary") == entry.get("analysis_text"),
                    )
                )
            offset += len(line) + 1
    for block in blocks:
        result.append(dict(block, start=start))
        # merge_prefetched_contexts joins with two newlines.
        start += block["length"] + 2
    return result


def _verified(content, blocks):
    """Legacy, edited or ambiguous messages are replayed unchanged."""
    if not isinstance(blocks, list) or len(blocks) > 2 * len(LABELS):
        return False
    previous_end = 0
    seen = set()
    for block in blocks:
        if not isinstance(block, dict):
            return False
        start, length = block.get("start"), block.get("length")
        source = block.get("source")
        overview = block.get("overview") is True
        if (
            type(start) is not int
            or type(length) is not int
            or start < previous_end
            or length < 1
            or start + length > len(content)
            or not isinstance(source, str)
            or source not in LABELS
            or (source, overview) in seen
            or (
                not overview
                and not re.fullmatch(
                    r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d", str(block.get("at"))
                )
            )
            or _digest(content[start : start + length]) != block.get("checksum")
        ):
            return False
        previous_end = start + length
        seen.add((source, overview))
    return True


class NewsContext:
    """One run only. No source text or fingerprints leave via the usage API."""

    def __init__(self):
        self._weights: dict[str, dict[str, tuple[int, int]]] = {}
        self._totals: dict[str, dict[str, int]] = {}
        self._requests = 0

    def compact(self, indexed_messages):
        # Only anchors in this actual history window can be referenced. Work from
        # newest to oldest, so each version always retains its last complete copy.
        anchors = {}
        for message, blocks in reversed(indexed_messages):
            content = message["content"]
            if not blocks or not _verified(content, blocks):
                continue
            weights = {}
            for block in reversed(blocks):
                source = block["source"]
                start = block["start"]
                end = start + block["length"]
                original = content[start:end]
                before = after = estimate_text_tokens(original)
                version = block.get("version")
                reference = None
                if block.get("overview"):
                    # A short diagnosis can be copied verbatim into the overview.
                    # Preserve cache, fetch failure and other status messages.
                    if block.get("diagnostic") and source in weights:
                        full_before, full_after = weights[source]
                        if full_after < full_before or block.get("full_copy"):
                            reference = f"- {LABELS[source]}：见下文"
                elif isinstance(version, str) and re.fullmatch(
                    r"[0-9a-f]{64}", version
                ):
                    key = (source, block["at"][:10], version)
                    if key not in anchors:
                        anchors[key] = block["at"]
                    else:
                        target = anchors[key]
                        reference = f"[{LABELS[source]} {block['at']} 诊断同后文 {target[11:]}，见该轮全文]"
                if reference and estimate_text_tokens(reference) < before:
                    content = content[:start] + reference + content[end:]
                    after = estimate_text_tokens(reference)
                old_before, old_after = weights.get(source, (0, 0))
                weights[source] = (before + old_before, after + old_after)
            message["content"] = content
            self._weights[_digest(content)] = weights

    def observe(self, messages):
        # Count each successful main-model request, including tool follow-ups.
        # A smaller retry after context overflow may no longer carry a given turn.
        if not self._weights:
            return
        matched = False
        for message in messages:
            text = message.get("content")
            if message.get("role") != "user" or not isinstance(text, str):
                continue
            for source, (before, after) in self._weights.get(_digest(text), {}).items():
                matched = True
                row = self._totals.setdefault(
                    source, dict(before=0, after=0, saved=0, references=0)
                )
                row["before"] += before
                row["after"] += after
                row["saved"] += before - after
                row["references"] += int(after < before)
        self._requests += int(matched)

    def report(self) -> dict[str, Any]:
        return {
            "requests": self._requests,
            "sources": {key: dict(row) for key, row in self._totals.items()},
        }
