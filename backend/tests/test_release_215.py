"""Synthetic same-size replays and safety boundaries, without private prompts or live IO."""

import json
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from app.services.aniu_service import aniu_service
from app.services.llm_service import LLMErrorCode, LLMUpstreamError, llm_service
from app.services.research.budget import (
    Budget,
    ContextBudgetExceeded,
    Options,
    scope,
)
from app.services.runs.tool_context import NEWS, SCREEN, Evidence, MainContext
from app.services.token_estimator import estimate_messages_tokens as cnt
from app.services.token_estimator import estimate_text_tokens as txt
from skills.mx_core.execution import mx_execution_service as mx


def js(x):
    return json.dumps(x, ensure_ascii=False, separators=(",", ":"))


def synthetic(n, is_screen):
    rows = []
    mk = (
        (
            lambda i: {
                "code": f"{i:06d}",
                "name": "模拟样本",
                "day": "2026-12-25",
                "vol": 12565,
                "industry": "合成数据",
                "close": 11.8,
                "amount": 928233.0,
                "change": 0.25,
            }
        )
        if is_screen
        else (
            lambda i: {
                "id": f"N{i}",
                "title": "合成样本",
                "content": "模拟新闻正文" * 35,
            }
        )
    )
    body = {"status": 0, "data": {"rows": rows}, "extra": ""}
    cur = len(js(body).encode())
    for i in range(1, 50000):
        t = mk(i)
        size = len(js(t).encode()) + int(i > 1)
        if size + cur > n:
            break
        rows.append(t)
        cur += size
    body["extra"] = "a" * (n - cur)
    assert len(js(body).encode()) == n
    return body


@pytest.mark.parametrize(
    "prev,news,screen",
    [(99426, 22716, 665365), (106333, 21611, 1108822), (87662, 0, 57635)],
)
def test_same_size_multitool(prev, news, screen):
    results = {}
    client = SimpleNamespace(
        screen_stocks=lambda _: synthetic(screen, True),
        search_news=lambda _: synthetic(news, False),
    )
    for name, call in [
        ("mx_screen_stocks", mx._handle_screen_stocks),
        ("mx_search_news", mx._handle_search_news),
    ]:
        if name == "mx_search_news" and not news:
            continue
        results[name] = call(
            client=client, app_settings=None, arguments={"query": "合成验证"}
        )
    names = list(reversed(list(results)))
    tools = [{"function": {"name": k, "description": ""}} for k in names]
    tools[0]["function"]["description"] = "测" * (
        3118 - txt(json.dumps(tools, ensure_ascii=False))
    )
    defs = txt(json.dumps(tools, ensure_ascii=False))
    initial = [dict(role="user", content="")]
    initial[0]["content"] = "例" * (prev - defs - cnt(initial))
    assert cnt(initial) + defs == prev and defs == 3118
    budget = Budget(Options(tokens=5000000))
    budget.prompt_limit = 111411
    attempted = []
    sent = []

    def fake_send(**kw):
        sent.append(1)
        if len(sent) == 1:
            message = {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "type": "function",
                        "id": f"call-{i}",
                        "function": {"name": name, "arguments": '{"query":"合成验证"}'},
                    }
                    for i, name in enumerate(names)
                ],
            }
        else:
            message = {"role": "assistant", "content": "合成任务结束"}
        return dict(choices=[dict(message=message)], usage={"total_tokens": 1000})

    def local(**kw):
        attempted.append(cnt(kw["payload"]["messages"]) + defs)
        return budget.transport(fake_send, **kw)

    ctx = scope.set(budget)
    try:
        with patch.object(llm_service, "_call_llm_stream", local):
            out = llm_service._agent_loop(
                model="synthetic",
                base_url="",
                api_key="",
                initial_messages=initial,
                run_type="analysis",
                timeout_seconds=20,
                tools_override=tools,
                tool_executor=lambda name, args, tool_call_id=None: results[name],
            )
        assert out["tool_history"][-1]["result"] is results[SCREEN]
        assert len(sent) == 2 and attempted[0] == prev
        rounds = budget.report()["context_rounds"]
        assert rounds[1]["input"] <= 111411 and rounds[0]["input"] == prev
        assert rounds[1]["definitions"] == 3118
        by_tool = [m for m in rounds[1]["messages"] if m["role"] == "tool"]
        assert [m["tool"] for m in by_tool] == names and all(
            m["shown"] and m["before"] > m["after"] for m in by_tool
        )
        assert [m["call_id"] for m in by_tool] == [
            f"call-{i}" for i in range(len(names))
        ]
        assert "模拟样本" not in js(rounds)
        assert out["messages"][0] == initial[0]
        print("replay", screen, prev, rounds[1]["input"], [m["shown"] for m in by_tool])
    finally:
        scope.reset(ctx)


