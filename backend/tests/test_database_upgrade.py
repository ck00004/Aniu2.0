"""Exercise real SQLite transactions, WAL, startup gates and interrupted migrations."""

from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from pathlib import Path
from threading import Event
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from app import main
from app.core.config import get_settings
from app.db import database, migrations
from app.db.database import init_db
from app.services.scheduler_service import scheduler_service


@pytest.fixture()
def legacy_db(tmp_path, monkeypatch):
    path = tmp_path / "old file.db"
    monkeypatch.setenv("SQLITE_DB_PATH", str(path))
    monkeypatch.setenv("APP_LOGIN_PASSWORD", "offline-test")
    monkeypatch.setattr(
        main.trading_calendar_service, "warm_up_months", lambda *_: None
    )
    get_settings.cache_clear()
    monkeypatch.setattr(database, "_engine", None)
    monkeypatch.setattr(database, "_session_local", None)
    init_db()
    database.get_engine().dispose()
    with closing(sqlite3.connect(path)) as c:
        c.executescript("""
            DROP TABLE research_records;
            DROP TABLE news_events;
            DROP TABLE research_config;
            DROP TABLE news_checkpoints;
            DROP TABLE shadow_records;
            DROP TABLE schema_migrations;
            DROP TABLE schema_meta;
            PRAGMA user_version=0;
            ALTER TABLE trade_intents DROP COLUMN unknown_checks;
            ALTER TABLE trade_intents DROP COLUMN first_unknown_at;
            ALTER TABLE strategy_runs DROP COLUMN metrics_status;
            INSERT INTO strategy_runs(id,status,run_type,market_day_type,trigger_source,schedule_name,decision_payload)
             VALUES(1,'completed','analysis','trading_day','manual','盘后','{"tool_calls":[{"name":"mx_moni_trade"}]}');
            INSERT INTO trade_intents(signal_date,symbol,side,tranche_id,intent_key,quantity,status,run_id,provider_order_id)
             VALUES('2026-12-22','600000','BUY',1,'test',200,'partially_filled',1,'OID');
            INSERT INTO strategy_schedules(name,run_type,market_day_type,interval_minutes,enabled,timeout_seconds,retry_count,task_prompt,cron_expression)
             VALUES('上午运行1号','analysis','trading_day',30,0,1800,0,'保留自定义策略','0 10 * * 1-5'),
                   ('午间复盘','trade','trading_day',30,0,1800,0,'保留另一条','0 12 * * 1-5');
        """)
    from app.db.models import AppSettings

    with database.session_scope() as db:
        db.add(
            AppSettings(
                id=1,
                automation_context_window_tokens=65536,
                automation_target_prompt_tokens=24000,
                llm_reasoning_effort="minimal",
                system_prompt="第九节保留",
            )
        )
    database.get_engine().dispose()
    yield path
    database.get_engine().dispose()
    get_settings.cache_clear()


def snapshot(path):
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        return (db.execute("PRAGMA user_version").fetchone()[0], tuple(db.iterdump()))


def backups(path):
    return list((path.parent / "migration_backups").glob("*.bak"))


def test_backup_includes_uncheckpointed_wal_and_legacy_upgrade_is_idempotent(legacy_db):
    with closing(sqlite3.connect(legacy_db)) as writer:
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute("UPDATE app_settings SET llm_model='only-in-wal'")
        writer.commit()
        assert Path(str(legacy_db) + "-wal").stat().st_size > 0
        before = snapshot(legacy_db)
        init_db()
    assert len(backups(legacy_db)) == 1
    assert snapshot(backups(legacy_db)[0]) == before
    with closing(sqlite3.connect(legacy_db)) as c:
        assert c.execute(
            "SELECT version FROM schema_migrations ORDER BY id"
        ).fetchall() == [("2.0.0",), ("2.0.1",), ("2.1.0",), ("2.1.1",), ("2.1.4",)]
        assert c.execute(
            "SELECT name,run_type,task_prompt FROM strategy_schedules ORDER BY id"
        ).fetchall() == [
            ("上午运行1号", "analysis", "保留自定义策略"),
            ("午间复盘", "trade", "保留另一条"),
        ]
        assert c.execute(
            "SELECT automation_context_window_tokens,automation_target_prompt_tokens,llm_reasoning_effort,system_prompt,llm_model FROM app_settings"
        ).fetchone() == (65536, 24000, "minimal", "第九节保留", "only-in-wal")
        assert c.execute(
            "SELECT status,provider_order_id,unknown_checks,first_unknown_at FROM trade_intents"
        ).fetchone() == ("partially_filled", "OID", 0, None)
        assert c.execute(
            "SELECT run_type,metrics_status FROM strategy_runs"
        ).fetchone() == ("trade", None)
        assert c.execute("PRAGMA foreign_key_check").fetchone() is None
        assert c.execute("SELECT count(*) FROM research_records").fetchone()[0] == 0
    first = snapshot(legacy_db)
    assert first[0] == migrations.NUMBER
    init_db()
    assert first == snapshot(legacy_db) and len(backups(legacy_db)) == 1


