"""A model that rejects a request parameter gets the request it accepts — once learned, every time.

Seen 2026-11-17: ``gpt-6.1-sol`` answers 400 to ``max_tokens`` ("Use 'max_completion_tokens' instead")
and ``claude-haiku-5-5`` answers 400 to ``temperature`` ("deprecated for this model"). Every path of
the client sent both, so those models failed on plain calls and on tool calls alike.

The client does not keep a list of model names. It reads the provider's own rejection, changes
that one parameter, retries once, and remembers the answer for that (provider, endpoint, model).
A 400 about anything else is passed on untouched.
"""
import ast
import types
from pathlib import Path

import pytest

from logosai.utils import llm_client as lc
from logosai.utils.llm_client import LLMClient

MAX_TOKENS_400 = ("Error code: 400 - {'error': {'message': \"Unsupported parameter: 'max_tokens' is not supported "
                  "with this model. Use 'max_completion_tokens' instead.\", 'code': 'unsupported_parameter'}}")
TEMP_VALUE_400 = ("Error code: 400 - {'error': {'message': \"Unsupported value: 'temperature' does not support 0.7 "
                  "with this model. Only the default (1) value is supported.\"}}")
TEMP_DEPRECATED_400 = "Error code: 400 - {'type': 'error', 'error': {'message': '`temperature` is deprecated for this model.'}}"
OTHER_400 = "Error code: 400 - {'error': {'message': 'Invalid schema for function lookup_order'}}"


class _Rejected(Exception):
    status_code = 400


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test")
    lc._PARAM_QUIRKS.clear()
    yield
    lc._PARAM_QUIRKS.clear()


class _OpenAI:
    """Rejects whatever ``rejects(kwargs)`` names; otherwise answers."""

    def __init__(self, rejects):
        self.calls, self._rejects = [], rejects

    async def create(self, **kw):
        self.calls.append(kw)
        message = self._rejects(kw)
        if message:
            raise _Rejected(message)
        msg = types.SimpleNamespace(content="ok", tool_calls=None)
        usage = types.SimpleNamespace(prompt_tokens=5, completion_tokens=1, total_tokens=6,
                                      dict=lambda: {"prompt_tokens": 5, "completion_tokens": 1})
        return types.SimpleNamespace(choices=[types.SimpleNamespace(message=msg, finish_reason="stop")], usage=usage)


def _openai(rejects, model="new-model"):
    c = LLMClient(provider="openai", model=model, max_tokens=300)
    fake = _OpenAI(rejects)
    c._client = types.SimpleNamespace(chat=types.SimpleNamespace(completions=fake))
    c._initialized = True
    return c, fake


class _Anthropic:
    def __init__(self, rejects):
        self.calls, self._rejects = [], rejects

    async def create(self, **kw):
        self.calls.append(kw)
        message = self._rejects(kw)
        if message:
            raise _Rejected(message)
        return types.SimpleNamespace(content=[types.SimpleNamespace(type="text", text="ok")],
                                     usage=types.SimpleNamespace(input_tokens=5, output_tokens=1), stop_reason="end_turn")


def _anthropic(rejects, model="new-claude"):
    c = LLMClient(provider="anthropic", model=model, max_tokens=300)
    fake = _Anthropic(rejects)
    c._client = types.SimpleNamespace(messages=fake)
    c._initialized = True
    return c, fake


async def _ask(c):
    return await c.invoke_messages([{"role": "user", "content": "hi"}], _max_retries=0)


TOOLS = [{"name": "lookup_order", "description": "주문 조회", "parameters": {"order_id": {"type": "string"}}}]
no_max_tokens = lambda kw: MAX_TOKENS_400 if "max_tokens" in kw else ""
no_temperature = lambda kw: TEMP_DEPRECATED_400 if "temperature" in kw else ""


# ── openai: the token cap parameter ───────────────────────────────────────────