def make_budget(limit=111411):
    b = Budget(Options(tokens=5000000, max_age=300))
    b.prompt_limit = limit
    return b


@pytest.mark.parametrize("size", [111410, 111411, 111412])
def test_exact_send_boundary(size):
    b = make_budget()
    body = {"messages": [dict(role="user", content="")], "tools": [{"name": "测试"}]}
    body["messages"][0]["content"] = "测" * (
        size
        - cnt(body["messages"])
        - txt(json.dumps(body["tools"], ensure_ascii=False))
    )
    send = Mock(return_value={"usage": {"input_tokens": 100, "output_tokens": 7}})
    if size > 111411:
        with pytest.raises(ContextBudgetExceeded, match="未发送请求"):
            b.transport(send, payload=body, timeout_seconds=10)
        send.assert_not_called()
        assert b.cost == 0 and not b.metrics
    else:
        b.transport(send, payload=body, timeout_seconds=10)
        send.assert_called_once()
        assert b.cost == 107 and b.metrics["strategy"]["input_tokens"] == 100
    r = b.report()["context_rounds"][0]
    assert r["input"] == size and r["status"] == (
        "blocked" if size > 111411 else "done"
    )


@pytest.mark.parametrize("reserved", [0, 100])
def test_total_including_concurrent_reservation(reserved):
    b = make_budget()
    b.cost = b.options.tokens - reserved - 10
    b.reserved = reserved
    send = Mock()
    with pytest.raises(ContextBudgetExceeded, match="剩余 Token"):
        b.transport(
            send,
            payload={"messages": [dict(role="user", content="正文" * 100)]},
            timeout_seconds=5,
        )
    assert b.reserved == reserved and not send.called
    assert b.report()["context_rounds"][0]["reason"] == "total"


def view(name, data):
    return Evidence(name, js({"ok": True, "tool_name": name, "result": {"data": data}}))


def test_nested_screen_balances_sectors_and_risks_in_provider_order():
    rows = [
        {
            "SECURITY_CODE": f"{i:06}",
            "股票简称": "模拟",
            "所属行业": "A",
            "成交量": 0,
            "交易日期": "2026-12-25",
            "涨跌幅": 1,
        }
        for i in range(400)
    ]
    rows += [
        rows[0],
        {**rows[0], "涨跌幅": -3, "反证": "减持"},
        {**rows[1], "所属行业": "B"},
    ]
    raw = {
        "data": js(
            {
                "partialResults": {"rows": [{"code": "bad"}]},
                "allResults": {
                    "result": {"total": 501, "hasMore": True, "dataList": rows}
                },
            }
        )
    }
    obj = json.loads(view(SCREEN, raw).render(750))
    assert obj["received"] == 403 and obj["duplicates"] == 1 and obj["groups"] == 2
    assert obj["metadata"]["total"] == 501 and obj["partial"] and obj["omitted"] > 0
    assert obj["shown"] + obj["omitted"] == 402
    assert [r["#"] for r in obj["rows"]][-2:] == [402, 403]
    assert obj["rows"][-2]["risk"] == "减持" and obj["rows"][-1]["sector"] == "B"
    assert obj["rows"][0]["volume"] == 0 and obj["rows"][0]["date"] == "2026-12-25"