@pytest.mark.parametrize("problem", ["data", "counts", "ddl", "verify"])
def test_fault_rolls_back_every_step_and_retains_valid_backup(
    legacy_db, monkeypatch, problem
):
    previous = snapshot(legacy_db)
    verify = migrations._validate

    def fault(db, counts, protected):
        if problem == "data":
            db.execute("UPDATE trade_intents SET status='filled'")
        if problem == "counts":
            db.execute("DELETE FROM trade_intents")
        if problem == "ddl":
            db.execute("DROP TABLE news_checkpoints")
        if problem == "verify":
            raise OSError("injected")
        verify(db, counts, protected)

    with monkeypatch.context() as m:
        m.setattr(migrations, "_validate", fault)
        with pytest.raises((migrations.MigrationError, OSError)):
            init_db()
    assert snapshot(legacy_db) == previous == snapshot(backups(legacy_db)[0])
    init_db()
    assert snapshot(legacy_db)[0] == migrations.NUMBER


def test_hard_exit_during_ddl_recovers_on_next_start(legacy_db):
    before = snapshot(legacy_db)
    script = """import os
from app.db.database import init_db
def progress(phase,pct):
    if phase=='validate':
        os._exit(47)
init_db(progress)
"""
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=Path(__file__).parents[1],
        env=dict(os.environ),
        timeout=20,
    )
    assert result.returncode == 47
    assert before == snapshot(legacy_db) == snapshot(backups(legacy_db)[0])
    init_db()
    assert snapshot(legacy_db)[0] == migrations.NUMBER


def test_migration_rejects_newer_version_and_preserves_file(legacy_db):
    with closing(sqlite3.connect(legacy_db)) as db:
        db.execute("PRAGMA user_version=99999")
    before = snapshot(legacy_db)
    with pytest.raises(migrations.MigrationError, match="高于"):
        init_db()
    assert before == snapshot(legacy_db)
    assert not backups(legacy_db)


def test_space_error_does_not_start_scheduler_or_expose_file(legacy_db, monkeypatch):
    start = Mock()
    monkeypatch.setattr(scheduler_service, "start", start)
    before = snapshot(legacy_db)
    monkeypatch.setattr(migrations.shutil, "disk_usage", lambda path: Mock(free=5))
    with TestClient(main.create_app()) as client:
        state = wait_status(client, "failed")
        assert state["error"] == "space" and str(legacy_db) not in str(state)
        assert client.get("/health").status_code == 503
        assert (
            client.post(
                "/api/aniu/login", json={"password": "offline-test"}
            ).status_code
            == 503
        )
        assert client.post("/api/aniu/run").status_code == 503
    assert not backups(legacy_db) and before == snapshot(legacy_db)
    start.assert_not_called()


def wait_status(client, target):
    for _ in range(250):
        r = client.get("/health/migration")
        if r.json()["status"] == target:
            return r.json()
        time.sleep(0.02)
    pytest.fail(str(r.json()))


