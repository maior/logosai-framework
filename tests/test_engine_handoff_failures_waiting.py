"""What the next agent is told, and what the workflow reports, when an agent fails or waits for a person.

Found by joining five agents built with different tools into one loan review (2026-12-24): an agent
that was down disappeared from the hand-off while the workflow said success, a run waiting for
approval was reported as finished, and long results lost their conclusions at 2,000 characters.
"""
import asyncio

import pytest

from logosai import AgentResponse, AgentResponseType
from logosai.orchestration import AgentTask, ExecutionEngine, ExecutionPlan, ExecutionStage


def plan(*stages, kind="sequential"):
    return ExecutionPlan(query="review", workflow_strategy="hybrid", stages=[
        ExecutionStage(i, "parallel" if len(s) > 1 and kind != "chain" else "sequential",
                       [AgentTask(a, f"{a} task", max_retries=0) for a in s])
        for i, s in enumerate(stages, 1)])


class Exec:
    def __init__(self, outputs, wants_handoff=False):
        self.outputs, self.calls, self.wants_handoff = outputs, [], wants_handoff

    async def __call__(self, agent_id, query, context):
        self.calls.append((agent_id, query, context))
        out = self.outputs.get(agent_id, f"{agent_id} ok")
        if isinstance(out, Exception):
            raise out
        return out

    def got(self, agent_id):
        return next((q, c) for a, q, c in self.calls if a == agent_id)

    @property
    def ran(self):
        return [a for a, _, _ in self.calls]


def pending(run_id="r1"):
    return AgentResponse(type=AgentResponseType.PENDING, content={"answer": "", "run_id": run_id},
                         message=f"waiting for approval of 'pay' (run {run_id})")


# ── a dead agent ─────────────────────────────────────────────────────────

async def test_the_next_agent_is_told_that_an_agent_failed():
    ex = Exec({"b": ConnectionError("refused")})
    result = await ExecutionEngine(agent_executor=ex).execute(plan(["a", "b"], ["c"]))
    query, context = ex.got("c")
    assert "a ok" in query and "b" in query and "refused" in query
    assert context["previous_failures"] == {"b": "refused"}
    assert result.failed_agents == 1


async def test_it_is_told_even_when_nothing_else_succeeded_and_two_stages_later():
    ex = Exec({"a": ConnectionError("refused")})
    await ExecutionEngine(agent_executor=ex).execute(plan(["a"], ["b"], ["c"]))
    for agent in ("b", "c"):
        assert "refused" in ex.got(agent)[0]


async def test_without_a_failure_the_query_and_context_are_what_they_were():
    ex = Exec({})
    await ExecutionEngine(agent_executor=ex).execute(plan(["a"], ["b"]))
    query, context = ex.got("b")
    assert query == "[이전 단계 결과]\na ok\n\n[요청]\nb task\n\n위의 이전 단계 결과를 활용하여 요청에 응답해주세요."
    assert set(context) == {"input_data", "original_query", "previous_results"}


# ── the full hand-off, for executors that ask for it ─────────────────────

async def test_an_executor_can_ask_for_the_whole_handoff():
    long = "x" * 3000 + " CONCLUSION"
    ex = Exec({"a": {"answer": long, "data": {"opinion": "ok", "amount": 5}},
               "b": AgentResponse.success(content={"answer": "risky", "data": {"opinion": "caution", "amount": 5.0}}),
               "d": ConnectionError("refused")}, wants_handoff=True)
    await ExecutionEngine(agent_executor=ex).execute(plan(["a", "b", "d"], ["mid"], ["c"]))
    query, context = ex.got("c")
    given = context["handoff"]
    assert query == "c task"
    by = {r["agent"]: r for r in given["results"]}
    assert set(by) == {"a", "b", "d", "mid"}                      # every earlier stage, not only the last
    assert by["a"]["answer"] == long and by["a"]["data"] == {"opinion": "ok", "amount": 5}
    assert by["b"]["answer"] == "risky" and by["b"]["data"]["opinion"] == "caution"
    assert by["d"]["ok"] is False and by["d"]["error"] == "refused"
    assert given["failed"] == ["d"]
    assert given["differences"] == {"opinion": {"a": "ok", "b": "caution"}}


async def test_a_returned_failure_is_a_failure_in_the_handoff():
    ex = Exec({"a": {"success": False, "error": "no data"}}, wants_handoff=True)
    await ExecutionEngine(agent_executor=ex).execute(plan(["a"], ["c"]))
    assert ex.got("c")[1]["handoff"]["failed"] == ["a"]


