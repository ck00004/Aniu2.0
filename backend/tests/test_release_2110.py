"""Offline #2951 simulation. No account, model service or real feed is used."""

import json
from datetime import timedelta
from unittest.mock import Mock

import httpx
import pytest
from test_release_217 import batch
from test_release_218 import plan
from test_release_219 import DUE, make, pin

from app.db.database import session_scope
from app.db.models import NewsEvent, StrategyRun
from app.services.execution_reconcile_service import execution_reconcile_service
from app.services.execution_runner_service import execution_runner_service
from app.services.research import team as tm
from app.services.research import watch_gate
from app.services.research.budget import BudgetExceeded, scope
from app.services.runs import actions, reports
from skills.mx_core.client import MXClient, WriteNotSent

A, B = "002212", "300454"
NAMES = {A: "天融信", B: "深信服"}
AT = DUE.replace(hour=12, minute=0)


def query(code):
    return f"把 {code} {NAMES[code]}加入我的自选股列表"


def watch(*codes):
    return {
        "total": len(codes),
        "items": [{"code": k, "name": NAMES[k]} for k in codes],
        "codes": list(codes),
    }


def start(mp, phase="lunch", at=AT, initial=()):
    c = make(at)
    t = c.team
    pin(mp, c.clock)
    t.run_id = 2951
    t.settings.llm_model = "test"
    t.settings.llm_api_key = "test"
    t.settings.llm_base_url = "https://test.invalid"
    t.options.collaborate = True
    t.watch_started = at.isoformat()
    t.snapshot.update(
        as_of=at.isoformat(),
        overview={
            "phase": phase,
            "complete": False,
            "research_only": True,
            "quotes": [],
            "as_of": at.isoformat(),
            "total": 90,
            "missing": [],
            "issues": [],
            "auction_missing": [],
        },
        historical_close={
            "total": 90,
            "expected": 120,
            "complete": False,
            "quotes": [],
            "missing": [B],
        },
    )
    from app.services.research.news_preparation import slot_key

    c.key = slot_key(t.settings, t.options, 2, at)
    c.worker.slots[c.key] = batch(c.key, c.clock())
    c.text, c.meta = c.pickup()
    assert c.meta["used_sources"]
    c.record_news()
    t.set_feeds(c.meta)
    c.running = True
    c.worker.current_lanes = lambda *a: {"cls"}
    t.read = Mock(return_value=watch(*initial))
    mp.setattr(
        watch_gate.llm_service, "generate_text", Mock(return_value=("[]", {}, {}))
    )

    def review(role, frozen, *a, **kw):
        assert len(frozen["plans"]) == 1 and "tool_index" not in frozen
        return {
            "plan_id": frozen["plan_id"],
            "verdict": "PASS",
            "summary": "ok",
            "evidence": ["watch_targets"],
            "risks": [],
        }

    mp.setattr(tm, "opinion", Mock(side_effect=review))
    return c


def read(c, name, data):
    return {
        "id": name,
        "name": name,
        "read_at": c.clock().isoformat(),
        "result": {"ok": True, "result": data},
    }


def decide(c, targets=(A, B), refs=None, *, calls=None, remove=False, finish=True):
    t = c.team
    if calls is None:
        calls = [
            read(c, "mx_screen_stocks", {"rows": watch(A, B)["items"]}),
            read(c, "mx_get_self_selects", t.read.return_value),
        ]
    for code in targets:
        p = plan(
            c,
            query=f"把{code}{NAMES[code]}移出自选" if remove else query(code),
            evidence=(refs or {}).get(code, ["T1", "watch_targets"]),
        )
        p["id"] = code
        calls.append(p)
    d = c.number({"tool_calls": calls, "data_validation_passed": True})
    t.validate(d)
    if finish:
        t.recheck_watch(None, d)
        c.finish(d)
    return d


