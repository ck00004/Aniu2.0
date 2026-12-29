"""Aniu 2.1.4 regression suite. Isolated SQLite, in-memory HTTP responses only."""

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from sqlalchemy import select

from app.core.config import get_settings
from app.db import database
from app.db.database import session_scope
from app.db.models import SelfSelectIntent as Intent
from app.db.models import StrategySchedule, TradeIntent
from app.db.models import ToolInvocationLog as Log
from app.services import aniu_service as service
from app.services import mx_usage as mx
from app.services import self_select_review as review
from app.services.aniu_service import aniu_service
from app.services.research.team import Team
from app.services.self_select_intent_service import (
    self_select_intent_service as intents,
)
from app.services.trade_intent_service import trade_intent_service
from skills.mx_core.client import MXBusinessRejected, MXClient
from skills.mx_core.execution import mx_execution_service

BASE = "/api/aniu/mx"
NOW = datetime(2026, 12, 26, 11, tzinfo=UTC)
OLD = datetime.now(UTC) - timedelta(days=15)
TARGET = "600001"
ROW = {"SECURITY_CODE": TARGET, "SECURITY_SHORT_NAME": "测试样本"}
FULL = {
    "data": {
        "securityCount": 1,
        "partialResults": {},
        "allResults": {"result": {"dataList": [ROW]}},
    }
}
EMPTY = {"data": {"rows": [], "total": 0}}


def make(*, symbol=TARGET, request_time=OLD, operation="ADD", status="unknown", **kw):
    with session_scope() as db:
        row = Intent(
            symbol=symbol,
            operation=operation,
            status=status,
            request_time=request_time,
            **kw,
        )
        db.add(row)
        db.flush()
        return row.id


def get(key):
    with session_scope() as db:
        return db.get(Intent, key)


def schedule(now, seconds=86400, key="test"):
    with session_scope() as db:
        settings = aniu_service.get_or_create_settings(db)
        settings.mx_api_key = key
        db.add(
            StrategySchedule(
                name="future",
                run_type="analysis",
                cron_expression="0 9 * * 1-5",
                enabled=True,
                next_run_at=now + timedelta(seconds=seconds),
            )
        )


def mock_http(monkeypatch, payload):
    def post(url, **options):
        return httpx.Response(200, json=payload, request=httpx.Request("POST", url))

    mock = Mock(side_effect=post)
    monkeypatch.setattr(httpx.Client, "post", mock)
    return mock


def query(client):
    return mx_execution_service.execute_tool(
        client=client, tool_name="mx_get_self_selects", app_settings=None, arguments={}
    )


def state(api):
    r = api.get(BASE + "/usage")
    assert r.status_code == 200
    return r.json()


def manual(api):
    key = make()
    row = state(api)["pending"][0]
    body = {k: row[k] for k in ("symbol", "operation", "updated_at")}
    return key, BASE + f"/watch/{key}", body


def test_health_and_historical_20101_upgrade(api):
    assert api.get("/health").json() == {
        "version": "2.1.10",
        "schema_version": "2.1.4",
        "status": "ok",
    }
    key = make(note="original")
    path = get_settings().sqlite_db_path
    database.get_engine().dispose()
    with closing(sqlite3.connect(path)) as db:
        db.executescript("""
        ALTER TABLE self_select_intents DROP COLUMN auto_checks;
        ALTER TABLE self_select_intents DROP COLUMN last_check_at;
        ALTER TABLE self_select_intents DROP COLUMN next_check_at;
        ALTER TABLE self_select_intents DROP COLUMN review;
        ALTER TABLE tool_invocation_logs DROP COLUMN source;
        ALTER TABLE tool_invocation_logs DROP COLUMN run_id;
        ALTER TABLE tool_invocation_logs DROP COLUMN schedule_id;
        INSERT INTO tool_invocation_logs (provider,operation,status,status_code,error_summary)
          VALUES('mx','/api/claw/self-select/get','failed',200,'妙想接口业务错误 status=113: quota');
        DELETE FROM schema_migrations WHERE version='2.1.4';
        UPDATE schema_meta SET value='2.1.1' WHERE key='schema_version';
        PRAGMA user_version=20101;
        """)
    database.init_db()
    database.init_db()
    assert len(list((path.parent / "migration_backups").glob("*.bak"))) == 1
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("PRAGMA user_version").fetchone() == (20104,)
        assert db.execute(
            "SELECT previous, version FROM schema_migrations ORDER BY id DESC LIMIT 1"
        ).fetchone() == ("2.1.1", "2.1.4")
    assert (get(key).status, get(key).auto_checks, get(key).note) == (
        "unknown",
        0,
        "original",
    )
    data = state(api)
    assert data["pending"][0]["manual"]
    assert data["groups"][0]["endpoints"][0]["sources"][0]["source"] == "unknown"
    with session_scope() as db:
        assert mx.paused(db, mx.WATCH, datetime.now(UTC))


