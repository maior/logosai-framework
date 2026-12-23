"""The tool loop can stop and carry on: checkpoints, resume, and approval per tool.

Before this, the conversation of a tool loop lived in one local variable. A process that died on the
third tool lost the run, and an approval waited 30 seconds inside the process that asked for it.

What these tests pin down:
  - without a run id nothing is written and the loop behaves as before
  - a resumed run does not call a finished tool again
  - a tool that was running when the process died is not called again by itself; a person decides
    whether to run it again
  - a tool marked ``requires_approval`` does not run until a named person approves it; rejection and
    expiry end the run as a failure
"""
import asyncio
import os
import stat
import time

import pytest

from logosai import LogosAIAgent
from logosai.agent_outcome import failure_reason, is_pending
from logosai.agent_types import AgentType
from logosai.checkpoints import CheckpointRejected, CheckpointStore
from logosai.config import AgentConfig


class Crash(BaseException):
    """Stands in for the process dying: nothing in the loop may catch it."""


class _Reply:
    def __init__(self, content="", calls=(), assistant_turn=None):
        self.content, self.tool_calls = content, list(calls)
        self.has_tool_calls = bool(calls)
        self.assistant_turn = assistant_turn


class _Call:
    def __init__(self, name, **args):
        self.name, self.args = name, args


class _LLM:
    max_tokens = 4000

    def __init__(self, script):
        self.script, self.seen = list(script), []

    async def invoke_with_tools(self, messages, tools=None):
        self.seen.append([dict(m) for m in messages])
        step = self.script.pop(0)
        if isinstance(step, BaseException):
            raise step
        return step


def _tool(name, approval=False):
    t = {"name": name, "description": name, "parameters": {"x": {"type": "string", "description": "x"}}}
    if approval:
        t["requires_approval"] = True
    return t


@pytest.fixture
def root(tmp_path, monkeypatch):
    monkeypatch.setenv("LOGOSAI_CHECKPOINTS_DIR", str(tmp_path / "ckpt"))
    monkeypatch.setenv("LOGOSAI_PLAYBOOKS", "false")
    monkeypatch.setenv("LOGOSAI_TOOL_LOOP_CONFIRM", "false")
    return tmp_path / "ckpt"


def _agent(llm):
    class A(LogosAIAgent):
        async def process(self, query, context=None):
            return None
    a = A(AgentConfig(name="t", agent_type=AgentType.CUSTOM, description="d"))
    a._llm, a.initialized = llm, True

    async def no_memory(query="", top_k=3):
        return ""
    a.recall_as_context = no_memory
    return a


class Tools:
    """Three plain tools and one that needs approval; counts every real execution."""

    def __init__(self, crash_on=None):
        self.calls, self.crash_on = [], crash_on
        self.specs = [_tool("t1"), _tool("t2"), _tool("t3"), _tool("send_mail", approval=True)]
        self.executors = {n: self._make(n) for n in ("t1", "t2", "t3", "send_mail")}

    def _make(self, name):
        async def run(x=""):
            self.calls.append((name, x))
            if self.crash_on == name:
                raise Crash()
            return f"{name} ok {x}"
        return run

    def count(self, name):
        return sum(1 for n, _ in self.calls if n == name)


def _kind(r):
    return str(getattr(r.type, "value", r.type)).upper()


def _start(agent, tools, **kw):
    return asyncio.run(agent.run_with_tools("일을 해줘", tools=tools.specs, tool_executors=tools.executors, **kw))


def _resume(agent, tools, run_id):
    return asyncio.run(agent.resume(run_id, tools=tools.specs, tool_executors=tools.executors))


THREE = [_Reply(calls=[_Call("t1", x="a")]), _Reply(calls=[_Call("t2", x="b")]),
         _Reply(calls=[_Call("t3", x="c")]), _Reply("다 했습니다")]


# ── nothing changes without a run id ─────────────────────────────────────────────────────────────

def test_no_run_id_writes_nothing(root):
    tools = Tools()
    tools.specs = tools.specs[:3]            # no tool that needs approval: such a tool gives the run an id
    r = _start(_agent(_LLM(THREE)), tools)
    assert _kind(r) == "SUCCESS" and r.content["answer"] == "다 했습니다"
    assert not root.exists()


def test_run_id_writes_a_finished_run(root):
    tools = Tools()
    r = _start(_agent(_LLM(THREE)), tools, run_id="r1")
    assert _kind(r) == "SUCCESS"
    run = CheckpointStore().load("r1")
    assert run.status == "done" and run.answer == "다 했습니다"
    assert [n for n, _ in tools.calls] == ["t1", "t2", "t3"]


