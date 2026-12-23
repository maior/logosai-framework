"""실행기가 AgentResponse 를 돌려줘도 dict 를 돌려준 것과 똑같이 다음 단계로 넘긴다.

발견 (2026-10-05, LLM 가이드 예제를 실제 LLM 으로 돌리다): 엔진의 핵심 결과 추출이
문자열·숫자·dict·list 만 알고 나머지 객체는 str() 로 떨어뜨려, 다음 단계 쿼리에
"<AgentResponse object at 0x...>" 가 실렸다. 그래서 SDK 자신의
AgentResponse 를 돌려주면 — `return await agent.process(...)`, 가장 자연스러운 실행기 —
단계 간 데이터가 조용히 끊겼다(요약 에이전트가 "텍스트를 붙여넣어 주세요"라고 답했다).
logos_api 는 ACP JSON 을 dict 로 넘겨 운영에선 드러나지 않았다.

대칭이 기준이다: 같은 내용을 dict 로 주든 AgentResponse 로 주든 다음 쿼리가 같은 것을 담는다.
실패도 마찬가지 — 돌려준 실패는 하류로 넘긴다(3-2 결정: 하류가 실패를 알아야 지어내지 않는다).
"""
import json

import pytest

from logosai import AgentResponse
from logosai.orchestration import (
    AgentRegistry, AgentRegistryEntry, AgentSchema, WorkflowOrchestrator,
)


def _registry():
    reg = AgentRegistry()
    for aid in ("first_agent", "second_agent"):
        reg.register_agent(AgentRegistryEntry(
            agent_id=aid, name=aid, description=aid, capabilities=[], tags=[],
            schema=AgentSchema(input_type="query", output_type="text")))
    return reg


def _llm(input_from):
    plan = json.dumps({"workflow_strategy": "sequential", "stages": [
        {"stage_id": 1, "execution_type": "sequential",
         "agents": [{"agent_id": "first_agent", "sub_query": "첫 일", "input_from": None}]},
        {"stage_id": 2, "execution_type": "sequential",
         "agents": [{"agent_id": "second_agent", "sub_query": "둘째 일", "input_from": input_from}]}]})

    async def invoke(prompt):
        if "두 가지만 판정하라" in prompt:
            return '{"unnecessary_agents": [], "broken_chain": false, "reason": "ok"}'
        return plan
    return invoke


FIRST = {
    "dict ok": {"success": True, "result": {"answer": "서울 21°C"}},
    "AgentResponse ok": AgentResponse.success(content={"answer": "서울 21°C"}),
    "dict fail": {"success": False, "error": "데이터 없음"},
    "AgentResponse fail": AgentResponse.error("데이터 없음"),
}


async def _second_query(first_result, input_from=("stage_1",)):
    seen = {}

    async def executor(agent_id, query, context):
        if agent_id == "first_agent":
            return first_result
        seen["query"] = query
        return {"success": True, "result": "ok"}

    await WorkflowOrchestrator(agent_executor=executor, registry=_registry(),
                               llm_invoke=_llm(list(input_from) if input_from else None)).run("x")
    return seen["query"]


@pytest.fixture(autouse=True)
def _gate_off(monkeypatch):
    monkeypatch.setenv("LOGOSAI_ARTIFACT_GATE", "off")


@pytest.mark.parametrize("kind", ["ok", "fail"])
async def test_agent_response_hands_off_like_a_dict(kind):
    from_dict = await _second_query(FIRST[f"dict {kind}"])
    from_response = await _second_query(FIRST[f"AgentResponse {kind}"])
    needle = "21°C" if kind == "ok" else "데이터 없음"
    assert needle in from_dict                               # 대조군 — dict 는 원래 넘어갔다
    assert needle in from_response, f"AgentResponse 결과가 다음 단계로 안 넘어갔다:\n{from_response}"


async def test_no_input_from_means_no_handoff_for_either_shape():
    """대조군 — 계획이 입력을 이어 주지 않으면 둘 다 넘기지 않는다 (추출만 고친 것)."""
    for first in (FIRST["dict ok"], FIRST["AgentResponse ok"]):
        assert "21°C" not in await _second_query(first, input_from=None)


