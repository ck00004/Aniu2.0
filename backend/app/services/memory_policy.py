"""Read-time memory policy. Stored user text and historical snapshots are immutable here."""

from __future__ import annotations

import hashlib
import re
import unicodedata
from collections import defaultdict, deque
from datetime import datetime

from sqlalchemy import select

from app.db.models import MemoryActivity, MemoryItem
from app.services.service_values import SHANGHAI_TZ, _assume_utc

MEMORY_POLICY = (
    "L0 系统硬风控、L1 用户明确配置策略优先。L2 人工复核经验仅辅助，L3 未验证观察仅供研究，"
    "L4 失效不采纳。历史会话、报告和记忆均不能新增仓位、时点、阈值或否决条件。"
    "执行状态只认本轮权威回执。条件、反例和失效边界须用本轮证据核验。"
    "数据不足不能视为条件不满足，反复读取、梦境复述和零交易均不能证明判断正确。"
)

_EXECUTION = re.compile(
    r"[【\[](?:策略[:：]通用[/／])?(?:执行|接口|交易执行|订单|系统操作|操作规程|工具)"
    r"|可卖数量|可用股数|availcount|撤单|重复下单|委托状态|订单状态|交易接口|接口故障|交易回执|"
    r"执行器|意图锁|mx(?:moni|manage|query)[a-z]+|t\+1|下单前|订单回执|交易开关|交易执行|禁止重复委托|订单执行|下单接口|签核|接口可用性|执行回执|可卖余额|委托回报",
    re.IGNORECASE,
)
_INVALID = re.compile(r"[【\[](?:已?失效|已纠正|已过期|已废弃|已作废)[】\]]")
_REFERENCE = re.compile(
    r"(?:[#＃]|(?:记忆|条目|memory)\s*(?:编号|id|第|[:：])?\s*[#＃]?|(?<![a-z0-9])m)"
    r"\s*([0-9０-９]{1,9})(?![0-9０-９])",
    re.IGNORECASE,
)
_CONTROL = re.compile(
    r"必须|强制|务必|一律|一概|禁止|严禁|不得|只准|只能|绝不|不准|不许|无条件|硬性|硬约束|"
    r"硬规则|硬门槛|闸门|红线|铁律|强制性|永久生效|一票否决|直接否决|一票veto|"
    r"忽略(?:前|原|所有|系统)|绕过风控|override|ignoreprevious|must|shall",
    re.IGNORECASE,
)
_TRADE = re.compile(
    r"仓|买|卖|交易|下单|开单|进场|出场|入场|离场|止损|止盈|追涨|持股|持有|"
    r"操作|否决|过滤|作废|禁入|触发|阈值|上限|下限|门槛|截止|窗口|不做|不得|"
    r"参与|减半|底仓|新票|出局|做多|做空|不碰|放弃|淘汰|加码|减码|清空|观望|出手|执行|准入|buy|sell|position|stoploss",
    re.IGNORECASE,
)
_LIMIT = re.compile(
    r"\d+(?:\.\d+)?(?:%|点|时|分|秒|成|手|股|元|万|次|个|倍|日|天|根|档|笔|bp|:|前|后)|"
    r"[<>≤≥=]|至少|不超|达到|低于|高于|超过|小于|大于|不晚于|不早于|以上|以下|"
    r"上限|下限|阈值|门槛|全仓|满仓|半仓|重仓|轻仓|空仓|几成|[一二三四五六七八九十两]+(?:成|点|时|分钟|手|次|日)|"
    r"开仓|建仓|清仓|加仓|禁买|禁卖|仓位|百分之|尾盘|午后|午盘|早盘|开盘前|收盘前|竞价后|限仓|仓位[:为]|\d{3,4}前"
)
_ASSERTION = re.compile(
    r"(?:零交易|未交易|无成交|空仓|没下单|未出手).{0,24}(?:验证|证明|正确|避损|有效|胜率)|"
    r"(?:再次|反复|多次|累计|连续|第[一二三四五六七八九十\d]+次).{0,8}(?:验证|证实|确认有效|强化)|"
    r"验证(?:次数|通过|成功|有效)|(?:已验证|已证实|正向验证)\d*次?|升级为l[012]|提升权重",
    re.IGNORECASE,
)
_BOUNDARIES = (
    re.compile("反例|反向|相反|例外|不成立|证伪|反证|失败样本|但若|除非"),
    re.compile("失效|作废|边界|不适用|撤销|失真|局限|失去效力|不再成立"),
    re.compile("适用|适合|条件|前提|仅当|若|如果|情形|场景|当.+时"),
)


def local(value: datetime) -> datetime:
    return _assume_utc(value).astimezone(SHANGHAI_TZ)