def test_stale_intent_never_polls_but_blocks_both_sides(api, monkeypatch):
    schedule(NOW)
    key = make(request_time=NOW - timedelta(hours=24))
    client = Mock()
    monkeypatch.setattr(service, "MXClient", client)
    for i in range(60):
        monkeypatch.setattr(service, "now_utc", lambda i=i: NOW + timedelta(minutes=i))
        assert aniu_service.reconcile_idle_intents() == {}
    client.assert_not_called()
    assert (get(key).status, get(key).auto_checks) == ("unknown", 0)
    for op in ("ADD", "REMOVE"):
        with pytest.raises(RuntimeError, match="未确认"):
            intents.check_and_register_intent(symbol=TARGET, operation=op)


def test_actual_scheduler_backoff_batch_and_lifetime_limit(api, monkeypatch):
    schedule(NOW)
    ids = [
        make(request_time=NOW, symbol=s, status=status)
        for s, status in ((TARGET, "submitted"), ("其他样本", "unknown"))
    ]
    client = Mock()
    client.get_self_selects.side_effect = [
        EMPTY,
        TimeoutError(),
        {"data": {"partialResults": []}},
        EMPTY,
    ]
    monkeypatch.setattr(service, "MXClient", Mock(return_value=client))
    sent = []
    for i in range(151):
        monkeypatch.setattr(service, "now_utc", lambda i=i: NOW + timedelta(minutes=i))
        if aniu_service.reconcile_idle_intents():
            sent.append(i)
            database.get_engine().dispose()
            intents.reconcile_stale_intents()
    assert sent == [1, 6, 21, 81]
    assert client.get_self_selects.call_count == 4
    client.manage_self_select.assert_not_called()
    for key in ids:
        row = get(key)
        assert row.auto_checks == 4 and row.next_check_at is None
        assert review.describe(row, NOW + timedelta(hours=2))["manual"]
        assert row.status in review.PENDING


def test_crash_and_concurrent_claim_never_replay(api):
    key = make(request_time=NOW - timedelta(minutes=2))
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(review.reserve, [NOW] * 4))
    assert sum(bool(r) for r in results) == 1
    database.get_engine().dispose()
    assert not review.reserve(NOW + timedelta(minutes=4, seconds=59))
    assert get(key).auto_checks == 1
    assert review.reserve(NOW + timedelta(minutes=5))
    assert get(key).auto_checks == 2


@pytest.mark.parametrize(
    "case", ["due", "no_schedule", "no_key", "run_lock", "executing"]
)
def test_will_not_spend_attempt_without_permission_or_idle_slot(api, monkeypatch, case):
    monkeypatch.setattr(service, "now_utc", lambda: NOW)
    if case != "no_schedule":
        schedule(
            NOW, 90 if case == "due" else 400, None if case == "no_key" else "test"
        )
    key = make(
        request_time=NOW - timedelta(minutes=5),
        status="executing" if case == "executing" else "unknown",
    )
    client = Mock()
    monkeypatch.setattr(service, "MXClient", client)
    if case == "run_lock":
        aniu_service._run_lock.acquire()
    try:
        assert aniu_service.reconcile_idle_intents() == {}
    finally:
        if case == "run_lock":
            aniu_service._run_lock.release()
    client.assert_not_called()
    assert get(key).auto_checks == 0


