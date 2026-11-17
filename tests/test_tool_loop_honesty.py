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


# ── past calls are replayed as calls, not as prose ────────────────────────────

def test_a_tool_call_is_replayed_to_the_model_as_a_call_with_its_result(monkeypatch):
    llm = _LLM([_Reply(calls=[_Call("lookup_order", order_id="A-1")]), _Reply("720,000원입니다.")])
    r, looked = _run(_agent(llm, monkeypatch))
    second = llm.seen[1]
    call = next(m for m in second if m["role"] == "assistant" and m.get("tool_calls"))
    assert [(c["name"], c["args"]) for c in call["tool_calls"]] == [("lookup_order", {"order_id": "A-1"})]
    result = next(m for m in second if m["role"] == "tool")
    assert result["name"] == "lookup_order" and "720000" in result["content"]
    assert result["tool_call_id"] == call["tool_calls"][0]["id"]
    # the old transcript — a sentence the model learned to imitate — is gone
    assert not any("[Tool call:" in (m.get("content") or "") for m in second)
    assert r.content["answer"] == "720,000원입니다."


def test_two_calls_of_one_tool_in_a_turn_get_distinct_ids(monkeypatch):
    llm = _LLM([_Reply(calls=[_Call("lookup_order", order_id="A-1"), _Call("lookup_order", order_id="A-2")]),
                _Reply("끝")])
    _run(_agent(llm, monkeypatch))
    ids = [m["tool_call_id"] for m in llm.seen[1] if m["role"] == "tool"]
    assert len(ids) == 2 and len(set(ids)) == 2


def test_a_call_to_an_unknown_tool_is_answered_as_a_tool_error(monkeypatch):
    llm = _LLM([_Reply(calls=[_Call("no_such_tool")]), _Reply("그 도구는 없습니다.")])
    r, looked = _run(_agent(llm, monkeypatch))
    result = next(m for m in llm.seen[1] if m["role"] == "tool")
    assert result["name"] == "no_such_tool" and "not available" in result["content"]
    assert looked == [] and _kind(r) == "success"


# ── the history is cut by the model's input window, and never the question ────
# It used to be cut at the *output* cap (llm.max_tokens, 4000 → 3000 tokens of input) and oldest
# first — so the first thing to go was the user's request.

BIG = "x" * 6000                                             # ~1,500 tokens per tool result


def _run_big(agent, n_results_before_answer=3):
    async def lookup_order(order_id):
        return f"order {order_id}: {BIG}"
    return asyncio.run(agent.run_with_tools("주문 A-1 환불", tools=TOOLS, system_prompt="너는 환불 담당이다.",
                                            tool_executors={"lookup_order": lookup_order}, max_iterations=6))


def _script(n):
    return [_Reply(calls=[_Call("lookup_order", order_id=f"A-{i}")]) for i in range(1, n + 1)] + [_Reply("끝")]


def test_without_a_known_input_window_nothing_is_cut(monkeypatch):
    llm = _LLM(_script(3))                                   # max_tokens=4000 is the output cap, not a window
    r = _run_big(_agent(llm, monkeypatch))
    last = llm.seen[-1]
    assert any(m["role"] == "user" and m["content"] == "주문 A-1 환불" for m in last)
    assert sum(1 for m in last if m["role"] == "tool") == 3 and r.content["answer"] == "끝"


def test_with_a_known_window_old_tool_turns_go_first_and_the_question_stays(monkeypatch):
    llm = _LLM(_script(3))
    llm.num_ctx, llm.max_tokens = 5000, 1000                 # room for the question and about two results
    _run_big(_agent(llm, monkeypatch))
    last = llm.seen[-1]
    assert last[0]["role"] == "system"
    assert any(m["role"] == "user" and m["content"] == "주문 A-1 환불" for m in last)
    kept = [m for m in last if m["role"] == "tool"]
    assert 1 <= len(kept) < 3 and "A-3" in kept[-1]["content"]          # the newest result survives
    calls = [c["id"] for m in last if m.get("tool_calls") for c in m["tool_calls"]]
    assert [m["tool_call_id"] for m in kept] == calls                   # no call without its result, no result without its call