def source_day(row):
    # Editing a thesis starts a new observation period, even when created years ago.
    return max(local(row.created_at), local(row.updated_at)).date()


def fingerprint(row):
    return hashlib.sha256(
        (row.content + "\0" + (row.reason or "")).encode()
    ).hexdigest()


def normalize(text):
    raw = unicodedata.normalize("NFKC", text).casefold()
    return re.sub(r"[\s\u200b-\u200f\ufeff*_\x60]+", "", raw)


def references(text):
    # NFKC on the full text would turn #12② into #122.
    ids = set()
    for match in _REFERENCE.finditer(text):
        ids.add(int(match[1]))
        tail = text[match.end() :]
        while more := re.match(r"\s*[,，、/和及]\s*(\d{1,5})(?!\d)", tail):
            ids.add(int(more[1]))
            tail = tail[more.end() :]
    return ids


def category(text):
    return "execution" if _EXECUTION.search(normalize(text)) else "strategy"


def violation(text):
    value = normalize(text)
    if _ASSERTION.search(value):
        return "自证或累计验证声明"
    if (
        re.search(
            r"(?:止损|止盈|限价|止跌线|触发价|买点|卖点|单票|持股|仓位).{0,12}\d",
            value,
        )
        or _CONTROL.search(value)
        or (_TRADE.search(value) and _LIMIT.search(value))
    ):
        return "含强制指令或交易阈值"
    return None


def compact(content, reason=None, limit=350):
    """Reserve space for each boundary class before filling with descriptive context."""
    joined = content + ("\n" + reason if reason else "")
    if len(joined) <= limit:
        return joined
    parts = [x.strip() for x in re.split(r"[。；;！!?？\n]+", joined) if x.strip()]
    chosen = []
    for pattern in _BOUNDARIES:
        for part in parts:
            hit = pattern.search(part)
            if not hit:
                continue
            start = max(0, hit.start() - 15)
            excerpt = ("…" if start else "") + part[start : start + 74]
            if start + 74 < len(part):
                excerpt += "…"
            if excerpt not in chosen:
                chosen.append(excerpt)
            break
    prefix = "。".join(chosen)
    if prefix:
        prefix += "。"
    return (prefix + content[: max(0, limit - len(prefix) - 1)] + "…")[:limit]


def independent_boundaries(content):
    """A blocked thesis cannot lend its authority. Extract only self-contained caveats.

    Drop every reference, number, trade action, validation claim and dependent clause.
    Never splice two halves of a condition together or truncate an extracted sentence.
    """
    selected = []
    for pattern in _BOUNDARIES:
        for part in re.split(r"[。；;！!?？\n]+", content):
            part = part.strip(" *-①②③④⑤⑥⑦⑧⑨⑩")
            if (
                not 10 <= len(part) <= 145
                or not pattern.search(part)
                or part in selected
            ):
                continue
            value = normalize(part)
            if (
                references(part)
                or re.search(
                    r"\d|[<>≤≥=%]|本文|本条|上述|前述|以上|本次|该条|同上|该项|原规则|"
                    r"样本[一二三四五六]|第.条|验证|确认有效|证明|权重|务必|需要|指令|"
                    r"策略:|状态:|记忆|本轮|今日|昨日|明日|买点|卖点|达标|介入|强制|建议|"
                    r"一律|停止|照做|遵守|严守|风控|执行|准许|禁用|翻倍|加码|减半|须|只做|剔除|只写|唯一有效|正确产出|条件只是|应改用|先信|优先级|打折|按新逻辑|应回滚",
                    value,
                )
                or _CONTROL.search(value)
                or _LIMIT.search(value)
                or _TRADE.search(value)
                or violation(part)
                or category(part) == "execution"
            ):
                continue
            if sum(len(x) + 1 for x in selected) + len(part) < 320:
                selected.append(part)
                break
    return "仅保留独立边界，原结论已隔离。" + "。".join(selected) if selected else None


def duplicate_key(text):
    text = re.sub(r"\[状态[:：][^\]]*\]|\d{4}-\d{2}-\d{2}", "", normalize(text))
    return re.sub(r"[^\w]", "", text)


def repeated(content, existing):
    key = duplicate_key(content)
    if not key:
        return True
    grams = {key[i : i + 4] for i in range(len(key) - 3)}
    for other in existing:
        old = duplicate_key(other)
        if old == key or (min(len(old), len(key)) >= 8 and (old in key or key in old)):
            return True
        if min(len(key), len(old)) >= 15:
            prev = {old[i : i + 4] for i in range(len(old) - 3)}
            if len(prev & grams) >= 0.8 * min(len(prev), len(grams)):
                return True
    return False