async def test_a_model_that_accepts_max_tokens_gets_it_unchanged():
    c, fake = _openai(lambda kw: "")
    r = await _ask(c)
    assert r.content == "ok" and len(fake.calls) == 1
    assert fake.calls[0]["max_tokens"] == 300 and fake.calls[0]["temperature"] == 0.7
    assert "max_completion_tokens" not in fake.calls[0]


async def test_a_rejected_max_tokens_is_resent_as_max_completion_tokens():
    c, fake = _openai(no_max_tokens)
    r = await _ask(c)
    assert r.content == "ok" and len(fake.calls) == 2
    assert fake.calls[1]["max_completion_tokens"] == 300 and "max_tokens" not in fake.calls[1]


async def test_the_answer_is_remembered_for_that_model_and_not_for_others():
    c, _ = _openai(no_max_tokens)
    await _ask(c)
    again, fake = _openai(no_max_tokens)                 # a new client, the same model
    await _ask(again)
    assert len(fake.calls) == 1 and "max_completion_tokens" in fake.calls[0]
    other, fake_other = _openai(lambda kw: "", model="old-model")
    await _ask(other)
    assert "max_tokens" in fake_other.calls[0] and "max_completion_tokens" not in fake_other.calls[0]


async def test_the_tool_path_adapts_too():
    c, fake = _openai(no_max_tokens)
    r = await c.invoke_with_tools([{"role": "user", "content": "hi"}], tools=TOOLS)
    assert r.content == "ok" and len(fake.calls) == 2      # adapted in place, not dropped to the prompt fallback
    assert "tools" in fake.calls[1] and fake.calls[1]["max_completion_tokens"] == 300


async def test_a_rejected_temperature_value_is_dropped_on_openai():
    c, fake = _openai(lambda kw: TEMP_VALUE_400 if "temperature" in kw else "")
    await _ask(c)
    assert len(fake.calls) == 2 and "temperature" not in fake.calls[1] and fake.calls[1]["max_tokens"] == 300


async def test_both_quirks_on_one_model_are_learned_in_turn():
    c, fake = _openai(lambda kw: no_max_tokens(kw) or (TEMP_VALUE_400 if "temperature" in kw else ""))
    r = await _ask(c)
    assert r.content == "ok" and len(fake.calls) == 3
    assert "temperature" not in fake.calls[2] and "max_completion_tokens" in fake.calls[2]


TOOLS_EFFORT_400 = ("Error code: 400 - {'error': {'message': \"Function tools with reasoning_effort are not supported for "
                    "new-model in /v1/chat/completions. To use function tools, use /v1/responses or set "
                    "reasoning_effort to 'none'.\", 'param': 'reasoning_effort'}}")


def _effort(kw):
    return (kw.get("extra_body") or {}).get("reasoning_effort")


async def test_tools_rejected_with_reasoning_get_the_effort_the_provider_names():
    c, fake = _openai(lambda kw: TOOLS_EFFORT_400 if "tools" in kw and _effort(kw) != "none" else "")
    r = await c.invoke_with_tools([{"role": "user", "content": "hi"}], tools=TOOLS)
    assert r.content == "ok" and len(fake.calls) == 2 and _effort(fake.calls[1]) == "none"
    await _ask(c)                                           # a plain call on the same model is left as it was
    assert "tools" not in fake.calls[2] and _effort(fake.calls[2]) is None


NONE_REJECTED_400 = ("Error code: 400 - {'error': {'message': \"Unsupported value: 'reasoning_effort' does not support "
                     "'none' with this model. Supported values are: 'low', 'medium', 'high', and 'xhigh'.\"}}")


