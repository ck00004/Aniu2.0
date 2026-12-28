"""Synthetic MX envelopes only. No private news, credentials or external requests."""

import gzip
import hashlib
import json
import sqlite3
import sys
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import Mock, patch

import httpx
import pytest

from app.services import mx_usage
from app.services.aniu_service import aniu_service
from app.services.llm_service import llm_service
from app.services.research.budget import Budget, Options, ContextBudgetExceeded, scope
from app.services.runs.actions import execute_decision
from app.services.runs.news_search import probe
from app.services.runs.requirements import _tool_result_has_valid_payload
from app.services.runs.tool_context import NEWS, SCREEN, Evidence, MainContext, dump
from app.services.token_estimator import estimate_text_tokens
from scripts import replay_news_216
from skills.mx_core.client import MXClient
from skills.mx_core.execution import mx_execution_service as mx


def sample(kind=1, size=15):
    fields = {
        1: dict(source="甲", authorityLevel="一级"),
        2: dict(
            publishDate="公告日", jumpUrl="url", attachType="附件", showText="摘要"
        ),
        3: dict(
            entityFullName="合成企业",
            insName="研究机构",
            blackListStatus=0,
            jumpUrl="url",
            rating="中性",
            emRatingName="类别",
            authorityLevel="数据",
        ),
        4: dict(
            source="乙",
            jumpUrl="url",
            logoUrl="logo",
            authorityLevel="二级",
            websiteCategory="网站",
        ),
        5: dict(source="丙", authorityLevel="三级"),
    }
    return [
        dict(
            code=str(i),
            title=f"标题{i}",
            content=f"正文{i}",
            date="日期",
            informationType="资讯",
            rankScore="0" if kind in (3, 5) else 0.0,
            communityFlag=False,
            indexAttention=True,
            recallIndex="索引",
            **fields[kind],
        )
        for i in range(size)
    ]


def envelope(rows, **flags):
    return dict(
        status=0,
        code=0,
        success=True,
        data=dict(
            status=0,
            code=0,
            data=dict(
                llmSearchRequest=dict(query="PRIVATE", traceId="PRIVATE", size=15),
                llmSearchResponse=dict(
                    data=rows,
                    extraInfos=dict(decomposedQueries=["PRIVATE"]),
                    traceId="PRIVATE",
                    **flags,
                ),
                protocolType="private",
                id="PRIVATE",
                refSeq=None,
            ),
        ),
    )


def wrap(body):
    return dict(ok=True, tool_name=NEWS, result=body)


def register(body, *, ctx=None):
    raw = wrap(body)
    call = dict(id="mx", name=NEWS, arguments={"query": "PRIVATE"}, result=raw)
    text = (ctx or MainContext()).register(call, dump(raw))
    return call, json.loads(text)


@pytest.mark.parametrize("kind", [1, 2, 3, 4, 5])
def test_five_response_shapes(kind):
    rows = sample(kind)
    body = envelope(rows)
    body["rows"] = [dict(title="PRIVATE")]
    before = dump(body)
    call, v = register(body)
    assert v["status"] == "SUCCESS" and _tool_result_has_valid_payload(call)
    assert (v["received"], v["valid"], v["shown"], v["omitted"]) == (15, 15, 15, 0)
    assert "PRIVATE" not in dump(v) and dump(call["result"]["result"]) == before
    assert v["missing"]["source"] == (15 if kind in (2, 3) else 0)
    for i, (given, got) in enumerate(zip(rows, v["rows"], strict=True), 1):
        assert got["#"] == i and got["body"] == given["content"]
        for k in [
            "title",
            "code",
            "date",
            "publishDate",
            "informationType",
            "authorityLevel",
            "communityFlag",
            "rankScore",
            "source",
            "jumpUrl",
            "insName",
        ]:
            assert got.get(k) == given.get(k) and type(got.get(k)) == type(given.get(k))


@pytest.mark.parametrize(
    "value",
    [
        {"newsList": [{"title": "one"}]},
        {"newsSearchResultDTO": {"dataList": [{"title": "one"}]}},
        {"rows": [], "items": [{"title": "one"}]},
        {"result": {"records": [{"title": "one"}]}},
        {"newsData": dump({"news": [{"title": "one"}]})},
        dump(envelope(dump([{"title": "one"}]))),
    ],
)
def test_legacy_and_serialized(value):
    call, v = register({"data": value})
    assert v["rows"][0]["title"] == "one" and _tool_result_has_valid_payload(call)


