"""Offline coverage for the actual automation history and per-request accounting."""

from copy import deepcopy
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from sqlalchemy import select

from app.db.database import session_scope
from app.db.models import ChatMessageRecord
from app.services.aniu_service import aniu_service
from app.services.llm_service import llm_service
from app.services.research.budget import Budget, Options, role, scope, stage
from app.services.runs import news, news_context
from app.services.service_values import SHANGHAI_TZ
from app.services.token_estimator import estimate_text_tokens
from test_automation_session import (
    _fake_run_result,
    _prepare_schedule,
    _required_read_tool_calls,
)

NOW = datetime(2026, 12, 24, 10, 0, tzinfo=SHANGHAI_TZ)
DIAGNOSIS = "示例新闻诊断。" * 75


def test_six_scheduled_runs_retain_one_copy_per_source_and_meter_api(api, monkeypatch):
    with session_scope() as db:
        settings = aniu_service.get_or_create_settings(db)
        settings.mx_api_key = "offline"
        settings.llm_base_url = "https://model.invalid"
        settings.llm_api_key = "offline"
        settings.llm_model = "demo-model"
        settings.jin10_api_base_url = "https://jin.invalid"
        settings.cls_api_base_url = "https://cls.invalid"
        schedule = _prepare_schedule(db, name="离线去重测试")
        schedule_id = schedule.id

    feeds = {}
    for key in ("jin10", "cls"):
        sample = dict(source_id="1", time="09:30:00", title="新闻", content="来源独立")
        fetch = Mock(return_value=([sample], {"ok": True, "has_more": False}))
        monkeypatch.setattr(
            getattr(news, key + "_news_service"), "fetch_news_items", fetch
        )
        feeds[key] = sample

    def send(**kwargs):
        assert role.get() in ("jin10", "cls")
        return dict(
            usage={"total_tokens": 321}, choices=[dict(message=dict(content=DIAGNOSIS))]
        )

    monkeypatch.setattr(llm_service, "_consume_llm_stream", send)
    captured = []

    def main(*, messages, **kwargs):
        captured.append(deepcopy(messages))
        scope.get().transport(
            lambda **kw: {"usage": {"total_tokens": 3000}},
            payload={"messages": messages},
            timeout_seconds=10,
        )
        return _fake_run_result("保留历史决策", _required_read_tool_calls("analysis"))

    monkeypatch.setattr(llm_service, "run_agent_with_messages", main)

    def execute(i):
        at = NOW + timedelta(minutes=5 * i)
        monkeypatch.setattr("app.services.aniu_service.now_shanghai", lambda: at)
        run = aniu_service.execute_run(
            trigger_source="schedule", schedule_id=schedule_id
        )
        assert run.status == "completed", run.error_message
        return api.get(f"/api/aniu/research/runs/{run.id}").json()["usage"]

    for i in range(6):
        usage = execute(i)
        assert usage["tokens"] == 3000 + (642 if i == 0 else 0)
        report = usage["news"]
        assert report["requests"] == 1
        for key in ("jin10", "cls"):
            assert usage["stages"].get(key, {}).get("tokens", 0) == (
                321 if i == 0 else 0
            )
            counts = report["sources"][key]
            assert counts["references"] == i
            assert counts["before"] == counts["after"] + counts["saved"]
            assert (counts["saved"] > 0) == (i > 0)
        users = [m["content"] for m in captured[-1] if m["role"] == "user"]
        assert len(users) == i + 1
        assert sum(u.count(DIAGNOSIS) for u in users) == 2
        assert users[-1].count(DIAGNOSIS) == 2
        assert all("离线去重测试 task prompt" in u for u in users)
        assert (
            sum(
                m["role"] == "assistant" and "保留历史决策" in m["content"]
                for m in captured[-1]
            )
            == i
        )

    with session_scope() as db:
        records = db.scalars(
            select(ChatMessageRecord).where(
                ChatMessageRecord.source == "automation_run",
                ChatMessageRecord.role == "user",
            )
        ).all()
        assert len(records) == 6
        assert all(r.content.count(DIAGNOSIS) == 2 for r in records)
        assert all(len(r.meta_payload["news_blocks"]) == 4 for r in records)

    # A correction must keep both versions even if the model uses identical words.
    feeds["cls"]["content"] = "更正：原证据已经失效"
    revised = execute(6)
    assert revised["stages"]["cls"]["tokens"] == 321
    assert revised["news"]["sources"]["jin10"]["references"] == 6
    assert revised["news"]["sources"]["cls"]["references"] == 5
    assert any("CLS 旧版本证据已失效" in m["content"] for m in captured[-1])
    assert sum(m["content"].count(DIAGNOSIS) for m in captured[-1]) == 3