def run(mp, c, d, initial=(), mode="ok"):
    members = set(initial)
    sent = []

    def post(self, url, **kw):
        if url.endswith("/manage"):
            q = kw["json"]["query"]
            sent.append(q)
            code = next(k for k in NAMES if k in q)
            if mode == "unknown":
                raise httpx.ReadTimeout("ambiguous")
            if mode == "reject":
                data = {"status": 113, "message": "quota"}
            else:
                if "移出" in q:
                    members.remove(code)
                else:
                    members.add(code)
                data = {"status": 0, "data": {}}
        else:
            assert url.endswith("/self-select/get")
            if mode == "preflight" or (mode == "lost_read" and sent):
                raise httpx.ReadTimeout("read failed")
            rows = [
                {"SECURITY_CODE": k, "SECURITY_SHORT_NAME": NAMES[k]} for k in members
            ]
            if mode == "rename" and rows:
                rows[0]["SECURITY_SHORT_NAME"] = "不同名称"
            data = (
                {
                    "data": {
                        "securityCount": len(rows),
                        "partialResults": {},
                        "allResults": {"result": {"dataList": rows}},
                    }
                }
                if rows
                else {"data": {"rows": [], "total": 0}}
            )
        return httpx.Response(200, json=data, request=httpx.Request("POST", url))

    mp.setattr(httpx.Client, "post", post)
    key = scope.set(c.budget)
    try:
        with MXClient(api_key="fixture") as client:
            out = actions.execute_decision(
                decision=d,
                run_id=c.team.run_id,
                settings=c.settings,
                client=client,
                runner=execution_runner_service,
                reconciler=execution_reconcile_service,
                check_aborted=lambda: None,
                cancel_event=None,
                emit=c.team.emit,
            )
    finally:
        scope.reset(key)
    report = reports.build_execution_report_payload(
        decision=d,
        executed_actions=out.executed,
        blocked_write_drafts=out.blocked,
        execution_summary=out.summary,
        planned_actions=out.planned,
    )
    return sent, report, out


def persist(c):
    with session_scope() as db:
        db.add(StrategyRun(id=c.team.run_id, status="running", run_type="analysis"))


def test_2951(api, monkeypatch):
    c = start(monkeypatch)
    persist(c)
    d = decide(c, refs={A: ["T999"]})
    assert [r["status"] for r in d["watch_checks"]] == ["blocked", "approved"], d[
        "watch_checks"
    ]
    assert tm.opinion.call_count == 1
    assert d["analysis_outcome"]["status"] == "partial"
    sent, r, out = run(monkeypatch, c, d)
    assert sent == [query(B)], (sent, out)
    assert r["overall_status"] == "PARTIAL", r
    assert [x["status"] for x in r["watch_results"]] == ["BLOCKED_NOT_SENT", "VERIFIED"]
    assert "002212" not in r["watch_results"][1]["reason"]
    assert not r["unresolved_count"]


@pytest.mark.parametrize(
    "phase,day,hour",
    [
        ("pre", 29, 8),
        ("lunch", 29, 12),
        ("closed", 29, 16),
        ("non_trading", 27, 12),
        ("morning", 29, 10),
        ("afternoon", 29, 14),
        ("auction", 29, 9),
        ("unknown", 29, 20),
    ],
)
def test_real_watch_runner_at_all_hours(api, monkeypatch, phase, day, hour):
    c = start(monkeypatch, phase, AT.replace(day=day, hour=hour))
    c.team.data["research_degraded"] = True
    persist(c)
    d = decide(c)
    assert not c.reason(d, final=True)
    assert d["watch_scoped"] and c.audit["scope"] == "watchlist"
    assert not d["analysis_outcome"]["history_verified"]
    sent, r, out = run(monkeypatch, c, d)
    assert sent == [query(A), query(B)], out
    assert r["overall_status"] == "VERIFIED" and not r["unresolved_actions"]
    assert tm.opinion.call_count == 2