async def test_a_model_that_cannot_take_tools_on_this_api_is_not_asked_again():
    """gpt-6.1-sol: tools need reasoning off, and reasoning cannot be turned off. The prompt fallback
    works; what must not happen is a rejected native request before every single tool call."""
    def rejects(kw):
        if "tools" not in kw:
            return ""
        return NONE_REJECTED_400 if _effort(kw) == "none" else TOOLS_EFFORT_400
    c, fake = _openai(rejects)
    r = await c.invoke_with_tools([{"role": "user", "content": "hi"}], tools=TOOLS)
    assert r.content == "ok"                                 # answered through the prompt fallback
    asked = len([k for k in fake.calls if "tools" in k])
    assert asked == 2
    await c.invoke_with_tools([{"role": "user", "content": "hi"}], tools=TOOLS)
    assert len([k for k in fake.calls if "tools" in k]) == asked          # no further native attempt


async def test_one_failed_tool_request_for_another_reason_does_not_switch_native_tools_off():
    state = {"n": 0}

    def rejects(kw):
        if "tools" in kw:
            state["n"] += 1
            return OTHER_400 if state["n"] == 1 else ""
        return ""
    c, fake = _openai(rejects)
    await c.invoke_with_tools([{"role": "user", "content": "hi"}], tools=TOOLS)
    await c.invoke_with_tools([{"role": "user", "content": "hi"}], tools=TOOLS)
    assert len([k for k in fake.calls if "tools" in k]) == 2              # tried natively again


# ── the prompt fallback reads the call it asked for ───────────────────────────

async def test_the_fallback_parses_a_call_whose_args_are_an_object(monkeypatch):
    """The old pattern stopped at the first '}}' — the end of the args — and the call was returned as prose."""
    c = LLMClient(provider="ollama", model="some-local")
    c._initialized = True

    async def fake_invoke(messages, **kw):
        return lc.LLMResponse(content='네, 조회합니다.\n```json\n{"tool_call": {"name": "lookup_order", "args": {"order_id": "A-1", '
                                      '"opts": {"full": true}}}}\n```', provider="ollama", model="some-local")
    monkeypatch.setattr(c, "invoke_messages", fake_invoke)
    r = await c._call_with_tools_fallback([lc.LLMMessage(role="user", content="hi")], TOOLS)
    assert r.has_tool_calls and r.tool_calls[0].name == "lookup_order"
    assert r.tool_calls[0].args == {"order_id": "A-1", "opts": {"full": True}} and r.content == ""


async def test_the_fallback_leaves_an_ordinary_answer_alone(monkeypatch):
    c = LLMClient(provider="ollama", model="some-local")
    c._initialized = True

    async def fake_invoke(messages, **kw):
        return lc.LLMResponse(content='형식은 {"tool_call": ...} 입니다.', provider="ollama", model="some-local")
    monkeypatch.setattr(c, "invoke_messages", fake_invoke)
    r = await c._call_with_tools_fallback([lc.LLMMessage(role="user", content="hi")], TOOLS)
    assert not r.has_tool_calls and "형식은" in r.content


# ── anthropic: temperature ────────────────────────────────────────────────────

async def test_a_rejected_temperature_is_dropped_on_anthropic():
    c, fake = _anthropic(no_temperature)
    r = await _ask(c)
    assert r.content == "ok" and len(fake.calls) == 2
    assert "temperature" not in fake.calls[1] and fake.calls[1]["max_tokens"] == 300   # the cap stays


async def test_anthropic_tool_path_adapts_too():
    c, fake = _anthropic(no_temperature)
    r = await c.invoke_with_tools([{"role": "user", "content": "hi"}], tools=TOOLS)
    assert r.content == "ok" and len(fake.calls) == 2 and "tools" in fake.calls[1]
    assert "temperature" not in fake.calls[1]


async def test_anthropic_that_accepts_temperature_keeps_it():
    c, fake = _anthropic(lambda kw: "")
    await _ask(c)
    assert len(fake.calls) == 1 and fake.calls[0]["temperature"] == 0.7


# ── what it must not do ───────────────────────────────────────────────────────

async def test_an_unrelated_400_is_passed_on_without_a_retry():
    c, fake = _openai(lambda kw: OTHER_400)
    with pytest.raises(_Rejected):
        await _ask(c)
    assert len(fake.calls) == 1 and lc._PARAM_QUIRKS == {}


