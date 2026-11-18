"""Growth requests — a goal that keeps getting wrong answers asks for a new agent; a person decides.

When a goal is paused because its answers kept failing evaluation, the resident records a growth
request with the failed runs as evidence. Nothing is built from it until a person approves it by
name. On approval a builder (FORGE, through the orchestrator) makes the agent, the same goal is run
once more, and the before/after is journalled. Outages do not produce requests — a new agent does
not fix a server that is down.
"""
import asyncio
import json

import pytest

from logosai import resident as resident_module
from logosai.resident import Resident, ResidentRejected, ResidentStore, grow, growth_outcome


class Clock:
    def __init__(self, t=1_000_000.0):
        self.t = t

    def __call__(self):
        return self.t


WRONG = {"answer": "celsius_temperature: -1.1111", "evaluation": {"passed": False, "reason": "방향이 반대"}}
RIGHT = {"answer": "섭씨 30도는 화씨 86도입니다", "evaluation": {"passed": True, "reason": ""}}


def _answers(*results):
    """An executor that returns the given results in order, repeating the last one."""
    calls = []

    async def run(goal_text):
        calls.append(goal_text)
        r = results[min(len(calls) - 1, len(results) - 1)]
        if isinstance(r, Exception):
            raise r
        return r
    run.calls = calls
    return run


def _paused_goal(tmp_path, *results, text="섭씨 30도는 화씨로 몇 도야?"):
    """A resident whose one goal has been run three times with the given results."""
    clock = Clock()
    store = ResidentStore(tmp_path, clock=clock)
    r = Resident("desk", _answers(*results), store=store, clock=clock)
    goal = store.add_goal(text, every_seconds=3600, by="owner")
    for _ in range(3):
        asyncio.run(r.tick())
        clock.t += 3600
    return r, store, store.goal(goal.id), clock


def _builder(result):
    calls = []

    async def build(goal_text, reason, rejected_agents=()):
        calls.append((goal_text, reason))
        build.rejected.append(list(rejected_agents))
        if isinstance(result, Exception):
            raise result
        return result
    build.calls, build.rejected = calls, []
    return build


# ── when a request is made ────────────────────────────────────────────────────

def test_answers_that_keep_failing_evaluation_pause_the_goal_and_ask_for_growth(tmp_path):
    _, store, goal, _ = _paused_goal(tmp_path, WRONG)
    assert goal.status == "paused"
    [req] = store.growth()
    assert req.status == "proposed" and req.goal_id == goal.id and req.goal == goal.text
    assert len(req.evidence) == 3
    assert all("방향이 반대" in e["reason"] and "-1.1111" in e["answer"] for e in req.evidence)
    assert "growth_proposed" in [e["event"] for e in store.journal()]


def test_an_outage_pauses_the_goal_but_asks_for_nothing(tmp_path):
    _, store, goal, _ = _paused_goal(tmp_path, RuntimeError("orchestrator returned HTTP 502"))
    assert goal.status == "paused"                      # control: the streak did happen
    assert store.growth() == []


def test_a_streak_that_includes_an_outage_asks_for_nothing(tmp_path):
    _, store, goal, _ = _paused_goal(tmp_path, WRONG, RuntimeError("timeout"), WRONG)
    assert goal.status == "paused"
    assert store.growth() == []


def test_a_goal_has_at_most_one_open_request(tmp_path):
    r, store, goal, clock = _paused_goal(tmp_path, WRONG)
    store.resume_goal(goal.id, by="owner")
    for _ in range(3):
        asyncio.run(r.tick())
        clock.t += 3600
    assert store.goal(goal.id).status == "paused"       # control: it failed its way to a pause again
    assert len(store.growth()) == 1


def test_a_request_without_evidence_is_refused(tmp_path):
    store = ResidentStore(tmp_path)
    goal = store.add_goal("섭씨를 화씨로", every_seconds=3600, by="owner")
    with pytest.raises(ResidentRejected):
        store.propose_growth(goal, evidence=[])
    with pytest.raises(ResidentRejected):
        store.propose_growth(goal, evidence=[{"reason": " ", "answer": "x"}])
    assert store.growth() == []
    assert store.propose_growth(goal, evidence=[{"reason": "틀림", "answer": "x"}]).status == "proposed"


# ── a person decides ──────────────────────────────────────────────────────────

