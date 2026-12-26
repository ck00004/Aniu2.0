"""Synthetic replay of a blocked write; no real model/broker/account."""
from types import SimpleNamespace
from unittest.mock import Mock

from app.services.aniu_service import aniu_service
from app.services.runs import reports
from test_run_components import run_decision


def test_blocked_self_select_authority_reaches_next_run():
    planned = [
        {"name": "mx_manage_self_select", "id": str(i), "result": {"ok": True,
            "planned_action": {"action": "MANAGE_SELF_SELECT", "query": query}}}
        for i, query in enumerate(["删除样例甲", "加入样例乙"])
    ]
    decision = {"tool_calls": planned, "review_block": "快照过期"}
    runner = Mock()
    outcome = run_decision(runner, decision)
    assert not runner.mock_calls
    report = reports.build_execution_report_payload(decision=decision,
        executed_actions=outcome.executed, blocked_write_drafts=outcome.blocked,
        execution_summary=outcome.summary, planned_actions=outcome.planned)
    assert report["unresolved_actions"] == []
    assert [item["status"] for item in report["blocked_not_sent"]] == ["BLOCKED_NOT_SENT"] * 2
    assert all(item["write_attempts"] == 0 for item in report["blocked_not_sent"])
    record = SimpleNamespace(role="assistant", source="automation_run",
        content="后端最终报告", meta_payload={"status": "completed", "execution_report": report,
        "replay_messages": [{"role": "assistant", "content": "等待回读（错误草案）"}]})
    history = aniu_service._build_persistent_session_history_messages([record])
    assert len(history) == 1
    assert 'BLOCKED_NOT_SENT' in history[0]['content']
    assert '等待回读' not in history[0]['content']
    assert '删除样例甲' in history[0]['content'] and '加入样例乙' in history[0]['content']


def test_legacy_automation_record_prefers_backend_final_over_model_trace():
    record = SimpleNamespace(role="assistant", source="automation_run",
        content="## 系统执行结果（后端权威记录）\n计划未发送", meta_payload={
            "status": "completed", "replay_messages": [{"role": "assistant", "content": "已发送"}]})
    history = aniu_service._build_persistent_session_history_messages([record])
    assert history == [{"role": "assistant", "content": record.content}]


def test_failed_run_without_report_does_not_infer_an_unsent_request():
    record = SimpleNamespace(role="assistant", source="automation_run",
        content="执行失败：超时", meta_payload={"status": "failed", "replay_messages": []})
    assert "禁止盲目重试" in aniu_service._build_persistent_session_history_messages([record])[0]["content"]


def test_compaction_labels_analysis_and_retains_independent_blocked_facts():
    report = {"blocked_not_sent": [{"status": "BLOCKED_NOT_SENT", "query": "样例", "write_attempts": 0}]}
    record = SimpleNamespace(role="assistant", run_id=1, content="模型称已发送", meta_payload={"execution_report": report})
    text = aniu_service._build_compacted_summary_text([record])
    assert "非执行证明" in text and "BLOCKED_NOT_SENT" in text and '"write_attempts":0' in text
    summary = aniu_service._build_persistent_session_context_system_message(session=SimpleNamespace(archived_summary=text))
    assert "UNKNOWN 仅允许按持久化执行记录对账" in summary["content"]


def test_legacy_cold_report_recovers_exact_blocked_targets_without_guessing(api):
    from app.db.database import session_scope
    from app.db.models import ChatSession, ChatMessageRecord, StrategyRun
    from app.services.run_payload_service import run_payload_service
    with session_scope() as db:
        session=ChatSession(kind="automation",title="synthetic")
        db.add(session);db.flush()
        tool={"name":"mx_manage_self_select","id":"fixture","result":{"ok":True,"planned_action":{"action":"MANAGE_SELF_SELECT","query":"移除样例"}}}
        decision={"tool_calls":[tool],"review_block":"快照过期","execution_report":{"blocked_actions":[{"tool_name":"mx_manage_self_select","action_type":"MANAGE_SELF_SELECT","reason":"快照过期"}]}}
        run=StrategyRun(status="completed",decision_payload=decision,executed_actions=[])
        db.add(run);db.flush();run_payload_service.store_run_payloads(db,run);run.decision_payload=None
        msg=ChatMessageRecord(session_id=session.id,role="assistant",source="automation_run",run_id=run.id,
            message_kind="live_turn",content="## 系统执行结果（后端权威记录）\n计划已拦截，未发送写请求。",meta_payload={"status":"completed"})
        db.add(msg);db.flush();sid=session.id
    with session_scope() as db:
        result=aniu_service._list_unarchived_persistent_session_records(db=db,session_id=sid)
        report=result[0].meta_payload["execution_report"]
        assert report["blocked_not_sent"][0]["query"]=="移除样例"
        assert report["blocked_not_sent"][0]["write_attempts"]==0
        assert report["unresolved_actions"]==[]


def test_restart_ambiguous_external_write_never_continues_pending_or_replaces_plan(api, monkeypatch):
    from app.db.database import session_scope
    from app.db.models import StrategyRun, StrategyRunAction, SelfSelectIntent
    from app.services.execution_runner_service import execution_runner_service as runner
    from app.services.self_select_intent_service import self_select_intent_service
    from app.services.mx_skill_service import mx_skill_service
    import pytest
    with session_scope() as db:
        run=StrategyRun(status="running",run_type="analysis")
        db.add(run);db.flush();rid=run.id
        db.add_all([StrategyRunAction(run_id=rid,sequence_no=1,tool_name="mx_manage_self_select",action_type="MANAGE_SELF_SELECT",status="executing"),
                    StrategyRunAction(run_id=rid,sequence_no=2,tool_name="mx_manage_self_select",action_type="MANAGE_SELF_SELECT",status="planned"),
                    SelfSelectIntent(symbol="600001",operation="ADD",run_id=rid,status="executing")])
    assert self_select_intent_service.reconcile_stale_intents() == 1
    send=Mock();monkeypatch.setattr(mx_skill_service,"execute_tool",send)
    assert runner.execute_plan(run_id=rid,client=None,app_settings=None).unresolved_count==2
    with pytest.raises(RuntimeError,match="不得替换"):
        runner.replace_plan(run_id=rid,planned_actions=[{"sequence_no":1,"tool_name":"mx_manage_self_select","action_type":"MANAGE_SELF_SELECT"}])
    send.assert_not_called()