async def test_a_model_that_keeps_rejecting_does_not_loop():
    c, fake = _openai(lambda kw: MAX_TOKENS_400)            # rejects whatever is sent
    with pytest.raises(_Rejected):
        await _ask(c)
    assert len(fake.calls) == 2


async def test_a_server_error_that_mentions_the_parameter_is_not_a_rejection():
    class _Down(Exception):
        status_code = 503

    class _C(_OpenAI):
        async def create(self, **kw):
            self.calls.append(kw)
            raise _Down("503 overloaded while validating max_tokens; use max_completion_tokens")
    c, _ = _openai(lambda kw: "")
    fake = _C(lambda kw: "")
    c._client = types.SimpleNamespace(chat=types.SimpleNamespace(completions=fake))
    with pytest.raises(_Down):
        await _ask(c)
    assert len(fake.calls) == 1 and lc._PARAM_QUIRKS == {}


# ── every path uses the one helper ────────────────────────────────────────────

def test_no_call_site_sends_the_two_parameters_by_hand():
    """Six call sites sent temperature/max_tokens themselves; a fix in one leaves five. Only
    ``_sampling`` may name them for the openai-compatible and anthropic requests."""
    src = Path(lc.__file__).read_text(encoding="utf-8")
    tree = ast.parse(src)
    offenders = []
    for fn in ast.walk(tree):
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if not any(tag in fn.name for tag in ("openai", "anthropic")) or fn.name.startswith("create_"):
            continue
        for node in ast.walk(fn):
            if isinstance(node, ast.keyword) and node.arg in ("temperature", "max_tokens", "max_completion_tokens"):
                offenders.append((fn.name, node.arg))
            if isinstance(node, ast.Dict):
                offenders += [(fn.name, k.value) for k in node.keys
                              if isinstance(k, ast.Constant) and k.value in ("temperature", "max_tokens")]
    assert offenders == []
    users = {fn.name for fn in ast.walk(tree) if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef))
             and "_sampling(" in ast.unparse(fn)}
    assert {"_call_openai", "_call_openai_with_tools", "_stream_openai_compat",
            "_call_anthropic", "_call_anthropic_with_tools", "_stream_anthropic"} <= users


# ── a tool-path call is visible as an LLM span ────────────────────────────────
# Plain calls recorded an ``llm.<model>`` span; calls made with tools did not, so a tool loop's
# trace showed its tools and none of the model calls between them (seen in Pulse, 2026-11-17).

@pytest.fixture
def spans(monkeypatch):
    from logosai.utils import pulse_client
    sent = []

    async def fake_post(endpoint, data):
        if endpoint.endswith("/span"):
            sent.append(data)
    monkeypatch.setattr(pulse_client, "_post", fake_post)
    return sent


async def test_a_native_tool_call_records_one_llm_span(spans):
    from logosai.utils import pulse_client
    c, _ = _openai(lambda kw: "")
    await c.invoke_with_tools([{"role": "user", "content": "주문 조회"}], tools=TOOLS)
    await pulse_client.flush()
    assert [(s["name"], s["metadata"]["stage"], s["metadata"]["path"]) for s in spans] == [("llm.new-model", "llm", "tools")]
    assert spans[0]["metadata"]["input_tokens"] == 5 and spans[0]["input_text"] == "주문 조회"


async def test_the_prompt_fallback_is_not_recorded_twice(spans, monkeypatch):
    from logosai.utils import pulse_client
    c = LLMClient(provider="ollama", model="some-local")
    c._initialized = True

    async def fake_dispatch(messages, tools, **kw):
        r = lc.LLMResponse(content="ok", provider="ollama", model="some-local")
        r._counted_by_messages = True                        # invoke_messages already recorded this call
        return r
    monkeypatch.setattr(c, "_dispatch_with_tools", fake_dispatch)
    await c.invoke_with_tools([{"role": "user", "content": "hi"}], tools=TOOLS)
    await pulse_client.flush()
    assert spans == []
