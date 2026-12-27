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
    block = {
        "source": source,
        "at": at.strftime("%Y-%m-%d %H:%M:%S"),
        "length": len(text),
        "checksum": _digest(text),
        "version": meta.get("diagnosis_version"),
    }
    analysis = meta.get("analysis_text")
    if block["version"] and isinstance(analysis, str) and analysis and text.count(analysis) == 1:
        revision = meta.get("feed_revision")
        if isinstance(revision, str) and re.fullmatch(r"[0-9a-f]{64}", revision):
            block["feed_revision"] = revision
            if (meta.get("analysis_meta") or {}).get("status") == "cached":
                block["cached"] = True
        offset = text.index(analysis)
        carry = meta.get("carry_length", 0)
        block.update(analysis_offset=offset, analysis_length=len(analysis), analysis_checksum=_digest(analysis))
        if type(carry) is int and 0 < carry < len(analysis) and carry <= 3500 and analysis[carry:].startswith("\n[本轮新增]\n"):
            block.update(carry_length=carry, carry_checksum=_digest(analysis[:carry]))
    return block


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
        carries = {}
        cached_suffixes = {}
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
                key = None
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
                    # A reused version must still address the same literal
                    # diagnosis, day, feed revision and independent source.
                    proof = block.get("analysis_checksum") or block["checksum"]
                    key = (source, block["at"][:10], version, str(block.get("feed_revision")), str(proof))
                    if key in anchors:
                        target = anchors[key]
                        reference = f"[{LABELS[source]} {block['at']} 诊断同后文 {target[11:]}，见该轮全文]"
                replacement = reference
                # A later incremental block carries a literal suffix of an older
                # diagnostic. Replace only an exactly verified occurrence within
                # the generated diagnosis, never a user's task or another feed.
                if not reference and not block.get("overview") and isinstance(version, str):
                    off, length = block.get("analysis_offset"), block.get("analysis_length")
                    valid_span = (type(off) is int and type(length) is int and 0 <= off < len(original)
                                  and 0 < length <= len(original)-off
                                  and _digest(original[off:off+length]) == block.get("analysis_checksum"))
                    lane = (source, block["at"][:10])
                    if valid_span:
                        analysis = original[off:off+length]
                        # A checkpoint may contain just the final 6000 characters.
                        # Unlike incremental carry, require an identical feed version
                        # and a literal suffix of the older generated diagnosis.
                        revision = block.get("feed_revision")
                        cache_key = (*lane, revision) if isinstance(revision, str) else None
                        candidates = []
                        suffix = cached_suffixes.get(cache_key)
                        if suffix and len(analysis) > len(suffix[0]) and analysis.endswith(suffix[0]):
                            candidates.append(suffix)
                        for carry, target in candidates + carries.get(lane, []):
                            if analysis.count(carry) == 1:
                                note = f"[{LABELS[source]} 原诊断重复节选，见后文 {target[11:]} 的历史承接；不代表当前有效性]"
                                if estimate_text_tokens(note) < estimate_text_tokens(carry):
                                    at = off + analysis.index(carry)
                                    replacement = original[:at] + note + original[at+len(carry):]
                                    break
                        # Only unchanged anchors are eligible; a reference must
                        # always point to literal content retained in this window.
                        if (cache_key and replacement is None and block.get("cached") is True
                                and len(analysis) == 6000):
                            cached_suffixes[cache_key] = (analysis, block["at"])
                        size = block.get("carry_length")
                        if (replacement is None and type(size) is int and 0 < size < len(analysis)
                                and _digest(analysis[:size]) == block.get("carry_checksum")):
                            carries.setdefault(lane, []).append((analysis[:size], block["at"]))
                if replacement and estimate_text_tokens(replacement) < before:
                    content = content[:start] + replacement + content[end:]
                    after = estimate_text_tokens(replacement)
                elif key is not None and key not in anchors:
                    anchors[key] = block["at"]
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