@pytest.mark.parametrize("payload", [{"status": 113}, {"code": "113"}])
def test_113_http_200_is_durable_and_no_fake_call_logs(api, monkeypatch, payload):
    post = mock_http(monkeypatch, payload)
    now = datetime.now(UTC)
    schedule(now)
    key = make(request_time=now - timedelta(minutes=3))
    assert aniu_service.reconcile_idle_intents() == {"self_select_confirmed": 0}
    database.get_engine().dispose()
    with session_scope() as db:
        assert mx.paused(db, mx.WATCH, now)
        assert not mx.paused(db, mx.ORDERS, now)
        assert mx.paused(db, mx.MANAGE, now)
        _, midnight = mx._window(now)
        assert not mx.paused(db, mx.WATCH, midnight)
    with (
        MXClient(api_key="fixture") as client,
        pytest.raises(RuntimeError, match="未请求上游"),
    ):
        client.get_self_selects()
    assert post.call_count == 1
    with session_scope() as db:
        rows = list(db.scalars(select(Log)))
        assert [(r.status, r.status_code, r.source) for r in rows] == [
            ("failed", 200, "idle_watch")
        ]
    assert get(key).auto_checks == 1 and get(key).status == "unknown"


def test_quota_does_not_consume_pending_attempts_or_silence_orders(api, monkeypatch):
    schedule(NOW)
    monkeypatch.setattr(service, "now_utc", lambda: NOW)
    key = make(request_time=NOW - timedelta(minutes=7))
    with session_scope() as db:
        db.add(
            Log(
                operation=mx.WATCH,
                status="failed",
                created_at=NOW,
                error_summary="status=113: quota",
            )
        )
        db.add(
            TradeIntent(
                signal_date="2026-12-26",
                symbol=TARGET,
                side="BUY",
                quantity=100,
                intent_key="x",
                status="unknown",
            )
        )
    client = Mock()
    monkeypatch.setattr(service, "MXClient", Mock(return_value=client))

    def orders(_client):
        assert mx.origin.get().source == "idle_trade"
        return {"unknown": 1}

    trade = Mock(side_effect=orders)
    monkeypatch.setattr(trade_intent_service, "reconcile_all_open_intents", trade)
    for _ in range(10):
        assert aniu_service.reconcile_idle_intents() == {"unknown": 1}
    assert trade.call_count == 10
    client.get_self_selects.assert_not_called()
    assert get(key).auto_checks == 0


@pytest.mark.parametrize(
    "message", ["status=1130: other", "连接失败 113", "status=429", "code=-113"]
)
def test_no_false_circuit(api, message):
    with session_scope() as db:
        db.add(
            Log(
                operation=mx.WATCH,
                status="failed",
                created_at=NOW,
                error_summary=message,
            )
        )
        db.flush()
        assert not mx.paused(db, mx.WATCH, NOW)


def test_310_calls_and_shanghai_midnight(api):
    start, end = mx._window(NOW)
    with session_scope() as db:
        for i in range(310):
            db.add(
                Log(
                    operation=mx.WATCH,
                    status="success" if i < 200 else "failed",
                    error_summary=None if i < 200 else "status=113: confidential",
                    status_code=200,
                    created_at=start.astimezone(UTC) + timedelta(minutes=i),
                    request_summary={"secret": "no-export"},
                    source="idle_watch",
                )
            )
        for t in (
            start.astimezone(UTC) - timedelta(microseconds=1),
            end.astimezone(UTC),
        ):
            db.add(Log(operation=mx.WATCH, status="success", created_at=t))
        db.flush()
        data = mx.usage(db, NOW)
        assert data["day"] == "2026-12-26"
        assert not mx.paused(db, mx.WATCH, end)
        assert mx.usage(db, end)["groups"][0]["success"] == 1
        g = data["groups"][0]
        assert (g["success"], g["failed"], g["quota_errors"], g["remaining"]) == (
            200,
            110,
            110,
            0,
        )
        assert g["first_113"] == "2026-12-26T03:20:00+08:00"
        assert "no-export" not in str(data) and "confidential" not in str(data)


