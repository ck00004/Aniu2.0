from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock
from app.services.research.budget import Options, scope
from app.services.research.news_preparation import NewsPreparationService, profile
from app.services.runs import news
from app.services.llm_service import llm_service
from app.services.service_values import SHANGHAI_TZ
from app.db.database import session_scope
from app.db.models import NewsEvent, NewsPreparationRecord
from sqlalchemy import select


def test_worker_prepares_two_lanes_once_then_consumes_without_new_requests(api, monkeypatch):
    now=datetime.now(SHANGHAI_TZ)
    settings=SimpleNamespace(jin10_api_base_url="https://jin.invalid",cls_api_base_url="https://cls.invalid",
        llm_base_url="https://llm.invalid",llm_api_key="synthetic",llm_model="sample",prompt_templates={})
    opts=Options(max_age=300); worker=NewsPreparationService()
    for svc in (news.jin10_news_service,news.cls_news_service):
        monkeypatch.setattr(svc,"fetch_news_items",Mock(return_value=([{"source_id":"1","time":"08:00:00","title":"样例","content":"样例"}],{"ok":True,"has_more":False})))
    def fake(**kwargs):
        scope.get().transport(lambda **kw:{"usage":{"total_tokens":321}},payload={"messages":[]},timeout_seconds=5)
        return "合成诊断，仅供测试",{},{}
    monkeypatch.setattr(llm_service,"generate_text",fake)
    key=(profile(settings,opts),f"1:{now.isoformat()}")
    worker.prepare(key,settings,opts,now)
    first,meta=worker.consume(settings,opts,now+timedelta(seconds=1))
    assert first and meta["background_snapshot_state"]=="ready"
    assert set(meta["used_sources"])=={"jin10","cls"}
    worker.prepare(key,settings,opts,now)
    second,again=worker.consume(settings,opts,now+timedelta(seconds=2))
    assert second==first and again["preparation_id"]==meta["preparation_id"]
    with session_scope() as db:
        rows=list(db.scalars(select(NewsPreparationRecord)).all())
        assert len(rows)==1 and rows[0].usage["tokens"]==642
    assert worker.consume(settings,opts,now+timedelta(seconds=301))[1]["background_snapshot_state"] in {"stale","pending"}
    with session_scope() as db:
        db.query(NewsEvent).filter(NewsEvent.source=="cls").update({"active":False})
    text,invalid=worker.consume(settings,opts,now+timedelta(seconds=3))
    assert text is None and invalid["background_snapshot_state"]=="revised"