def turn(at=NOW, *, version="a" * 64, source="jin10", heading="任务内容"):
    text = "[新闻诊断]\n" + DIAGNOSIS
    block = news_context.describe(source, text, dict(diagnosis_version=version), at)
    prefetched = text + "\n\n实时行情及账户快照"
    content = heading + "\n\n交接记录\n\n" + prefetched + "\n\n交易规则"
    index = news_context.locate(content, prefetched, {"news_blocks": [block]})
    return SimpleNamespace(
        role="user",
        source="automation_run",
        content=content,
        meta_payload={"news_blocks": index},
    )


@pytest.mark.parametrize(
    "case",
    [
        "legacy",
        "edited",
        "other_source",
        "different_day",
        "other_version",
        "fallback",
        "malformed",
        "manual_chat",
        "replay",
    ],
)
def test_never_delete_unverified_or_different_evidence(case):
    old = turn()
    new = turn(NOW + timedelta(minutes=1))
    if case == "legacy":
        old.meta_payload = {}
    elif case == "edited":
        old.content = old.content.replace("示例", "修订")
    elif case == "other_source":
        new = turn(source="cls")
    elif case == "different_day":
        new = turn(NOW + timedelta(days=1))
    elif case == "other_version":
        new = turn(version="c" * 64)
    elif case == "fallback":
        new = turn(version=None)
    elif case == "malformed":
        old.meta_payload["news_blocks"][0]["start"] = -1
    elif case == "manual_chat":
        old.source = "chat"
    elif case == "replay":
        old.meta_payload["replay_messages"] = [
            {"role": "assistant", "content": "保留工具链"}
        ]
    messages = aniu_service._build_persistent_session_history_messages([old, new])
    assert messages[-1]["content"] == new.content
    assert messages[0]["content"] == ("保留工具链" if case == "replay" else old.content)


def test_request_meter_attributes_only_present_sections_and_successful_strategy_calls():
    budget = Budget(Options())
    old = turn()
    new = turn(NOW + timedelta(minutes=1))
    data = aniu_service._build_persistent_session_history_messages(
        [old, new], news_meter=budget.news
    )
    assert DIAGNOSIS not in data[0]["content"]
    assert all(
        k in data[0]["content"]
        for k in ("任务内容", "交接记录", "实时行情及账户快照", "交易规则", "10:01:00")
    )
    assert budget.report()["news"]["requests"] == 0

    def invoke(messages):
        budget.transport(
            lambda **kw: dict(usage={"total_tokens": 123}),
            payload={"messages": messages},
            timeout_seconds=2,
        )

    with stage("review"):
        invoke(data)
    with pytest.raises(RuntimeError):
        budget.transport(
            Mock(side_effect=RuntimeError("failed")),
            payload={"messages": data},
            timeout_seconds=2,
        )
    assert budget.report()["news"]["requests"] == 0
    invoke(data)
    first = budget.report()["news"]
    invoke(data + [{"role": "tool", "content": data[0]["content"]}])
    invoke(data[-1:])
    result = budget.report()["news"]
    assert result["requests"] == 3 and first["requests"] == 1
    row = result["sources"]["jin10"]
    assert row["references"] == 2
    assert row["before"] == 5 * estimate_text_tokens("[新闻诊断]\n" + DIAGNOSIS)
    assert row["saved"] == 2 * first["sources"]["jin10"]["saved"] > 0
    assert row["after"] == row["before"] - row["saved"]
    assert DIAGNOSIS not in str(result)


