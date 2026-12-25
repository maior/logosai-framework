"""One answer to the question that was asked, checked against the question."""
import json

import pytest

from logosai.orchestration import (AgentRegistry, AgentTask, ExecutionEngine, ExecutionPlan, ExecutionStage,
                                   WorkflowOrchestrator, fit_answer)
from logosai.orchestration.models import AgentRegistryEntry, AgentSchema
from logosai import AgentResponse, AgentResponseType


async def ran(outputs, *stages):
    async def ex(agent_id, query, context):
        out = outputs[agent_id]
        if isinstance(out, Exception):
            raise out
        return out
    return await ExecutionEngine(agent_executor=ex).execute(ExecutionPlan("which is cheaper?", "hybrid", [
        ExecutionStage(i, "parallel" if len(s) > 1 else "sequential", [AgentTask(a, a, max_retries=0) for a in s])
        for i, s in enumerate(stages, 1)]))


class Model:
    """Judges by `good`; writes `text`."""
    def __init__(self, good, text="B is cheaper"):
        self.good, self.text, self.prompts = good, text, []

    async def __call__(self, prompt):
        self.prompts.append(prompt)
        if '"missing"' in prompt:
            answer = prompt.split("[답]\n")[1]
            found = any(g in answer for g in self.good)
            return "```json\n" + json.dumps({"asked": ["price"], "missing": [] if found else ["price"], "reason": "why"}) + "\n```"
        return self.text

    @property
    def wrote(self):
        return [p for p in self.prompts if '"missing"' not in p]


async def test_parallel_answers_become_one_answer():
    model = Model(["cheaper"])
    got = await fit_answer(await ran({"a": "A 10", "b": "B 9"}, ["a", "b"]), model)
    assert (got.text, got.passed, got.how) == ("B is cheaper", True, "written")
    assert "A 10" in model.wrote[0] and "B 9" in model.wrote[0] and "which is cheaper?" in model.wrote[0]


async def test_an_agents_report_is_not_handed_over_as_the_answer():
    """Real model, 2026-12-24: "what is the ratio?" got an 800-character report because the ratio was in it."""
    report = "Report. " + "background " * 80 + "B is cheaper."
    model = Model(["cheaper"], text="B.  B is cheaper")
    result = await ran({"a": "A 10", "c": report}, ["a"], ["c"])
    got = await fit_answer(result, model)
    assert (got.text, got.passed, got.how) == ("B.  B is cheaper", True, "written")
    assert len(model.wrote) == 1 and len(model.prompts) == 2 and report in model.wrote[0]
    assert report in str(result.stages[-1].results[0].data)            # the agent's own words are still there


async def test_a_last_agent_that_misses_the_question_is_replaced_from_all_results():
    model = Model(["cheaper"])
    got = await fit_answer(await ran({"a": "A 10", "b": "B 9", "c": "nice weather"}, ["a", "b"], ["c"]), model)
    assert (got.text, got.passed, got.how) == ("B is cheaper", True, "written")


async def test_an_answer_that_does_not_fit_says_what_is_missing():
    """Real model, 2026-12-24: it used to be thrown away for 10,000 characters of raw results."""
    for outputs in ({"a": "A 10", "b": "B 9"}, {"a": "A 10"}):
        got = await fit_answer(await ran(outputs, list(outputs)), Model([]))
        assert (got.text, got.passed, got.how) == ("B is cheaper", False, "written") and got.reason == "missing: price"


async def test_one_agent_that_buries_the_answer_is_rewritten():
    model = Model(["cheaper"])
    got = await fit_answer(await ran({"a": "a very long report"}, ["a"]), model)
    assert (got.text, got.passed) == ("B is cheaper", True) and "a very long report" in model.wrote[0]


