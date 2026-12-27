"""Compatibility steps for pre-versioned SQLite files. Never commits independently."""

from __future__ import annotations

import json
import logging
import os

from sqlalchemy import UniqueConstraint, inspect, literal

from app.db.models import Base

log = logging.getLogger(__name__)
BACKFILL = "backfill_strategy_run_types_v1"
BATCH_SIZE = 250

# Do not infer a successful write, an order identity, or an intent state from a missing column.
_DEFAULTS = {
    "self_select_intents": {"auto_checks": 0},
    "trade_intents": {"unknown_checks": 0, "tranche_id": 1},
    "memory_items": {"version": 1, "trust_level": "L3"},
    "chat_sessions": {"kind": "user", "summary_revision": 0},
    "strategy_schedules": {
        "run_type": "analysis",
        "market_day_type": "trading_day",
        "timeout_seconds": 1800,
        "retry_count": 0,
        "enabled": 0,
        "interval_minutes": 30,
    },
    "strategy_runs": {
        "run_type": "analysis",
        "market_day_type": "trading_day",
        "trigger_source": "manual",
    },
    "strategy_run_actions": {
        "sequence_no": 1,
        "phase": "planned",
        "action_type": "UNKNOWN",
    },
    "strategy_run_action_results": {"attempt_no": 1},
    "app_settings": {"trade_enabled": False},
}
_INDEXES = {
    "strategy_run_actions_run_id_sequence_no": "strategy_run_actions(run_id,sequence_no)",
    "strategy_run_actions_run_id_status": "strategy_run_actions(run_id,status)",
    "strategy_run_action_results_action_id_attempt_no": "strategy_run_action_results(action_id,attempt_no)",
    "chat_messages_session_kind_id": "chat_messages(session_id,message_kind,id DESC)",
    "strategy_runs_chat_session_id": "strategy_runs(chat_session_id)",
    "strategy_runs_schedule_id": "strategy_runs(schedule_id)",
}


def add_missing_columns(conn, table, present):
    name = table.name
    for col in table.columns:
        if col.name in present:
            continue
        definition = col.type.compile(dialect=conn.dialect)
        default = _DEFAULTS.get(name, {}).get(col.name)
        if (
            name == "app_settings"
            and default is None
            and col.default is not None
            and col.default.is_scalar
        ):
            default = col.default.arg
        if default is not None:
            value = literal(default).compile(
                dialect=conn.dialect, compile_kwargs={"literal_binds": True}
            )
            definition += f" DEFAULT {value}"
        elif col.primary_key or not col.nullable:
            # Omitting a timestamp on old actions is safe only with a known creation time.
            if col.name == "updated_at" and "created_at" in present:
                conn.exec_driver_sql(
                    f'ALTER TABLE "{name}" ADD COLUMN updated_at DATETIME'
                )
                conn.exec_driver_sql(f'UPDATE "{name}" SET updated_at=created_at')
                continue
            raise RuntimeError(f"数据库缺少无法安全推断的字段 {name}.{col.name}")
        for fk in col.foreign_keys:
            definition += f' REFERENCES "{fk.column.table.name}"("{fk.column.name}") ON DELETE {fk.ondelete or "NO ACTION"}'
        conn.exec_driver_sql(
            f'ALTER TABLE "{name}" ADD COLUMN "{col.name}" {definition}'
        )


def ensure_indexes(conn):
    for table in Base.metadata.sorted_tables:
        names = {index["name"] for index in inspect(conn).get_indexes(table.name)}
        for index in table.indexes:
            if index.name not in names:
                index.create(conn)
        # SQLite will not add a unique constraint to an existing table on create_all.
        unique = [
            tuple(c.columns.keys())
            for c in table.constraints
            if isinstance(c, UniqueConstraint)
        ]
        if unique:
            indices = conn.exec_driver_sql(f'PRAGMA index_list("{table.name}")').all()
            actual = {
                tuple(
                    r[0]
                    for r in conn.exec_driver_sql(
                        "SELECT name FROM pragma_index_info(?) ORDER BY seqno", (i[1],)
                    )
                )
                for i in indices
                if i[2] and not i[4]
            }
            for cols in unique:
                if cols not in actual:
                    key = f"uq_{table.name}_{'_'.join(cols)}"
                    conn.exec_driver_sql(
                        f'CREATE UNIQUE INDEX "{key}" ON "{table.name}" ({",".join(cols)})'
                    )
    for key, ddl in _INDEXES.items():
        conn.exec_driver_sql(f"CREATE INDEX IF NOT EXISTS ix_{key} ON {ddl}")
    if os.getenv("ANIU_SKIP_HEAVY_INDEXES", "").lower() not in ("", "0", "false"):
        return
    if conn.exec_driver_sql(
        "SELECT 1 FROM sqlite_master WHERE name='ix_strategy_runs_status_started_id'"
    ).first():
        return
    if conn.exec_driver_sql("""SELECT 1 FROM strategy_runs
         WHERE llm_request_payload IS NOT NULL OR llm_response_payload IS NOT NULL
         OR skill_payloads IS NOT NULL OR decision_payload IS NOT NULL LIMIT 1""").first():
        log.info(
            "Deferred large strategy_runs index until legacy payloads are archived"
        )
    else:
        conn.exec_driver_sql(
            "CREATE INDEX ix_strategy_runs_status_started_id ON strategy_runs(status, started_at DESC, id DESC)"
        )