def test_overview_exact_copy_is_shortened_without_losing_status_or_body():
    overview = "本轮资讯来源摘要"
    summary = "短诊断与全文完全一致，需要复核原始证据。"
    body = "[Jin10 新闻诊断]\n" + summary

    def user(status, brief):
        entry = dict(
            source_key="jin10",
            source_label="Jin10",
            analysis_text=summary,
            analysis_meta=dict(status=status, summary=brief),
            diagnosis_version="a" * 64,
        )
        meta = dict(
            sources={"jin10": entry},
            used_sources=["jin10"],
            news_blocks=[news_context.describe("jin10", body, entry, NOW)],
        )
        content = f"任务\n{overview}\n- Jin10：{brief}\n\n{body}"
        return SimpleNamespace(
            role="user",
            source="automation_run",
            content=content,
            meta_payload={"news_blocks": news_context.locate(content, body, meta)},
        )

    old = user("ok", summary)
    current = user("cached", "没有新增资讯，复用当天诊断")
    single = aniu_service._build_persistent_session_history_messages([old])
    assert single[0]["content"].count(summary) == 1
    assert single[0]["content"].endswith(body) and old.content.count(summary) == 2
    pair = aniu_service._build_persistent_session_history_messages([old, current])
    assert summary not in pair[0]["content"]
    assert "没有新增资讯" in pair[1]["content"] and pair[1]["content"].endswith(body)


@pytest.mark.parametrize("mode", ["incomplete", "raw"])
def test_incomplete_or_failed_news_is_metered_but_never_substituted(
    api, monkeypatch, mode
):
    sample = dict(source_id="1", time="09:32:00", title="快讯", content="重复原文")
    monkeypatch.setattr(
        news.jin10_news_service,
        "fetch_news_items",
        Mock(return_value=([sample], {"ok": True, "has_more": mode == "incomplete"})),
    )
    generate = Mock(return_value=(DIAGNOSIS, {}, {}))
    if mode == "raw":
        generate.side_effect = RuntimeError("fixture failure")
    monkeypatch.setattr(llm_service, "generate_text", generate)
    settings = SimpleNamespace(
        jin10_api_base_url="https://feed.invalid",
        llm_model="offline",
        llm_base_url="https://model.invalid",
        llm_api_key="offline",
    )
    records = []
    budget = Budget(Options())
    token = scope.set(budget)
    try:
        for i in range(2):
            body, meta = news.prefetch_analysis_context(
                NOW + timedelta(minutes=i), settings=settings, emit=None
            )
            assert body and meta["news_blocks"][0]["version"] is None
            records.append(
                SimpleNamespace(
                    role="user",
                    source="automation_run",
                    content=body,
                    meta_payload={"news_blocks": news_context.locate(body, body, meta)},
                )
            )
    finally:
        scope.reset(token)
    messages = aniu_service._build_persistent_session_history_messages(
        records, news_meter=budget.news
    )
    assert [m["content"] for m in messages] == [r.content for r in records]
    budget.news.observe(messages)
    counts = budget.report()["news"]["sources"]["jin10"]
    assert counts["before"] == counts["after"] > 0 and counts["saved"] == 0


def test_incremental_carry_compacts_only_exact_anchored_same_feed_span():
    from app.services.runs.news_context import describe, locate
    carry = "共享历史证据，仅属过去诊断。" * 90
    def record(source, time, text, version, carry_length=0):
        body = "[新闻诊断]\n" + text
        meta = {"diagnosis_version": version, "analysis_text":text, "carry_length":carry_length}
        msg = "任务及规则与" + carry + "\n\n" + body
        block = describe(source, body, meta, time)
        return SimpleNamespace(role="user", source="automation_run", content=msg,
            meta_payload={"news_blocks":locate(msg,body,{"news_blocks":[block]})})
    old = record("jin10", NOW, "独立旧证据\n" + carry, "a"*64)
    other = record("cls", NOW, "CLS证据\n"+carry, "b"*64)
    current = record("jin10", NOW+timedelta(minutes=1), carry+"\n[本轮新增]\n新增证据", "c"*64, len(carry))
    messages = aniu_service._build_persistent_session_history_messages([old,other,current])
    assert messages[0]["content"].count(carry) == 1 and "见后文" in messages[0]["content"]
    assert "独立旧证据" in messages[0]["content"] and other.content == messages[1]["content"]
    assert current.content == messages[2]["content"] and "新增证据" in messages[2]["content"]
    assert aniu_service._build_persistent_session_history_messages([old])[0]["content"] == old.content