def test_the_resident_cannot_approve_or_build(tmp_path):
    r, store, _, _ = _paused_goal(tmp_path, WRONG)
    assert [n for n in dir(r) if "approve" in n or "build" in n or n == "grow"] == []
    assert hasattr(store, "approve_growth")             # control: the person's path exists


def test_a_proposed_request_builds_nothing(tmp_path):
    r, store, goal, clock = _paused_goal(tmp_path, WRONG)
    executor_calls = len(r.executor.calls)
    clock.t += 10 * 3600
    assert asyncio.run(r.tick()) == []                  # paused goal, proposed request: nothing runs
    assert len(r.executor.calls) == executor_calls
    assert store.growth()[0].status == "proposed" and store.growth()[0].agent_id == ""


def test_approval_needs_a_name_and_happens_once(tmp_path):
    _, store, _, _ = _paused_goal(tmp_path, WRONG)
    req = store.growth()[0]
    with pytest.raises(ResidentRejected):
        store.approve_growth(req.id, by="  ")
    assert store.growth()[0].status == "proposed"
    assert store.approve_growth(req.id, by="owner").decided_by == "owner"
    with pytest.raises(ResidentRejected):
        store.approve_growth(req.id, by="owner")


def test_a_rejected_request_cannot_be_built(tmp_path):
    _, store, _, _ = _paused_goal(tmp_path, WRONG)
    req = store.growth()[0]
    assert store.reject_growth(req.id, by="owner").status == "rejected"
    build = _builder({"ok": True, "agent_id": "a1"})
    with pytest.raises(ResidentRejected):
        asyncio.run(grow(store, req.id, by="owner", builder=build, executor=_answers(RIGHT)))
    assert build.calls == []


# ── building and measuring again ──────────────────────────────────────────────

def test_an_approved_request_is_built_and_the_goal_is_run_again(tmp_path):
    _, store, goal, _ = _paused_goal(tmp_path, WRONG)
    req = store.growth()[0]
    build, retry = _builder({"ok": True, "agent_id": "forge_generated_new1"}), _answers(RIGHT)
    done = asyncio.run(grow(store, req.id, by="owner", builder=build, executor=retry))
    assert build.calls == [(goal.text, req.reason)] and retry.calls == [goal.text]
    assert done.status == "built" and done.agent_id == "forge_generated_new1" and done.decided_by == "owner"
    assert done.retry_ok is True
    after = store.goal(goal.id)
    assert after.status == "active" and after.consecutive_failures == 0
    result = [e for e in store.journal() if e["event"] == "growth_result"][-1]
    assert result["ok"] is True and result["agent_id"] == "forge_generated_new1"
    assert "방향이 반대" in result["before"] and "86" in result["after"]


def test_a_built_agent_that_does_not_fix_the_answer_leaves_the_goal_paused(tmp_path):
    _, store, goal, _ = _paused_goal(tmp_path, WRONG)
    req = store.growth()[0]
    done = asyncio.run(grow(store, req.id, by="owner",
                            builder=_builder({"ok": True, "agent_id": "a1"}), executor=_answers(WRONG)))
    assert done.status == "built" and done.retry_ok is False and "방향이 반대" in done.outcome
    assert store.goal(goal.id).status == "paused"
    assert [e for e in store.journal() if e["event"] == "growth_result"][-1]["ok"] is False


@pytest.mark.parametrize("built", [{"ok": False, "error": "generation_failed"}, RuntimeError("FORGE down"),
                                   {"ok": True, "agent_id": ""}])
def test_a_build_that_fails_is_recorded_and_nothing_is_rerun(tmp_path, built):
    _, store, goal, _ = _paused_goal(tmp_path, WRONG)
    req = store.growth()[0]
    retry = _answers(RIGHT)
    done = asyncio.run(grow(store, req.id, by="owner", builder=_builder(built), executor=retry))
    assert done.status == "failed" and done.outcome and done.retry_ok is None
    assert retry.calls == [] and store.goal(goal.id).status == "paused"
    assert "growth_failed" in [e["event"] for e in store.journal()]


# ── what the orchestrator's reply means ───────────────────────────────────────

