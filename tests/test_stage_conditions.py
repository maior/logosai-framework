"""``ExecutionStage.when``: a stage that runs only if the earlier results call for it."""
import pytest

from logosai import AgentResponse
from logosai.orchestration import (AgentRegistry, AgentTask, ExecutionEngine, ExecutionPlan, ExecutionStage,
                                   PlanValidator, WorkflowStore)
from logosai.orchestration.models import AgentRegistryEntry, AgentSchema


def says(**data):
    return AgentResponse.success(content={"answer": "text", "data": data})


def plan(when, last=True):
    stages = [ExecutionStage(1, "parallel", [AgentTask("a", "a", max_retries=0), AgentTask("b", "b", max_retries=0)]),
              ExecutionStage(2, "sequential", [AgentTask("extra", "e", max_retries=0)], when=when)]
    if last:
        stages.append(ExecutionStage(3, "sequential", [AgentTask("end", "end", max_retries=0)]))
    return ExecutionPlan("q", "hybrid", stages)


async def run(when, a, b, last=True, store=None):
    ran = []

    async def ex(agent_id, query, context):
        ran.append((agent_id, query))
        out = {"a": a, "b": b}.get(agent_id, f"{agent_id} ok")
        if isinstance(out, Exception):
            raise out
        return out
    result = await ExecutionEngine(agent_executor=ex, store=store).execute(plan(when, last))
    return result, [n for n, _ in ran], dict(ran)


DOWN = ConnectionError("down")
CASES = [
    ({"differs": "opinion"}, says(opinion="yes"), says(opinion="no"), True),
    ({"differs": "opinion"}, says(opinion="yes"), says(opinion="yes"), False),
    ({"not": {"differs": "opinion"}}, says(opinion="yes"), says(opinion="yes"), True),
    ({"failed": "b"}, says(), DOWN, True),
    ({"failed": "a"}, says(), DOWN, False),
    ({"failed": "*"}, says(), DOWN, True),
    ({"failed": "*"}, says(), says(), False),
    ({"agent": "a", "field": "amount", "above": 10}, says(amount=11), says(), True),
    ({"agent": "a", "field": "amount", "above": 10}, says(amount=10), says(), False),
    ({"agent": "a", "field": "amount", "below": 10}, says(amount=9.5), says(), True),
    ({"agent": "a", "field": "ok", "is": False}, says(ok=False), says(), True),
    ({"agent": "a", "field": "ok", "is": False}, says(ok=True), says(), False),
    ({"any": [{"failed": "*"}, {"agent": "a", "field": "n", "is": 1}]}, says(n=1), says(), True),
    ({"all": [{"failed": "*"}, {"agent": "a", "field": "n", "is": 1}]}, says(n=1), says(), False),
    (lambda handoff: len(handoff["results"]) == 2, says(), says(), True),
]


@pytest.mark.parametrize("when,a,b,runs", CASES)
async def test_the_stage_runs_only_when_its_condition_holds(when, a, b, runs):
    result, ran, _ = await run(when, a, b)
    assert ("extra" in ran) is runs and ran[-1] == "end"
    assert result.stages[1].skipped is (not runs) and result.stages[1].success


async def test_a_skipped_stage_changes_nothing_for_the_next_one():
    _, _, queries = await run({"failed": "*"}, "A-text", "B-text")
    assert "A-text" in queries["end"] and "B-text" in queries["end"]


async def test_the_answer_survives_when_the_last_stage_is_skipped():
    result, _, _ = await run({"failed": "*"}, "A-text", "B-text", last=False)
    assert result.success and "A-text" in str(result.final_output)
    assert result.to_dict()["stages"][1]["skipped"] is True and "skipped" not in result.to_dict()["stages"][0]


@pytest.mark.parametrize("when,a", [
    ({"agent": "a", "field": "amount", "above": 10}, says(other=1)),          # no such value
    ({"agent": "a", "field": "amount", "above": 10}, DOWN),                   # the agent failed
    ({"agent": "a", "field": "amount", "above": 10}, says(amount="many")),    # not a number
    ({"differs": "opinion"}, says(opinion="yes")),                            # only one of them said
    ({"failed": "nobody"}, says()),
    ({"typo": 1}, says()),
])
async def test_a_condition_that_cannot_be_judged_is_a_failure_not_a_no(when, a):
    result, ran, queries = await run(when, a, says())
    assert "extra" not in ran and result.success is False
    assert not result.stages[1].skipped and "extra" in queries["end"] and "when" in queries["end"]


async def test_resume_takes_the_same_road(tmp_path):
    store = WorkflowStore(tmp_path)
    result, _, _ = await run({"failed": "*"}, says(), says(), store=store)
    ran = []

    async def ex(agent_id, query, context):
        ran.append(agent_id)
        return "x"
    again = await ExecutionEngine(agent_executor=ex, store=store).resume(result.workflow_id)
    assert ran == [] and again.success and again.stages[1].skipped


async def test_a_function_cannot_be_saved(tmp_path):
    with pytest.raises(ValueError, match="function"):
        await run(lambda h: True, "a", "b", store=WorkflowStore(tmp_path))


@pytest.mark.parametrize("when,ok", [
    ({"differs": "opinion"}, True), ({"failed": "*"}, True), ({"failed": "a"}, True),
    ({"not": {"agent": "a", "field": "n", "is": 1}}, True), ({"any": [{"failed": "a"}]}, True),
    ({"failed": "end"}, False), ({"typo": 1}, False), ({}, False), ("yes", False),
    ({"agent": "a", "field": "n"}, False), ({"agent": "zzz", "field": "n", "is": 1}, False),
    ({"any": []}, False), ({"not": {"typo": 1}}, False), ({"failed": "a", "differs": "x"}, False),
])
async def test_the_validator_reads_conditions(when, ok):
    registry = AgentRegistry()
    for name in ("a", "b", "extra", "end"):
        registry.register_agent(AgentRegistryEntry(agent_id=name, name=name, description=name,
                                                   schema=AgentSchema("any", "any")))
    got = await PlanValidator(registry=registry).validate(plan(when))
    assert got.is_valid is ok, got.errors
    first = plan(None)
    first.stages[0].when = {"failed": "*"}
    assert not (await PlanValidator(registry=registry).validate(first)).is_valid


def test_a_plan_without_conditions_looks_as_before():
    assert "when" not in str(plan(None).to_dict()) and plan({"failed": "*"}).to_dict()["stages"][1]["when"]
