"""Fit gate — a one-agent plan is checked against that agent's own description.

The exclusion gate only looks at agents whose description carries an exclusion marker, and the plan
critique only runs on plans with two or more agents. A plan with one agent got no check at all, and
that is where the planner's "nearest agent" mistakes landed (measured 2026-11-17: a 섭씨→화씨
request sent to a 화씨→섭씨 converter, 3/3). The gate asks one narrow question — can this agent do
this request — and on "no" replans once without that agent; if that does not help it declares a gap.

It never blocks a plan it cannot judge: no description, an unreadable verdict, or a failed call all
leave the plan as it was.
"""
import asyncio

import pytest

from logosai.orchestration.planner import QueryPlanner, check_single_agent_fit, enforce_fit_gate

DESCS = {
    "f2c": "이 에이전트는 화씨 온도를 섭씨 온도로 변환합니다.",
    "calculator_agent": "수학적 계산을 수행하는 계산기 에이전트입니다.",
    "llm_search_agent": "LLM의 내장 지식을 활용한 직접 검색을 수행하는 에이전트입니다.",
    "nodesc": "",
}
QUERY = "섭씨 30도는 화씨로 몇 도야?"


def plan(*agent_ids, gap=False):
    data = {"stages": [{"stage_id": i + 1, "execution_type": "sequential",
                        "agents": [{"agent_id": a, "sub_query": QUERY}]} for i, a in enumerate(agent_ids)],
            "reasoning": "r"}
    if gap:
        data["capability_gap"] = {"detected": True, "missing_capabilities": ["x"]}
    return data


def judge(verdicts):
    """A fake LLM that answers by the agent description found in the prompt."""
    calls = []

    async def invoke(prompt):
        calls.append(prompt)
        for agent_id, answer in verdicts.items():
            if DESCS[agent_id] and DESCS[agent_id] in prompt:
                if isinstance(answer, Exception):
                    raise answer
                return answer
        return "가능"
    invoke.calls = calls
    return invoke


def replanner(result):
    calls = []

    async def replan(forbidden):
        calls.append(forbidden)
        return result
    replan.calls = calls
    return replan


def run(coro):
    return asyncio.run(coro)


def ids(plan_data):
    return [a["agent_id"] for st in plan_data.get("stages") or [] for a in st["agents"]]


# ── the judgement ─────────────────────────────────────────────────────────────

def test_an_agent_judged_unable_is_named():
    llm = judge({"f2c": "불가"})
    assert run(check_single_agent_fit(QUERY, plan("f2c"), DESCS, llm)) == "f2c"
    assert QUERY in llm.calls[0] and DESCS["f2c"] in llm.calls[0]


def test_an_agent_judged_able_passes():
    assert run(check_single_agent_fit(QUERY, plan("f2c"), DESCS, judge({"f2c": "가능"}))) is None


@pytest.mark.parametrize("case", [
    plan("f2c", "calculator_agent"),            # two agents — the plan critique's territory
    plan(),                                      # nothing planned
    plan("f2c", gap=True),                       # a gap is already declared
    plan("nodesc"),                              # nothing to judge against
])
def test_plans_outside_its_scope_are_not_judged(case):
    llm = judge({"f2c": "불가", "calculator_agent": "불가"})
    assert run(check_single_agent_fit(QUERY, case, DESCS, llm)) is None
    assert llm.calls == []


def test_an_exempt_general_agent_is_not_judged():
    llm = judge({"llm_search_agent": "불가"})
    assert run(check_single_agent_fit(QUERY, plan("llm_search_agent"), DESCS, llm,
                                      exempt=frozenset({"llm_search_agent"}))) is None
    assert llm.calls == []
    assert run(check_single_agent_fit(QUERY, plan("llm_search_agent"), DESCS, llm)) == "llm_search_agent"