def test_news_dedup_never_merges_other_sources_corrections_or_versions():
    row = dict(source="A", publishTime="10:10", title="同一标题", content="公告")
    correction = {
        **row,
        "revision": 2,
        "content": "ab文" * 500 + "更正：否认传闻" + "x" * 500,
    }
    items = [
        row,
        row,
        {**row, "source": "B"},
        correction,
        {**row, "publishTime": "10:15"},
    ]
    obj = json.loads(view(NEWS, {"newsList": items}).default)
    assert obj["shown"] == 4 and obj["duplicates"] == 1
    assert [item["#"] for item in obj["rows"]] == [1, 3, 4, 5]
    assert obj["rows"][2]["revision"] == 2 and "否认传闻" in obj["rows"][2]["body"]
    assert obj["rows"][3]["time"] == "10:15" and len(obj["rows"][2]["body"]) < 450


@pytest.mark.parametrize("name", [NEWS, SCREEN])
def test_empty_missing_and_partial_are_not_invented(name):
    from app.services.runs.requirements import _tool_result_has_valid_payload

    ctx = MainContext()
    raw = dict(ok=True, tool_name=name, result={"data": {"rows": [{}, None]}})
    call = {"name": name, "id": "t", "result": raw}
    v = json.loads(ctx.register(call, js(raw)))
    assert (
        not v["ok"] and v["invalid"] == 2 and not _tool_result_has_valid_payload(call)
    )
    partial = {"title": "仅标题"} if name == NEWS else {"name": "仅名称"}
    obj = json.loads(view(name, {"partialResults": {"dataList": [partial]}}).default)
    assert obj["shown"] == 1
    assert obj["metadata"]["preview"] and 1 in obj["missing"].values()
    assert not json.loads(view(name, []).default)["rows"]


@pytest.mark.parametrize(
    "name",
    [
        "mx_get_positions",
        "mx_get_self_selects",
        "mx_get_balance",
        "mx_get_orders",
        "mx_moni_trade",
        "mx_moni_cancel",
        "mx_manage_self_select",
        "memory_read",
    ],
)
def test_protected_evidence_is_never_shortened(name):
    b = make_budget(100)
    raw = js({"ok": True, "result": {"rows": ["原件" * 1000]}})
    text = b.context.register(dict(name=name, id="id"), raw)
    assert text == raw
    messages = [dict(role="tool", tool_call_id="id", content=text)]
    send = Mock()
    with pytest.raises(ContextBudgetExceeded):
        b.transport(send, payload={"messages": messages}, timeout_seconds=10)
    assert messages[0]["content"] == raw and not send.called
    assert b.report()["context_rounds"][0]["messages"][0]["tool"] == name


def test_history_and_authority_in_corrections():
    b = make_budget(500)
    ctx = b.context
    old = "旧任务" * 700
    ctx.history.add(old)
    msgs = [
        dict(role="system", content="完整规则"),
        dict(role="user", content=old),
        dict(role="assistant", content="权威报告 UNKNOWN"),
        dict(role="user", content="当前完整任务"),
        dict(
            role="assistant",
            content="",
            reasoning_content="续接",
            tool_calls=[dict(id="x")],
        ),
        dict(role="tool", tool_call_id="x", content="已核对全部持仓"),
        dict(role="user", content="追加复核"),
    ]
    fitted, details = ctx.fit(msgs, 500)
    assert (
        fitted[0] == msgs[0]
        and fitted[2:] == msgs[2:]
        and details[1]["before"] > details[1]["after"]
    )
    assert old == msgs[1]["content"] and cnt(fitted) < 500
    settings = SimpleNamespace(system_prompt="完整策略", llm_model="test")
    r = llm_service.build_request_payload_from_messages(
        app_settings=settings, messages=msgs[1:]
    )
    again = llm_service.build_request_payload_from_messages(
        app_settings=settings, messages=r["messages"]
    )
    assert r["messages"] == again["messages"]