@pytest.mark.parametrize(
    "body,expected",
    [
        (envelope([]) | dict(items=sample()), "NO_RESULTS"),
        ({"data": {"extraInfos": {"decomposedQueries": ["fake"]}}}, "SCHEMA_UNKNOWN"),
        ({"data": {"llmSearchRequest": {"data": sample()}}}, "SCHEMA_UNKNOWN"),
        ({"data": {"traceId": ["fake"]}}, "SCHEMA_UNKNOWN"),
        (envelope(None) | dict(items=sample()), "SCHEMA_UNKNOWN"),
        (
            envelope(
                [
                    "query",
                    None,
                    {},
                    {"revision": 1},
                    {"content": False},
                    {"title": " "},
                    {"title": {"query": "fake"}},
                ]
            ),
            "PROJECTION_EMPTY",
        ),
        (envelope(sample(), status=113), "QUOTA_EXCEEDED"),
        (envelope(sample(), code="503"), "UPSTREAM_ERROR"),
        (envelope(sample()) | dict(status=401), "UPSTREAM_ERROR"),
        (envelope(sample()) | dict(success=False), "UPSTREAM_ERROR"),
    ],
)
def test_failure_cannot_satisfy_gate(body, expected):
    call, v = register(body)
    assert not v["ok"] and v["status"] == expected and call["news_status"] == expected
    assert v["shown"] == len(v["rows"]) == v["omitted"] == 0
    assert not _tool_result_has_valid_payload(call)
    if expected == "SCHEMA_UNKNOWN":
        assert "修改关键词无法修复" in v["error"]


def test_dedup_is_exact_and_original_index_survives_clipping():
    row = dict(
        title="原文", content="正文" * 800, source="甲", code="113", date="第一天"
    )
    rows = [
        None,
        row,
        row,
        dict(row, source="乙"),
        dict(row, revision=2),
        dict(row, content=row["content"] + "更正"),
        dict(row, date="次日"),
    ]
    _, v = register(envelope(rows))
    assert [r["#"] for r in v["rows"]] == [2, 4, 5, 6, 7]
    assert v["rows"][2]["revision"] == 2 and "更正" in v["rows"][3]["body"]
    assert v["received"] == 7 and v["duplicates"] == v["invalid"] == 1


@pytest.mark.parametrize("name", [NEWS, SCREEN])
@pytest.mark.parametrize("rows", [[], [{}, None], sample(4, 180)])
def test_count_invariants(name, rows):
    v = Evidence(name, dump({"ok": True, "result": {"data": {"rows": rows}}}))
    for room in [0, 500, 1100, 6000]:
        text = v.render(room)
        obj = json.loads(text)
        assert obj["received"] == obj["valid"] + obj["duplicates"] + obj["invalid"]
        assert obj["valid"] == obj["shown"] + obj["omitted"] and obj["omitted"] >= 0
        assert obj["shown"] == len(obj["rows"])
        if obj["shown"]:
            assert estimate_text_tokens(text) <= room
        if name == NEWS and v.rows and not room:
            assert not obj["ok"] and obj["status"] == "BUDGET_LIMITED"


def invoke(ctx, query, fn):
    args = dict(query=query)
    raw, stats = ctx.searches.invoke(args, fn)
    call = dict(name=NEWS, id=query, result=raw, arguments=args)
    view = json.loads(ctx.register(call, dump(raw), stats))
    return view["status"], stats


def test_empty_can_search_again_and_success_resets_parse_streak():
    ctx = MainContext()
    fn = Mock(
        side_effect=[
            wrap(envelope([])),
            wrap({"data": {"x": 1}}),
            wrap(envelope(sample())),
            wrap({"data": {"x": 2}}),
        ]
    )
    assert [invoke(ctx, q, fn)[0] for q in "abcd"] == [
        "NO_RESULTS",
        "SCHEMA_UNKNOWN",
        "SUCCESS",
        "SCHEMA_UNKNOWN",
    ]
    assert fn.call_count == 4 and not ctx.searches.paused


