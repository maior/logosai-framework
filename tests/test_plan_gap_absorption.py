"""gap 을 선언하기 전에 범용 에이전트가 풀 수 있는지 한 번 묻는다 (2026-11-19).

측정: 좁은 전문 에이전트가 등록돼 있으면 그 옆 질문(파운드→kg, 섭씨→화씨, 로마 숫자 …)의 31%가
"에이전트가 없다"로 끝났다(48회 중 15회). 운영에서 그 선언은 좁은 에이전트를 하나 더 만드는 길이다.
같은 질문을 범용 에이전트에 직접 주면 22개 중 21개를 맞혔다 — 능력이 없는 것이 아니라 묻지 않은 것이다.

걷지 않는 gap: 외부 자원이 필요한 것(`required_resources`), 판정이 'NONE' 이거나 후보 이름이 아닌 것,
호출이 실패한 것. 명시적 생성 요청은 호출자(조직의 플래너)가 거른다.
"""
import asyncio

from logosai.orchestration.planner import absorb_gap_with_general_agent

GENERAL = {"calculator_agent": "수학적 계산을 수행하는 LLM 기반 계산기", "llm_search_agent": "LLM 지식으로 답하는 범용 에이전트"}


def _gap(**extra):
    return {"stages": [], "workflow_strategy": "sequential", "reasoning": "r", "capability_gap": {
        "detected": True, "missing_capabilities": ["x"], "required_resources": [], "reason": "없음", **extra}}


def _llm(answer):
    calls = []

    async def invoke(prompt):
        calls.append(prompt)
        if isinstance(answer, Exception):
            raise answer
        return answer
    invoke.calls = calls
    return invoke


def _run(plan, llm, general=GENERAL, query="150파운드는 몇 킬로그램이야?"):
    return asyncio.run(absorb_gap_with_general_agent(query, plan, general, llm))


def test_a_gap_a_general_agent_can_answer_becomes_a_one_agent_plan():
    llm = _llm("calculator_agent")
    plan, took = _run(_gap(), llm)
    assert took == "calculator_agent" and len(llm.calls) == 1
    assert plan["capability_gap"] is None
    [stage] = plan["stages"]
    assert stage["stage_id"] == 1 and [a["agent_id"] for a in stage["agents"]] == ["calculator_agent"]
    assert stage["agents"][0]["sub_query"] == "150파운드는 몇 킬로그램이야?" and not stage["agents"][0]["input_from"]
    assert "calculator_agent" in plan["reasoning"]                  # 왜 계획이 바뀌었는지 계획에 남는다


def test_the_question_shows_the_request_and_only_the_candidates():
    llm = _llm("NONE")
    _run(_gap(), llm)
    prompt = llm.calls[0]
    assert "150파운드는 몇 킬로그램이야?" in prompt and "calculator_agent" in prompt and "llm_search_agent" in prompt
    assert "NONE" in prompt


def test_none_keeps_the_gap():
    before = _gap()
    plan, took = _run(before, _llm("NONE"))
    assert took == "" and plan is before and plan["capability_gap"]["detected"] is True and plan["stages"] == []


def test_an_answer_that_is_not_exactly_a_candidate_keeps_the_gap():
    for answer in ("weather_agent", "calculator_agent 가 할 수 있습니다", "가능", "", "calculator"):
        plan, took = _run(_gap(), _llm(answer))
        assert took == "" and plan["capability_gap"]["detected"] is True, answer


def test_surrounding_whitespace_and_quotes_do_not_hide_an_exact_answer():
    for answer in (" calculator_agent\n", "`calculator_agent`", '"llm_search_agent"'):
        _, took = _run(_gap(), _llm(answer))
        assert took in GENERAL, answer


def test_a_failed_call_keeps_the_gap():
    plan, took = _run(_gap(), _llm(RuntimeError("503")))
    assert took == "" and plan["capability_gap"]["detected"] is True


def test_a_gap_that_needs_an_outside_resource_is_not_asked_about():
    llm = _llm("calculator_agent")
    plan, took = _run(_gap(required_resources=["api:mastodon"]), llm)
    assert took == "" and llm.calls == [] and plan["capability_gap"]["detected"] is True


def test_an_agent_already_judged_unable_is_not_offered():
    llm = _llm("calculator_agent")
    plan, took = _run(_gap(rejected_agents=["calculator_agent"]), llm)
    assert took == "" and plan["capability_gap"]["detected"] is True
    assert "llm_search_agent" in llm.calls[0] and "calculator_agent:" not in llm.calls[0]


def test_nothing_is_asked_when_there_is_no_gap_or_no_candidate():
    llm = _llm("calculator_agent")
    fine = {"stages": [{"stage_id": 1, "agents": [{"agent_id": "weather_agent"}]}], "capability_gap": None}
    assert _run(fine, llm) == (fine, "")
    undeclared = {"stages": fine["stages"], "capability_gap": {"detected": False, "required_resources": []}}
    assert _run(undeclared, llm) == (undeclared, "")          # gap 칸이 있어도 선언되지 않았으면 묻지 않는다
    assert _run(_gap(), llm, general={})[1] == ""
    assert _run(_gap(rejected_agents=list(GENERAL)), llm)[1] == ""
    assert llm.calls == []


# ── 관측: 물은 횟수와 결과가 Pulse 에 남는다 ───────────────────────────────────────
# 운영 로그는 INFO 를 걸러 이 판정이 몇 번 일어났는지 보이지 않았다. 물을 때마다 span 한 줄 —
# 걷힌 것(absorbed)·남은 것(kept)·묻지 못한 것(failed)을 관측에서 센다. 묻지 않았으면 남기지 않는다.

import pytest

from logosai.utils.trace_span import TraceSpan


@pytest.fixture
def spans(monkeypatch):
    got = []
    monkeypatch.setattr(TraceSpan, "record", classmethod(lambda cls, **kw: got.append(kw)))
    return got


def test_an_absorbed_gap_leaves_one_span_naming_the_agent(spans):
    _run(_gap(), _llm("calculator_agent"))
    [s] = spans
    assert s["name"] == "plan.gap_check" and s["stage"] == "plan" and s["success"] is True
    assert s["metadata"]["outcome"] == "absorbed" and s["metadata"]["agent"] == "calculator_agent"
    assert s["metadata"]["candidates"] == 2 and "150파운드" in s["input_text"]


def test_a_kept_gap_and_a_failed_question_are_told_apart(spans):
    _run(_gap(), _llm("NONE"))
    _run(_gap(), _llm(RuntimeError("503")))
    assert [s["metadata"]["outcome"] for s in spans] == ["kept", "failed"]
    assert [s["success"] for s in spans] == [True, False] and spans[0]["metadata"]["agent"] == ""


def test_nothing_is_recorded_when_nothing_was_asked(spans):
    _run(_gap(required_resources=["api:mastodon"]), _llm("calculator_agent"))
    _run({"stages": [], "capability_gap": None}, _llm("calculator_agent"))
    assert spans == []


def test_a_broken_recorder_does_not_change_the_plan(monkeypatch):
    def boom(cls, **kw):
        raise RuntimeError("pulse down")
    monkeypatch.setattr(TraceSpan, "record", classmethod(boom))
    plan, took = _run(_gap(), _llm("calculator_agent"))
    assert took == "calculator_agent" and plan["capability_gap"] is None
