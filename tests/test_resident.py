"""Resident — one long-lived agent that holds goals, runs them on a schedule and keeps a journal.

It does not plan or act by itself: each run is handed to an executor (the orchestrator, an ACP
agent, a function). What the resident adds is continuity — which goals exist, when each is due,
what happened last time — and the rules that keep unattended runs honest and bounded:
a person adds or approves goals, a failed run is recorded as failed, a goal that keeps failing
is paused, and one tick runs at most a fixed number of goals.
"""
import asyncio
import json
import pytest

from logosai.agent_types import AgentResponse, AgentResponseType
from logosai.resident import Resident, ResidentRejected, ResidentStore


class Clock:
    def __init__(self, t=1_000_000.0):
        self.t = t

    def __call__(self):
        return self.t


def _resident(tmp_path, executor, clock=None, notify=None, **kw):
    clock = clock or Clock()
    store = ResidentStore(tmp_path, clock=clock)
    return Resident("desk", executor, store=store, notify=notify, clock=clock, **kw), store, clock


def _ok(text="환율은 1,380원입니다"):
    async def run(goal_text):
        return AgentResponse(type=AgentResponseType.SUCCESS, content={"answer": text}, message="ok")
    return run


def _tick(resident):
    return asyncio.run(resident.tick())


# ── goals belong to a person ──────────────────────────────────────────────────

def test_a_goal_added_by_a_person_is_active_and_due_at_once(tmp_path):
    r, store, _ = _resident(tmp_path, _ok())
    g = store.add_goal("매일 환율 요약", every_seconds=3600, by="owner")
    assert g.status == "active" and g.added_by == "owner"
    entries = _tick(r)
    assert [e["goal_id"] for e in entries] == [g.id] and entries[0]["ok"] is True


def test_a_goal_needs_an_owner_a_text_and_a_sane_interval(tmp_path):
    _, store, _ = _resident(tmp_path, _ok())
    for kw in ({"by": " "}, {"text": "  "}, {"every_seconds": 5}):
        args = {"text": "환율 요약", "every_seconds": 3600, "by": "owner", **kw}
        with pytest.raises(ResidentRejected):
            store.add_goal(args.pop("text"), **args)
    assert store.goals() == []


def test_a_goal_the_agent_proposes_does_not_run_until_approved(tmp_path):
    calls = []

    async def run(text):
        calls.append(text)
        return {"answer": "done"}
    r, store, _ = _resident(tmp_path, run)
    g = r.propose_goal("주간 보고서 초안", every_seconds=7 * 86400, reason="같은 요청이 3주 연속 들어왔다")
    assert g.status == "proposed"
    assert _tick(r) == [] and calls == []
    assert not any("approve" in n for n in dir(r))             # the agent has no way to approve
    store.approve_goal(g.id, by="owner")
    assert len(_tick(r)) == 1 and calls == ["주간 보고서 초안"]


# ── schedule ──────────────────────────────────────────────────────────────────

def test_a_goal_runs_again_only_after_its_interval(tmp_path):
    r, store, clock = _resident(tmp_path, _ok())
    store.add_goal("환율 요약", every_seconds=3600, by="owner")
    assert len(_tick(r)) == 1
    clock.t += 3599
    assert _tick(r) == []
    clock.t += 2
    assert len(_tick(r)) == 1


def test_one_tick_runs_a_bounded_number_of_goals_oldest_first(tmp_path):
    ran = []

    async def run(text):
        ran.append(text)
        return {"answer": "ok"}
    r, store, clock = _resident(tmp_path, run, max_runs_per_tick=2)
    for i in range(4):
        store.add_goal(f"goal-{i}", every_seconds=3600, by="owner")
        clock.t += 1
    assert len(_tick(r)) == 2 and ran == ["goal-0", "goal-1"]
    assert len(_tick(r)) == 2 and ran[2:] == ["goal-2", "goal-3"]     # the rest wait for the next tick


# ── honest outcomes ───────────────────────────────────────────────────────────

@pytest.mark.parametrize("result, fragment", [
    (AgentResponse(type=AgentResponseType.ERROR, content={"error": "API 503"}, message="API 503"), "API 503"),
    ({"result": {"error": "분석할 숫자 데이터가 없습니다"}}, "숫자 데이터"),
    ({"answer": "부산 날씨만", "evaluation": {"passed": False, "reason": "비교가 없다"}}, "비교가 없다"),
])
def test_a_run_that_failed_is_journaled_as_failed(tmp_path, result, fragment):
    async def run(text):
        return result
    r, store, _ = _resident(tmp_path, run)
    store.add_goal("날씨 비교", every_seconds=3600, by="owner")
    entry = _tick(r)[0]
    assert entry["ok"] is False and fragment in entry["reason"]


def test_an_executor_exception_is_a_failed_run_not_a_crash(tmp_path):
    async def run(text):
        raise RuntimeError("connection refused")
    r, store, _ = _resident(tmp_path, run)
    store.add_goal("환율 요약", every_seconds=3600, by="owner")
    entry = _tick(r)[0]
    assert entry["ok"] is False and "connection refused" in entry["reason"]


def test_an_empty_answer_is_not_a_success(tmp_path):
    async def run(text):
        return {"answer": "   "}
    r, store, _ = _resident(tmp_path, run)
    store.add_goal("환율 요약", every_seconds=3600, by="owner")
    assert _tick(r)[0]["ok"] is False