@pytest.mark.parametrize(
    "mode,expected",
    [
        ("unknown", "UNKNOWN"),
        ("reject", "REJECTED"),
        ("noop", "NOOP"),
        ("remove", "VERIFIED"),
    ],
)
def test_outcomes(api, monkeypatch, mode, expected):
    members = (B,) if mode in {"noop", "remove"} else ()
    c = start(monkeypatch, initial=members)
    persist(c)
    d = decide(c, (B,), remove=mode == "remove")
    sent, r, out = run(monkeypatch, c, d, initial=members, mode=mode)
    assert len(sent) == int(mode != "noop"), out
    assert r["watch_results"][0]["status"] == expected, (r, out)
    if mode in ("unknown", "reject"):
        assert r["overall_status"] == expected, r


def test_early_reference(monkeypatch):
    c = start(monkeypatch)
    reads = [read(c, "mx_screen_stocks", {"rows": watch(B)["items"]})]
    reads.extend(
        read(c, "mx_query_market", {"rows": watch(A)["items"]}) for _ in range(30)
    )
    reads.append(read(c, "mx_get_self_selects", watch()))
    d = decide(c, refs={A: ["T1"], B: ["T1"]}, calls=reads)
    assert d["watch_checks"][0]["invalid_refs"] == ["T1"]
    assert len(c.team.snapshot["tools"]) == 24
    assert len(c.team.snapshot["tool_index"]) == 32
    assert d["watch_checks"][1]["status"] == "approved"
    frozen = tm.opinion.call_args.args[1]
    assert "T1" in tm._refset(frozen) and "T2" not in tm._refset(frozen)
    assert frozen["watch_targets"]["observations"]["T1"]["code"] == B
    watch_gate.llm_service.generate_text.assert_not_called()


@pytest.mark.parametrize("change", ["ok", "reason", "query", "evidence", "omitted"])
def test_limited_repair(monkeypatch, change):
    c = start(monkeypatch)

    def reply(**kwargs):
        (request,) = json.loads(kwargs["messages"][0]["content"])
        assert "T1" in request["allowed"]
        p = request["plan"]
        p["evidence"] = ["T1", "watch_targets"]
        if change in ("reason", "query"):
            p[change] = "changed"
        if change == "evidence":
            p["evidence"] = ["T888"]
        if change == "omitted":
            p["evidence"] = ["T1"]
        return json.dumps([p]), {}, {}

    watch_gate.llm_service.generate_text.side_effect = reply
    d = decide(c, refs={A: ["T999", "watch_targets"]})
    assert watch_gate.llm_service.generate_text.call_count == 1
    assert c.audit["watch_repair"]["accepted"] == int(change == "ok")
    assert len(d["plan_revisions"]) == 1 + int(change == "ok")
    assert d["watch_checks"][1]["status"] == "approved"
    assert (d["watch_checks"][0]["status"] == "approved") == (change == "ok")
    if change == "ok":
        assert d["plan_revisions"][0]["actions"][0]["evidence"][0] == "T999"
        assert tm.opinion.call_args_list[0].args[1]["plan_id"] == "2951-v2-" + A


@pytest.mark.parametrize("bad", ["RECHECK", "BLOCK", "wrong_id", "unverified"])
def test_review_independent(monkeypatch, bad):
    c = start(monkeypatch)
    original = tm.opinion.side_effect

    def vote(*args, **kwargs):
        v = original(*args, **kwargs)
        if v["plan_id"].endswith(A):
            if bad == "wrong_id":
                v["plan_id"] += "0"
            elif bad == "unverified":
                v["evidence"] = ["T777"]
            else:
                v["verdict"] = bad
        return v

    tm.opinion.side_effect = vote
    d = decide(c)
    assert [r["status"] for r in d["watch_checks"]] == ["blocked", "approved"]
    assert len(d["block_reasons"]) == 1 and A in d["block_reasons"][0]


