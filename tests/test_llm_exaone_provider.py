"""EXAONE(K-EXAONE 2.5) 공급자 — OpenAI-호환 레지스트리 + 추론 강도 + 응답 공백 정리 (2026-11-13).

실측(2026-11-13, api.exaone.ai):
  - OpenAI-호환 /v1/chat/completions, 도구 호출도 된다. 모델 id = k-exaone_v2.5.
  - 추론은 끌 수 없다. 강도만 reasoning_effort(low|high|max, 기본 max) 로 조절. 추론 토큰이
    max_tokens 에 포함된다(출력 166 중 141) → 기본 한도 2000 은 빠듯하다.
  - content 앞에 "\\n\\n" 이 붙어 온다 (문서도 strip 을 권한다).

계약:
  - provider="exaone" → 키 EXAONE_API_KEY, 주소 레지스트리, 모델·max_tokens 는 레지스트리 기본값.
    명시 인자 > (설정 공급자가 exaone 일 때) 설정 모델 > 레지스트리 기본 모델.
  - reasoning_effort: 생성자 또는 호출 kwargs. 있을 때만 extra_body 에 싣는다. num_ctx 와 함께 실린다.
  - 레지스트리에 strip_content 가 있는 공급자만 응답 앞뒤 공백을 지운다. 다른 공급자는 그대로.
  - create( 를 부르는 모든 경로가 같은 도우미(_request_extra)를 쓴다 → test_llm_onprem_num_ctx 의 AST 검사.
"""
import types

import pytest


def _defaults():
    from logosai.config import llm_defaults
    return llm_defaults


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("LOGOS_PULSE_DISABLED", "1")
    monkeypatch.setenv("EXAONE_API_KEY", "sk-exaone-test")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    for k in ("LOGOSAI_LLM_PROVIDER", "LOGOSAI_LLM_MODEL", "LOGOSAI_LLM_BASE_URL", "LOGOSAI_LLM_NUM_CTX"):
        monkeypatch.delenv(k, raising=False)
    _defaults().reload_config()
    yield
    monkeypatch.undo()
    _defaults().reload_config()


class _Fake:
    def __init__(self, content="ok", chunks=None):
        self.calls, self.content, self.chunks = [], content, chunks or []

    async def create(self, **kw):
        self.calls.append(kw)
        if kw.get("stream"):
            async def gen():
                for c in self.chunks:
                    yield types.SimpleNamespace(choices=[types.SimpleNamespace(delta=types.SimpleNamespace(content=c))])
                yield types.SimpleNamespace(choices=[])          # 마지막 usage 조각 — choices 가 비어 온다
            return gen()
        msg = types.SimpleNamespace(content=self.content, tool_calls=None)
        usage = types.SimpleNamespace(prompt_tokens=10, completion_tokens=3, dict=lambda: {})
        return types.SimpleNamespace(choices=[types.SimpleNamespace(message=msg, finish_reason="stop")], usage=usage)


def _client(content="ok", chunks=None, **kw):
    from logosai.utils.llm_client import LLMClient
    c = LLMClient(**{"provider": "exaone", **kw})
    fake = _Fake(content, chunks)
    c._client = types.SimpleNamespace(chat=types.SimpleNamespace(completions=fake))
    c._initialized = True
    return c, fake


async def _ask(c, **kw):
    return await c.invoke_messages([{"role": "user", "content": "hi"}], _max_retries=0, **kw)


# ── 공급자 해석 ─────────────────────────────────────────────────────────
def test_exaone_resolves_from_registry():
    c, _ = _client()
    assert c._compat
    assert c.base_url == "https://api.exaone.ai/v1"
    assert c.api_key == "sk-exaone-test"
    assert c.model == "k-exaone_v2.5"
    assert c.max_tokens == 4096                  # 추론 토큰이 한도를 먹는다 — 2000 보다 넉넉히


def test_explicit_arguments_win():
    c, _ = _client(model="k-exaone_next", max_tokens=512, api_key="sk-explicit")
    assert (c.model, c.max_tokens, c.api_key) == ("k-exaone_next", 512, "sk-explicit")


def test_global_default_model_of_other_provider_is_not_used(monkeypatch):
    """설정 기본 공급자가 google 이면 그 모델(gemini)을 exaone 서버에 보내면 안 된다."""
    monkeypatch.setenv("LOGOSAI_LLM_PROVIDER", "google")
    monkeypatch.setenv("LOGOSAI_LLM_MODEL", "gemini-2.5-flash-lite")
    _defaults().reload_config()
    c, _ = _client()
    assert c.model == "k-exaone_v2.5"


def test_configured_model_wins_when_exaone_is_the_configured_provider(monkeypatch):
    monkeypatch.setenv("LOGOSAI_LLM_PROVIDER", "exaone")
    monkeypatch.setenv("LOGOSAI_LLM_MODEL", "k-exaone_custom")
    _defaults().reload_config()
    from logosai.utils.llm_client import LLMClient
    assert LLMClient().model == "k-exaone_custom"