async def test_what_no_agent_can_do_is_not_answered_with_something_else():
    """Real model: it declared the gap and still planned `finance` for a personal credit score."""
    model = Model(["cheaper"])
    result = await ran({"a": "the company is healthy"}, ["a"])
    result.plan.capability_gap = {"detected": True, "missing_capabilities": ["credit score"], "reason": "no such agent"}
    await fit_answer(result, model)
    assert "credit score" in model.wrote[0] and "no such agent" in model.wrote[0] and "실패" in model.wrote[0]
    result.stages = []
    got = await fit_answer(result, Model([]))
    assert got.text == "" and got.passed is False and "no such agent" in got.reason


async def test_the_writer_is_told_which_agent_failed():
    model = Model(["cheaper"])
    await fit_answer(await ran({"a": "A 10", "b": "B 9", "c": ConnectionError("down")}, ["a", "b", "c"]), model)
    assert "실패" in model.wrote[0] and "c: down" in model.wrote[0]
    model = Model(["cheaper"])
    await fit_answer(await ran({"a": "A 10", "b": "B 9"}, ["a", "b"]), model)
    assert "실패" not in model.wrote[0]


async def test_a_judge_that_cannot_judge_is_not_a_pass():
    async def broken(prompt):
        raise TimeoutError("quota")
    got = await fit_answer(await ran({"a": "A 10"}, ["a"]), broken)
    assert (got.text, got.passed, got.how) == ("A 10", None, "agent") and "quota" in got.reason
    last = await fit_answer(await ran({"a": "A 10", "b": "B 9"}, ["a"], ["b"]), broken)
    assert (last.text, last.how) == ("B 9", "agent")                    # it has seen everything before it
    both = await fit_answer(await ran({"a": "A 10", "b": "B 9"}, ["a", "b"]), broken)
    assert both.passed is None and both.how == "joined" and "B 9" in both.text

    async def rambling(prompt):
        return "looks fine {to me}" if '"missing"' in prompt else "text"
    assert (await fit_answer(await ran({"a": "A 10"}, ["a"]), rambling)).passed is None


@pytest.mark.parametrize("empty", ["", "{}", {}, None, {"answer": ""}])
async def test_empty_shells_are_not_answers(empty):
    model = Model(["cheaper"])
    got = await fit_answer(await ran({"a": empty, "b": "B 9"}, ["a", "b"]), model)
    assert got.passed and "[b 결과]" in model.wrote[0] and "[a 결과]" not in model.wrote[0]


async def test_nothing_to_answer_with_calls_no_model():
    model = Model(["x"])
    got = await fit_answer(await ran({"a": ConnectionError("down")}, ["a"]), model)
    assert got.text == "" and got.passed is False and "down" in got.reason and model.prompts == []
    waiting = AgentResponse(type=AgentResponseType.PENDING, content={"answer": "", "run_id": "r1"}, message="w")
    got = await fit_answer(await ran({"a": "A", "b": waiting}, ["a"], ["b"]), model)
    assert got.text == "" and got.passed is None and "r1" in got.reason and model.prompts == []


@pytest.mark.parametrize("made", ["<!DOCTYPE html><html>chart</html>", {"answer": "opened", "file_path": "/x/a.xlsx"}])
async def test_a_page_or_a_file_is_not_judged_as_text(made):
    model = Model([])
    got = await fit_answer(await ran({"a": "A", "b": made}, ["a"], ["b"]), model)
    assert got.passed is None and got.how == "agent" and model.prompts == []


async def test_a_long_result_keeps_its_conclusion():
    model = Model(["cheaper"])
    await fit_answer(await ran({"a": "x" * 5000 + " END-A", "b": "B 9"}, ["a", "b"]), model)
    assert "END-A" in model.wrote[0]


async def test_the_writer_gets_the_numbers_not_only_the_words():
    """Real model: "is it within the limit?" was answered with "no information" — the 78% was in the data."""
    model = Model(["cheaper"])
    await fit_answer(await ran({"a": {"answer": "over the limit", "data": {"value": 78.0, "limit": 70.0}}}, ["a"]), model)
    assert "over the limit" in model.wrote[0] and '"value": 78.0' in model.wrote[0] and '"limit": 70.0' in model.wrote[0]