def test_a_goal_that_keeps_failing_is_paused_and_a_person_resumes_it(tmp_path):
    state = {"fail": True}
    notes = []

    async def run(text):
        if state["fail"]:
            raise RuntimeError("down")
        return {"answer": "ok"}

    async def notify(entry):
        notes.append(entry)
    r, store, clock = _resident(tmp_path, run, notify=notify, pause_after_failures=3)
    g = store.add_goal("환율 요약", every_seconds=60, by="owner")
    for _ in range(3):
        _tick(r)
        clock.t += 61
    assert store.goal(g.id).status == "paused"
    assert _tick(r) == []                                      # paused goals do not run
    assert notes[-1]["event"] == "goal_paused" and notes[-1]["goal_id"] == g.id
    state["fail"] = False
    store.resume_goal(g.id, by="owner")
    assert _tick(r)[0]["ok"] is True and store.goal(g.id).consecutive_failures == 0


def test_a_success_resets_the_failure_count(tmp_path):
    seq = [RuntimeError("x"), RuntimeError("x"), {"answer": "ok"}, RuntimeError("x")]

    async def run(text):
        step = seq.pop(0)
        if isinstance(step, Exception):
            raise step
        return step
    r, store, clock = _resident(tmp_path, run, pause_after_failures=3)
    g = store.add_goal("환율 요약", every_seconds=60, by="owner")
    for _ in range(4):
        _tick(r)
        clock.t += 61
    assert store.goal(g.id).status == "active" and store.goal(g.id).consecutive_failures == 1


# ── continuity ────────────────────────────────────────────────────────────────

def test_state_survives_a_restart(tmp_path):
    clock = Clock()
    r, store, _ = _resident(tmp_path, _ok(), clock=clock)
    g = store.add_goal("환율 요약", every_seconds=3600, by="owner")
    _tick(r)
    r2, store2, _ = _resident(tmp_path, _ok(), clock=clock)     # a new process
    assert store2.goal(g.id).runs == 1
    assert _tick(r2) == []                                      # not due again just because it restarted
    journal = [json.loads(line) for line in (tmp_path / "journal.jsonl").read_text(encoding="utf-8").splitlines()]
    assert len(journal) == 1 and journal[0]["goal_id"] == g.id and journal[0]["answer"].startswith("환율은")


def test_notify_receives_each_run_and_its_failure_does_not_stop_the_tick(tmp_path):
    seen = []

    async def notify(entry):
        seen.append(entry["ok"])
        raise RuntimeError("telegram down")
    r, store, _ = _resident(tmp_path, _ok(), notify=notify)
    store.add_goal("a", every_seconds=3600, by="owner")
    store.add_goal("b", every_seconds=3600, by="owner")
    assert len(_tick(r)) == 2 and seen == [True, True]


def test_run_forever_stops_when_asked(tmp_path):
    r, store, _ = _resident(tmp_path, _ok())
    store.add_goal("환율 요약", every_seconds=3600, by="owner")

    async def main():
        stop = asyncio.Event()
        task = asyncio.create_task(r.run_forever(poll_seconds=0.01, stop=stop))
        await asyncio.sleep(0.05)
        stop.set()
        await asyncio.wait_for(task, timeout=1)
    asyncio.run(main())
    assert store.goals()[0].runs == 1


# ── orchestrator transcript ───────────────────────────────────────────────────

from logosai.resident import judge, parse_orchestrator_stream  # noqa: E402


def _sse(*events):
    return "".join(f"event: {name}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n" for name, data in events)


def test_transcript_with_a_passing_evaluation_is_a_completed_run():
    out = parse_orchestrator_stream(_sse(
        ("agent_start", {"agent_id": "weather_agent"}), ("agent_start", {"agent_id": "llm_search_agent"}),
        ("final_result", {"code": 0, "data": {"result": "부산이 더 따뜻합니다",
                                              "metadata": {"result_evaluation": {"passed": True, "reason": "비교함"}}}})))
    assert out["answer"] == "부산이 더 따뜻합니다" and out["agents"] == ["weather_agent", "llm_search_agent"]
    assert judge(out) == ""


def test_transcript_whose_evaluation_failed_is_a_failed_run_even_with_code_zero():
    out = parse_orchestrator_stream(_sse(
        ("result_evaluation", {"passed": False, "score": 0.0, "reason": "비교가 없다"}),
        ("final_result", {"code": 0, "data": {"result": "# busan 현재 날씨"}})))
    assert "비교가 없다" in judge(out)


def test_a_skipped_evaluation_is_not_treated_as_a_verdict():
    out = parse_orchestrator_stream(_sse(
        ("final_result", {"code": 0, "data": {"result": "답", "metadata": {
            "result_evaluation": {"passed": True, "skipped": True, "reason": "eval unavailable"}}}})))
    assert "evaluation" not in out and judge(out) == ""


def test_transcript_without_a_final_result_is_a_failed_run():
    out = parse_orchestrator_stream(_sse(("agent_start", {"agent_id": "weather_agent"})))
    assert judge(out) == "the run returned no answer"


def test_an_error_in_the_final_result_is_a_failed_run():
    out = parse_orchestrator_stream(_sse(("final_result", {"code": 0, "data": {"result": {"error": "invalid UUID"}}})))
    assert "invalid UUID" in judge(out)