def test_other_compat_providers_keep_config_model_and_2000_tokens(monkeypatch):
    """대조군 — 레지스트리 기본값이 없는 공급자는 예전 동작 그대로."""
    monkeypatch.setenv("LOGOSAI_LLM_MODEL", "llama3.1")
    _defaults().reload_config()
    from logosai.utils.llm_client import LLMClient
    c = LLMClient(provider="ollama")
    assert (c.model, c.max_tokens) == ("llama3.1", 2000)


# ── 추론 강도 ───────────────────────────────────────────────────────────
async def test_reasoning_effort_from_constructor_is_sent():
    c, fake = _client(reasoning_effort="low")
    await _ask(c)
    assert fake.calls[0]["extra_body"]["reasoning_effort"] == "low"


async def test_reasoning_effort_per_call_overrides_and_is_not_sent_when_unset():
    c, fake = _client()
    await _ask(c)
    assert "reasoning_effort" not in (fake.calls[0].get("extra_body") or {})
    await _ask(c, reasoning_effort="high")             # 대조군: 값을 주면 실린다
    assert fake.calls[1]["extra_body"]["reasoning_effort"] == "high"
    c2, fake2 = _client(reasoning_effort="low")
    await _ask(c2, reasoning_effort="max")
    assert fake2.calls[0]["extra_body"]["reasoning_effort"] == "max"


async def test_reasoning_effort_and_num_ctx_travel_together():
    c, fake = _client(reasoning_effort="low", num_ctx=32768)
    await _ask(c)
    assert fake.calls[0]["extra_body"] == {"options": {"num_ctx": 32768}, "reasoning_effort": "low"}


async def test_reasoning_effort_reaches_tool_and_stream_paths():
    c, fake = _client(reasoning_effort="low", chunks=["a"])
    await c.invoke_with_tools([{"role": "user", "content": "hi"}], tools=[{"name": "t", "parameters": {}}])
    async for _ in c.invoke_stream("hi"):
        pass
    assert [k["extra_body"]["reasoning_effort"] for k in fake.calls] == ["low", "low"]


# ── 혼잡(429) ───────────────────────────────────────────────────────────
class _Busy(Exception):
    status_code = 429


class _Flaky(_Fake):
    """앞의 n 번은 예외, 그다음은 정상."""

    def __init__(self, fails, exc=_Busy):
        super().__init__("\n\nok")
        self.fails, self.exc = fails, exc

    async def create(self, **kw):
        if self.fails:
            self.fails -= 1
            self.calls.append(kw)
            raise self.exc("service is busy, too many concurrent requests(600)")
        return await super().create(**kw)


@pytest.fixture
def waits(monkeypatch):
    rec = []

    async def fake_sleep(s):
        rec.append(s)
    import asyncio
    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    return rec


def _flaky(provider, fails, exc=_Busy, **kw):
    from logosai.utils.llm_client import LLMClient
    c = LLMClient(provider=provider, **kw)
    fake = _Flaky(fails, exc)
    c._client = types.SimpleNamespace(chat=types.SimpleNamespace(completions=fake))
    c._initialized = True
    return c, fake


async def test_exaone_waits_out_congestion(waits):
    """실측(2026-11-13): 서버 전체 동시 요청 한도 429 가 30초 넘게 이어진다. 기본 3회·최대 5초 대기로는
    7초 만에 포기했다 → 레지스트리 rate_limit_retries 만큼 길게(2·4·8·16…, 상한 30초) 기다린다."""
    c, fake = _flaky("exaone", fails=4)
    r = await c.invoke_messages([{"role": "user", "content": "hi"}])
    assert r.content == "ok" and len(fake.calls) == 5
    assert waits == [2.0, 4.0, 8.0, 16.0]


async def test_congestion_retries_are_bounded(waits):
    c, fake = _flaky("exaone", fails=99)
    with pytest.raises(_Busy):
        await c.invoke_messages([{"role": "user", "content": "hi"}])
    assert len(fake.calls) == 6 and max(waits) == 30.0          # 1 + rate_limit_retries(5)


async def test_explicit_no_retry_is_respected(waits):
    c, fake = _flaky("exaone", fails=1)
    with pytest.raises(_Busy):
        await c.invoke_messages([{"role": "user", "content": "hi"}], _max_retries=0)
    assert len(fake.calls) == 1