def test_only_a_created_agent_counts_as_built():
    assert growth_outcome({"created": True, "agent_id": "a1", "promoted": True}) == \
        {"ok": True, "agent_id": "a1", "promoted": True, "error": ""}
    reused = growth_outcome({"created": False, "reused": "weather_agent"})
    assert reused["ok"] is False and "weather_agent" in reused["error"]
    assert growth_outcome({"created": False, "error": "forge_unavailable"})["error"] == "forge_unavailable"
    assert growth_outcome({"created": True, "agent_id": ""})["ok"] is False
    assert growth_outcome("nonsense")["ok"] is False


def test_the_cli_offers_growth_and_takes_the_approver_from_by():
    import ast
    import inspect
    from logosai.cli import main as cli
    src = inspect.getsource(cli.cmd_resident)
    assert '"growth"' in inspect.getsource(cli.main)
    tree = ast.parse(inspect.getsource(cli).replace("\t", "    "))
    calls = [ast.unparse(c) for c in ast.walk(tree) if isinstance(c, ast.Call) and ast.unparse(c.func) == "grow"]
    assert calls and all("by=by" in c for c in calls), calls
    assert "reject_growth" in src and resident_module.grow is grow


# ── the agents that gave the wrong answers travel with the request ────────────
# 2026-11-18, first approval ever run: the build stopped at "an equivalent agent already exists:
# forge_generated_111b08e3" — the Fahrenheit→Celsius converter that had produced the three wrong
# answers. The request carried the answers and the reasons but not who gave them, so the
# "does this already exist?" check handed the culprit back.

def _wrong_by(*agents):
    return {**WRONG, "agents": list(agents)}


def test_a_request_names_the_agents_behind_every_failed_answer(tmp_path):
    _, store, _, _ = _paused_goal(tmp_path, _wrong_by("llm_search_agent", "f2c"), _wrong_by("f2c"), _wrong_by("f2c"))
    [req] = store.growth()
    assert [e["agents"] for e in req.evidence] == [["llm_search_agent", "f2c"], ["f2c"], ["f2c"]]
    assert req.rejected_agents() == ["f2c"]            # in every failed run — not one that only took part once
    assert [e["agents"] for e in store.journal() if e["event"] == "run"][0] == ["llm_search_agent", "f2c"]


def test_the_builder_is_told_which_agents_not_to_hand_back(tmp_path):
    _, store, _, _ = _paused_goal(tmp_path, _wrong_by("f2c"))
    build = _builder({"ok": True, "agent_id": "c2f_new"})
    asyncio.run(grow(store, store.growth()[0].id, by="owner", builder=build, executor=_answers(RIGHT)))
    assert build.rejected == [["f2c"]]


def test_runs_that_did_not_say_which_agent_answered_reject_nobody(tmp_path):
    _, store, _, _ = _paused_goal(tmp_path, WRONG)                       # the journal format before this change
    [req] = store.growth()
    assert req.rejected_agents() == []
    build = _builder({"ok": True, "agent_id": "a1"})
    asyncio.run(grow(store, req.id, by="owner", builder=build, executor=_answers(RIGHT)))
    assert build.rejected == [[]]


def test_a_stored_request_without_agents_still_loads(tmp_path):
    _, store, _, _ = _paused_goal(tmp_path, WRONG)
    path = tmp_path / "growth.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    for e in data[0]["evidence"]:
        e.pop("agents", None)
    path.write_text(json.dumps(data), encoding="utf-8")
    assert store.growth()[0].rejected_agents() == []


def test_the_orchestrator_builder_sends_the_rejected_agents(monkeypatch):
    import aiohttp
    from logosai.resident import orchestrator_builder
    sent = {}

    class Resp:
        status = 200
        async def text(self):
            return json.dumps({"created": True, "agent_id": "c2f_new"})
        async def __aenter__(self):
            return self
        async def __aexit__(self, *a):
            return False

    class Session:
        def __init__(self, *a, **k):
            pass
        async def __aenter__(self):
            return self
        async def __aexit__(self, *a):
            return False
        def post(self, url, json=None, headers=None):
            sent.update(url=url, body=json)
            return Resp()

    monkeypatch.setattr(aiohttp, "ClientSession", Session)
    out = asyncio.run(orchestrator_builder("http://x", email="boss@corp.com")("q", "why", ["f2c"]))
    assert sent["body"] == {"query": "q", "reason": "why", "rejected_agents": ["f2c"]}
    assert out["ok"] is True and out["agent_id"] == "c2f_new"
