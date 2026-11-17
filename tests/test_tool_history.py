"""Past tool calls go back to the model as tool calls, not as prose.

The loop used to replay a call as an assistant sentence, ``[Tool call: lookup_order({...})]``, and
the result as a user sentence. A real model then wrote its next call the same way — as text — and
the loop took that text for the final answer (3–4 of 6 runs, 2026-11-17). Each provider has its own
structure for a call and its result; the history is rendered into that structure, and into plain
text only where the pairing was lost (context pruning can drop the call and keep the result).
"""
import json

from logosai.utils.llm_client import (
    LLMMessage,
    tool_history_anthropic,
    tool_history_google,
    tool_history_openai,
    tool_history_text,
)


def _history():
    return [
        LLMMessage(role="system", content="너는 환불 담당이다."),
        LLMMessage(role="user", content="주문 A-1 환불"),
        LLMMessage(role="assistant", content="", tool_calls=[
            {"name": "lookup_order", "args": {"order_id": "A-1"}, "id": "c1"},
            {"name": "playbook_view", "args": {"name": "refund"}, "id": "c2"}]),
        LLMMessage(role="tool", name="lookup_order", tool_call_id="c1", content="order A-1: 720000 KRW"),
        LLMMessage(role="tool", name="playbook_view", tool_call_id="c2", content="1. 금액 확인"),
    ]


def _orphan():
    # the call was pruned away; only its result is left
    return [LLMMessage(role="user", content="주문 A-1 환불"),
            LLMMessage(role="tool", name="lookup_order", tool_call_id="c1", content="order A-1: 720000 KRW")]


# ── google ────────────────────────────────────────────────────────────────────

def test_google_gets_function_call_and_function_response_parts():
    system, contents = tool_history_google(_history())
    assert system == "너는 환불 담당이다."
    assert [c.role for c in contents] == ["user", "model", "user"]
    calls = [p.function_call for p in contents[1].parts if p.function_call]
    assert [(c.name, dict(c.args)) for c in calls] == [("lookup_order", {"order_id": "A-1"}),
                                                       ("playbook_view", {"name": "refund"})]
    answers = [p.function_response for p in contents[2].parts if p.function_response]
    assert [a.name for a in answers] == ["lookup_order", "playbook_view"]       # both results in one turn
    assert "720000" in json.dumps(dict(answers[0].response), ensure_ascii=False)
    assert not any(p.text and "Tool call" in p.text for c in contents for p in c.parts)


def test_google_reuses_the_models_own_turn_when_it_was_kept():
    from google.genai import types
    kept = types.Content(role="model", parts=[types.Part(
        function_call=types.FunctionCall(name="lookup_order", args={"order_id": "A-1"}), thought_signature=b"sig")])
    msgs = [LLMMessage(role="user", content="q"),
            LLMMessage(role="assistant", content="", raw=kept,
                       tool_calls=[{"name": "lookup_order", "args": {"order_id": "A-1"}, "id": "c1"}]),
            LLMMessage(role="tool", name="lookup_order", tool_call_id="c1", content="ok")]
    _, contents = tool_history_google(msgs)
    assert contents[1] is kept                                   # the signature travels back untouched


def test_google_orphan_result_becomes_text():
    _, contents = tool_history_google(_orphan())
    assert all(p.function_response is None for c in contents for p in c.parts)
    assert "720000" in contents[-1].parts[0].text and "lookup_order" in contents[-1].parts[0].text


# ── openai ────────────────────────────────────────────────────────────────────

def test_openai_gets_tool_calls_and_tool_messages():
    out = tool_history_openai(_history())
    assert [m["role"] for m in out] == ["system", "user", "assistant", "tool", "tool"]
    calls = out[2]["tool_calls"]
    assert [c["id"] for c in calls] == ["c1", "c2"] and calls[0]["type"] == "function"
    assert json.loads(calls[0]["function"]["arguments"]) == {"order_id": "A-1"}
    assert out[3] == {"role": "tool", "tool_call_id": "c1", "content": "order A-1: 720000 KRW"}


def test_openai_orphan_result_becomes_a_user_message():
    out = tool_history_openai(_orphan())
    assert [m["role"] for m in out] == ["user", "user"] and "720000" in out[1]["content"]


def test_openai_a_call_without_its_result_is_not_sent_as_a_call():
    msgs = _history()[:3]                                        # results missing
    out = tool_history_openai(msgs)
    assert not any("tool_calls" in m for m in out)               # an unanswered call is a 400 at the provider


def test_a_turn_with_one_of_two_results_missing_is_sent_as_text_altogether():
    msgs = _history()[:4]                                        # c1 answered, c2 not
    out = tool_history_openai(msgs)
    assert not any("tool_calls" in m or m["role"] == "tool" for m in out)
    assert "720000" in out[-1]["content"] and out[-1]["role"] == "user"   # the result that did arrive is kept
    _, anth = tool_history_anthropic(msgs)
    assert all(isinstance(m["content"], str) for m in anth)


# ── anthropic ─────────────────────────────────────────────────────────────────

def test_anthropic_gets_tool_use_and_tool_result_blocks():
    system, out = tool_history_anthropic(_history())
    assert system == "너는 환불 담당이다."
    assert [m["role"] for m in out] == ["user", "assistant", "user"]
    uses = [b for b in out[1]["content"] if b["type"] == "tool_use"]
    assert [(b["id"], b["name"], b["input"]) for b in uses] == [("c1", "lookup_order", {"order_id": "A-1"}),
                                                                ("c2", "playbook_view", {"name": "refund"})]
    results = out[2]["content"]
    assert [(b["type"], b["tool_use_id"]) for b in results] == [("tool_result", "c1"), ("tool_result", "c2")]


def test_anthropic_orphan_result_becomes_text():
    _, out = tool_history_anthropic(_orphan())
    assert all(isinstance(m["content"], str) for m in out) and "720000" in out[-1]["content"]


# ── prompt fallback ───────────────────────────────────────────────────────────

def test_text_fallback_replays_a_call_in_the_format_the_prompt_asks_for():
    out = tool_history_text(_history())
    assert [m.role for m in out] == ["system", "user", "assistant", "user", "user"]
    assert json.loads(out[2].content.splitlines()[0]) == {"tool_call": {"name": "lookup_order", "args": {"order_id": "A-1"}}}
    assert out[3].content.startswith("[Tool result: lookup_order]") and "720000" in out[3].content
    assert not any(m.tool_calls or m.role == "tool" for m in out)     # nothing a plain chat call cannot carry


def test_plain_history_passes_through_unchanged():
    msgs = [LLMMessage(role="system", content="s"), LLMMessage(role="user", content="u"),
            LLMMessage(role="assistant", content="a")]
    assert tool_history_openai(msgs) == [{"role": "system", "content": "s"}, {"role": "user", "content": "u"},
                                         {"role": "assistant", "content": "a"}]
    assert [(m.role, m.content) for m in tool_history_text(msgs)] == [("system", "s"), ("user", "u"), ("assistant", "a")]