def test_failed_query_reparsed_locally_and_breaker_scoped_to_one_run():
    ctx = MainContext()
    fn = Mock(return_value=wrap(envelope([{"unknown": 1}])))
    results = [invoke(ctx, q, fn) for q in "aabc"]
    assert [s["mode"] for _, s in results] == ["call", "replay", "call", "blocked"]
    assert all(status == "PROJECTION_EMPTY" for status, _ in results)
    assert fn.call_count == 2 and probe.get() is None
    invoke(MainContext(), "c", fn)
    assert fn.call_count == 3


@pytest.mark.parametrize(
    "code,body,expected",
    [
        (200, envelope(sample()), "SUCCESS"),
        (200, envelope([]), "NO_RESULTS"),
        (200, dict(status=0, data={"opaque": "other"}), "SCHEMA_UNKNOWN"),
        (200, envelope(sample(), status=113), "QUOTA_EXCEEDED"),
        (200, dict(status=113), "QUOTA_EXCEEDED"),
        (200, dict(status=9), "UPSTREAM_ERROR"),
        (503, {}, "UPSTREAM_ERROR"),
        (None, None, "NETWORK_ERROR"),
    ],
)
def test_http_and_business_layers_and_durable_113(
    api, monkeypatch, code, body, expected
):
    def post(url, **params):
        if not code:
            raise httpx.ReadTimeout("slow")
        return httpx.Response(code, json=body, request=httpx.Request("POST", url))

    send = Mock(side_effect=post)
    monkeypatch.setattr(httpx.Client, "post", send)
    with (
        mx_usage.calling("main", schedule_id=11),
        MXClient(api_key="fixture") as client,
    ):

        def execute():
            return mx.execute_tool(
                client=client,
                app_settings=None,
                tool_name=NEWS,
                arguments=dict(query="合成"),
            )

        ctx = MainContext()
        result, stats = invoke(ctx, "合成", execute)
        assert result == expected and stats["sent"] and stats.get("http") == code
        assert bool(stats.get("business")) == (
            result in {"SUCCESS", "NO_RESULTS", "SCHEMA_UNKNOWN"}
        )
        if expected == "QUOTA_EXCEEDED":
            status, local = invoke(MainContext(), "changed", execute)
            assert (
                status == "QUOTA_EXCEEDED"
                and not local["sent"]
                and send.call_count == 1
            )
        assert probe.get() is None


def test_missing_news_skips_blind_followup_and_blocks_action():
    budget = Budget(Options())
    call, _ = register({"data": {"opaque": 1}}, ctx=budget.context)
    calls = [
        call,
        dict(name="mx_get_self_selects", result=wrap(dict(total=0))),
        dict(name=SCREEN, result=wrap(dict(rows=[{"code": "1"}]))),
        dict(
            name="mx_manage_self_select",
            result=dict(ok=True, planned_action=dict(action="ADD", symbol="600001")),
        ),
    ]
    token = scope.set(budget)
    try:
        decision, *_ = aniu_service._enforce_required_tools(
            settings=SimpleNamespace(run_type="analysis"),
            client=None,
            decision=dict(tool_calls=calls),
            llm_request={},
            llm_response={},
            runtime_trace=dict(messages=[dict(role="user", content="合成")]),
        )
    finally:
        scope.reset(token)
    assert (
        decision["missing_required_tools"] == [NEWS]
        and not decision["data_validation_passed"]
    )
    runner = Mock()
    result = execute_decision(
        decision=decision,
        run_id=1,
        settings=None,
        client=None,
        runner=runner,
        reconciler=Mock(),
        check_aborted=Mock(),
        cancel_event=None,
        emit=Mock(),
    )
    assert len(result.blocked) == 1 and not result.executed and not runner.mock_calls


