"""A workflow on disk: carry on after the process died, and call only the agents that failed."""
import asyncio
import os
import stat
import subprocess
import sys

import pytest

from logosai import AgentResponse, AgentResponseType
from logosai.orchestration import AgentTask, ExecutionEngine, ExecutionPlan, ExecutionStage, WorkflowStore


def plan(*stages, chain=False):
    return ExecutionPlan(query="review", workflow_strategy="hybrid", stages=[
        ExecutionStage(i, "parallel" if len(s) > 1 and not chain else "sequential",
                       [AgentTask(a, f"{a} task", max_retries=0, timeout_ms=5000) for a in s])
        for i, s in enumerate(stages, 1)])


class Exec:
    def __init__(self, **outputs):
        self.outputs, self.ran, self.seen = outputs, [], {}

    async def __call__(self, agent_id, query, context):
        self.ran.append(agent_id)
        self.seen[agent_id] = query
        out = self.outputs.get(agent_id, f"{agent_id} ok")
        if isinstance(out, BaseException):
            raise out
        return out


def pending(run_id="r1"):
    return AgentResponse(type=AgentResponseType.PENDING, content={"answer": "", "run_id": run_id}, message="waiting")


@pytest.fixture
def store(tmp_path):
    return WorkflowStore(tmp_path)


def engine(store, ex):
    return ExecutionEngine(agent_executor=ex, store=store)


# ── carry on in another process ──────────────────────────────────────────

async def test_a_waiting_workflow_is_finished_by_id_from_a_new_engine(store, tmp_path):
    first = Exec(a=AgentResponse.success(content={"answer": "A!", "data": {"n": 1}}), b=pending())
    result = await engine(store, first).execute(plan(["a"], ["b"], ["c"]))
    assert [w.workflow_id for w in store.list("waiting")] == [result.workflow_id]
    later, again = Exec(), WorkflowStore(tmp_path)
    assert again.load(result.workflow_id).waiting == {"r1": "b"}
    done = await engine(again, later).resume(result.workflow_id, {"r1": "approved"})
    assert later.ran == ["c"] and "approved" in later.seen["c"]
    assert done.success and not done.waiting and done.query == "review" and done.workflow_id == result.workflow_id
    assert done.stages[0].results[0].data.content == {"answer": "A!", "data": {"n": 1}}      # an object again
    assert [w.status for w in again.list()] == ["done"]


def test_a_killed_process_leaves_what_it_finished(tmp_path):
    """b finishes, then the process is killed while c is running."""
    code = f"""
import asyncio, os
from logosai.orchestration import *
async def ex(a, q, c):
    if a == "slow":
        await asyncio.sleep(0.3)
        os._exit(9)
    return a + " ok"
s = [ExecutionStage(1, "parallel", [AgentTask("a", "a"), AgentTask("slow", "s")]), ExecutionStage(2, "sequential", [AgentTask("d", "d")])]
asyncio.run(ExecutionEngine(agent_executor=ex, store=WorkflowStore({str(tmp_path)!r})).execute(ExecutionPlan("q", "hybrid", s), workflow_id="w"))
"""
    assert subprocess.run([sys.executable, "-c", code], capture_output=True, timeout=60).returncode == 9
    store, ex = WorkflowStore(tmp_path), Exec()
    assert store.load("w").interrupted == ["slow"]
    with pytest.raises(ValueError, match="slow"):                         # did it take effect? nobody knows
        asyncio.run(engine(store, ex).resume("w"))
    assert ex.ran == []
    done = asyncio.run(engine(store, ex).resume("w", rerun_interrupted=True))
    assert ex.ran == ["slow", "d"] and done.success


async def test_the_same_workflow_cannot_run_twice_at_once(store):
    gate = asyncio.Event()

    async def slow(agent_id, query, context):
        await gate.wait()
        return "ok"
    running = asyncio.create_task(engine(store, slow).execute(plan(["a"]), workflow_id="w"))
    await asyncio.sleep(0.05)
    ex = Exec()
    with pytest.raises(ValueError, match="running"):
        await engine(store, ex).resume("w", rerun_interrupted=True)
    gate.set()
    assert (await running).success and ex.ran == []


async def test_a_cancelled_workflow_can_be_resumed(store):
    async def forever(agent_id, query, context):
        await asyncio.sleep(60)
    task = asyncio.create_task(engine(store, forever).execute(plan(["a"], ["b"]), workflow_id="w"))
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert store.load("w").status == "stopped"
    assert (await engine(store, Exec()).resume("w", rerun_interrupted=True)).success


async def test_ids(store):
    ex = Exec()
    p = plan(["a"])
    p.plan_id = "same"
    one, two = await engine(store, ex).execute(p), await engine(store, ex).execute(p)
    assert one.workflow_id != two.workflow_id                             # one plan may run many times
    with pytest.raises(ValueError, match="already"):
        await engine(store, ex).execute(p, workflow_id=one.workflow_id)
    with pytest.raises(ValueError, match="nope"):
        await engine(store, ex).resume("nope")
    with pytest.raises(ValueError, match="store"):
        await ExecutionEngine(agent_executor=ex).resume("nope")
    assert ex.ran == ["a", "a"]