def repair_columns(conn):
    inspector = inspect(conn)
    for table in Base.metadata.sorted_tables:
        columns = {r["name"] for r in inspector.get_columns(table.name)}
        add_missing_columns(conn, table, columns)
    # Only fill missing fields. Preserve custom task types, model options and token limits.
    conn.exec_driver_sql("""UPDATE app_settings SET
        llm_thinking_enabled=coalesce(llm_thinking_enabled,0),
        llm_reasoning_effort=coalesce(nullif(llm_reasoning_effort,''),'high'),
        prompt_templates_json=coalesce(prompt_templates_json,'{}'),
        automation_context_window_tokens=coalesce(automation_context_window_tokens,131072),
        automation_target_prompt_tokens=coalesce(automation_target_prompt_tokens,111411),
        automation_recent_message_limit=coalesce(automation_recent_message_limit,24),
        automation_enable_auto_compaction=coalesce(automation_enable_auto_compaction,1),
        automation_idle_summary_hours=coalesce(automation_idle_summary_hours,12),
        automation_context_source=coalesce(nullif(automation_context_source,''),'default')
        WHERE llm_thinking_enabled IS NULL OR coalesce(llm_reasoning_effort,'')=''
        OR prompt_templates_json IS NULL OR automation_context_window_tokens IS NULL
        OR automation_target_prompt_tokens IS NULL OR automation_recent_message_limit IS NULL
        OR automation_enable_auto_compaction IS NULL OR automation_idle_summary_hours IS NULL
        OR coalesce(automation_context_source,'')=''""")
    conn.exec_driver_sql("""UPDATE chat_sessions SET kind=coalesce(nullif(kind,''),'user'),
        summary_revision=coalesce(summary_revision,0)
        WHERE coalesce(kind,'')='' OR summary_revision IS NULL""")
    conn.exec_driver_sql(
        "UPDATE trade_intents SET unknown_checks=0 WHERE unknown_checks IS NULL"
    )
    conn.exec_driver_sql(
        "UPDATE strategy_schedules SET market_day_type='trading_day' WHERE trim(coalesce(market_day_type,''))=''"
    )
    conn.exec_driver_sql(
        "UPDATE strategy_schedules SET run_type='analysis' WHERE trim(coalesce(run_type,''))=''"
    )
    if conn.exec_driver_sql(
        "SELECT 1 FROM strategy_schedules WHERE run_type NOT IN ('analysis','trade') LIMIT 1"
    ).first():
        raise RuntimeError("无法识别的定时任务类型，请人工核对")
    ensure_indexes(conn)


def _has_trade(conn, run_id):
    # Load only one JSON at a time. Never collect all historical requests in memory.
    for field in ("executed_actions", "skill_payloads", "decision_payload"):
        raw = conn.exec_driver_sql(
            f"SELECT {field} FROM strategy_runs WHERE id=?", (run_id,)
        ).scalar()
        if not raw:
            continue
        try:
            obj = json.loads(raw)
        except (TypeError, ValueError, RecursionError):
            continue
        if field == "executed_actions":
            if isinstance(obj, list) and any(
                isinstance(i, dict)
                and str(i.get("action")).upper() in ("BUY", "SELL", "CANCEL")
                for i in obj
            ):
                return True
        elif isinstance(obj, dict) and isinstance(obj.get("tool_calls"), list):
            if any(
                isinstance(i, dict)
                and i.get("name") in ("mx_moni_trade", "mx_moni_cancel")
                for i in obj["tool_calls"]
            ):
                return True
    return False


def backfill_runs(conn, report):
    if (
        conn.exec_driver_sql(
            "SELECT value FROM schema_meta WHERE key=?", (BACKFILL,)
        ).scalar()
        == "done"
    ):
        return
    total = conn.exec_driver_sql("SELECT count(*) FROM strategy_runs").scalar()
    last = None
    done = 0
    while True:
        predicate = "WHERE r.id>?" if last is not None else ""
        parameters = (last, BATCH_SIZE) if last is not None else (BATCH_SIZE,)
        rows = (
            conn.exec_driver_sql(
                f"""SELECT r.id,r.schedule_name,r.run_type,r.market_day_type,
                s.market_day_type AS schedule_day,
                EXISTS(SELECT 1 FROM trade_orders o WHERE o.run_id=r.id) AS traded
                FROM strategy_runs r LEFT JOIN strategy_schedules s ON s.id=r.schedule_id
                {predicate} ORDER BY r.id LIMIT ?""",
                parameters,
            )
            .mappings()
            .all()
        )
        if not rows:
            break
        changes = []
        for row in rows:
            name = (row["schedule_name"] or "").strip()
            kind = (
                row["run_type"]
                if row["run_type"] in ("analysis", "trade")
                else "analysis"
            )
            if name.startswith(("上午运行", "下午运行")) or row["traded"]:
                kind = "trade"
            elif (
                kind != "trade"
                and name not in {"盘前分析", "午间复盘", "收盘分析", "夜间分析"}
                and _has_trade(conn, row["id"])
            ):
                kind = "trade"
            day = row["schedule_day"] or row["market_day_type"] or "trading_day"
            if (kind, day) != (row["run_type"], row["market_day_type"]):
                changes.append((kind, day, row["id"]))
        if changes:
            conn.exec_driver_sql(
                "UPDATE strategy_runs SET run_type=?,market_day_type=? WHERE id=?",
                changes,
            )
        last = rows[-1]["id"]
        done += len(rows)
        report("backfill", 60 + int(20 * done / max(1, total)))
    conn.exec_driver_sql(
        "INSERT OR REPLACE INTO schema_meta(key,value) VALUES (?, 'done')", (BACKFILL,)
    )
