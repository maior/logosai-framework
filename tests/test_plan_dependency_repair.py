"""계획 보정 — 플래너가 뜻은 맞게 쓰고 배치만 틀린 계획을 검증 전에 바로잡는다 (2026-11-18).

"150달러를 원화로 바꾸고, 그 금액의 10%" 에 flash-lite 가 낸 계획 18개 중 8개는 계산을 환율과
같은 단계에 두고 input_from 에 그 형제를 적었고, 5개는 계획에 없는 출력을 참조했다. 검증기는
둘 다 거절만 했고 요청은 대체 답변(가정 환율)으로 끝났다.

보정은 두 가지뿐이다:
  · 같은 단계의 형제를 참조하는 에이전트 → 바로 다음 단계로 내린다
  · 계획에 없는 출력 참조 → 다른 유효한 참조가 남을 때만 지운다
뜻을 알 수 없는 계획(서로를 참조, 유일한 입력이 없는 출력)은 건드리지 않는다 — 검증기가 거절한다.
"""
import asyncio

from logosai.orchestration import AgentRegistry, AgentRegistryEntry, AgentSchema
from logosai.orchestration.plan_validator import PlanValidator
from logosai.orchestration.planner import QueryPlanner, repair_stage_dependencies


def _a(agent_id, input_from=None, sub_query="q"):
    return {"agent_id": agent_id, "sub_query": sub_query, "input_from": input_from}


def _st(stage_id, kind, *agents):
    return {"stage_id": stage_id, "execution_type": kind, "agents": list(agents)}


def _shape(stages):
    return [(s["stage_id"], [(a["agent_id"], a.get("input_from")) for a in s["agents"]]) for s in stages]


SIBLING = [_st(1, "parallel", _a("fx"), _a("calc", ["stage_1.fx"]))]


def test_an_agent_that_reads_a_same_stage_sibling_moves_to_the_next_stage():
    out = repair_stage_dependencies(SIBLING)
    assert _shape(out) == [(1, [("fx", None)]), (2, [("calc", ["stage_1.fx"])])]


def test_a_correct_two_stage_plan_is_returned_unchanged():
    good = [_st(1, "sequential", _a("fx")), _st(2, "sequential", _a("calc", ["stage_1.fx"]))]
    assert repair_stage_dependencies(good) == good


def test_independent_parallel_agents_stay_together():
    par = [_st(1, "parallel", _a("weather"), _a("fx")), _st(2, "sequential", _a("sum", ["stage_1.weather", "stage_1.fx"]))]
    assert repair_stage_dependencies(par) == par


def test_the_input_is_not_modified_in_place():
    before = _shape(SIBLING)
    repair_stage_dependencies(SIBLING)
    assert _shape(SIBLING) == before


def test_later_stages_are_renumbered_and_their_references_follow():
    stages = [_st(1, "parallel", _a("fx"), _a("calc", ["stage_1.fx"])),
              _st(2, "sequential", _a("sum", ["stage_1.calc", "stage_1.fx"]))]
    out = repair_stage_dependencies(stages)
    assert _shape(out) == [(1, [("fx", None)]), (2, [("calc", ["stage_1.fx"])]),
                           (3, [("sum", ["stage_2.calc", "stage_1.fx"])])]


def test_a_chain_inside_one_stage_unfolds_into_one_stage_per_step():
    stages = [_st(1, "parallel", _a("a"), _a("b", ["stage_1.a"]), _a("c", ["stage_1.b"]))]
    out = repair_stage_dependencies(stages)
    assert _shape(out) == [(1, [("a", None)]), (2, [("b", ["stage_1.a"])]), (3, [("c", ["stage_2.b"])])]


def test_a_sibling_reference_in_a_later_stage_is_repaired_too():
    stages = [_st(1, "sequential", _a("search")),
              _st(2, "parallel", _a("fx", ["stage_1.search"]), _a("calc", ["stage_2.fx"]))]
    out = repair_stage_dependencies(stages)
    assert _shape(out) == [(1, [("search", None)]), (2, [("fx", ["stage_1.search"])]), (3, [("calc", ["stage_2.fx"])])]


def test_agents_that_read_each_other_are_left_for_the_validator():
    loop = [_st(1, "parallel", _a("a", ["stage_1.b"]), _a("b", ["stage_1.a"]))]
    assert repair_stage_dependencies(loop) == loop


def test_a_reference_to_an_output_that_is_not_in_the_plan_is_dropped_when_another_remains():
    stages = [_st(1, "parallel", _a("fx")), _st(2, "sequential", _a("llm", ["stage_1.fx", "stage_1.calc"]))]
    out = repair_stage_dependencies(stages)
    assert _shape(out) == [(1, [("fx", None)]), (2, [("llm", ["stage_1.fx"])])]


def test_the_only_reference_is_never_dropped():
    stages = [_st(1, "sequential", _a("fx")), _st(2, "sequential", _a("llm", ["stage_1.calc"]))]
    assert repair_stage_dependencies(stages) == stages


def test_a_bare_stage_reference_and_final_are_kept():
    stages = [_st(1, "sequential", _a("fx")), _st(2, "sequential", _a("calc", ["stage_1", "final"]))]
    assert repair_stage_dependencies(stages) == stages


def test_malformed_stages_do_not_raise():
    odd = [{"stage_id": 1, "agents": [{"agent_id": "a", "input_from": "stage_1.b"}, {"agent_id": None}]}, {"stage_id": "x"}]
    assert isinstance(repair_stage_dependencies(odd), list)
    assert repair_stage_dependencies([]) == [] and repair_stage_dependencies(None) is None


# ── 결선: 플래너가 만든 계획이 실제로 보정을 거쳐 검증기를 통과한다 ─────────────────

def _registry(*ids):
    reg = AgentRegistry()
    for i in ids:
        reg.register_agent(AgentRegistryEntry(agent_id=i, name=i, description=i, capabilities=[], tags=[],
                                              schema=AgentSchema(input_type="query", output_type="text")))
    return reg


def _validate(reg, plan):
    return asyncio.run(PlanValidator(reg).validate(plan))


def test_the_planner_builds_a_valid_plan_from_the_shape_that_used_to_be_rejected():
    reg = _registry("fx", "calc")
    plan = QueryPlanner(registry=reg)._build_execution_plan(
        "q", {"workflow_strategy": "parallel", "stages": [dict(s) for s in SIBLING]}, "p1")
    assert [(s.stage_id, [a.agent_id for a in s.agents]) for s in plan.stages] == [(1, ["fx"]), (2, ["calc"])]
    result = _validate(reg, plan)
    assert result.is_valid, result.errors


def test_the_validator_still_rejects_that_shape_when_it_is_not_repaired():
    """대조군 — 위 시험이 통과하는 까닭이 보정이지 검증기가 느슨해서가 아님을 보인다."""
    from logosai.orchestration.models import AgentTask, ExecutionPlan, ExecutionStage
    reg = _registry("fx", "calc")
    raw = ExecutionPlan(plan_id="p", query="q", workflow_strategy="parallel", stages=[ExecutionStage(stage_id=1, execution_type="parallel", agents=[
        AgentTask(agent_id="fx", sub_query="q"), AgentTask(agent_id="calc", sub_query="q", input_from=["stage_1.fx"])])])
    assert not _validate(reg, raw).is_valid
