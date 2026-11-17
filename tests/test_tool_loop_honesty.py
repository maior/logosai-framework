"""The tool loop says what happened.

Three ways it used to report success without an answer (seen with a real model, 2026-11-17):
  - the model call failed            -> SUCCESS, "도구 실행 결과를 종합할 수 없습니다."
  - the iteration limit was reached  -> SUCCESS, with whatever the last tool-calling turn said
  - the model wrote "I'll look that up" and called nothing -> SUCCESS, that sentence as the answer
    (3 of 4 runs of one request ended this way)
"""
import asyncio
import pytest

from logosai import LogosAIAgent
from logosai.agent_outcome import failure_reason
from logosai.agent_types import AgentType
from logosai.config import AgentConfig

TOOLS = [{"name": "lookup_order", "description": "주문 조회",
          "parameters": {"order_id": {"type": "string", "description": "주문번호"}}}]


class _Reply:
    def __init__(self, content="", calls=()):
        self.content, self.tool_calls = content, list(calls)
        self.has_tool_calls = bool(calls)


class _Call:
    def __init__(self, name, **args):
        self.name, self.args = name, args


class _LLM:
    max_tokens = 4000

    def __init__(self, script):
        self.script, self.seen = list(script), []

    async def invoke_with_tools(self, messages, tools=None):
        self.seen.append([dict(m) for m in messages])
        step = self.script.pop(0) if len(self.script) > 1 else self.script[0]
        if isinstance(step, Exception):
            raise step
        return step


def _agent(llm, monkeypatch):
    monkeypatch.setenv("LOGOSAI_PLAYBOOKS", "false")

    class A(LogosAIAgent):
        async def process(self, query, context=None):
            return None
    a = A(AgentConfig(name="t", agent_type=AgentType.CUSTOM, description="d"))
    a._llm, a.initialized = llm, True

    async def no_memory(query="", top_k=3):
        return ""
    a.recall_as_context = no_memory
    return a


def _run(agent, tools=TOOLS, **kw):
    looked = []

    async def lookup_order(order_id):
        looked.append(order_id)
        return f"order {order_id}: 720000 KRW"
    r = asyncio.run(agent.run_with_tools("주문 A-1 환불", tools=tools,
                                         tool_executors={"lookup_order": lookup_order} if tools else {}, **kw))
    return r, looked


def _kind(r):
    return str(getattr(r.type, "value", r.type)).lower()


# ── a failed model call is a failure ──────────────────────────────────────────

def test_a_failed_model_call_is_reported_as_an_error(monkeypatch):
    llm = _LLM([RuntimeError("503 unavailable")])
    r, _ = _run(_agent(llm, monkeypatch))
    assert _kind(r) == "error" and "503 unavailable" in failure_reason(r)


def test_a_model_call_that_fails_after_tool_use_is_also_an_error(monkeypatch):
    llm = _LLM([_Reply(calls=[_Call("lookup_order", order_id="A-1")]), RuntimeError("timeout"), RuntimeError("timeout")])
    r, looked = _run(_agent(llm, monkeypatch))
    assert looked == ["A-1"] and _kind(r) == "error" and "timeout" in failure_reason(r)


# ── running out of iterations is not an answer ────────────────────────────────

def test_reaching_the_iteration_limit_is_reported_as_an_error(monkeypatch):
    llm = _LLM([_Reply(content="", calls=[_Call("lookup_order", order_id="A-1")])])     # calls a tool forever
    r, looked = _run(_agent(llm, monkeypatch), max_iterations=3)
    assert len(looked) == 3
    assert _kind(r) == "error" and "3" in failure_reason(r)
    assert r.content.get("iterations") == 3


# ── a promise is not an answer: ask once ──────────────────────────────────────

def test_a_reply_without_a_tool_call_is_checked_once_and_the_tool_gets_called(monkeypatch):
    llm = _LLM([_Reply("주문 정보를 조회하겠습니다. 잠시만 기다려 주세요."),
                _Reply(calls=[_Call("lookup_order", order_id="A-1")]),
                _Reply("환불 금액은 720,000원입니다.")])
    r, looked = _run(_agent(llm, monkeypatch))
    assert looked == ["A-1"]
    assert _kind(r) == "success" and r.content["answer"] == "환불 금액은 720,000원입니다."
    assert any("lookup_order" in m["content"] for m in llm.seen[1] if m["role"] == "user")   # the check names the tools


def test_a_direct_answer_survives_the_check(monkeypatch):
    llm = _LLM([_Reply("안녕하세요."), _Reply("안녕하세요. 무엇을 도와드릴까요?")])
    r, looked = _run(_agent(llm, monkeypatch))
    assert looked == [] and _kind(r) == "success"
    assert r.content["answer"] == "안녕하세요."      # the first answer stands; the check only offers a chance to call a tool
    assert len(llm.seen) == 2                       # asked once, not in a loop


def test_the_check_is_not_repeated_after_a_tool_was_used(monkeypatch):
    llm = _LLM([_Reply(calls=[_Call("lookup_order", order_id="A-1")]), _Reply("720,000원입니다.")])
    r, looked = _run(_agent(llm, monkeypatch))
    assert len(llm.seen) == 2 and r.content["answer"] == "720,000원입니다."


def test_no_check_when_no_tools_were_offered(monkeypatch):
    llm = _LLM([_Reply("답입니다.")])
    r, _ = _run(_agent(llm, monkeypatch), tools=[])
    assert len(llm.seen) == 1 and r.content["answer"] == "답입니다."


def test_the_check_can_be_switched_off(monkeypatch):
    llm = _LLM([_Reply("조회하겠습니다.")])
    agent = _agent(llm, monkeypatch)
    monkeypatch.setenv("LOGOSAI_TOOL_LOOP_CONFIRM", "false")
    r, _ = _run(agent)
    assert len(llm.seen) == 1 and r.content["answer"] == "조회하겠습니다."


def test_an_empty_first_reply_does_not_hide_the_second(monkeypatch):
    llm = _LLM([_Reply(""), _Reply("서울입니다.")])
    r, _ = _run(_agent(llm, monkeypatch))
    assert r.content["answer"] == "서울입니다."