@pytest.mark.parametrize(
    "value",
    ["failed", "future", "old", "empty", "wrong", "incomplete", "missing", "changed"],
)
def test_identity_and_validity(monkeypatch, value):
    c = start(monkeypatch)
    data = watch(B)
    if value == "wrong":
        data["items"][0]["name"] = "天融信"
    calls = [
        read(c, "mx_query_market", {"rows": data["items"]}),
        read(c, "mx_get_self_selects", watch()),
    ]
    if value in ("future", "old"):
        calls[0]["read_at"] = (
            AT + timedelta(seconds=1 if value == "future" else -1)
        ).isoformat()
    if value == "failed":
        calls[0]["result"]["ok"] = False
    if value == "empty":
        calls[0]["projection_empty"] = True
    if value == "incomplete":
        calls[-1]["result"]["result"]["total"] = 2
    if value == "missing":
        calls.pop()
    if value == "changed":
        c.team.read.return_value = watch(B)
    d = decide(c, (B,), calls=calls)
    assert not d["data_validation_passed"], d["watch_checks"]


@pytest.mark.parametrize("delta,valid", [(599, True), (600, False), (601, False)])
def test_boundary(monkeypatch, delta, valid):
    c = start(monkeypatch)
    d = decide(c, (B,), finish=False)
    c.team.recheck_watch(None, d)
    c.clock.return_value += timedelta(seconds=delta)
    c.finish(d)
    assert d["data_validation_passed"] == valid


def test_late_expiry_and_replay(api, monkeypatch):
    c = start(monkeypatch)
    persist(c)
    d = decide(c, (B,))
    c.clock.return_value += timedelta(seconds=600)
    sent, r, _out = run(monkeypatch, c, d)
    assert not sent and r["watch_results"][0]["status"] == "BLOCKED_NOT_SENT"
    assert not r["unresolved_count"]
    b = c.watch_batch
    b.active = query(B)
    with pytest.raises(BudgetExceeded):
        b.before_send()
    with pytest.raises(WriteNotSent):
        b.bind_http("/api/claw/mockTrading/buy", {"query": query(B)})
    with pytest.raises(WriteNotSent):
        b.bind_http("/api/claw/self-select/manage", {"query": query(A)})


def add_event(key):
    with session_scope() as db:
        db.add(
            NewsEvent(
                id=key,
                source="jin10",
                day="2026-12-29",
                feed="feed",
                external_id=str(key),
                version=1,
                fingerprint=str(key),
                published="12:00",
                first_seen=int(AT.timestamp()),
                kind="new",
                title="mock",
                content="mock",
            )
        )


@pytest.mark.parametrize("ref", ["E100", "jin10"])
@pytest.mark.parametrize(
    "change", ["added", "withdrawn", "expired", "version", "wrong_lane"]
)
def test_direct_reference(api, monkeypatch, ref, change):
    from app.services.research.events import digest

    c = start(monkeypatch)
    add_event(100)
    entry = c.meta["sources"]["jin10"]
    entry.update(
        feed_id="feed",
        feed_day="2026-12-29",
        feed_profile="p",
        feed_revision=digest(("feed", "2026-12-29", "p", 1, 100)),
        last_event_id=100,
        events=[{"id": 100, "version": 1, "stage": "发现"}],
    )
    c.team.set_feeds(c.meta)
    d = decide(c, refs={A: ["T1", ref]}, finish=False)
    assert d["watch_checks"][0]["status"] == "reviewed", d["watch_checks"]
    add_event(101)
    with session_scope() as db:
        row = db.get(NewsEvent, 100)
        if change == "withdrawn":
            row.active = False
        if change == "expired":
            row.first_seen -= 86400 * 31
        if change == "version":
            row.version = 2
        if change == "wrong_lane":
            row.feed = "other"
    c.team.recheck_watch(None, d)
    c.finish(d)
    assert (d["watch_checks"][0]["status"] == "approved") == (change == "added")
    assert d["watch_checks"][1]["status"] == "approved"
    watch_gate.llm_service.generate_text.assert_not_called()