@pytest.mark.parametrize("wants", [True, False])
async def test_parallel_agents_do_not_see_each_other(wants):
    """A fast sibling's result used to appear or not depending on timing."""
    ex = Exec({}, wants_handoff=wants)

    class Slow:
        async def agent_queued(self, agent_id, **k):
            if agent_id == "slow":
                await asyncio.sleep(0.05)

        def __getattr__(self, name):
            async def noop(*a, **k):
                return None
            return noop
    await ExecutionEngine(agent_executor=ex, streamer=Slow()).execute(plan(["first"], ["fast", "slow"]))
    assert ex.ran[-1] == "slow"                                       # control: fast had finished by then
    context = ex.got("slow")[1]
    assert set(context["previous_results"]) == {"first"}
    if wants:
        assert [r["agent"] for r in context["handoff"]["results"]] == ["first"]


# ── waiting for a person ─────────────────────────────────────────────────

@pytest.mark.parametrize("wrap", [lambda r: r, lambda r: {"success": True, "data": {
    "response_type": "PENDING", "result": r.content, "message": r.message}}])
async def test_waiting_stops_the_workflow_and_is_not_success(wrap):
    ex = Exec({"b": wrap(pending())})
    result = await ExecutionEngine(agent_executor=ex).execute(plan(["a"], ["b"], ["c"]))
    assert result.success is False
    assert result.waiting == {"r1": "b"}
    assert result.failed_agents == 0 and result.successful_agents == 1
    assert ex.ran == ["a", "b"]                                       # c needs a decision nobody has made
    assert result.to_dict()["waiting"] == {"r1": "b"}


async def test_waiting_also_stops_the_rest_of_a_sequential_stage():
    ex = Exec({"b": pending()})
    result = await ExecutionEngine(agent_executor=ex).execute(plan(["a", "b", "c"], ["d"], kind="chain"))
    assert ex.ran == ["a", "b"] and result.waiting == {"r1": "b"}


async def test_resume_runs_only_what_is_left():
    ex = Exec({"b": pending()})
    engine = ExecutionEngine(agent_executor=ex)
    result = await engine.execute(plan(["a", "b", "x"], ["d"], kind="chain"))
    done = await engine.resume(result, {"r1": AgentResponse.success(content={"answer": "paid"})})
    assert ex.ran == ["a", "b", "x", "d"]
    assert "paid" in ex.got("x")[0]
    assert done.success is True and done.waiting == {} and done.successful_agents == 4


async def test_resume_on_another_engine_keeps_earlier_failures_and_refuses_unknown_runs():
    ex = Exec({"a": ConnectionError("refused"), "b": pending()})
    result = await ExecutionEngine(agent_executor=ex).execute(plan(["a"], ["b"], ["c"]))
    later = ExecutionEngine(agent_executor=ex)
    with pytest.raises(ValueError):
        await later.resume(result, {"other": "x"})
    assert (await later.resume(result, {})).waiting == {"r1": "b"}      # nobody decided yet
    done = await later.resume(result, {"r1": "approved"})
    assert ex.ran == ["a", "b", "c"]
    assert "refused" in ex.got("c")[0] and done.failed_agents == 1 and not done.waiting


async def test_one_of_two_parallel_runs_waiting():
    ex = Exec({"b": pending("r1"), "c": pending("r2")})
    engine = ExecutionEngine(agent_executor=ex)
    result = await engine.execute(plan(["a", "b", "c"], ["d"]))
    assert result.waiting == {"r1": "b", "r2": "c"}
    half = await engine.resume(result, {"r1": "approved"})
    assert half.waiting == {"r2": "c"} and "d" not in ex.ran
    assert (await engine.resume(half, {"r2": "approved"})).success and ex.ran[-1] == "d"


async def test_the_stream_ends_with_a_waiting_event_not_an_error():
    from logosai.orchestration import ProgressStreamer
    streamer, seen = ProgressStreamer(workflow_id="w"), []

    async def emit(event):
        seen.append(event)
    streamer.emit = emit
    await ExecutionEngine(agent_executor=Exec({"a": pending()}), streamer=streamer).execute(plan(["a"]))
    last = seen[-1]
    assert (last.type.value, last.status.value) == ("workflow_complete", "pending")
    assert last.data["waiting"] == {"r1": "a"} and "successfully" not in last.message
    agent = next(e for e in seen if e.type.value == "agent_complete")
    assert agent.status.value == "pending" and "failed" not in agent.message