def test_normal_team_and_main_calls_reuse_complete_snapshot_with_provenance(
    api, monkeypatch
):
    post = mock_http(monkeypatch, FULL)
    ids = [make(), make(symbol="测试样本"), make(symbol="600002", operation="REMOVE")]
    pending = make(symbol="测试", status="unknown")
    busy = make(status="executing")
    team = SimpleNamespace(
        budget=Mock(), settings=SimpleNamespace(), run_id=93, snapshot={}
    )

    @mx.track_run
    def run(*, run_id, schedule_id):
        with MXClient(api_key="fixture") as client:
            Team.read(team, client, "mx_get_self_selects")
            assert all(get(k).status == "verified" for k in ids)
            assert post.call_count == 1
            assert query(client)["ok"]

    run(run_id=93, schedule_id=12)
    assert mx.origin.get().source == "manual"
    assert get(pending).status == "unknown" and get(busy).status == "executing"
    sources = state(api)["groups"][0]["endpoints"][0]["sources"]
    assert [(s["source"], s["run_id"], s["schedule_id"]) for s in sources] == [
        ("research", 93, 12),
        ("main", 93, 12),
    ]
    assert post.call_count == 2


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"data": {"partialResults": {"rows": []}}},
        {"data": {"rows": []}},
        {"data": {"total": 2, "rows": [ROW]}},
        {"data": {"total": 0, "rows": [], "hasMore": True}},
        {"data": {"rows": [{"name": "A"}], "total": 1}},
        {"data": {"rows": [{"code": "??"}], "total": 1}},
        {"data": {"rows": [ROW, ROW], "total": 2}},
        {"data": {"rows": [{}], "total": 1}},
        {"data": {"total": 0, "rows": [], "partialResults": {}}},
    ],
)
def test_incomplete_or_ambiguous_list_never_proves_remove(api, payload):
    key = make(symbol="600003", operation="REMOVE")
    client = Mock()
    client.get_self_selects.return_value = payload
    query(client)
    assert get(key).status == "unknown"
    assert client.get_self_selects.call_count == 1


def test_snapshot_does_not_resolve_later_intent_or_overwrite_review(api):
    key = make()

    def read():
        with session_scope() as db:
            db.get(Intent, key).status = "failed"
        make()
        return FULL

    query(SimpleNamespace(get_self_selects=read))
    assert get(key).status == "failed"
    assert get(key + 1).status == "unknown"


def test_scheduled_query_breaker_does_not_block_other_reads_or_writes(api, monkeypatch):
    post = mock_http(monkeypatch, {"status": 113})
    with (
        MXClient(api_key="fixture") as client,
        mx.calling("main", run_id=1, schedule_id=4),
    ):
        with pytest.raises(MXBusinessRejected):
            client.query_market("demo")
        with pytest.raises(RuntimeError, match="未请求上游"):
            client.query_market("demo")
        with pytest.raises(MXBusinessRejected):
            client.get_positions()
        with pytest.raises(MXBusinessRejected):
            client._post(mx.PREFIX + "mockTrading/cancel", {})
    assert post.call_count == 3


@pytest.mark.parametrize("outcome", ["verified", "failed"])
def test_manual_closure_has_explicit_versioned_audit_without_remote_write(api, outcome):
    key, url, body = manual(api)
    args = dict(
        body, outcome=outcome, confirmed=True, evidence="独立核对妙想操作流水记录"
    )
    assert api.post(url + "/resolve", json=args).status_code == 200
    assert api.post(url + "/resolve", json=args).status_code == 409
    assert get(key).status == outcome
    assert (get(key).verified_at is not None) == (outcome == "verified")
    data = state(api)
    assert not data["pending"]
    audit = data["history"][0]["review"]
    assert (
        audit["user"]
        and audit["previous"] == "unknown"
        and audit["evidence"] == args["evidence"]
    )
    with session_scope() as db:
        assert db.scalar(select(Log)) is None


@pytest.mark.parametrize(
    "change",
    [
        {"confirmed": False},
        {"confirmed": "true"},
        {"evidence": "  "},
        {"outcome": "delete"},
        {"updated_at": "stale"},
        {"symbol": "600002"},
        {"operation": "REMOVE"},
        {"user": "other"},
    ],
)
def test_review_rejects_invalid_confirmation(api, change):
    key, url, body = manual(api)
    body.update(outcome="failed", confirmed=True, evidence="外部已核对未执行")
    assert api.post(url + "/resolve", json=body | change).status_code in (409, 422)
    assert get(key).status == "unknown"


def test_authentication_and_busy_guard(api):
    key, url, body = manual(api)
    with aniu_service._run_lock:
        assert api.post(url + "/check", json=body).status_code == 409
    api.headers.pop("authorization")
    assert api.get(BASE + "/usage").status_code == 401
    for endpoint in ("check", "resolve"):
        assert api.post(url + "/" + endpoint, json=body).status_code == 401
    assert get(key).status == "unknown"


