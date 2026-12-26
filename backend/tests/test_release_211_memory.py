from app.services.memory_service import memory_service


def test_memory_trust_is_user_reviewed_not_model_self_promoted(api):
    path="/api/aniu/memories"
    auto=memory_service.write_for_agent(action="create",content="样例经验",reason="单样本")
    assert auto["ok"] and auto["item"]["trust_level"]=="L3"
    mid=auto["item"]["id"]
    assert api.put(f"{path}/{mid}",json={"expected_version":1,"trust_level":"L2"}).status_code==400
    assert api.put(f"{path}/{mid}",json={"expected_version":1,"trust_level":"L1","review_evidence":"不允许"}).status_code==422
    reviewed=api.put(f"{path}/{mid}",json={"expected_version":1,"trust_level":"L2","review_evidence":"人工核验了独立样本"})
    assert reviewed.status_code==200 and reviewed.json()["trust_level"]=="L2"
    assert not memory_service.write_for_agent(action="delete",memory_id=mid,expected_version=2)["ok"]
    assert not memory_service.write_for_agent(action="update",memory_id=mid,content="自动改写",expected_version=2)["ok"]
    changed=api.put(f"{path}/{mid}",json={"expected_version":2,"content":"样例经验更新"})
    assert changed.json()["trust_level"]=="L3"
    invalid=api.put(f"{path}/{mid}",json={"expected_version":3,"trust_level":"L4","review_evidence":"存在反例"})
    assert invalid.json()["trust_level"]=="L4"
    result=memory_service.search_for_agent(keywords=["样例经验"])
    assert not result["items"] and "L0" in result["memory_policy"]
    assert any(row["id"]==mid and row["content"]=="样例经验更新" for row in api.get(path).json()["items"])