def test_real_agent_loop_keeps_pairs_and_limits_six_bad_searches_to_two():
    b = Budget(Options(tokens=5000000))
    b.prompt_limit = 111411
    upstream = Mock(return_value=wrap(envelope([{"unrecognized": True}])))
    sent = []

    def send(**kw):
        sent.append(kw["payload"]["messages"][:])
        message = dict(role="assistant", content="结束")
        if len(sent) == 1:
            message = dict(
                role="assistant",
                content="",
                tool_calls=[
                    dict(
                        type="function",
                        id=str(i),
                        function=dict(name=NEWS, arguments=dump({"query": str(i)})),
                    )
                    for i in range(6)
                ],
            )
        return dict(choices=[dict(message=message)], usage={"total_tokens": 42})

    token = scope.set(b)
    try:
        with patch.object(
            llm_service, "_call_llm_stream", lambda **kw: b.transport(send, **kw)
        ):
            out = llm_service._agent_loop(
                model="synthetic",
                base_url="",
                api_key="",
                timeout_seconds=20,
                initial_messages=[dict(role="user", content="本轮")],
                run_type="analysis",
                tools_override=[{"function": {"name": NEWS}}],
                tool_executor=lambda *args: upstream(),
            )
    finally:
        scope.reset(token)
    assert len(out["tool_history"]) == 6 and upstream.call_count == 2
    assert [m["tool_call_id"] for m in sent[-1] if m["role"] == "tool"] == list(
        "012345"
    )
    rows = b.report()["mx_news"]
    assert (
        len(rows) == 6 and [r["mode"] for r in rows] == ["call"] * 2 + ["blocked"] * 4
    )
    assert not any(r["shown"] or r["saved"] for r in rows)


@pytest.mark.parametrize("fail", ["blocked", "failed", "done"])
def test_delivered_counts_once_and_never_credits_failed_requests(fail):
    b = Budget(Options(tokens=5000000))
    b.prompt_limit = 1 if fail == "blocked" else 111411
    raw = wrap(envelope(sample(1, 300)))
    msg = b.context.register(dict(name=NEWS, id="n", result=raw), dump(raw))
    payload = dict(messages=[dict(role="tool", tool_call_id="n", content=msg)])
    send = Mock(return_value=dict(usage={"total_tokens": 100}))

    def run():
        b.transport(send, payload=payload, timeout_seconds=2)

    if fail == "blocked":
        with pytest.raises(ContextBudgetExceeded):
            run()
        send.assert_not_called()
    elif fail == "failed":
        send.side_effect = RuntimeError("failed")
        with pytest.raises(RuntimeError):
            run()
    else:
        run()
        run()
    report = b.report()["mx_news"]
    assert len(report) == 1 and "标题" not in dump(report)
    r = report[0]
    assert r["shown"] + r["omitted"] == r["valid"] == 300
    if fail == "done":
        assert r["delivered"] and r["shown"] > 0 and r["saved"] > 0
    else:
        assert not r["delivered"] and not r["shown"] and not r["saved"]
        if fail == "blocked":
            assert r["status"] == "BUDGET_LIMITED"


@pytest.mark.parametrize("corrupt", [False, True])
def test_offline_replay_real_sqlite_cold_hot_private_and_unchanged(
    tmp_path, monkeypatch, capsys, corrupt
):
    path = tmp_path / "copy.sqlite3"

    def archived(n):
        return dump(
            dict(
                tool_calls=[
                    dict(
                        name=NEWS,
                        projection_empty=True,
                        result=wrap(envelope(sample())),
                    )
                    for _ in range(n)
                ]
            )
        )

    with closing(sqlite3.connect(path)) as db:
        db.execute("CREATE TABLE strategy_runs(id,skill_payloads,decision_payload)")
        db.execute(
            "CREATE TABLE strategy_run_payloads(run_id,payload_type,payload_data,compression,sha256)"
        )
        db.execute("INSERT INTO strategy_runs VALUES(2918,NULL,?)", (archived(1),))
        body = archived(6).encode()
        db.execute(
            "INSERT INTO strategy_run_payloads VALUES(2920,'skill',?,'gzip',?)",
            (
                gzip.compress(body),
                "bad" if corrupt else hashlib.sha256(body).hexdigest(),
            ),
        )
        db.commit()
    before = path.read_bytes()
    monkeypatch.setattr(sys, "argv", ["replay", "--db", str(path), "--check-1228"])
    assert replay_news_216.main() == int(corrupt)
    text = capsys.readouterr().out
    assert "PRIVATE" not in text and "标题" not in text and path.read_bytes() == before
    assert text.count('"news_gate": true') == (1 if corrupt else 7)
