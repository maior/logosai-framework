"""A model that cannot take tools on chat.completions is asked through the Responses API before the
prompt fallback.

Measured 2026-11-18: ``gpt-6.1-sol`` rejects function tools on ``/v1/chat/completions`` (tools need
reasoning off, and reasoning cannot be turned off), but on ``/v1/responses`` it returns a native
``function_call`` and accepts the ``function_call_output`` on the next turn. Until now such a model
went straight to the prompt fallback, where a call is text the client has to parse.

Only the official OpenAI provider is tried this way — a compatible server may have no such endpoint.
If the Responses request fails too, that is remembered and the prompt fallback is used as before.
"""
import json
import types

import pytest

from logosai.utils import llm_client as lc
from logosai.utils.llm_client import LLMClient, LLMMessage, tool_history_responses

TOOLS = [{"name": "lookup_order", "description": "주문 조회", "parameters": {"order_id": {"type": "string"}}}]
TOOLS_EFFORT_400 = ("Error code: 400 - {'error': {'message': \"Function tools with reasoning_effort are not supported "
                    "for this model in /v1/chat/completions. To use function tools, set reasoning_effort to 'none'.\"}}")
NONE_REJECTED_400 = ("Error code: 400 - {'error': {'message': \"Unsupported value: 'reasoning_effort' does not support "
                     "'none' with this model.\"}}")


class _Rejected(Exception):
    status_code = 400


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    lc._PARAM_QUIRKS.clear()
    yield
    lc._PARAM_QUIRKS.clear()


class _Chat:
    """chat.completions that refuses tools the way gpt-6.1-sol does, and answers plain requests."""

    def __init__(self, refuse_tools=True):
        self.calls, self.refuse_tools = [], refuse_tools

    async def create(self, **kw):
        self.calls.append(kw)
        if "tools" in kw and self.refuse_tools:
            effort = (kw.get("extra_body") or {}).get("reasoning_effort")
            raise _Rejected(NONE_REJECTED_400 if effort == "none" else TOOLS_EFFORT_400)
        msg = types.SimpleNamespace(content='{"tool_call": {"name": "lookup_order", "args": {"order_id": "FB"}}}',
                                    tool_calls=None)
        usage = types.SimpleNamespace(prompt_tokens=5, completion_tokens=1, total_tokens=6,
                                      dict=lambda: {"prompt_tokens": 5, "completion_tokens": 1})
        return types.SimpleNamespace(choices=[types.SimpleNamespace(message=msg, finish_reason="stop")], usage=usage)


class _Responses:
    def __init__(self, output=None, fail=None):
        self.calls, self._output, self._fail = [], output, fail

    async def create(self, **kw):
        self.calls.append(kw)
        if self._fail:
            raise self._fail
        output = self._output if self._output is not None else [types.SimpleNamespace(
            type="function_call", name="lookup_order", arguments='{"order_id": "A-1001"}', call_id="call_1")]
        text = "".join(getattr(o, "text", "") for o in output if o.type == "message")
        return types.SimpleNamespace(output=output, output_text=text, status="completed",
                                     usage=types.SimpleNamespace(input_tokens=57, output_tokens=22))


def _client(provider="openai", responses=True, refuse_tools=True, **rkw):
    c = LLMClient(provider=provider, model="sol-like", max_tokens=300,
                  **({"base_url": "http://compat.invalid/v1", "api_key": "k"} if provider != "openai" else {}))
    chat, resp = _Chat(refuse_tools), _Responses(**rkw)
    c._client = types.SimpleNamespace(chat=types.SimpleNamespace(completions=chat),
                                      **({"responses": resp} if responses else {}))
    c._initialized = True
    return c, chat, resp


async def _tools(c, messages=None):
    return await c.invoke_with_tools(messages or [{"role": "user", "content": "주문 A-1001 조회"}], tools=TOOLS)


# ── history in the Responses shape ────────────────────────────────────────────