@pytest.mark.parametrize(
    "mode,attempts,status",
    [
        ("preflight", 0, "BLOCKED_NOT_SENT"),
        ("lost_read", 1, "UNKNOWN"),
        ("rename", 0, "BLOCKED_NOT_SENT"),
    ],
)
def test_read_failure_is_not_a_send(api, monkeypatch, mode, attempts, status):
    members = (B,) if mode == "rename" else ()
    c = start(monkeypatch, initial=members)
    persist(c)
    d = decide(c, (B,), remove=bool(members))
    sent, r, _out = run(monkeypatch, c, d, members, mode)
    assert len(sent) == attempts
    assert r["watch_results"][0]["status"] == status, r
    assert r["watch_results"][0]["write_attempts"] == attempts
    assert bool(r["unresolved_count"]) == bool(attempts)


def test_report_and_audit(api, monkeypatch):
    from scripts.audit_freshness_2110 import inspect_run

    c = start(monkeypatch)
    persist(c)
    d = decide(c, refs={A: ["T999"]})
    c.team.save()
    _, r, _ = run(monkeypatch, c, d)
    c.team.data["execution"] = r
    c.team.save()
    with session_scope() as db:
        result = inspect_run(db.connection().connection, 2951)
    assert [v["attempts"] for v in result["watch"]["results"]] == [0, 1]
    assert result["watch"]["checks"][0]["invalid"] == 1
    assert A not in json.dumps(result) and B not in json.dumps(result)


@pytest.mark.parametrize("action", ["BUY", "SELL", "CANCEL"])
def test_analysis_cannot_authorize_orders(monkeypatch, action):
    c = start(monkeypatch)
    order = {
        "name": "mx_moni_trade",
        "result": {
            "ok": True,
            "planned_action": {"action": action, "symbol": A, "quantity": 100},
        },
    }
    d = c.number({"tool_calls": [plan(c), order], "data_validation_passed": True})
    assert not watch_gate.applicable(c.team, d)
    c.team.validate(d)
    assert "analysis_scope" in d["missing_required_tools"]
    assert not d["data_validation_passed"]
    assert not c.watch_batch
    c.settings.run_type = "trade"
    assert not watch_gate.applicable(c.team, {"tool_calls": [plan(c)]})


def test_required_read_and_coverage(monkeypatch):
    from app.services.aniu_service import aniu_service

    c = start(monkeypatch)
    d = {
        "tool_calls": [
            read(c, "mx_query_market", {"rows": watch(B)["items"]}),
            read(c, "mx_get_self_selects", watch()),
            plan(c, query=query(B)),
        ]
    }
    kwargs = {
        "settings": c.settings,
        "client": None,
        "decision": d,
        "llm_request": {},
        "llm_response": {},
        "runtime_trace": {},
    }
    token = scope.set(c.budget)
    try:
        aniu_service._enforce_required_tools(**kwargs)
        assert d["data_validation_passed"]
        assert set(c.team.data["analysis_gaps"]) == {
            "mx_search_news",
            "mx_screen_stocks",
        }
        d["tool_calls"].pop(1)
        aniu_service._enforce_required_tools(**kwargs)
        assert not d["data_validation_passed"]
        assert d["missing_required_tools"] == ["mx_get_self_selects"]
    finally:
        scope.reset(token)


def test_altered_plan_is_not_sent(api, monkeypatch):
    c = start(monkeypatch)
    persist(c)
    d = decide(c, (B,))
    d["tool_calls"][-1]["result"]["planned_action"]["reason"] = "changed"
    sent, r, _ = run(monkeypatch, c, d)
    assert not sent and r["watch_results"][0]["status"] == "BLOCKED_NOT_SENT"


def test_open_intent_no_resend(api, monkeypatch):
    from test_release_214 import make as pending

    pending(symbol=B, operation="ADD")
    c = start(monkeypatch)
    persist(c)
    d = decide(c, (B,))
    sent, r, _ = run(monkeypatch, c, d)
    assert not sent and r["watch_results"][0]["status"] == "BLOCKED_NOT_SENT"


def test_explicit_remove_wording(monkeypatch):
    c = start(monkeypatch, initial=(B,))
    p = plan(c, query="从自选股中删除300454深信服")
    assert watch_gate.parse(p["result"]["planned_action"]) == ("REMOVE", B, NAMES[B])