@pytest.mark.parametrize("scenario", ["fresh", "stale", "write", "market", "news"])
def test_provider_recovery_at_most_once_only_before_writes_and_while_fresh(scenario):
    b = make_budget()
    old = "旧记录" * 500
    b.context.history.add(old)
    b.context.write_started = scenario == "write"
    if scenario == "stale":
        b.snapshot_start = b.start - 400
    if scenario == "market":
        b.market_validator = lambda: "过期"
    if scenario == "news":
        b.retry_check = lambda: False
    err = LLMUpstreamError(
        "too large", status_code=400, error_code=LLMErrorCode.CONTEXT_OVERFLOW
    )
    token = scope.set(b)
    try:
        with patch.object(llm_service, "_consume_llm_stream", side_effect=err) as send:
            with pytest.raises(ContextBudgetExceeded):
                llm_service._agent_loop(
                    model="m",
                    initial_messages=[
                        dict(role="user", content=old),
                        dict(role="user", content="当次要求"),
                    ],
                    run_type="analysis",
                    base_url="",
                    api_key="",
                    timeout_seconds=10,
                    tools_override=[],
                    tool_executor=Mock(),
                )
            assert send.call_count == (2 if scenario == "fresh" else 1)
            assert (
                send.call_args.kwargs["payload"]["messages"][-1]["content"]
                == "当次要求"
            )
            assert all(
                x["reason"] == "provider_context" for x in b.report()["context_rounds"]
            )
    finally:
        scope.reset(token)


def test_failed_bodies_omitted_while_facts_retained():
    def event(role, rid, txt, **meta):
        return SimpleNamespace(
            source="automation_run",
            role=role,
            run_id=rid,
            content=txt,
            meta_payload=meta,
        )

    old = event("user", 1, "全量历史" * 6000, schedule_id=41)
    records = [
        old,
        event(
            "assistant", 1, "失败", status="failed", failure_facts={"order": "UNKNOWN"}
        ),
        event("user", 2, "重要任务"),
        event(
            "assistant",
            2,
            "新报告",
            status="completed",
            execution_report={"action": "verified"},
        ),
        event("user", 3, "完整任务"),
    ]
    m = aniu_service._build_persistent_session_history_messages(records)
    assert old.content == "全量历史" * 6000 and "全量历史" not in js(m)
    assert (
        m[-1]["content"] == "完整任务" and "重要任务" in js(m) and "verified" in js(m)
    )
    assert "UNKNOWN" in js(m) and "禁止盲目重试" in js(m)


def test_day_attempts_do_not_displace_first_analysis(api):
    from datetime import datetime, timedelta

    from app.db.database import session_scope
    from app.db.models import StrategyRun
    from app.services.service_values import SHANGHAI_TZ

    now = datetime(2026, 12, 27, 12, tzinfo=SHANGHAI_TZ)
    with session_scope() as db:
        for status, days in [("failed", 0), ("failed", 0), ("completed", 1)]:
            db.add(
                StrategyRun(
                    run_type="analysis",
                    status=status,
                    started_at=now - timedelta(days=days),
                )
            )
        db.flush()
        ctx = aniu_service._build_daily_run_context(
            db=db,
            run_id=500,
            current_time=now,
            run_type="analysis",
            market_day_type="non_trading",
        )
        assert ctx["analysis_call_index"] == 1 and ctx["call_index"] == 3