def test_the_window_can_be_set_by_hand(monkeypatch):
    monkeypatch.setenv("LOGOSAI_TOOL_LOOP_INPUT_TOKENS", "2500")
    llm = _LLM(_script(3))
    _run_big(_agent(llm, monkeypatch))
    assert sum(1 for m in llm.seen[-1] if m["role"] == "tool") == 1


# ── the loop's decisions are visible in Pulse ─────────────────────────────────

@pytest.fixture
def spans(monkeypatch):
    from logosai.utils import pulse_client
    sent = []

    async def fake_post(endpoint, data):
        if endpoint.endswith("/span"):
            sent.append(data)
    monkeypatch.setattr(pulse_client, "_post", fake_post)
    return sent


def _run_and_flush(agent, **kw):
    from logosai.utils import pulse_client

    async def go():
        async def lookup_order(order_id):
            return f"order {order_id}: 720000 KRW"
        r = await agent.run_with_tools("주문 A-1 환불", tools=TOOLS, tool_executors={"lookup_order": lookup_order}, **kw)
        await pulse_client.flush()
        return r
    return asyncio.run(go())


def test_the_check_and_the_tool_call_each_leave_a_span(monkeypatch, spans):
    llm = _LLM([_Reply("조회하겠습니다."), _Reply(calls=[_Call("lookup_order", order_id="A-1")]), _Reply("720,000원")])
    _run_and_flush(_agent(llm, monkeypatch))
    names = [s["name"] for s in spans]
    assert names == ["tool_loop.check", "tool(lookup_order)"]
    assert all(s["metadata"]["stage"] == "harness_tool" and s["status"] == "success" for s in spans)


def test_ending_without_an_answer_leaves_a_failed_span_with_the_cause(monkeypatch, spans):
    llm = _LLM([_Reply(calls=[_Call("lookup_order", order_id="A-1")])])
    _run_and_flush(_agent(llm, monkeypatch), max_iterations=2)
    last = spans[-1]
    assert last["name"] == "tool_loop.no_answer" and last["status"] == "error"
    assert last["metadata"]["cause"] == "iteration_limit" and "2 iterations" in last["output_text"]


def test_a_failed_model_call_leaves_a_failed_span(monkeypatch, spans):
    llm = _LLM([RuntimeError("503 unavailable")])
    _run_and_flush(_agent(llm, monkeypatch))
    assert [(s["name"], s["metadata"]["cause"]) for s in spans] == [("tool_loop.no_answer", "model_call_failed")]


def test_a_normal_answer_leaves_no_failure_span(monkeypatch, spans):
    llm = _LLM([_Reply(calls=[_Call("lookup_order", order_id="A-1")]), _Reply("720,000원")])
    _run_and_flush(_agent(llm, monkeypatch))
    assert [s["name"] for s in spans] == ["tool(lookup_order)"]


def test_dropping_a_call_drops_its_result_with_it():
    """A big call with a small result: removing the call alone already fits — and would leave the result orphaned."""
    from logosai.utils.context_manager import ContextManager
    msgs = [{"role": "system", "content": "s"}, {"role": "user", "content": "질문"},
            {"role": "assistant", "content": "", "tool_calls": [{"name": "write", "args": {"text": "y" * 8000}, "id": "c1"}]},
            {"role": "tool", "name": "write", "tool_call_id": "c1", "content": "ok"},
            {"role": "assistant", "content": "", "tool_calls": [{"name": "read", "args": {}, "id": "c2"}]},
            {"role": "tool", "name": "read", "tool_call_id": "c2", "content": "내용"}]
    out = ContextManager(max_tokens=500).fit_messages(msgs, max_tokens=500, reserve_for_response=0, keep_first_user=True)
    assert [m["role"] for m in out] == ["system", "user", "assistant", "tool"]
    assert out[1]["content"] == "질문" and out[3]["tool_call_id"] == "c2"
    assert ContextManager(max_tokens=500).count_messages_tokens(msgs) > 500      # control: there was something to cut
