"""Per-generation memory search reuse. Empty hits never become cited evidence."""

from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timezone


def classify(result):
    if not isinstance(result, dict) or result.get("ok") is not True:
        return "failed", 0
    payload = result.get("result") if isinstance(result.get("result"), dict) else result
    items = payload.get("items")
    count = payload.get("result_count")
    if not isinstance(items, list) or (
        count is not None and (type(count) is not int or count != len(items))
    ):
        return "empty", 0
    if not items:
        return ("no_match" if payload.get("keywords") and count == 0 else "empty"), 0
    if not all(
        isinstance(i, dict)
        and isinstance(i.get("content"), str)
        and i["content"].strip()
        for i in items
    ):
        return "empty", 0
    return "matched", len(items)


def _key(args):
    if not isinstance(args, dict) or set(args) - {"keywords", "limit", "match_mode"}:
        return None
    words = args.get("keywords")
    if isinstance(words, str):
        words = [words]
    if not isinstance(words, list) or not all(isinstance(w, str) for w in words):
        return None
    terms = tuple(dict.fromkeys(w.strip() for w in words if w.strip()))
    mode = args.get("match_mode", "any")
    limit = args.get("limit", 5)
    if (
        not terms
        or len(terms) > 14
        or mode not in ("any", "all")
        or type(limit) is not int
        or not 1 <= limit <= 10
    ):
        return None
    return terms, mode, limit


class MemoryReads:
    def __init__(self):
        self.cache = {}
        self.records = []

    def invoke(self, args, execute, cycle):
        # Only the analysis pipeline reuses a read. No cache across tool writes,
        # collection generations, runs or the evidence cutoff.
        key = (
            _key(args)
            if cycle and getattr(cycle.settings, "run_type", None) == "analysis"
            else None
        )
        clock = cycle.clock if cycle else lambda: datetime.now(timezone.utc)
        saved = self.cache.get(key)
        reused = False
        if saved:
            at, previous = saved
            now = clock()
            reused = (
                at.date() == now.date() and 0 <= (now - at).total_seconds() < cycle.ttl
            )
        if reused:
            result = deepcopy(previous)
        else:
            result = execute()
            at = clock()
        status, count = classify(result)
        if key and not reused and status in ("matched", "no_match"):
            self.cache[key] = (at, deepcopy(result))
        info = {"status": status, "count": count, "reused": reused}
        self.records.append(info)
        return result, at.isoformat(), info