@pytest.mark.parametrize("mode", ["budget", "network", "intent", "execution"])
def test_schedule_failure_archives_completed_usage_raw_tools_and_stops_unsafe_retry(
    api, monkeypatch, mode
):
    from datetime import datetime, timedelta, timezone

    import app.services.aniu_service as module
    from app.db.database import session_scope
    from app.db.models import ResearchRecord, SelfSelectIntent, StrategySchedule
    from app.services.runs.failed import slot_identity

    now = datetime.now(timezone.utc)
    due = now - timedelta(seconds=3)
    with session_scope() as db:
        settings = aniu_service.get_or_create_settings(db)
        settings.mx_api_key = "test"
        schedule = StrategySchedule(
            name="sim",
            run_type="analysis",
            cron_expression="0 12 * * *",
            enabled=True,
            timeout_seconds=1800,
            next_run_at=due,
        )
        db.add(schedule)
        db.flush()
        sid = schedule.id
    monkeypatch.setattr(
        module.trading_calendar_service, "is_trading_day", lambda _: False
    )
    monkeypatch.setattr(
        aniu_service,
        "_safe_compute_next_run_at",
        lambda *a, **kw: now + timedelta(days=1),
    )
    rid, settings = aniu_service._prepare_run("schedule", sid)
    monkeypatch.setattr(module, "MXClient", Mock())
    monkeypatch.setattr(
        aniu_service, "_prefetch_analysis_context", lambda **kw: (None, None)
    )
    for name in ("collect", "refresh_before_decision", "validate", "recheck_watch"):
        monkeypatch.setattr(module.Team, name, lambda *a, **kw: None)

    def run(**kw):
        b = scope.get()
        b.prompt_limit = 400
        for _ in range(2):
            b.transport(
                lambda **k: {"usage": {"prompt_tokens": 100, "completion_tokens": 9}},
                payload={"messages": [{"role": "user", "content": "简短"}]},
                timeout_seconds=5,
            )
        raw = dict(
            ok=True,
            tool_name=SCREEN,
            result={"data": {"rows": [{"name": "合成验证", "code": "000000"}]}},
        )
        b.context.register(dict(name=SCREEN, id="sample", result=raw), js(raw))
        if mode == "budget":
            b.transport(
                Mock(),
                payload={"messages": [{"role": "user", "content": "超限" * 400}]},
                timeout_seconds=5,
            )
        if mode == "intent":
            with session_scope() as db:
                db.add(
                    SelfSelectIntent(
                        symbol="000000", operation="ADD", run_id=rid, status="unknown"
                    )
                )
        if mode == "execution":
            from test_automation_session import _required_read_tool_calls

            return (
                {
                    "tool_calls": _required_read_tool_calls("analysis"),
                    "final_answer": "完成",
                },
                {},
                {},
                {},
            )
        raise RuntimeError("network")

    monkeypatch.setattr(aniu_service, "_run_agent_with_optional_tool_executor", run)
    execute = Mock(side_effect=RuntimeError("execution"))
    monkeypatch.setattr(module.actions, "execute_decision", execute)
    with pytest.raises(
        RuntimeError,
        match={"budget": "单次请求", "execution": "execution"}.get(mode, "network"),
    ):
        aniu_service._run_body(
            run_id=rid,
            settings_snapshot=settings,
            trigger_source="schedule",
            schedule_id=sid,
        )
    assert execute.call_count == int(mode == "execution")
    with session_scope() as db:
        s = db.get(StrategySchedule, sid)
        assert bool(s.retry_after_at) == (mode == "network")
        data = db.get(ResearchRecord, rid).payload
        assert data["usage"]["stages"]["strategy"]["requests"] == 2
        if mode == "network":
            link = slot_identity(db, sid, None, settings["slot_deadline"], 1)
            assert (
                link["prior_run"] == rid
                and link["original_due"] == settings["slot"]["original_due"]
            )
        r = aniu_service.get_run(db, rid)
        assert (r.input_tokens, r.output_tokens, r.total_tokens, r.api_call_count) == (
            200,
            18,
            218,
            1,
        )
        assert r.skill_payloads["audit_only"] and "合成验证" in js(r.skill_payloads)
        assert "合成验证" not in js(data["usage"])
        assert r.status == "failed" and r.metrics_status == "partial"