async def test_empty_agent_response_does_not_leak_an_empty_shell():
    """내용 없는 성공 응답이 "{}" 같은 빈 껍데기 문자열로 새지 않는다."""
    query = await _second_query(AgentResponse.success(content={}))
    assert "{}" not in query


# ── 병렬 단계의 결과를 한 에이전트가 이어받는다 (2026-12-23) ───────────────────
# 계획이 `stage_1.<에이전트>` 로 입력을 가리키면 변환기가 병렬 결과 목록을 JSON 으로 쓰는데,
# AgentResponse 가 섞이면 거기서 예외가 나 단계가 통째로 사라졌고 결말은 success=True 였다.

def _fan_in_registry():
    reg = AgentRegistry()
    for aid in ("a_agent", "b_agent", "join_agent"):
        reg.register_agent(AgentRegistryEntry(
            agent_id=aid, name=aid, description=aid, capabilities=[], tags=[],
            schema=AgentSchema(input_type="query", output_type="text")))
    return reg


async def _fan_in(results, registry=None):
    plan = json.dumps({"workflow_strategy": "hybrid", "stages": [
        {"stage_id": 1, "execution_type": "parallel", "agents": [
            {"agent_id": "a_agent", "sub_query": "a", "input_from": None},
            {"agent_id": "b_agent", "sub_query": "b", "input_from": None}]},
        {"stage_id": 2, "execution_type": "sequential", "agents": [
            {"agent_id": "join_agent", "sub_query": "합쳐라",
             "input_from": ["stage_1.a_agent", "stage_1.b_agent"]}]}]})

    async def llm(prompt):
        if "두 가지만 판정하라" in prompt:
            return '{"unnecessary_agents": [], "broken_chain": false, "reason": "ok"}'
        return plan
    seen = {}

    async def executor(agent_id, query, context):
        if agent_id == "join_agent":
            seen["query"] = query
            return AgentResponse.success(content={"answer": "합침"})
        return results[agent_id]

    outcome = await WorkflowOrchestrator(agent_executor=executor, registry=registry or _fan_in_registry(),
                                         llm_invoke=llm).run("x")
    return outcome, seen.get("query", "")


@pytest.mark.parametrize("shape", ["dict", "AgentResponse"])
async def test_parallel_results_all_reach_the_next_agent(shape):
    def ok(text):
        return ({"success": True, "result": {"answer": text}} if shape == "dict"
                else AgentResponse.success(content={"answer": text}))
    outcome, query = await _fan_in({"a_agent": ok("서울 21°C"), "b_agent": ok("부산 24°C")})
    assert "21°C" in query and "24°C" in query
    assert "object at 0x" not in query
    assert outcome.success and outcome.successful_agents == 3


@pytest.mark.parametrize("shape", ["dict", "AgentResponse"])
async def test_a_returned_failure_next_to_a_success_still_reaches_the_next_agent(shape):
    bad = ({"success": False, "error": "데이터 없음"} if shape == "dict"
           else AgentResponse.error("데이터 없음"))
    _, query = await _fan_in({"a_agent": AgentResponse.success(content={"answer": "서울 21°C"}),
                              "b_agent": bad})
    assert "21°C" in query and "데이터 없음" in query


async def test_a_stage_that_never_ran_is_not_a_successful_workflow(monkeypatch):
    """단계가 실행되기 전에 무너지면 결과가 하나도 안 남는다 — 앞 단계가 됐다고 성공이 아니다."""
    from logosai.orchestration.data_transformer import DataTransformer

    async def broken(self, **kwargs):
        raise RuntimeError("cannot hand over")
    monkeypatch.setattr(DataTransformer, "transform", broken)
    ok = AgentResponse.success(content={"answer": "ok"})
    outcome, query = await _fan_in({"a_agent": ok, "b_agent": ok})
    assert query == ""                    # 대조군 — 이어받을 에이전트가 정말 안 돌았다
    assert outcome.success is False
    assert outcome.failed_agents == 1