@pytest.mark.parametrize("payload,expected", [(FULL, True), (EMPTY, False)])
def test_manual_check_target_only_and_read_only(api, monkeypatch, payload, expected):
    schedule(datetime.now(UTC))
    key, url, body = manual(api)
    other = make(symbol="测试样本")
    post = mock_http(monkeypatch, payload)
    result = api.request("POST", url + "/check", json=body)
    assert result.status_code == 200 and result.json()["verified"] == expected
    assert post.call_count == 1 and post.call_args.args[0].endswith(mx.WATCH)
    assert get(other).status == "unknown" and get(key).auto_checks == 0
    assert get(key).status == ("verified" if expected else "unknown")
    assert (
        state(api)["groups"][0]["endpoints"][0]["sources"][0]["source"]
        == "manual_review"
    )


def test_passive_read_does_not_race_an_inflight_write(api):
    from skills.mx_core.execution import _SELF_SELECT_OP_LOCK

    key = make(status="submitted")
    client = Mock()
    client.get_self_selects.return_value = FULL
    with _SELF_SELECT_OP_LOCK:
        assert query(client)["ok"]
    assert get(key).status == "submitted"
    assert query(client)["ok"] and get(key).status == "verified"


def test_midnight_resumes_only_due_unexpired_checks(api, monkeypatch):
    start, end = mx._window(NOW)
    midnight = end.astimezone(UTC)
    schedule(NOW)
    old = make(request_time=start.astimezone(UTC) - timedelta(hours=1))
    current = make(symbol="600002", request_time=midnight - timedelta(minutes=5))
    with session_scope() as db:
        db.add(
            Log(
                operation=mx.MANAGE,
                status="failed",
                error_summary="code=113",
                created_at=NOW,
            )
        )
    client = Mock()
    client.get_self_selects.return_value = EMPTY
    monkeypatch.setattr(service, "MXClient", Mock(return_value=client))
    monkeypatch.setattr(service, "now_utc", lambda: midnight - timedelta(seconds=1))
    assert not aniu_service.reconcile_idle_intents()
    assert get(current).auto_checks == 0
    monkeypatch.setattr(service, "now_utc", lambda: midnight)
    aniu_service.reconcile_idle_intents()
    assert get(old).auto_checks == 0 and get(current).auto_checks == 1
    client.get_self_selects.assert_called_once()


def test_no_circuit_for_mandatory_trade_preflight_or_order_writes(api, monkeypatch):
    post = mock_http(monkeypatch, {"status": 113})
    with (
        MXClient(api_key="fixture") as client,
        mx.calling("main", run_id=12, schedule_id=56),
    ):
        with pytest.raises(MXBusinessRejected):
            client.get_orders()
        with pytest.raises(RuntimeError, match="未请求上游"):
            client.get_orders()
        with mx.calling("execution"):
            with pytest.raises(MXBusinessRejected):
                client.get_orders()
            with pytest.raises(MXBusinessRejected):
                client._post(mx.PREFIX + "mockTrading/trade", {})
    assert post.call_count == 3


def test_manual_check_while_paused_costs_nothing(api):
    key, url, body = manual(api)
    with session_scope() as db:
        db.add(
            Log(operation=mx.WATCH, status="failed", error_summary="status=113: quota")
        )
    assert api.post(url + "/check", json=body).status_code == 429
    assert get(key).status == "unknown"
    assert state(api)["groups"][0]["failed"] == 1


def test_ordinary_read_can_confirm_only_positive_name_or_complete_absence(api):
    a = make(symbol="样本一", operation="REMOVE")
    b = make(symbol="样本二", operation="REMOVE")
    c = make(symbol="样本三", operation="ADD")
    d = make(symbol="600002", operation="REMOVE")
    client = Mock()
    client.get_self_selects.return_value = {
        "data": {
            "total": 2,
            "rows": [{"code": "600003", "name": "样本三"}, {"code": "600005"}],
        }
    }
    query(client)
    assert [get(k).status for k in (a, b, c, d)] == [
        "unknown",
        "unknown",
        "verified",
        "verified",
    ]
    client.get_self_selects.return_value = EMPTY
    query(client)
    assert get(a).status == get(b).status == "verified"


def test_restart_recovers_executing_without_resetting_the_clock(api):
    key = make(status="executing")
    assert intents.reconcile_stale_intents() == 1
    row = get(key)
    assert row.status == "unknown" and row.next_check_at is None
    assert review.describe(row, datetime.now(UTC))["manual"]
