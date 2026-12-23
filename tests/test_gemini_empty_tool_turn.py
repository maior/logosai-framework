"""
Gemini sometimes answers a tool turn with nothing: finish_reason STOP, ``content.parts`` None.

Measured 2026-12-09 with gemini-2.5-flash-lite: 1 of 6 runs, on the call that follows a tool result.
The client iterated over ``parts`` and the whole run ended with
``'NoneType' object is not iterable``.

Contract:
1. An empty turn is asked again once; a real answer on the second try is returned.
2. Two empty turns in a row raise an error that says the model returned nothing — the tool loop
   reports that as a failed model call. An empty string is never passed on as the answer.
3. A turn that has an answer is not asked twice.
"""
from types import SimpleNamespace as NS

import pytest

from logosai.utils.llm_client import LLMClient, LLMMessage

TOOLS = [{"name": "lookup", "description": "look something up",
          "parameters": {"q": {"type": "string", "description": "query"}}}]


def _turn(parts):
    return NS(candidates=[NS(content=NS(parts=parts), finish_reason="STOP")], text=None)


def _text(s):
    return _turn([NS(function_call=None, text=s)])


def _client(turns):
    llm = LLMClient(provider="google", model="gemini-test")
    calls = []

    def generate_content(**kwargs):
        calls.append(kwargs)
        return turns[min(len(calls), len(turns)) - 1]

    llm._client = NS(models=NS(generate_content=generate_content))
    return llm, calls


async def test_an_empty_turn_is_asked_again_and_the_answer_is_returned():
    llm, calls = _client([_turn(None), _text("답입니다")])
    out = await llm._call_google_with_tools([LLMMessage(role="user", content="질문")], TOOLS)
    assert out.content == "답입니다"
    assert len(calls) == 2


async def test_two_empty_turns_raise_instead_of_returning_an_empty_answer():
    llm, calls = _client([_turn(None), NS(candidates=[NS(content=None, finish_reason="STOP")], text=None)])
    with pytest.raises(RuntimeError, match="empty response"):
        await llm._call_google_with_tools([LLMMessage(role="user", content="질문")], TOOLS)
    assert len(calls) == 2


async def test_a_turn_with_an_answer_is_not_asked_twice():
    llm, calls = _client([_text("바로 답")])
    out = await llm._call_google_with_tools([LLMMessage(role="user", content="질문")], TOOLS)
    assert out.content == "바로 답" and len(calls) == 1


async def test_a_function_call_turn_is_returned_as_a_tool_call():
    call = NS(function_call=NS(name="lookup", args={"q": "x"}), text=None)
    llm, calls = _client([_turn([call])])
    out = await llm._call_google_with_tools([LLMMessage(role="user", content="질문")], TOOLS)
    assert [(c.name, c.args) for c in out.tool_calls] == [("lookup", {"q": "x"})] and len(calls) == 1