def test_a_paired_call_and_result_become_function_call_items():
    items = tool_history_responses([
        LLMMessage(role="system", content="규칙"),
        LLMMessage(role="user", content="주문 A-1001 조회"),
        LLMMessage(role="assistant", content="", tool_calls=[{"name": "lookup_order", "args": {"order_id": "A-1001"}, "id": "call_1"}]),
        LLMMessage(role="tool", name="lookup_order", tool_call_id="call_1", content='{"status": "배송 중"}'),
    ])
    assert items[0] == {"role": "system", "content": "규칙"} and items[1] == {"role": "user", "content": "주문 A-1001 조회"}
    assert items[2] == {"type": "function_call", "call_id": "call_1", "name": "lookup_order",
                        "arguments": json.dumps({"order_id": "A-1001"}, ensure_ascii=False)}
    assert items[3] == {"type": "function_call_output", "call_id": "call_1", "output": '{"status": "배송 중"}'}


def test_a_call_without_its_result_is_sent_as_text_not_as_a_dangling_item():
    items = tool_history_responses([
        LLMMessage(role="user", content="조회"),
        LLMMessage(role="assistant", content="", tool_calls=[{"name": "lookup_order", "args": {}, "id": "call_9"}]),
    ])
    assert all("type" not in i for i in items) and items[1]["role"] == "assistant" and "lookup_order" in items[1]["content"]


# ── dispatch ──────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_tools_refused_on_chat_are_answered_natively_through_responses():
    c, chat, resp = _client()
    r = await _tools(c)
    assert [(t.name, t.args, t.id) for t in r.tool_calls] == [("lookup_order", {"order_id": "A-1001"}, "call_1")]
    [req] = resp.calls
    assert req["model"] == "sol-like" and req["max_output_tokens"] == 300
    assert req["tools"] == [{"type": "function", "name": "lookup_order", "description": "주문 조회",
                             "parameters": {"type": "object", "properties": {"order_id": {"type": "string"}}}}]
    assert req["input"] == [{"role": "user", "content": "주문 A-1001 조회"}]
    assert "temperature" not in req and "max_tokens" not in req


@pytest.mark.asyncio
async def test_once_learned_chat_is_not_asked_for_tools_again():
    c, chat, resp = _client()
    await _tools(c)
    asked = len([k for k in chat.calls if "tools" in k])
    await _tools(c)
    assert len([k for k in chat.calls if "tools" in k]) == asked and len(resp.calls) == 2
    assert len(chat.calls) == asked                                # and no prompt-fallback request either


@pytest.mark.asyncio
async def test_the_second_turn_sends_the_call_and_its_result_back():
    c, chat, resp = _client()
    first = await _tools(c)
    call = first.tool_calls[0]
    resp._output = [types.SimpleNamespace(type="message", text="배송 중입니다")]
    second = await _tools(c, [
        {"role": "user", "content": "주문 A-1001 조회"},
        {"role": "assistant", "content": "", "tool_calls": [{"name": call.name, "args": call.args, "id": call.id}]},
        {"role": "tool", "name": call.name, "tool_call_id": call.id, "content": "배송 중"},
    ])
    assert second.content == "배송 중입니다" and not second.tool_calls
    kinds = [i.get("type", i.get("role")) for i in resp.calls[-1]["input"]]
    assert kinds == ["user", "function_call", "function_call_output"]


@pytest.mark.asyncio
async def test_token_usage_is_read_from_the_responses_shape():
    c, chat, resp = _client()
    r = await _tools(c)
    assert c._extract_token_usage(r) == {"input": 57, "output": 22}


@pytest.mark.asyncio
async def test_a_responses_failure_falls_back_to_the_prompt_and_is_not_retried():
    c, chat, resp = _client(fail=_Rejected("Error code: 400 - {'error': {'message': 'model not available on this endpoint'}}"))
    r = await _tools(c)
    assert [(t.name, t.args) for t in r.tool_calls] == [("lookup_order", {"order_id": "FB"})]   # parsed from the fallback text
    await _tools(c)
    assert len(resp.calls) == 1                                    # asked once, remembered


@pytest.mark.asyncio
async def test_a_compatible_server_is_never_sent_to_responses():
    c, chat, resp = _client(provider="deepseek")
    r = await _tools(c)
    assert resp.calls == [] and r.tool_calls[0].args == {"order_id": "FB"}
    c2, chat2, resp2 = _client(provider="openai")                  # control: the official provider is
    await _tools(c2)
    assert len(resp2.calls) == 1


@pytest.mark.asyncio
async def test_a_model_that_takes_tools_on_chat_never_touches_responses():
    c, chat, resp = _client(refuse_tools=False)
    await _tools(c)
    assert resp.calls == [] and len([k for k in chat.calls if "tools" in k]) == 1