def test_gate_and_history(legacy_db, monkeypatch):
    start = Mock()
    monkeypatch.setattr(scheduler_service, "start", start)
    monkeypatch.setattr(scheduler_service, "stop", lambda: None)
    original = migrations._validate
    pause, release = Event(), Event()

    def hold(*a):
        pause.set()
        assert release.wait(6)
        original(*a)

    monkeypatch.setattr(migrations, "_validate", hold)
    with TestClient(main.create_app()) as client:
        try:
            assert pause.wait(5)
            assert client.get("/health/migration").json()["phase"] == "validate"
            assert client.get("/health").status_code == 503
            assert client.post("/api/aniu/run").status_code == 503
            start.assert_not_called()
        finally:
            release.set()
        assert wait_status(client, "ready")["progress"] == 100
        start.assert_called_once()
        assert client.get("/health").status_code == 200
        url = "/api/aniu/database/history"
        assert client.get(url).status_code == 401
        token = client.post(
            "/api/aniu/login", json={"password": "offline-test"}
        ).json()["token"]
        info = client.get(url, headers={"Authorization": "Bearer " + token}).json()
        assert info["version"] == migrations.VERSION
        assert info["history"][0]["backup"] == backups(legacy_db)[0].name
        assert info["history"][0]["counts"]["trade_intents"] == 1


def test_many_legacy_rows_keyset_and_corrupt_json(legacy_db, monkeypatch):
    monkeypatch.setattr(migrations.legacy, "BATCH_SIZE", 3)
    with closing(sqlite3.connect(legacy_db)) as db:
        db.executemany(
            """INSERT INTO strategy_runs(id,status,run_type,market_day_type,trigger_source,decision_payload)
            VALUES(?,'completed','analysis','trading_day','manual',?)""",
            [
                (
                    i * 20,
                    "bad"
                    if i % 2 == 0
                    else '{"tool_calls":[{"name":"mx_moni_cancel"}]}',
                )
                for i in range(1, 31)
            ],
        )
        db.commit()
    progress = []
    init_db(lambda p, n: progress.append(n) if p == "backfill" else None)
    assert len(progress) == 11 and progress == sorted(progress)
    with closing(sqlite3.connect(legacy_db)) as c:
        assert (
            c.execute(
                "SELECT count(*) FROM strategy_runs WHERE run_type='trade'"
            ).fetchone()[0]
            == 16
        )


def test_old_stage_d_version_and_schema_repair(legacy_db):
    with closing(sqlite3.connect(legacy_db)) as c:
        c.executescript(
            "CREATE TABLE schema_meta(key TEXT PRIMARY KEY,value TEXT); INSERT INTO schema_meta VALUES('schema_version','2026-11-03-stage-d');"
        )
    init_db()
    with closing(sqlite3.connect(legacy_db)) as c:
        c.execute("ALTER TABLE trade_intents DROP COLUMN unknown_checks")
    assert migrations.pending(legacy_db)
    init_db()
    assert not migrations.pending(legacy_db)
    with closing(sqlite3.connect(legacy_db)) as c:
        assert (
            c.execute(
                "SELECT kind FROM schema_migrations ORDER BY id DESC LIMIT 1"
            ).fetchone()[0]
            == "repair"
        )
    assert len(backups(legacy_db)) == 2


def test_missing_schedule_type_never_enables_trading(legacy_db):
    with closing(sqlite3.connect(legacy_db)) as c:
        c.execute("ALTER TABLE strategy_schedules DROP COLUMN run_type")
        c.execute("UPDATE strategy_schedules SET enabled=1")
        c.commit()
    init_db()
    with closing(sqlite3.connect(legacy_db)) as c:
        assert c.execute(
            "SELECT run_type,enabled FROM strategy_schedules"
        ).fetchall() == [("analysis", 1), ("analysis", 1)]


def test_failed_fk_check_preserves_unresolved_intent_for_manual_repair(legacy_db):
    with closing(sqlite3.connect(legacy_db)) as c:
        c.execute("PRAGMA foreign_keys=OFF")
        c.execute("UPDATE trade_intents SET run_id=999")
        c.commit()
    before = snapshot(legacy_db)
    with pytest.raises(migrations.MigrationError) as error:
        init_db()
    assert error.value.code == "foreign_key"
    assert snapshot(legacy_db) == before