def test_checkpoint_file_is_private(root):
    _start(_agent(_LLM(THREE)), Tools(), run_id="r1")
    mode = stat.S_IMODE(os.stat(CheckpointStore().path).st_mode)
    assert mode == 0o600


def test_a_run_id_cannot_be_started_twice(root):
    _start(_agent(_LLM(THREE)), Tools(), run_id="r1")
    again = Tools()
    r = _start(_agent(_LLM(THREE)), again, run_id="r1")
    assert _kind(r) == "ERROR" and "r1" in failure_reason(r)
    assert again.calls == []


def test_provider_turn_object_is_not_written(root):
    """Gemini's raw turn is an SDK object: it must not reach the file, and the run must still save."""
    script = [_Reply(calls=[_Call("t1", x="a")], assistant_turn=object()), _Reply("끝")]
    r = _start(_agent(_LLM(script)), Tools(), run_id="r1")
    assert _kind(r) == "SUCCESS"
    turn = next(m for m in CheckpointStore().load("r1").messages if m.get("tool_calls"))
    assert turn.get("raw") is None and turn["tool_calls"][0]["name"] == "t1"


# ── resume ───────────────────────────────────────────────────────────────────────────────────────

def test_resume_after_second_tool_does_not_repeat_the_first_two(root):
    """The process dies in the model call that follows the second tool."""
    tools = Tools()
    with pytest.raises(Crash):
        _start(_agent(_LLM([THREE[0], THREE[1], Crash()])), tools, run_id="r1")
    assert [n for n, _ in tools.calls] == ["t1", "t2"]
    assert CheckpointStore().load("r1").status == "running"

    llm = _LLM([THREE[2], THREE[3]])
    r = _resume(_agent(llm), tools, "r1")
    assert _kind(r) == "SUCCESS" and r.content["answer"] == "다 했습니다"
    assert (tools.count("t1"), tools.count("t2"), tools.count("t3")) == (1, 1, 1)
    seen = llm.seen[0]
    assert [m["content"] for m in seen if m.get("role") == "tool"] == ["t1 ok a", "t2 ok b"]
    assert CheckpointStore().load("r1").status == "done"


def _crash_in_t3(tools):
    with pytest.raises(Crash):
        _start(_agent(_LLM(THREE)), tools, run_id="r1")
    assert tools.count("t3") == 1
    tools.crash_on = None


def test_tool_running_at_the_crash_waits_for_a_person(root):
    """Whether t3 took effect is unknown. Telling the model so was tried with a real model: it
    answered "refund filed, receipt number [Tool result unknown ...]". So a person decides."""
    tools = Tools(crash_on="t3")
    _crash_in_t3(tools)
    llm = _LLM([])
    r = _resume(_agent(llm), tools, "r1")
    assert _kind(r) == "PENDING" and is_pending(r)
    assert r.content["pending"]["tool"] == "t3" and r.content["pending"]["interrupted"] is True
    assert tools.count("t3") == 1 and llm.seen == []
    assert CheckpointStore().load("r1").status == "pending"


def test_interrupted_tool_runs_again_only_after_approval(root):
    tools = Tools(crash_on="t3")
    _crash_in_t3(tools)
    _resume(_agent(_LLM([])), tools, "r1")
    CheckpointStore().approve("r1", by="kim")
    llm = _LLM([_Reply("다 했습니다")])
    r = _resume(_agent(llm), tools, "r1")
    assert _kind(r) == "SUCCESS"
    assert (tools.count("t1"), tools.count("t2"), tools.count("t3")) == (1, 1, 2)
    assert [m["content"] for m in llm.seen[0] if m.get("role") == "tool"][-1] == "t3 ok c"


def test_interrupted_tool_rejected_fails_the_run(root):
    tools = Tools(crash_on="t3")
    _crash_in_t3(tools)
    _resume(_agent(_LLM([])), tools, "r1")
    CheckpointStore().reject("r1", by="lee", reason="이미 처리됨")
    r = _resume(_agent(_LLM([])), tools, "r1")
    assert _kind(r) == "ERROR" and "이미 처리됨" in failure_reason(r) and tools.count("t3") == 1


def test_interrupted_approval_tool_is_asked_again(root):
    """The first approval was for a call whose outcome is now unknown: running it again is a new decision."""
    tools = Tools(crash_on="send_mail")
    _start(_agent(_LLM([_Reply(calls=[_Call("send_mail", x="kim")])])), tools, run_id="r1")
    CheckpointStore().approve("r1", by="kim")
    with pytest.raises(Crash):
        _resume(_agent(_LLM([])), tools, "r1")
    tools.crash_on = None
    r = _resume(_agent(_LLM([])), tools, "r1")
    assert _kind(r) == "PENDING" and r.content["pending"]["interrupted"] is True
    assert tools.count("send_mail") == 1
    assert CheckpointStore().load("r1").decided_by == ""


