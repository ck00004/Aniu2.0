"""Bounded evidence handover. One task, one budget, at most two decision generations."""

from __future__ import annotations

from datetime import datetime, timedelta
from time import monotonic

from .news_preparation import missing_meta
from .team import _phase, market_reason
from ..runs import revisions

READS = frozenset(
    (
        "mx_search_news",
        "mx_screen_stocks",
        "mx_query_market",
        "memory_read",
        "mx_get_positions",
        "mx_get_balance",
        "mx_get_orders",
        "mx_get_self_selects",
    )
)
DRAFTS = frozenset(("mx_moni_trade", "mx_moni_cancel", "mx_manage_self_select"))


def safe_to_discard(calls):
    for call in calls:
        if not isinstance(call, dict):
            return False
        result = call.get("result") or {}
        if (
            not isinstance(result, dict)
            or "executed_action" in result
            or "executed_actions" in result
        ):
            return False
        if call.get("name") in READS:
            continue
        if call.get("name") not in DRAFTS or not isinstance(
            result.get("planned_action") or result.get("retired_plan"), dict
        ):
            return False
    return True


def phase_left(now):
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    return next(
        (t - now).total_seconds()
        for minutes in (555, 570, 690, 780, 900, 1440)
        if (t := midnight + timedelta(minutes=minutes)) > now
    )


def age_at(stamp, now, market=False):
    try:
        at = datetime.fromisoformat(stamp)
        if at.tzinfo is None:
            return None
        at = at.astimezone(now.tzinfo)
        if at.date() != now.date() or (market and _phase(at) != _phase(now)):
            return None
        return (now - at).total_seconds()
    except (ValueError, TypeError, OverflowError):
        return None


class RenewDecision(Exception):
    """Unwind only the planning stack. Execution never retries."""

    def __init__(self, reason, messages, responses):
        super().__init__(reason)
        self.messages = messages
        self.responses = responses


