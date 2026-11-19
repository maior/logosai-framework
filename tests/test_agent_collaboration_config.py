"""agents.json 의 두 형태를 모두 읽는다 (2026-11-19).

패키지 기본 설정(config/agents.json)은 `agents` 가 {id: {...}} dict 인데 로더는
list 만 가정해, 기동마다 "'str' object has no attribute 'get'" ERROR 를 내고
에이전트 0개로 시작했다.
"""
import json

from logosai.agent_collaboration import AgentCollaborationManager


def _write(tmp_path, payload):
    p = tmp_path / "agents.json"
    p.write_text(json.dumps(payload), encoding="utf-8")
    return str(p)


def test_dict_form_keyed_by_id(tmp_path):
    path = _write(tmp_path, {"agents": {
        "calc": {"name": "Calc", "description": "계산", "capabilities": ["math"]},
        "search": {"description": "검색"},
    }})
    m = AgentCollaborationManager(agents_config_path=path)
    assert set(m.available_agents) == {"calc", "search"}
    assert m.available_agents["calc"]["name"] == "Calc"
    assert m.available_agents["search"]["name"] == "search"   # 이름 없으면 id


def test_list_form_still_works(tmp_path):   # 대조군 — ACP 의 agents.json 형태
    path = _write(tmp_path, {"agents": [{"agent_id": "calc", "name": "Calc"}]})
    m = AgentCollaborationManager(agents_config_path=path)
    assert list(m.available_agents) == ["calc"]


def test_dict_form_explicit_agent_id_wins(tmp_path):
    path = _write(tmp_path, {"agents": {"k": {"agent_id": "real_id"}}})
    m = AgentCollaborationManager(agents_config_path=path)
    assert list(m.available_agents) == ["real_id"]


def test_packaged_default_config_loads_without_error(caplog):
    m = AgentCollaborationManager()
    assert len(m.available_agents) > 0