def test_resume_of_a_finished_run_returns_its_answer_without_calling_anything(root):
    tools = Tools()
    _start(_agent(_LLM(THREE)), tools, run_id="r1")
    llm = _LLM([])
    r = _resume(_agent(llm), tools, "r1")
    assert _kind(r) == "SUCCESS" and r.content["answer"] == "다 했습니다"
    assert llm.seen == [] and len(tools.calls) == 3


def test_resume_of_an_unknown_run_is_an_error(root):
    r = _resume(_agent(_LLM([])), Tools(), "nope")
    assert _kind(r) == "ERROR" and "nope" in failure_reason(r)


def test_resume_uses_registered_tools_when_none_are_given(root):
    tools = Tools()
    with pytest.raises(Crash):
        _start(_agent(_LLM([THREE[0], Crash()])), tools, run_id="r1")
    agent = _agent(_LLM([THREE[1], _Reply("끝")]))
    agent.register_tool("t2", "t2", tools.executors["t2"], parameters={"x": {"type": "string"}})
    r = asyncio.run(agent.resume("r1"))
    assert _kind(r) == "SUCCESS" and tools.count("t2") == 1 and tools.count("t1") == 1


# ── approval ─────────────────────────────────────────────────────────────────────────────────────

MAIL = [_Reply(calls=[_Call("t1", x="a")]), _Reply(calls=[_Call("send_mail", x="kim")]), _Reply("보냈습니다")]


def _to_pending(tools, run_id="r1"):
    r = _start(_agent(_LLM(MAIL[:2])), tools, run_id=run_id)
    return r


def test_tool_needing_approval_stops_the_run(root):
    tools = Tools()
    r = _to_pending(tools)
    assert _kind(r) == "PENDING"
    assert r.content["run_id"] == "r1"
    assert r.content["pending"]["tool"] == "send_mail" and r.content["pending"]["args"] == {"x": "kim"}
    assert tools.count("send_mail") == 0 and tools.count("t1") == 1
    assert CheckpointStore().load("r1").status == "pending"


def test_pending_is_neither_failure_nor_success(root):
    r = _to_pending(Tools())
    assert failure_reason(r) == "" and is_pending(r) is True
    done = _start(_agent(_LLM(THREE)), Tools(), run_id="r2")
    assert is_pending(done) is False


def test_resume_before_approval_keeps_waiting(root):
    tools = Tools()
    _to_pending(tools)
    llm = _LLM([])
    r = _resume(_agent(llm), tools, "r1")
    assert _kind(r) == "PENDING" and tools.count("send_mail") == 0 and llm.seen == []


def test_approved_tool_runs_once_and_the_run_finishes(root):
    tools = Tools()
    _to_pending(tools)
    run = CheckpointStore().approve("r1", by="kim")
    assert run.status == "approved" and run.decided_by == "kim"
    r = _resume(_agent(_LLM([MAIL[2]])), tools, "r1")
    assert _kind(r) == "SUCCESS" and r.content["answer"] == "보냈습니다"
    assert tools.calls == [("t1", "a"), ("send_mail", "kim")]


def test_rejected_tool_never_runs_and_the_run_fails(root):
    tools = Tools()
    _to_pending(tools)
    CheckpointStore().reject("r1", by="lee", reason="받는 사람이 틀림")
    llm = _LLM([])
    r = _resume(_agent(llm), tools, "r1")
    assert _kind(r) == "ERROR"
    assert "lee" in failure_reason(r) and "받는 사람이 틀림" in failure_reason(r)
    assert tools.count("send_mail") == 0 and llm.seen == []


def test_expired_approval_fails_and_cannot_be_approved(root, monkeypatch):
    monkeypatch.setenv("LOGOSAI_APPROVAL_TTL", "1")
    tools = Tools()
    r = _to_pending(tools)
    assert _kind(r) == "PENDING"
    real = time.time()
    monkeypatch.setattr(time, "time", lambda: real + 5)
    with pytest.raises(CheckpointRejected):
        CheckpointStore().approve("r1", by="kim")
    r = _resume(_agent(_LLM([])), tools, "r1")
    assert _kind(r) == "ERROR" and "expired" in failure_reason(r)
    assert tools.count("send_mail") == 0