# ── from a question to an answer ─────────────────────────────────────────

async def test_the_orchestrator_goes_from_question_to_answer():
    registry = AgentRegistry()
    for name in ("a", "b"):
        registry.register_agent(AgentRegistryEntry(agent_id=name, name=name, description=f"price of {name}",
                                                   schema=AgentSchema("any", "any")))
    judge = Model(["cheaper"])

    async def llm(prompt):
        if "플래너" in prompt:
            return json.dumps({"workflow_strategy": "parallel", "stages": [{"stage_id": 1, "execution_type": "parallel",
                               "agents": [{"agent_id": n, "sub_query": f"price of {n}"} for n in "ab"]}]})
        if "unnecessary_agents" in prompt:
            return '{"unnecessary_agents": [], "broken_chain": false}'
        return await judge(prompt)

    async def ex(agent_id, query, context):
        return {"a": "A 10", "b": "B 9"}[agent_id]
    flow = WorkflowOrchestrator(agent_executor=ex, registry=registry, llm_invoke=llm)
    result = await flow.answer("which is cheaper?")
    assert result.answer.text == "B is cheaper" and result.answer.passed and result.to_dict()["answer"]["passed"]
    assert result.plan.workflow_strategy == "parallel"
    plain = await flow.run("which is cheaper?")                              # run() spends nothing extra
    assert plain.answer is None and "answer" not in plain.to_dict()


async def test_the_orchestrator_saves_and_resumes(tmp_path):
    from logosai.orchestration import WorkflowStore
    registry = AgentRegistry()
    registry.register_agent(AgentRegistryEntry(agent_id="a", name="a", description="a", schema=AgentSchema("any", "any")))
    calls = []

    async def llm(prompt):
        return json.dumps({"workflow_strategy": "sequential", "stages": [
            {"stage_id": 1, "execution_type": "sequential", "agents": [{"agent_id": "a", "sub_query": "a"}]}]})

    async def ex(agent_id, query, context):
        calls.append(agent_id)
        return {"success": False, "error": "x"} if len(calls) == 1 else "ok"
    make = lambda: WorkflowOrchestrator(agent_executor=ex, registry=registry, llm_invoke=llm, store=WorkflowStore(tmp_path))  # noqa: E731
    result = await make().run("q")
    assert (await make().resume(result.workflow_id, retry_failed=True)).failed_agents == 0 and calls == ["a", "a"]


@pytest.mark.parametrize("aggregation", [None, {"type": "combine"}])
async def test_a_gap_plan_without_stages_becomes_an_answer_and_run_still_raises(aggregation):
    from logosai.orchestration import PlanValidationError
    registry = AgentRegistry()
    registry.register_agent(AgentRegistryEntry(agent_id="a", name="a", description="a", schema=AgentSchema("any", "any")))
    stages = [{"stage_id": 1, "execution_type": "sequential", "agents": [{"agent_id": "a", "sub_query": "a"}]}]
    reply = {"workflow_strategy": "sequential", "stages": [], "final_aggregation": aggregation,
             "capability_gap": {"detected": True, "missing_capabilities": ["credit score"], "reason": "no such agent"}}

    async def llm(prompt):
        return json.dumps(reply)

    async def ex(agent_id, query, context):
        return "ok"
    flow = WorkflowOrchestrator(agent_executor=ex, registry=registry, llm_invoke=llm)
    got = await flow.answer("credit score?")
    assert got.success is False and got.answer.passed is False and "no such agent" in got.answer.reason
    with pytest.raises(PlanValidationError):
        await flow.run("credit score?")
    reply.update(stages=stages, capability_gap=None)
    assert (await flow.run("q")).success                        # final_aggregation: null used to crash here