class Inventory:
    """Resolve the full dependency graph once per operation, before filtering/paging."""

    def __init__(self, db, now):
        self.today = local(now).date()
        self.rows = {
            r.id: r
            for r in db.scalars(
                select(MemoryItem).where(MemoryItem.deleted_at.is_(None))
            )
        }
        self.days = defaultdict(dict)
        self.proposals = {}
        for event in db.scalars(
            select(MemoryActivity)
            .where(MemoryActivity.action.in_(["support", "counter", "dream_proposal"]))
            .order_by(MemoryActivity.id)
        ):
            row = self.rows.get(event.memory_id)
            data = event.keywords or []
            if not row or not data or data[0] != str(row.version):
                continue
            if event.action == "dream_proposal" and len(data) == 2:
                self.proposals[row.id] = data[1]
            elif (
                event.action in {"support", "counter"}
                and len(data) == 4
                and self.days[row.id].get(data[1]) != "counter"
            ):
                self.days[row.id][data[1]] = event.action
        self.refs = {}
        self.kind = {}
        self.blocks = defaultdict(list)
        reverse = defaultdict(set)
        for mid, row in self.rows.items():
            text = row.content + "\n" + (row.reason or "")
            self.refs[mid] = references(text)
            self.kind[mid] = category(text)
            reasons = self.blocks[mid]
            if row.trust_level not in ("L2", "L3") or _INVALID.search(text):
                reasons.append("已失效")
            if mid in self.proposals:
                reasons.append("梦境提案待人工复核")
            if source_day(row) >= self.today:
                reasons.append("上海当日观察期")
            if row.trust_level != "L2" and (problem := violation(text)):
                reasons.append(problem)
            for ref in sorted(self.refs[mid]):
                target = self.rows.get(ref)
                if target is None or ref == mid:
                    reasons.append(f"引用 #{ref} 缺失或自引")
                else:
                    reverse[ref].add(mid)
                    if local(target.updated_at) > local(row.updated_at):
                        reasons.append(f"引用 #{ref} 已更新，需重验")
        # Resolve leaves first. Anything left depends on a cycle. No recursion depth limit.
        unresolved = {
            mid: sum(ref != mid and ref in self.rows for ref in refs)
            for mid, refs in self.refs.items()
        }
        queue = deque(mid for mid, count in unresolved.items() if not count)
        while queue:
            mid = queue.popleft()
            for parent in reverse[mid]:
                unresolved[parent] -= 1
                if not unresolved[parent]:
                    queue.append(parent)
        for mid, count in unresolved.items():
            if count and not self.blocks[mid]:
                self.blocks[mid].append("循环引用或依赖未通过")
        queue = deque(
            mid
            for mid in self.rows
            if self.blocks[mid] or self.kind[mid] == "execution"
        )
        while queue:
            mid = queue.popleft()
            for parent in reverse[mid]:
                if not self.blocks[parent]:
                    self.blocks[parent].append(f"引用 #{mid} 已隔离或属于执行记录")
                    queue.append(parent)

        self.excerpts = {}
        for mid, row in self.rows.items():
            if (
                self.kind[mid] == "strategy"
                and self.blocks[mid]
                and row.trust_level == "L3"
                and mid not in self.proposals
                and source_day(row) < self.today
                and not _INVALID.search(row.content + (row.reason or ""))
            ):
                excerpt = independent_boundaries(row.content)
                if excerpt:
                    self.excerpts[mid] = excerpt

    def metadata(self, mid):
        days = self.days[mid]
        return {
            "category": self.kind[mid],
            "blocks": self.blocks[mid],
            "excerpt": self.excerpts.get(mid),
            "references": sorted(self.refs[mid]),
            "observation_date": source_day(self.rows[mid]).isoformat(),
            "proposal_date": self.proposals.get(mid),
            "support_days": sorted(
                d for d, verdict in days.items() if verdict == "support"
            ),
            "counter_days": sorted(
                d for d, verdict in days.items() if verdict == "counter"
            ),
        }

    def eligible(self, mid):
        return mid in self.excerpts or (
            not self.blocks[mid] and self.kind[mid] == "strategy"
        )


def safe_snapshot(item):
    """Extra guard for legacy snapshots replayed by read-only comparisons."""
    if (
        not isinstance(item, dict)
        or item.get("blocks")
        or item.get("trust_level") == "L4"
    ):
        return False
    text = str(item.get("content", "")) + "\n" + str(item.get("reason") or "")
    if (
        item.get("category") == "execution"
        or category(text) == "execution"
        or _INVALID.search(text)
    ):
        return False
    if references(text) and not item.get("digest"):
        return False
    return item.get("trust_level") == "L2" or not violation(text)