def test_retry_yields_to_inflight_batch_without_extending_deadline(monkeypatch):
    from datetime import datetime, timedelta, timezone

    from app.services.research.news_preparation import NewsPreparationService, profile
    from app.services.service_values import SHANGHAI_TZ

    worker = NewsPreparationService()
    settings = SimpleNamespace(cls_api_base_url="test")
    options = Options(max_age=300)
    monkeypatch.setattr(worker, "_profile_for", lambda db: (settings, options))
    due = datetime(2026, 12, 27, 4, tzinfo=timezone.utc)
    end = due + timedelta(minutes=20)
    key = (profile(settings, options), f"1:{due.isoformat()}:slot")
    worker.inflight = key
    worker.attempted[key] = due.timestamp()
    assert not worker.defer_retry(None, 1, due, end, due)
    worker.active = True
    worker.cache = (
        key[0],
        due.astimezone(SHANGHAI_TZ) - timedelta(seconds=497),
        1,
        "旧内容",
        {},
        "ready",
        1,
    )
    assert worker.defer_retry(None, 1, due, end, due)
    assert not worker.defer_retry(None, 2, due, end, due)
    assert not worker.defer_retry(None, 1, due, end, due + timedelta(seconds=91))
    assert not worker.defer_retry(None, 1, due, due + timedelta(seconds=10), due)
    assert (
        worker.consume(settings, options, due.astimezone(SHANGHAI_TZ))[1][
            "background_snapshot_state"
        ]
        == "stale"
    )
    worker.inflight = None
    assert not worker.defer_retry(None, 1, due, end, due)


@pytest.mark.parametrize(
    "data", [{"data": {"rows": [{"name": "仅名称"}]}}, {"other": "超长内容" * 20000}]
)
def test_unreadable_news_does_not_count_as_verified(data):
    from app.services.runs.requirements import _tool_result_has_valid_payload

    raw = {"ok": True, "tool_name": NEWS, "result": data}
    call = dict(name=NEWS, id="n", result=raw)
    ctx = MainContext()
    preview = ctx.register(call, js(raw))
    assert not _tool_result_has_valid_payload(call)
    assert (
        not json.loads(preview)["ok"]
        and txt(preview) < 2000
        and ctx.audit[0]["result"] == raw
    )


def test_dated_fields_keep_units_and_provider_timestamp():
    key = "010000_CHG<70>{2026-12-25}"
    raw = {
        "data": {
            "executionTime": "2026-12-27 12:00:00",
            "securityCount": 30,
            "allResults": {
                "result": {"dataList": [{"SECURITY_CODE": "000000", key: "-3%"}]}
            },
        }
    }
    result = json.loads(view(SCREEN, raw).default)
    assert result["metadata"]["securityCount"] == 30 and result["metadata"][
        "executionTime"
    ].startswith("2026-12-27")
    assert result["rows"][0]["date"] == "2026-12-25"
    assert result["rows"][0]["change@" + key] == "-3%"


def test_later_correction_refits_pairs_and_all_definitions():
    b = make_budget(3200)
    raw = js({"ok": True, "result": synthetic(57635, True)})
    msg = b.context.register({"name": SCREEN, "id": "r"}, raw)
    messages = [
        dict(role="system", content="完整策略"),
        dict(role="user", content="任务"),
        dict(role="assistant", content="", tool_calls=[dict(id="r")]),
        dict(role="tool", tool_call_id="r", content=msg),
    ]
    sent = []

    def send(**kw):
        sent.append(kw["payload"])
        return {"usage": {"total_tokens": 3800}}

    for step in ("", "补查" * 300, "复核" * 420):
        if step:
            messages.append(dict(role="user", content=step))
        b.transport(
            send,
            payload=dict(messages=messages, tools=[dict(name="全部工具")]),
            timeout_seconds=30,
        )
    rounds = b.report()["context_rounds"]
    sizes = [r["messages"][3]["shown"] for r in rounds]
    assert sizes[0] > sizes[1] > sizes[2] > 0 and all(
        r["input"] <= 3200 for r in rounds
    )
    for p in sent:
        assert (
            p["messages"][2]["tool_calls"][0]["id"] == p["messages"][3]["tool_call_id"]
        )
        assert p["tools"] == [dict(name="全部工具")]
    assert len(sent[0]["messages"]) == 4 and len(sent[2]["messages"]) == 6