def test_fresh_database_no_backup(legacy_db):
    database.get_engine().dispose()
    legacy_db.unlink()
    init_db()
    assert not backups(legacy_db)
    assert not migrations.pending(legacy_db)
    with closing(sqlite3.connect(legacy_db)) as c:
        assert c.execute(
            "SELECT kind FROM schema_migrations ORDER BY id DESC LIMIT 1"
        ).fetchone() == ("create",)


def test_failed_recovery_keeps_scheduler_stopped_after_committed_schema(
    legacy_db, monkeypatch
):
    start = Mock()
    monkeypatch.setattr(scheduler_service, "start", start)
    monkeypatch.setattr(
        main.aniu_service,
        "fail_stale_running_runs",
        Mock(side_effect=RuntimeError("interrupted")),
    )
    with TestClient(main.create_app()) as client:
        assert wait_status(client, "failed")["phase"] == "restore"
        assert client.post("/api/aniu/run").status_code == 503
        start.assert_not_called()
    assert snapshot(legacy_db)[0] == migrations.NUMBER
    assert len(backups(legacy_db)) == 1


def test_upgrade_201_once_and_retain_research(legacy_db):
    init_db()
    with closing(sqlite3.connect(legacy_db)) as db:
        db.executescript("""
            DROP TABLE event_reviews;
            DROP TABLE replay_records;
            DROP TABLE market_observations;
            DELETE FROM schema_migrations WHERE version IN ('2.1.0','2.1.1','2.1.4');
            UPDATE schema_meta SET value='2.0.1' WHERE key='schema_version';
            PRAGMA user_version=20001;
            INSERT OR REPLACE INTO research_config(id,options) VALUES(1,'{"collaborate":false}');
        """)
    n = len(backups(legacy_db))
    init_db()
    init_db()
    assert len(backups(legacy_db)) == n + 1
    with closing(sqlite3.connect(legacy_db)) as db:
        assert db.execute(
            "SELECT previous,version FROM schema_migrations ORDER BY id DESC LIMIT 2"
        ).fetchall() == [("2.1.1", "2.1.4"), ("2.1.0", "2.1.1")]
        assert (
            db.execute("SELECT options FROM research_config WHERE id=1").fetchone()[0]
            == '{"collaborate":false}'
        )
        for table in ("event_reviews", "market_observations", "replay_records"):
            assert db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0


def test_210_to_211_migration_preserves_prompt_switches_and_defaults_memory(legacy_db):
    init_db()
    with closing(sqlite3.connect(legacy_db)) as db:
        db.executescript("""
            DROP TABLE news_preparation_records;
            ALTER TABLE strategy_schedules DROP COLUMN retry_deadline_at;
            ALTER TABLE memory_items DROP COLUMN trust_level;
            ALTER TABLE memory_items DROP COLUMN review_evidence;
            INSERT INTO memory_items(content,reason,version) VALUES('历史经验不能自动变规则','原始依据',3);
            UPDATE app_settings SET trade_enabled=1;
            UPDATE strategy_schedules SET enabled=1;
            DELETE FROM schema_migrations WHERE version IN ('2.1.1','2.1.4');
            UPDATE schema_meta SET value='2.1.0' WHERE key='schema_version';
            PRAGMA user_version=20100;
        """)
    before=snapshot(legacy_db); n=len(backups(legacy_db))
    init_db(); init_db()
    assert len(backups(legacy_db))==n+1
    assert snapshot(legacy_db)[0]==20104
    assert any(snapshot(p)==before for p in backups(legacy_db))
    with closing(sqlite3.connect(legacy_db)) as db:
        assert db.execute("SELECT system_prompt,trade_enabled FROM app_settings").fetchone()==("第九节保留",1)
        assert db.execute("SELECT count(*) FROM strategy_schedules WHERE enabled=1").fetchone()==(2,)
        assert db.execute("SELECT content,reason,version,trust_level FROM memory_items").fetchone()==("历史经验不能自动变规则","原始依据",3,"L3")
        assert db.execute("PRAGMA foreign_key_check").fetchone() is None