async def test_the_saved_state_wins_over_an_old_result_object(store):
    ex = Exec(b=pending("r1"), c=pending("r2"))
    eng = engine(store, ex)
    old = await eng.execute(plan(["b", "c"], ["d"]))
    await eng.resume(old, {"r1": "yes"})
    done = await eng.resume(old, {"r2": "yes"})                            # `old` still says both are waiting
    assert done.success and ex.ran == ["b", "c", "d"]


def test_the_file_is_private_and_the_plan_survives(store):
    p = plan(["a", "a"])
    p.stages[0].agents[1].timeout_ms, p.stages[0].when = 77, {"failed": "*"}
    p.final_aggregation = {"type": "single"}
    store.begin("w", p)
    got = store.load("w").plan
    assert got.stages[0].agents[1].timeout_ms == 77 and got.stages[0].when == {"failed": "*"}
    assert got.final_aggregation == {"type": "single"} and got.stages[0].execution_type == "parallel"
    assert stat.S_IMODE(os.stat(store.path).st_mode) == 0o600


async def test_the_context_is_not_written_to_disk(store):
    await engine(store, Exec()).execute(plan(["a"]), {"token": "SECRET-1"})
    assert b"SECRET-1" not in store.path.read_bytes()


async def test_a_save_that_fails_does_not_call_the_agent_again(store, monkeypatch):
    def broken(*a, **k):
        raise OSError("disk full")
    monkeypatch.setattr(store, "finished", broken)
    p, ex = plan(["a"], ["b"]), Exec()
    p.stages[0].agents[0].max_retries = 2
    result = await engine(store, ex).execute(p)
    assert ex.ran == ["a", "b"] and result.success
    assert store.load(result.workflow_id).interrupted == ["a", "b"]        # not known to be finished


async def test_without_a_store_nothing_is_written(tmp_path, monkeypatch):
    monkeypatch.setenv("LOGOSAI_CHECKPOINTS_DIR", str(tmp_path / "x"))
    await ExecutionEngine(agent_executor=Exec()).execute(plan(["a"]))
    assert not (tmp_path / "x").exists()
    assert WorkflowStore().root == tmp_path / "x"
    assert WorkflowStore().list() == [] and WorkflowStore().load("w") is None


# ── only what failed ─────────────────────────────────────────────────────

@pytest.mark.parametrize("by_id", [True, False])
@pytest.mark.parametrize("bad", [ConnectionError("down"), {"success": False, "error": "no data"}])
async def test_retry_failed_calls_the_failed_agent_and_what_came_after(store, bad, by_id):
    ex = Exec(b=bad)
    eng = engine(store, ex) if by_id else ExecutionEngine(agent_executor=ex)
    result = await eng.execute(plan(["x"], ["a", "b"], ["c"], ["d"]))
    ex.outputs, ex.ran = {}, []
    target = result.workflow_id if by_id else result
    assert (await eng.resume(target)).failed_agents == 1 and ex.ran == []   # not unless asked
    done = await eng.resume(target, retry_failed=True)
    assert ex.ran == ["b", "c", "d"]                                       # c and d had worked without b
    assert "b ok" in ex.seen["c"] and "실패" not in ex.seen["c"]
    assert done.success and done.failed_agents == 0


async def test_in_a_chain_only_the_agents_after_the_failure_run_again(store):
    ex = Exec(b=ConnectionError("down"))
    result = await engine(store, ex).execute(plan(["a", "b", "c"], chain=True))
    ex.outputs, ex.ran = {}, []
    await engine(store, ex).resume(result.workflow_id, retry_failed=True)
    assert ex.ran == ["b", "c"]


async def test_a_retry_that_dies_does_not_bring_back_the_old_later_results(store):
    ex = Exec(b=ConnectionError("down"))
    result = await engine(store, ex).execute(plan(["a", "b"], ["c"]))

    async def hangs(agent_id, query, context):
        await asyncio.sleep(60)
    task = asyncio.create_task(engine(store, hangs).resume(result.workflow_id, retry_failed=True))
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert set(store.load(result.workflow_id).results) == {"stage_1.a"}       # c's answer was about the old b
    ex.outputs, ex.ran = {}, []
    await engine(store, ex).resume(result.workflow_id, rerun_interrupted=True)
    assert ex.ran == ["b", "c"]


async def test_what_ran_after_an_unfinished_agent_runs_again(store, monkeypatch):
    """a's result was lost (disk full), b's was not. b worked with the lost one, so both run again."""
    real = store.finished
    monkeypatch.setattr(store, "finished", lambda w, key, r: None if key.endswith(".a") else real(w, key, r))
    ex = Exec()
    result = await engine(store, ex).execute(plan(["a"], ["b"]))
    monkeypatch.undo()
    ex.ran = []
    await engine(store, ex).resume(result.workflow_id, rerun_interrupted=True)
    assert ex.ran == ["a", "b"]