def test_approval_needs_a_name_and_happens_once(root):
    _to_pending(Tools())
    store = CheckpointStore()
    with pytest.raises(CheckpointRejected):
        store.approve("r1", by="  ")
    assert store.load("r1").status == "pending"
    store.approve("r1", by="kim")           # the valid call does pass
    with pytest.raises(CheckpointRejected):
        store.approve("r1", by="kim")
    with pytest.raises(CheckpointRejected):
        store.reject("r1", by="lee")


def test_only_a_pending_run_can_be_approved(root):
    _start(_agent(_LLM(THREE)), Tools(), run_id="r1")
    with pytest.raises(CheckpointRejected):
        CheckpointStore().approve("r1", by="kim")
    with pytest.raises(CheckpointRejected):
        CheckpointStore().approve("missing", by="kim")


def test_approval_tool_without_a_run_id_gets_one(root):
    tools = Tools()
    r = asyncio.run(_agent(_LLM(MAIL[:2])).run_with_tools(
        "일을 해줘", tools=tools.specs, tool_executors=tools.executors))
    assert _kind(r) == "PENDING" and r.content["run_id"]
    assert CheckpointStore().load(r.content["run_id"]).status == "pending"
    assert tools.count("send_mail") == 0


def test_two_calls_in_one_turn_the_first_is_not_repeated(root):
    tools = Tools()
    script = [_Reply(calls=[_Call("t1", x="a"), _Call("send_mail", x="kim")])]
    r = _start(_agent(_LLM(script)), tools, run_id="r1")
    assert _kind(r) == "PENDING" and tools.calls == [("t1", "a")]
    CheckpointStore().approve("r1", by="kim")
    r = _resume(_agent(_LLM([_Reply("끝")])), tools, "r1")
    assert _kind(r) == "SUCCESS" and tools.calls == [("t1", "a"), ("send_mail", "kim")]


def test_second_approval_tool_asks_again(root):
    """Approving one call is not approving the next one."""
    tools = Tools()
    _start(_agent(_LLM([_Reply(calls=[_Call("send_mail", x="kim")])])), tools, run_id="r1")
    CheckpointStore().approve("r1", by="kim")
    r = _resume(_agent(_LLM([_Reply(calls=[_Call("send_mail", x="park")])])), tools, "r1")
    assert _kind(r) == "PENDING" and r.content["pending"]["args"] == {"x": "park"}
    assert tools.calls == [("send_mail", "kim")]


def test_register_tool_carries_the_approval_mark(root):
    """Wiring: the flag given at registration reaches the loop."""
    tools = Tools()
    agent = _agent(_LLM([_Reply(calls=[_Call("send_mail", x="kim")])]))
    agent.register_tool("send_mail", "메일", tools.executors["send_mail"],
                        parameters={"x": {"type": "string"}}, requires_approval=True)
    agent.register_tool("t1", "t1", tools.executors["t1"], parameters={"x": {"type": "string"}})
    assert [t.get("requires_approval", False) for t in agent._tools] == [True, False]
    r = asyncio.run(agent.run_with_tools("메일", tools=agent._tools, tool_executors=agent._tool_executors))
    assert _kind(r) == "PENDING" and tools.calls == []


# ── store housekeeping and the command line ──────────────────────────────────────────────────────

def test_purge_removes_old_finished_runs_and_keeps_waiting_ones(root, monkeypatch):
    _start(_agent(_LLM(THREE)), Tools(), run_id="old-done")
    _to_pending(Tools(), run_id="old-pending")
    store = CheckpointStore()
    real = time.time()
    monkeypatch.setattr(time, "time", lambda: real + 3600)
    assert store.purge(older_than=60) == 1
    assert store.load("old-done") is None
    assert store.load("old-pending") is not None


def test_cli_lists_and_approves(root, capsys):
    from logosai.cli.main import main
    tools = Tools()
    _to_pending(tools)
    assert _cli(main, ["runs", "list"]) == 0
    out = capsys.readouterr().out
    assert "r1" in out and "pending" in out and "send_mail" in out
    assert _cli(main, ["runs", "approve", "r1", "--by", "kim"]) == 0
    assert CheckpointStore().load("r1").status == "approved"
    assert _cli(main, ["runs", "approve", "r1", "--by", "kim"]) == 1     # already decided


def test_cli_rejects_with_a_reason(root, capsys):
    from logosai.cli.main import main
    _to_pending(Tools())
    assert _cli(main, ["runs", "reject", "r1", "--by", "lee", "--reason", "안 됨"]) == 0
    run = CheckpointStore().load("r1")
    assert run.status == "rejected" and run.decision_reason == "안 됨"


def _cli(main, argv):
    import sys
    old = sys.argv
    sys.argv = ["logosai"] + argv
    try:
        main()
        return 0
    except SystemExit as e:
        return int(e.code or 0)
    finally:
        sys.argv = old