class EvidenceCycle:
    def __init__(self, team, worker, key, text, meta, clock):
        self.team = team
        self.worker = worker
        self.key = key
        self.clock = clock
        self.start = clock()
        due = getattr(team.settings, "evidence_due", None)
        if due is not None and due.tzinfo is not None:
            self.start = due.astimezone(self.start.tzinfo)
        self.text = text
        self.meta = meta
        self.budget = team.budget
        self.options = team.options
        self.settings = team.settings
        self.ttl = self.options.max_age
        self.managed = isinstance(meta, dict) and "background_snapshot_state" in meta
        self.inline = False
        self.retired = None
        self.suppress_reason = None
        self.prompt_id = None
        self.running = False
        self.audit = team.data["freshness"] = dict(
            slot=key[1] if key else None, max_age=self.ttl, renewals=0, events=[]
        )
        self.budget.evidence_cycle = self
        if self.managed:
            self.budget.retry_check = self.news_valid
            self.record_news()
        self.event("start")

    def reserve(self):
        measured = [
            r.get("elapsed_ms", 0) / 1000 for r in self.budget.context.rounds[-3:]
        ]
        return min(self.ttl / 3, max(15, 2 * max(measured, default=0)))

    def skip_followup(self, decision):
        """Omit redundant corrections only when writes cannot be justified."""
        if not self.running:
            return False
        reason = self.reason(decision)
        if reason:
            raise RenewDecision(reason, [], [])
        left = self.window()
        if (
            min(left.values()) <= 0
            or min(left["task"], left.get("phase", 9999)) <= self.reserve()
        ):
            self.suppress_reason = "剩余时效不足，已停止追加补查，本轮只读"
            self.event("read_only", self.budget.round_reason)
            return True
        return False

    def record_news(self):
        self.team.data["news_preparation"] = {
            k: self.meta.get(k)
            for k in (
                "preparation_id",
                "background_snapshot_state",
                "background_age_seconds",
                "background_cutoff",
                "preparation_seconds",
                "used_sources",
            )
        }

    def news_valid(self):
        if not self.managed:
            return True
        if self.meta.get(
            "background_snapshot_state"
        ) != "ready" or not self.worker.still_current(self.meta, self.settings):
            return False
        age = age_at(self.meta.get("background_cutoff"), self.clock())
        return age is not None and 0 <= age < self.ttl

    def window(self):
        now = self.clock()
        report = self.team.snapshot.get("overview")
        meta = self.meta or {}
        left = {"task": max(0, self.budget.deadline - monotonic())}
        if report is not None:
            age = age_at(report.get("as_of"), now, True)
            left["market"] = self.ttl - age if age is not None and age >= 0 else 0
            left["phase"] = (
                phase_left(now)
                if now.date() == self.start.date() and _phase(now) == _phase(self.start)
                else 0
            )
        if self.budget.snapshot_start is not None:
            left["research"] = self.ttl - (monotonic() - self.budget.snapshot_start)
        if self.managed:
            age = age_at(meta.get("background_cutoff"), now)
            left["news"] = (
                self.ttl - age
                if age is not None
                and age >= 0
                and meta.get("background_snapshot_state") == "ready"
                else 0
            )
        return left

    def event(self, stage, reason=None):
        meta = self.meta or {}
        self.audit["events"].append(
            dict(
                stage=stage,
                reason=reason,
                at=self.clock().isoformat(timespec="seconds"),
                state=meta.get("background_snapshot_state"),
                preparation_id=meta.get("preparation_id"),
                market_at=(self.team.snapshot.get("overview") or {}).get("as_of"),
                seconds={k: round(v, 2) for k, v in self.window().items()},
            )
        )

    def pickup(self):
        return self.worker.consume(
            self.settings, self.options, self.clock(), key=self.key
        )

    def handover(self, client, research):
        """Spend slow work first. Read the formal batch again, then timestamp fresh live reads."""
        self.budget.check()
        self.event("research_done" if not self.retired else "renewing")
        initial = self.meta
        if self.managed:
            if self.key and not self.inline:
                self.text, self.meta = self.pickup()
                if self.meta["background_snapshot_state"] == "pending":
                    wait = min(
                        90, self.budget.remaining() - 15, phase_left(self.clock()) - 15
                    )
                    if wait > 0:
                        self.event("waiting")
                        self.worker.wait_slot(self.key, wait, self.budget)
                        self.text, self.meta = self.pickup()
            state = self.meta["background_snapshot_state"]
            left = self.window()
            # One incremental repair, including a missed producer after a restart.
            # Never shift an existing cutoff or create a second task budget.
            renew = state != "pending" and (
                left["news"] <= max(self.reserve(), min(90, self.ttl / 3))
                or not self.news_valid()
            )
            if (
                not self.inline
                and (
                    self.key is not None
                    or getattr(self.settings, "schedule_id", None) is None
                )
                and (state == "pending" or renew)
                and min(left["task"], left.get("phase", 9999)) > 30
            ):
                self.event("fetch", state)
                old = self.meta
                self.text, self.meta = self.worker.manual_or_cached(
                    self.settings,
                    self.options,
                    self.clock(),
                    self.team.emit,
                    key=self.key,
                    renew=renew,
                )
                self.inline = (
                    self.meta.get("preparation_id") is None
                    and self.meta["background_snapshot_state"] != "pending"
                )
                if self.meta is not old and self.inline:
                    self.audit["inline"] = True
            age = age_at(self.meta.get("background_cutoff"), self.clock())
            if (
                self.meta["background_snapshot_state"] == "ready"
                and not self.news_valid()
            ):
                state = "stale" if age is None or not 0 <= age < self.ttl else "revised"
                self.text = None
                self.meta = dict(
                    missing_meta(
                        self.settings,
                        state,
                        age=age,
                        preparation_id=self.meta.get("preparation_id"),
                    ),
                    background_cutoff=self.meta.get("background_cutoff"),
                )
            if age is not None:
                self.meta["background_age_seconds"] = round(age, 1)
            self.record_news()
            self.team.set_feeds(self.meta)
        self.budget.check()
        report = self.team.snapshot.get("overview")
        if report and market_reason(report) == "non_trading":
            self.event("historical")
        elif (self.retired and self.options.collaborate) or (
            report is not None
            and (
                self.retired
                or not report.get("complete")
                or self.window()["market"] <= self.ttl - min(30, self.ttl / 5)
                or (
                    self.managed
                    and initial != self.meta
                    and initial.get("preparation_id") != self.meta.get("preparation_id")
                )
            )
        ):
            self.event("live_refresh")
            research = self.team.live_frame(client, self.meta or {})
        else:
            updated = self.team.refresh_before_decision(client, self.meta or {})
            if updated is not None:
                research = updated
        self.budget.check()
        self.running = True
        self.budget.round_reason = "redecision" if self.retired else "initial"
        self.event("decision")
        return self.text, self.meta, research

    def reason(self, decision=None, *, final=False):
        if self.retired is not None or not self.running:
            return None
        self.budget.check()
        left = self.window()
        report = self.team.snapshot.get("overview")
        if (
            report
            and not report.get("complete")
            and (decision or {}).get("market_reason") != "expired"
        ):
            return None
        if self.team.data.get("review", {}).get("verdict") in {"RECHECK", "BLOCK"}:
            return None
        if (
            min(left["task"], left.get("phase", 9999)) <= max(30, self.reserve())
            or self.budget.calls >= self.options.tools
            or self.budget.cost + self.budget.reserved >= self.options.tokens
            or self.budget.context.searches.deterministic
        ):
            return None
        if self.budget.context.write_started and not any(
            call.get("name") in DRAFTS
            for call in self.budget.context.audit
            if isinstance(call, dict)
        ):
            return None
        if not safe_to_discard(self.budget.context.audit) or not safe_to_discard(
            (decision or {}).get("tool_calls") or []
        ):
            return None
        if self.managed and left["news"] <= 0:
            if (
                self.key
                and not self.inline
                and self.pickup()[1]["background_snapshot_state"] == "ready"
            ):
                return "batch_ready"
            if (
                self.meta.get("background_snapshot_state") == "ready"
                and not self.inline
            ):
                return "news_expired"
            return None
        if self.managed and final and not self.news_valid() and not self.inline:
            return "news_revised"
        if left.get("market", 9999) <= 0 or left.get("research", 9999) <= 0:
            return "market_expired"
        if not final:
            reserve = self.reserve()
            if (
                left.get("market", 9999) <= reserve
                or left.get("research", 9999) <= reserve
            ):
                return "market_short"
            if left.get("news", 9999) <= reserve and not self.inline:
                return "news_short"
        return None

    def before_round(self, messages, responses):
        reason = self.reason()
        if reason:
            raise RenewDecision(reason, messages, responses)

    def retire(self, reason, decision, request, response, prompt_id):
        self.event("retired", reason)
        self.running = False
        self.prompt_id = prompt_id
        self.suppress_reason = None
        self.audit["renewals"] = 1
        self.retired = dict(
            reason=reason,
            decision=revisions.current_revision(decision),
            request=request,
            review=self.team.data.get("review"),
        )
        self.responses = response
        for name in (
            "review",
            "blocked",
            "plans",
            "plan_id",
            "revisions",
            "answer",
            "validation_passed",
        ):
            self.team.data.pop(name, None)
        self.budget.market_validator = self.budget.snapshot_validator = None
        self.budget.context.views.clear()
        self.budget.context.searches.required_verified = False
        self.team.emit(
            "stage",
            stage="research",
            message="原草案已作废，重新核验实时证据并独立决策",
        )

    def number(self, decision):
        decision = revisions.current_revision(decision)
        if self.retired:
            old = self.retired["decision"]["plan_revisions"]
            old[-1]["status"] = (
                "superseded"
                if decision["plan_revisions"][-1]["actions"]
                else "withdrawn"
            )
            decision["plan_revisions"] = old + [
                dict(
                    row,
                    revision=n,
                    supersedes=n - 1,
                    stage="redecision" if n == len(old) + 1 else row["stage"],
                )
                for n, row in enumerate(decision["plan_revisions"], len(old) + 1)
            ]
        return decision

    def finish(self, decision):
        self.running = False
        fresh = self.news_valid()
        left = self.window()
        self.event("final")
        self.audit["remaining"] = round(max(0, min(left.values())), 2)
        if self.managed:
            prep = self.team.data["news_preparation"]
            age = age_at(prep.get("background_cutoff"), self.clock())
            fresh = fresh and left["news"] > 0
            prep.update(
                write_eligible=fresh,
                decision_age_seconds=round(age, 1) if age is not None else None,
            )
            self.budget.snapshot_validator = self.news_valid
        issue = self.suppress_reason
        if left.get("phase", 1) <= 0 or left.get("market", 1) <= 0:
            issue = (
                "任务已跨交易阶段" if left["phase"] <= 0 else "行情已过期或时间无法核验"
            )
            report = self.team.snapshot.get("overview") or {}
            code = decision.get("market_reason") or market_reason(
                report, "超过有效期" if report.get("as_of") else "时间无法核验"
            )
            decision["market_reason"] = "phase" if left["phase"] <= 0 else code
            if code in {"upstream", "non_trading", "watch_changed"}:
                issue = "自选行情采集或清单核验未通过"
            decision["missing_required_tools"] = sorted(
                set(decision.get("missing_required_tools") or []) | {"gotdx_overview"}
            )
            decision["data_validation_passed"] = self.team.data["validation_passed"] = (
                False
            )
            self.team.data.setdefault("market_data_state", {}).update(
                fresh=False, write_eligible_market=False
            )
        elif left.get("research", 1) <= 0:
            issue = "研究快照已过期，需重新核验"
        elif not fresh:
            issue = "后台资讯快照未就绪、已修订或过期，写操作需新鲜证据与新决策"
        elif left["task"] <= 0:
            issue = "任务时段已结束"
        plans = self.team.data.get("plans")
        if issue and plans:
            decision["review_block"] = self.team.data["blocked"] = issue
            decision["plan_revisions"][-1]["status"] = "blocked"
        self.audit["eligible"] = bool(
            not issue
            and not decision.get("review_block")
            and decision.get("data_validation_passed")
        )
        if issue:
            self.audit["reason"] = issue
        if plans and self.audit["eligible"]:
            self.budget.deadline = min(
                self.budget.deadline, monotonic() + min(left.values())
            )
        self.budget.check()
