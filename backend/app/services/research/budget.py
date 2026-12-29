"""One shared budget across news threads, research, corrections and action review."""

from __future__ import annotations

import json
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from threading import Lock
from time import monotonic
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

from app.services.runs.news_context import NewsContext
from app.services.runs.tool_context import MainContext
from app.services.token_estimator import estimate_messages_tokens, estimate_text_tokens


class ShadowSpec(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    model: str = Field(default="", max_length=128)
    strategy: str = Field(min_length=2, max_length=2000)


class Options(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    collaborate: bool = False
    models: dict[
        Literal["market", "stocks", "holdings", "review", "jin10", "cls"],
        Annotated[str, Field(min_length=1, max_length=128)],
    ] = Field(default_factory=dict)
    variants: list[ShadowSpec] = Field(default_factory=list, max_length=3)
    auto_shadow: bool = False
    incremental: bool = True
    parallel: bool = True
    memory: bool = True
    seconds: int = Field(900, ge=30, le=5400)
    tokens: int = Field(500000, ge=2048, le=5000000)
    tools: int = Field(100, ge=5, le=500)
    repeats: int = Field(5, ge=2, le=50)
    max_age: int = Field(600, ge=15, le=1800)
    max_orders: int = Field(5, ge=1, le=50)
    effort: Literal["low", "medium", "high", "max"] = "medium"


class BudgetExceeded(RuntimeError):
    pass


class ContextBudgetExceeded(BudgetExceeded):
    """A deterministic refusal. Retrying the entire schedule cannot resolve it."""


scope: ContextVar[Budget | None] = ContextVar("agent_budget", default=None)
role: ContextVar[str] = ContextVar("agent_role", default="strategy")


@contextmanager
def stage(name):
    token = role.set(name)
    try:
        yield
    finally:
        role.reset(token)


class Budget:
    def __init__(self, options: Options, cancel=None):
        self.options, self.cancel = options, cancel
        self.start = monotonic()
        self.deadline = self.start + options.seconds
        self.snapshot_start = None
        self.prompt_limit = None
        self.context = MainContext()
        self.retry_check = None
        self.evidence_cycle = None
        self.round_reason = "initial"
        self.seen_calls = set()
        self.repeat_counts = {}
        self.snapshot_validator = None
        self.market_validator = None
        self.watch_batch = None
        self.lock = Lock()
        self.cost = self.calls = self.reserved = 0
        self.repetitions = {}
        self.metrics = {}
        self.news = NewsContext()
        self.news_steps = []
        self.publish_news = None
        self.yield_warm = None
        self.stop = None
        self.events = []
        self.active = {}
        self.tools_by_role = {}

    def check(self):
        if self.yield_warm is not None and self.yield_warm.is_set():
            raise BudgetExceeded("预热已让位给正式资讯批次")
        if self.cancel is not None and self.cancel.is_set():
            from app.services.llm_service import LLMStreamCancelled

            raise LLMStreamCancelled("运行已被用户中止。")
        if monotonic() >= min(self.deadline, self.start + self.options.seconds):
            self.stop = "超出任务时间预算"
        if self.cost > self.options.tokens:
            self.stop = "超出任务 Token 预算"
        if self.stop:
            raise BudgetExceeded(self.stop)

    def limit_seconds(self, seconds):
        self.deadline = min(self.deadline, self.start + max(0, seconds))

    def remaining(self):
        self.check()
        return max(
            0.0, min(self.deadline, self.start + self.options.seconds) - monotonic()
        )

    def before_execution(self):
        self.check()
        if self.watch_batch is not None:
            self.watch_batch.before_send()
        # Revision verification may wait on SQLite. Recheck both clocks AFTER it.
        if self.snapshot_validator is not None and not self.snapshot_validator():
            self.stop = "后台资讯版本已改变，写操作需重新研究"
        if self.market_validator is not None:
            self.stop = self.stop or self.market_validator()
        if (
            self.snapshot_start is not None
            and monotonic() - self.snapshot_start >= self.options.max_age
        ):
            self.stop = self.stop or "研究快照超过有效期，需重新核验"
        self.check()

    def tool(self, name, args):
        import json

        with self.lock:
            self.check()
            if self.calls >= self.options.tools:
                self.stop = "超出工具调用预算"
            # Never replay cached responses for time-sensitive account or order reads.
            if name in (
                "mx_query_market",
                "mx_search_news",
                "mx_screen_stocks",
                "memory_read",
            ):
                key = (name, json.dumps(args, ensure_ascii=False, sort_keys=True))
                self.repetitions[key] = self.repetitions.get(key, 0) + 1
                if self.repetitions[key] > self.options.repeats:
                    self.stop = f"同参数调用过多，已中止 {name}"
            self.check()
            key = (role.get(), name, json.dumps(args, ensure_ascii=False, sort_keys=True, default=str))
            if key in self.seen_calls:
                self.repeat_counts[name] = self.repeat_counts.get(name, 0) + 1
            self.seen_calls.add(key)
            self.calls += 1
            actor = role.get()
            self.tools_by_role[actor] = self.tools_by_role.get(actor, 0) + 1
            self._event(actor, "tool", name)

    def _event(self, actor, kind, name):
        self.events.append(
            dict(
                role=actor,
                kind=kind,
                name=name,
                ms=round((monotonic() - self.start) * 1000),
            )
        )
        self.events = self.events[-200:]

    def main_active(self):
        return role.get() == "strategy" and self.prompt_limit is not None

    def recover_context(self, body):
        """One smaller read-only provider retry. No tool or run is replayed."""
        ctx = self.context
        if (
            ctx.recovered
            or ctx.write_started
            or self.stop
            or (
                self.snapshot_start is not None
                and monotonic() - self.snapshot_start >= self.options.max_age
            )
            or (self.retry_check and not self.retry_check())
            or (self.market_validator and self.market_validator())
            or (self.snapshot_validator and not self.snapshot_validator())
        ):
            return False
        self.check()
        original = estimate_messages_tokens(body["messages"])
        reduced, _ = ctx.fit(body["messages"], original * 3 // 4)
        if estimate_messages_tokens(reduced) >= original:
            return False
        ctx.recovered = True
        body["messages"][:] = reduced
        return True

    def transport(self, send, **kwargs):

        body = kwargs["payload"]
        tools = (
            estimate_text_tokens(json.dumps(body["tools"], ensure_ascii=False))
            if body.get("tools")
            else 0
        )
        trace = None
        if self.main_active():
            with self.lock:
                self.check()
                room = (
                    min(
                        self.prompt_limit,
                        self.options.tokens - self.cost - self.reserved,
                    )
                    - tools
                )
            # Do not hold the shared reservation lock while projecting large inputs.
            messages = body.get("messages", [])
            fitted, breakdown = self.context.fit(messages, room)
            messages[:] = fitted
            body = kwargs["payload"] = {**body, "messages": fitted}
            trace = dict(
                limit=self.prompt_limit,
                definitions=tools,
                messages=breakdown,
                status="blocked",
                reason=None,
            )
        message_tokens = estimate_messages_tokens(body.get("messages", []))
        estimate = message_tokens + tools
        with self.lock:
            self.check()
            detail = (
                f"（消息 {message_tokens}，工具 {tools}，已用 {self.cost}，"
                f"并发预留 {self.reserved}，总预算 {self.options.tokens}）"
            )
            if trace is not None:
                trace.update(
                    input=estimate,
                    used=self.cost,
                    reserved=self.reserved,
                    remaining=self.options.tokens - self.cost - self.reserved,
                )
                trace["request_reason"] = self.round_reason
                if self.evidence_cycle:
                    trace["seconds_left"] = {k:round(v, 1) for k,v in self.evidence_cycle.window().items()}
                self.context.rounds.append(trace)
                if estimate > self.prompt_limit:
                    self.stop = (
                        f"主模型单次请求超过目标上下文预算 {self.prompt_limit}，未发送请求"
                        + detail
                    )
                    trace["reason"] = "context"
                    raise ContextBudgetExceeded(self.stop)
            if self.cost + self.reserved + estimate > self.options.tokens:
                self.stop = "剩余 Token 预算不足以发送下一次请求" + detail
                if trace is not None:
                    trace["reason"] = "total"
                raise ContextBudgetExceeded(self.stop)
            if trace is not None:
                trace["status"] = "sent"
            self.reserved += estimate
            actor = role.get()
            self.active[actor] = self.active.get(actor, 0) + 1
            self._event(actor, "start", str(body.get("model", ""))[:128])
        start = monotonic()
        kwargs["timeout_seconds"] = min(
            kwargs["timeout_seconds"],
            max(0.001, self.deadline - start),
        )
        response = None
        try:
            response = send(**kwargs)
            return response
        except Exception as exc:
            if trace is not None:
                with self.lock:
                    trace["reason"] = (
                        "provider_context"
                        if getattr(exc, "error_code", None) == "context_overflow"
                        else "upstream"
                    )
            raise
        finally:
            usage = (response or {}).get("usage") or {}

            def read(*names):
                for name in names:
                    try:
                        if usage.get(name) is not None:
                            return max(0, int(usage[name]))
                    except (ValueError, TypeError, AttributeError, OverflowError):
                        pass
                return None

            inp = read("prompt_tokens", "input_tokens")
            out = read("completion_tokens", "output_tokens")
            used = read("total_tokens") or (
                (inp or 0) + (out or 0) if inp is not None and out is not None else 0
            )
            value = (
                used
                if used > 0
                else estimate
                + estimate_text_tokens(
                    json.dumps((response or {}).get("choices", []), ensure_ascii=False)
                )
            )
            with self.lock:
                self.reserved -= estimate
                self.active[actor] -= 1
                self._event(
                    actor,
                    "failed" if response is None else "done",
                    str(body.get("model", ""))[:128],
                )
                self.cost += value
                if actor == "strategy" and response is not None:
                    self.news.observe(body.get("messages", []))
                metric = self.metrics.setdefault(
                    role.get(),
                    dict(
                        requests=0,
                        ms=0,
                        tokens=0,
                        estimated=False,
                        failures=0,
                        failed_tokens=0,
                        max_input_estimate=0,
                        efforts=[],
                    ),
                )
                if trace is not None:
                    trace.update(
                        elapsed_ms=round((monotonic() - start) * 1000),
                        status="failed" if response is None else "done",
                        tokens=value,
                        estimated=used <= 0,
                    )
                for key, part in (("input_tokens", inp), ("output_tokens", out)):
                    if part is None or metric.get(key, 0) is None:
                        metric[key] = None
                    else:
                        metric[key] = metric.get(key, 0) + part
                metric["requests"] += 1
                metric["ms"] += round((monotonic() - start) * 1000)
                metric["tokens"] += value
                metric["estimated"] |= used <= 0
                metric["failures"] += int(response is None)
                metric["failed_tokens"] += value if response is None else 0
                metric["max_input_estimate"] = max(
                    metric["max_input_estimate"], estimate
                )
                effort = body.get("reasoning_effort") or "default"
                if effort not in metric["efforts"]:
                    metric["efforts"].append(effort)
            if response is not None:
                self.check()

    def report(self):
        with self.lock:
            return dict(
                seconds=round(monotonic() - self.start, 2),
                tokens=self.cost,
                news=self.news.report(),
                news_steps=deepcopy(self.news_steps),
                tools=self.calls,
                stages={
                    k: {**v, "efforts": list(v["efforts"])}
                    for k, v in self.metrics.items()
                },
                active=[name for name, n in self.active.items() if n],
                tool_counts=dict(self.tools_by_role),
                repeat_counts=dict(self.repeat_counts),
                memory_reads=deepcopy(self.context.memory_reads.records),
                events=list(self.events),
                stop=self.stop,
                context_rounds=deepcopy(self.context.rounds),
                mx_news_verified=self.context.searches.required_verified,
                mx_news=self.context.searches.report(self.context.rounds),
            )


def transport(send, **kwargs):
    budget = scope.get()
    return budget.transport(send, **kwargs) if budget else send(**kwargs)


# Runs already serialize inside AniuService. This registry stores only live counters.
_live: dict[int, Budget] = {}
_live_lock = Lock()


def track(run_id: int, budget: Budget | None):
    with _live_lock:
        if budget:
            _live[run_id] = budget
        else:
            _live.pop(run_id, None)


def live_reports():
    with _live_lock:
        return [dict(run_id=rid, **b.report()) for rid, b in _live.items()]
