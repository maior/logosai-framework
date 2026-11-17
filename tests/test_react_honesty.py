"""react() says what happened — the same three rules as the tool loop.

It used to return SUCCESS with "추론 단계를 초과했습니다." when the model call failed or the step
limit was reached, and it replayed a tool call as an assistant sentence (``Action: name({...})``).
"""
import asyncio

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
        self.name, self.args, self.id = name, args, ""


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

    invoke_messages = invoke_with_tools


def _react(script, **kw):
    llm = _LLM(script)

    class A(LogosAIAgent):
        async def process(self, query, context=None):
            return None
    a = A(AgentConfig(name="t", agent_type=AgentType.CUSTOM, description="d"))
    a._llm, a.initialized = llm, True

    async def no_memory(query="", top_k=3):
        return ""
    a.recall_as_context = no_memory
    looked = []

    async def lookup_order(order_id):
        looked.append(order_id)
        return f"order {order_id}: 720000 KRW"
    r = asyncio.run(a.react("주문 A-1 환불", tools=TOOLS, tool_executors={"lookup_order": lookup_order}, **kw))
    return r, looked, llm


def _kind(r):
    return str(getattr(r.type, "value", r.type)).lower()


def test_a_final_answer_is_a_success():
    r, looked, _ = _react([_Reply(calls=[_Call("lookup_order", order_id="A-1")]),
                           _Reply("Thought: 금액 확인\nFinal Answer: 720,000원입니다.")])
    assert _kind(r) == "success" and r.content["answer"] == "720,000원입니다." and looked == ["A-1"]


def test_a_failed_model_call_is_an_error():
    r, _, _ = _react([RuntimeError("503 unavailable")])
    assert _kind(r) == "error" and "503 unavailable" in failure_reason(r)


def test_a_model_call_that_fails_after_a_tool_step_is_an_error_and_keeps_the_trace():
    r, looked, _ = _react([_Reply("Thought: 조회", calls=[_Call("lookup_order", order_id="A-1")]),
                           RuntimeError("timeout"), RuntimeError("timeout")])
    assert looked == ["A-1"] and _kind(r) == "error" and "timeout" in failure_reason(r)
    assert any(t["type"] == "observation" for t in r.content["trace"])


def test_reaching_the_step_limit_is_an_error():
    r, looked, _ = _react([_Reply("Thought: 또 조회", calls=[_Call("lookup_order", order_id="A-1")])], max_steps=3)
    assert len(looked) == 3 and _kind(r) == "error" and "3" in failure_reason(r)


def test_a_tool_step_is_replayed_as_a_call_with_its_result():
    _, _, llm = _react([_Reply("Thought: 조회가 필요하다", calls=[_Call("lookup_order", order_id="A-1")]),
                        _Reply("Final Answer: 720,000원입니다.")])
    second = llm.seen[1]
    call = next(m for m in second if m["role"] == "assistant" and m.get("tool_calls"))
    assert call["tool_calls"][0]["name"] == "lookup_order" and "조회가 필요하다" in call["content"]
    result = next(m for m in second if m["role"] == "tool")
    assert "720000" in result["content"] and result["tool_call_id"] == call["tool_calls"][0]["id"]
    assert not any("Action: lookup_order" in (m.get("content") or "") for m in second)


# ── a Thought is not an answer ────────────────────────────────────────────────
# Seen with a real model (2026-11-17): the reply was "Thought: … I should call lookup_order" with no
# tool call and no "Final Answer:", and react() returned it as a successful answer.

def test_a_thought_without_a_call_or_a_final_answer_is_asked_to_finish():
    r, looked, llm = _react([_Reply("Thought: 주문 정보를 조회하기 위해 lookup_order 를 써야 한다."),
                             _Reply("Thought: 조회", calls=[_Call("lookup_order", order_id="A-1")]),
                             _Reply("Thought: 확인\nFinal Answer: 720,000원입니다.")])
    assert looked == ["A-1"] and _kind(r) == "success" and r.content["answer"] == "720,000원입니다."
    asked = [m["content"] for m in llm.seen[1] if m["role"] == "user"][-1]
    assert "Final Answer:" in asked and "lookup_order" in asked


def test_thoughts_that_never_finish_are_an_error_not_an_answer():
    r, looked, _ = _react([_Reply("Thought: 조회해야 한다.")], max_steps=3)
    assert looked == [] and _kind(r) == "error" and "3 steps" in failure_reason(r)
    assert "Thought:" not in (r.content.get("answer") or "")


def test_a_plain_answer_without_the_format_is_still_an_answer():
    r, _, llm = _react([_Reply("720,000원입니다.")])
    assert _kind(r) == "success" and r.content["answer"] == "720,000원입니다." and len(llm.seen) == 1


# ── a function call outranks the words around it ──────────────────────────────
# Real model, 2026-11-17: the reply carried a lookup_order call *and* the text "Thought: …\nFinal Answer:"
# (nothing after it). react() looked for the words first and returned an empty answer as success.

def test_a_reply_that_calls_a_tool_is_a_tool_step_even_if_it_says_final_answer():
    r, looked, _ = _react([_Reply("Thought: 조회한다.\nFinal Answer:", calls=[_Call("lookup_order", order_id="A-1")]),
                           _Reply("Thought: 확인\nFinal Answer: 720,000원입니다.")])
    assert looked == ["A-1"] and r.content["answer"] == "720,000원입니다."


def test_an_empty_final_answer_is_not_an_answer():
    r, _, llm = _react([_Reply("Thought: 끝.\nFinal Answer:   "), _Reply("Thought: 끝.\nFinal Answer: 720,000원입니다.")])
    assert r.content["answer"] == "720,000원입니다." and len(llm.seen) == 2
    r2, _, _ = _react([_Reply("Thought: 끝.\nFinal Answer:")], max_steps=2)
    assert _kind(r2) == "error"