@pytest.mark.parametrize("answer", [RuntimeError("503"), "", "잘 모르겠습니다", "가능할 수도 불가할 수도"])
def test_a_verdict_it_cannot_read_leaves_the_plan_alone(answer):
    assert run(check_single_agent_fit(QUERY, plan("f2c"), DESCS, judge({"f2c": answer}))) is None


# ── what happens after "no" ───────────────────────────────────────────────────

def test_a_fitting_plan_is_returned_untouched_and_nothing_is_replanned():
    original, replan = plan("f2c"), replanner(plan("calculator_agent"))
    out, verdict = run(enforce_fit_gate(QUERY, original, DESCS, judge({"f2c": "가능"}), replan))
    assert out is original and verdict == {} and replan.calls == []


def test_an_unfit_agent_is_replaced_by_the_replan():
    replan = replanner(plan("calculator_agent"))
    out, verdict = run(enforce_fit_gate(QUERY, plan("f2c"), DESCS, judge({"f2c": "불가"}), replan))
    assert ids(out) == ["calculator_agent"] and replan.calls == ["f2c"]
    assert verdict == {"unfit": "f2c", "outcome": "replanned"}
    assert not (out.get("capability_gap") or {}).get("detected")


@pytest.mark.parametrize("second", [
    plan("f2c"),                                 # the replan used the agent it was told not to
    plan("llm_search_agent", "f2c"),             # … or used it next to another agent
    plan(),                                      # the replan came back empty
    plan("calculator_agent"),                    # the replan's agent is judged unable as well
    RuntimeError("replan failed"),
])
def test_a_replan_that_does_not_help_becomes_a_gap(second):
    async def replan(forbidden):
        if isinstance(second, Exception):
            raise second
        return second
    llm = judge({"f2c": "불가", "calculator_agent": "불가"})
    out, verdict = run(enforce_fit_gate(QUERY, plan("f2c"), DESCS, llm, replan))
    assert out["stages"] == [] and out["capability_gap"]["detected"] is True
    assert "f2c" in out["capability_gap"]["reason"] and out["capability_gap"]["suggested_agent_description"] == QUERY
    assert verdict == {"unfit": "f2c", "outcome": "gap"}
    assert out["capability_gap"]["rejected_agents"] == ["f2c"]
    assert out["reasoning"] == "r"                # the rest of the plan data is kept


def test_a_replan_that_declares_a_gap_is_kept_as_it_is():
    declared = plan(gap=True)
    out, verdict = run(enforce_fit_gate(QUERY, plan("f2c"), DESCS, judge({"f2c": "불가"}), replanner(declared)))
    assert out is declared and verdict == {"unfit": "f2c", "outcome": "gap"}


def test_a_multi_agent_replan_is_accepted_without_a_second_judgement():
    llm = judge({"f2c": "불가", "calculator_agent": "불가"})
    out, verdict = run(enforce_fit_gate(QUERY, plan("f2c"), DESCS, llm,
                                        replanner(plan("llm_search_agent", "calculator_agent"))))
    assert ids(out) == ["llm_search_agent", "calculator_agent"] and verdict["outcome"] == "replanned"


# ── wiring ────────────────────────────────────────────────────────────────────

def test_the_planner_runs_the_hook_between_the_exclusion_gate_and_the_critique():
    import ast
    import inspect
    import textwrap
    src = textwrap.dedent(inspect.getsource(QueryPlanner.create_plan))
    calls = [ast.unparse(c.func) for c in ast.walk(ast.parse(src)) if isinstance(c, ast.Call)]
    order = [c for c in calls if c in ("self._apply_exclusion_gate", "self._apply_fit_gate", "critique_plan")]
    assert order == ["self._apply_exclusion_gate", "self._apply_fit_gate", "critique_plan"]


def test_the_base_planner_has_no_fit_rule_of_its_own():
    original = plan("f2c")
    out = run(QueryPlanner._apply_fit_gate(object(), QUERY, "prompt", original))
    assert out is original
