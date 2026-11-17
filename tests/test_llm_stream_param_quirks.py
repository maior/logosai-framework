"""The streaming paths adapt to a rejected request parameter too — and never send the same text twice.

The plain and tool paths were tested when the adaptation was written (2026-11-17); the two streaming
paths used the same helper but had no test of their own. The stream adds one rule the others do not
need: once any text has been yielded, an error is raised rather than retried — a restart would send
the beginning of the answer again.
"""
import types

import pytest

from logosai.utils import llm_client as lc
from logosai.utils.llm_client import LLMClient

TEMP_VALUE_400 = ("Error code: 400 - {'error': {'message': \"Unsupported value: 'temperature' does not support 0.7 "
                  "with this model. Only the default (1) value is supported.\"}}")
TEMP_DEPRECATED_400 = "Error code: 400 - {'type': 'error', 'error': {'message': '`temperature` is deprecated for this model.'}}"
OTHER_400 = "Error code: 400 - {'error': {'message': 'Invalid request: messages too long'}}"


class _Rejected(Exception):
    status_code = 400


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test")
    lc._PARAM_QUIRKS.clear()
    yield
    lc._PARAM_QUIRKS.clear()


async def _collect(c):
    return [chunk async for chunk in c.invoke_stream("hi")]


# ── openai-compatible ─────────────────────────────────────────────────────────

class _OpenAIStream:
    def __init__(self, rejects, pieces=("안녕", "하세요")):
        self.calls, self._rejects, self._pieces = [], rejects, pieces

    async def create(self, **kw):
        self.calls.append(kw)
        message = self._rejects(kw)
        if message:
            raise _Rejected(message)

        async def chunks():
            for p in self._pieces:
                yield types.SimpleNamespace(choices=[types.SimpleNamespace(delta=types.SimpleNamespace(content=p))])
        return chunks()


def _openai(rejects):
    c = LLMClient(provider="openai", model="new-model", max_tokens=300)
    fake = _OpenAIStream(rejects)
    c._client = types.SimpleNamespace(chat=types.SimpleNamespace(completions=fake))
    c._initialized = True
    return c, fake


@pytest.mark.asyncio
async def test_an_openai_stream_drops_a_rejected_temperature_and_streams():
    c, fake = _openai(lambda kw: TEMP_VALUE_400 if "temperature" in kw else "")
    assert await _collect(c) == ["안녕", "하세요"]
    assert len(fake.calls) == 2 and "temperature" in fake.calls[0] and "temperature" not in fake.calls[1]
    assert fake.calls[1]["stream"] is True


@pytest.mark.asyncio
async def test_an_openai_stream_that_is_accepted_is_sent_once_with_temperature():
    c, fake = _openai(lambda kw: "")
    assert await _collect(c) == ["안녕", "하세요"]
    assert len(fake.calls) == 1 and "temperature" in fake.calls[0]


@pytest.mark.asyncio
async def test_what_the_stream_learned_is_used_by_the_plain_call():
    c, fake = _openai(lambda kw: TEMP_VALUE_400 if "temperature" in kw else "")
    await _collect(c)
    assert lc._PARAM_QUIRKS[c._quirk_key()] == {"no_temperature": True}
    assert "temperature" not in c._sampling()


@pytest.mark.asyncio
async def test_an_unrelated_400_ends_the_openai_stream_without_a_retry():
    c, fake = _openai(lambda kw: OTHER_400)
    with pytest.raises(_Rejected):
        await _collect(c)
    assert len(fake.calls) == 1


# ── anthropic ─────────────────────────────────────────────────────────────────

class _AnthropicStream:
    """``messages.stream(**kw)`` → async context manager with ``.text_stream``.
    ``fail_after`` raises the given error after that many pieces have been yielded."""

    def __init__(self, rejects, pieces=("안녕", "하세요"), fail_after=None, fail_with=None):
        self.calls, self._rejects, self._pieces = [], rejects, pieces
        self._fail_after, self._fail_with = fail_after, fail_with

    def stream(self, **kw):
        self.calls.append(kw)
        outer = self

        class _Ctx:
            async def __aenter__(self):
                message = outer._rejects(kw)
                if message:
                    raise _Rejected(message)

                async def texts():
                    for i, p in enumerate(outer._pieces):
                        if outer._fail_after is not None and i == outer._fail_after:
                            raise _Rejected(outer._fail_with)
                        yield p
                return types.SimpleNamespace(text_stream=texts())

            async def __aexit__(self, *exc):
                return False
        return _Ctx()


def _anthropic(rejects, **kw):
    c = LLMClient(provider="anthropic", model="new-claude", max_tokens=300)
    fake = _AnthropicStream(rejects, **kw)
    c._client = types.SimpleNamespace(messages=fake)
    c._initialized = True
    return c, fake


@pytest.mark.asyncio
async def test_an_anthropic_stream_drops_a_rejected_temperature_and_streams():
    c, fake = _anthropic(lambda kw: TEMP_DEPRECATED_400 if "temperature" in kw else "")
    assert await _collect(c) == ["안녕", "하세요"]
    assert len(fake.calls) == 2 and "temperature" in fake.calls[0] and "temperature" not in fake.calls[1]
    assert fake.calls[1]["max_tokens"] == 300


@pytest.mark.asyncio
async def test_an_anthropic_stream_that_is_accepted_is_sent_once():
    c, fake = _anthropic(lambda kw: "")
    assert await _collect(c) == ["안녕", "하세요"]
    assert len(fake.calls) == 1 and "temperature" in fake.calls[0]


@pytest.mark.asyncio
async def test_text_already_sent_is_never_sent_again():
    # the rejection arrives after the first piece: learnable, but a restart would repeat "안녕"
    c, fake = _anthropic(lambda kw: "", fail_after=1, fail_with=TEMP_DEPRECATED_400)
    got = []
    with pytest.raises(_Rejected):
        async for chunk in c.invoke_stream("hi"):
            got.append(chunk)
    assert got == ["안녕"] and len(fake.calls) == 1


@pytest.mark.asyncio
async def test_an_unrelated_400_ends_the_anthropic_stream_without_a_retry():
    c, fake = _anthropic(lambda kw: OTHER_400)
    with pytest.raises(_Rejected):
        await _collect(c)
    assert len(fake.calls) == 1


@pytest.mark.asyncio
async def test_an_anthropic_stream_that_keeps_rejecting_stops():
    c, fake = _anthropic(lambda kw: TEMP_DEPRECATED_400)          # rejects even without temperature
    with pytest.raises(_Rejected):
        await _collect(c)
    assert len(fake.calls) == 2                                    # once, then once more after learning