async def test_other_errors_and_other_providers_keep_old_retry(waits):
    """대조군 — 429 가 아닌 오류, rate_limit_retries 가 없는 공급자는 예전대로 3회."""
    class Boom(Exception):
        pass
    c, fake = _flaky("exaone", fails=99, exc=Boom)
    with pytest.raises(Boom):
        await c.invoke_messages([{"role": "user", "content": "hi"}])
    assert len(fake.calls) == 3
    c2, fake2 = _flaky("openai", fails=99, model="gpt-x")
    with pytest.raises(_Busy):
        await c2.invoke_messages([{"role": "user", "content": "hi"}])
    assert len(fake2.calls) == 3


# ── 에이전트 반복의 LLM 제한 시간 ───────────────────────────────────────
def test_exaone_has_a_long_call_timeout_and_others_keep_none():
    from logosai.utils.llm_client import LLMClient, llm_call_timeout
    c, _ = _client()
    assert c.timeout == 180 and llm_call_timeout(c) == 180
    o = LLMClient(provider="ollama")
    assert o.timeout is None and llm_call_timeout(o) == 15            # 대조군: 예전 15초 그대로
    assert llm_call_timeout(object()) == 15


class _SlowLLM:
    def __init__(self, delay, timeout):
        self.delay, self.timeout, self.max_tokens = delay, timeout, 4000

    async def invoke_with_tools(self, messages, tools):
        import asyncio
        await asyncio.sleep(self.delay)
        from logosai.utils.llm_client import LLMResponse
        return LLMResponse(content="done", provider="x", model="x")


def _agent(llm):
    from logosai.agent import LogosAIAgent
    from logosai.config import AgentConfig

    class A(LogosAIAgent):
        async def process(self, query, context=None):
            return await self.run_with_tools(query, [], {}, max_iterations=1)
    a = A(AgentConfig(name="t", agent_type="custom"))
    a._llm = llm
    return a


async def test_tool_loop_uses_the_clients_timeout():
    """실측(2026-11-13): 도구 결과를 받은 K-EXAONE 이 추론하느라 15초를 넘겨, 박힌 15초에 잘렸다."""
    slow = await _agent(_SlowLLM(delay=0.3, timeout=0.05)).process("q")
    assert slow.content["answer"] != "done"                          # 클라이언트 제한(0.05초)이 실제로 적용됐다
    ok = await _agent(_SlowLLM(delay=0.3, timeout=None)).process("q")
    assert ok.content["answer"] == "done"                            # 대조군: 제한 없으면 15초 기본값 — 통과


def test_no_hardcoded_15s_llm_timeouts_left_in_mixins():
    """같은 모양 다섯 곳(도구·ReAct·계획) — 하나만 고치면 나머지 경로가 같은 이유로 잘린다."""
    import re
    from pathlib import Path
    root = Path(__file__).resolve().parents[1] / "logosai" / "mixins"
    left = [f"{p.name}:{i}" for p in root.glob("*.py")
            for i, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1) if re.search(r"timeout\s*=\s*15\b", line)]
    assert not left, f"박힌 15초: {left}"
    users = [p.name for p in root.glob("*.py") if "llm_call_timeout(" in p.read_text(encoding="utf-8")]
    assert {"tool_use.py", "react.py", "planning.py"} <= set(users)


# ── 응답 공백 ───────────────────────────────────────────────────────────
async def test_exaone_content_is_stripped():
    c, _ = _client(content="\n\n391\n")
    assert (await _ask(c)).content == "391"


async def test_tool_path_content_is_stripped():
    c, _ = _client(content="\n\n")
    r = await c.invoke_with_tools([{"role": "user", "content": "hi"}], tools=[{"name": "t", "parameters": {}}])
    assert r.content == ""


async def test_stream_drops_leading_blank_only():
    c, _ = _client(chunks=["\n\n", "39", "1\n", "끝"])
    out = [d async for d in c.invoke_stream("hi")]
    assert "".join(out) == "391\n끝"                   # 앞 공백만 — 중간 줄바꿈은 내용이다


async def test_other_providers_keep_content_untouched():
    """대조군 — strip_content 가 없는 공급자는 공백을 그대로 둔다(코드 블록 등 의미 있는 공백)."""
    from logosai.utils.llm_client import LLMClient
    c = LLMClient(provider="openai", model="gpt-x")
    fake = _Fake("\n\n  keep")
    c._client = types.SimpleNamespace(chat=types.SimpleNamespace(completions=fake))
    c._initialized = True
    assert (await _ask(c)).content == "\n\n  keep"


async def test_daily_quota_429_is_not_waited_out(waits):
    """혼잡 429 는 기다리지만, 하루 한도 429 는 기다려도 오늘 풀리지 않는다 — 예전 짧은 재시도(3회)만."""
    class DayLimit(Exception):
        status_code = 429
    c, fake = _flaky("exaone", fails=99, exc=lambda m: DayLimit("day limit(100), called 100 times today"))
    with pytest.raises(DayLimit):
        await c.invoke_messages([{"role": "user", "content": "hi"}])
    assert len(fake.calls) == 3 and max(waits) <= 5.0