def test_identical_news_version_with_changed_revision_or_body_cannot_reference():
    from app.services.runs import news_context
    from datetime import datetime

    def turn(rev, text):
        body = "同一来源" + text
        meta = dict(
            feed_revision=rev * 64, analysis_text=text, diagnosis_version="a" * 64
        )
        item = news_context.describe("jin10", body, meta, datetime(2026, 12, 27))
        return dict(role="user", content=body), [dict(item, start=0)]

    rows = [turn("a", "正文" * 100), turn("b", "正文" * 100), turn("b", "更正" * 100)]
    before = js(rows)
    news_context.NewsContext().compact(rows)
    assert js(rows) == before


def test_non_stream_retries_count_as_separate_attempts(monkeypatch):
    import httpx
    from unittest.mock import MagicMock

    b = make_budget()
    client = MagicMock()
    client.__enter__.return_value.post.side_effect = [
        httpx.TimeoutException("offline"),
        httpx.Response(200, json={"usage": {"total_tokens": 31}}),
    ]
    monkeypatch.setattr(llm_service, "_create_http_client", lambda t: client)
    monkeypatch.setattr("app.services.llm_service.time.sleep", lambda s: None)
    token = scope.set(b)
    try:
        llm_service._call_llm(
            base_url="https://test.invalid",
            api_key="",
            payload={"messages": [dict(role="user", content="问")]},
            timeout_seconds=6,
        )
        rounds = b.report()["context_rounds"]
        assert [r["status"] for r in rounds] == ["failed", "done"]
        assert rounds[0]["estimated"] and not rounds[1]["estimated"]
        assert b.cost == rounds[0]["tokens"] + 31
    finally:
        scope.reset(token)


def test_scheduled_retry_waits_one_tick_then_yields_to_new_regular(api, monkeypatch):
    from app.services.research.news_preparation import news_preparation
    from app.services.service_values import SHANGHAI_TZ
    from datetime import datetime, timedelta, timezone
    import app.services.aniu_service as module
    from app.db.database import session_scope
    from app.db.models import StrategySchedule

    now = datetime(2026, 12, 24, 10, tzinfo=SHANGHAI_TZ)
    current = now.astimezone(timezone.utc)
    monkeypatch.setattr(module, "now_shanghai", lambda: now)
    monkeypatch.setattr(
        module.trading_calendar_service, "is_trading_day", lambda _: True
    )
    due = current - timedelta(seconds=3)
    deadline = due + timedelta(minutes=10)
    with session_scope() as db:
        row = StrategySchedule(
            name="重试",
            run_type="analysis",
            enabled=True,
            cron_expression="50 9 * * *",
            next_run_at=current + timedelta(days=1),
            retry_after_at=due,
            retry_deadline_at=deadline,
            retry_count=1,
        )
        db.add(row)
        db.flush()
        sid = row.id
    wait = Mock(return_value=True)
    send = Mock()
    monkeypatch.setattr(news_preparation, "defer_retry", wait)
    monkeypatch.setattr(aniu_service, "execute_run", send)
    aniu_service.process_due_schedule()
    assert wait.called and not send.called
    with session_scope() as db:
        assert db.get(StrategySchedule, sid).retry_count == 1
        other = StrategySchedule(
            name="新时段",
            run_type="analysis",
            enabled=True,
            cron_expression="0 10 * * *",
            next_run_at=current,
        )
        db.add(other)
        db.flush()
        new = other.id
    aniu_service.process_due_schedule()
    send.assert_called_once_with(trigger_source="schedule", schedule_id=new)
    with session_scope() as db:
        assert db.get(StrategySchedule, sid).retry_after_at is None
