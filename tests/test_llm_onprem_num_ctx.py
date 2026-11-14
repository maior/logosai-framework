"""온-프렘 컨텍스트 크기(num_ctx) 전달과 입력 잘림 표시 (2026-11-13).

Ollama 의 OpenAI-호환 /v1 은 컨텍스트 크기를 요청마다 받지 않으면 기본값(16k)을 쓰고,
넘는 입력의 **앞부분을 말없이 자른다** (LogosWorks 2026-10-31 실측: prompt_tokens == 16,384).
FORGE 의 계획 프롬프트는 입력 1.9만 토큰 — 그대로 Qwen 에 보내면 지시문이 잘려 나간 채 답이 온다.

계약:
  - num_ctx 출처: 생성자 인자 > env LOGOSAI_LLM_NUM_CTX > config llm.num_ctx. 없으면 보내지 않는다.
  - 온-프렘(base_url 이 있거나 OpenAI-호환 공급자)일 때만 extra_body.options.num_ctx 로 보낸다.
    클라우드 OpenAI 에는 모르는 인자를 보내지 않는다.
  - chat.completions.create 를 부르는 모든 경로가 같은 값을 싣는다 (일반·도구·스트리밍).
  - 응답의 prompt_tokens 가 num_ctx 이상이면 metadata.input_truncated=True + 경고.
    num_ctx 를 모르면 None (모름 ≠ 잘리지 않음).
"""
import ast
import types
from pathlib import Path

import pytest

_ONPREM = "http://onprem.local:8000/v1"


def _defaults():
    from logosai.config import llm_defaults
    return llm_defaults


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("LOGOS_PULSE_DISABLED", "1")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    for k in ("LOGOSAI_LLM_PROVIDER", "LOGOSAI_LLM_MODEL", "LOGOSAI_LLM_BASE_URL", "LOGOSAI_LLM_NUM_CTX"):
        monkeypatch.delenv(k, raising=False)
    _defaults().reload_config()
    yield
    monkeypatch.undo()
    _defaults().reload_config()


class _FakeCompletions:
    def __init__(self, prompt_tokens=100):
        self.calls = []
        self.prompt_tokens = prompt_tokens

    async def create(self, **kw):
        self.calls.append(kw)
        msg = types.SimpleNamespace(content="ok", tool_calls=None)
        usage = types.SimpleNamespace(prompt_tokens=self.prompt_tokens, completion_tokens=3, total_tokens=self.prompt_tokens + 3,
                                      dict=lambda: {"prompt_tokens": self.prompt_tokens, "completion_tokens": 3})
        return types.SimpleNamespace(choices=[types.SimpleNamespace(message=msg, finish_reason="stop")], usage=usage)


def _client(prompt_tokens=100, **kw):
    from logosai.utils.llm_client import LLMClient
    c = LLMClient(**{"provider": "openai", "model": "qwen3.8:27b", **kw})
    fake = _FakeCompletions(prompt_tokens)
    c._client = types.SimpleNamespace(chat=types.SimpleNamespace(completions=fake))
    c._initialized = True
    return c, fake


async def _ask(c):
    return await c.invoke_messages([{"role": "user", "content": "hi"}], _max_retries=0)


async def test_env_num_ctx_is_sent_to_onprem_endpoint(monkeypatch):
    monkeypatch.setenv("LOGOSAI_LLM_NUM_CTX", "32768")
    _defaults().reload_config()
    c, fake = _client(base_url=_ONPREM)
    await _ask(c)
    assert fake.calls[0]["extra_body"] == {"options": {"num_ctx": 32768}}


async def test_no_num_ctx_configured_sends_nothing_extra():
    c, fake = _client(base_url=_ONPREM)
    await _ask(c)
    assert "extra_body" not in fake.calls[0]
    # 대조군: 같은 클라이언트 구성에 값만 주면 실린다 — 위 부정 단언이 실제로 잴 것이 있다
    c2, fake2 = _client(base_url=_ONPREM, num_ctx=8192)
    await _ask(c2)
    assert fake2.calls[0]["extra_body"] == {"options": {"num_ctx": 8192}}


async def test_constructor_overrides_env(monkeypatch):
    monkeypatch.setenv("LOGOSAI_LLM_NUM_CTX", "16384")
    _defaults().reload_config()
    c, fake = _client(base_url=_ONPREM, num_ctx=65536)
    await _ask(c)
    assert fake.calls[0]["extra_body"]["options"]["num_ctx"] == 65536


async def test_cloud_openai_never_gets_ollama_options(monkeypatch):
    monkeypatch.setenv("LOGOSAI_LLM_NUM_CTX", "32768")
    _defaults().reload_config()
    c, fake = _client()                       # base_url 없음 = 클라우드 OpenAI
    assert c.base_url is None
    await _ask(c)
    assert "extra_body" not in fake.calls[0]


async def test_compat_provider_gets_num_ctx(monkeypatch):
    monkeypatch.setenv("LOGOSAI_LLM_NUM_CTX", "32768")
    _defaults().reload_config()
    c, fake = _client(provider="ollama")
    assert c._compat
    await _ask(c)
    assert fake.calls[0]["extra_body"] == {"options": {"num_ctx": 32768}}


async def test_tool_call_path_sends_num_ctx_too():
    c, fake = _client(base_url=_ONPREM, num_ctx=32768)
    await c.invoke_with_tools([{"role": "user", "content": "hi"}], tools=[{"name": "t", "parameters": {}}])
    assert fake.calls[0]["extra_body"] == {"options": {"num_ctx": 32768}}


def test_every_completions_call_carries_the_extra():
    """경로마다 손으로 붙이면 새 경로가 빠진다 — create( 를 부르는 모든 호출이 같은 도우미를 쓴다."""
    src = Path(__file__).resolve().parents[1] / "logosai" / "utils" / "llm_client.py"
    tree = ast.parse(src.read_text(encoding="utf-8"))
    calls = [n for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
             and n.func.attr == "create" and "completions" in ast.unparse(n.func)]
    assert len(calls) >= 3, "일반·도구·스트리밍 경로를 찾지 못했다 — 검사가 아무것도 재지 않는다"
    # 도우미는 _request_extra (num_ctx + reasoning_effort, 2026-11-13 EXAONE) — 그 안에서 _onprem_extra 를 부른다
    missing = [n.lineno for n in calls
               if not any(k.arg is None and "_request_extra" in ast.unparse(k.value) for k in n.keywords)]
    assert not missing, f"요청 추가값(num_ctx·reasoning_effort)을 싣지 않는 create 호출: {missing}"
    helper = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == "_request_extra")
    assert "_onprem_extra" in ast.unparse(helper), "_request_extra 가 num_ctx 를 빠뜨린다"


async def test_prompt_at_context_cap_is_marked_truncated():
    from loguru import logger
    seen = []
    sink = logger.add(lambda m: seen.append(str(m)), level="WARNING")   # logosai 는 loguru 로 남긴다
    try:
        c, _ = _client(base_url=_ONPREM, num_ctx=16384, prompt_tokens=16384)
        r = await _ask(c)
    finally:
        logger.remove(sink)
    assert r.metadata["input_truncated"] is True
    assert any("num_ctx=16384" in m for m in seen)


async def test_prompt_below_cap_is_not_truncated():
    c, _ = _client(base_url=_ONPREM, num_ctx=16384, prompt_tokens=9000)
    r = await _ask(c)
    assert r.metadata["input_truncated"] is False


async def test_unknown_cap_is_unknown_not_false():
    c, _ = _client(base_url=_ONPREM, prompt_tokens=16384)
    r = await _ask(c)
    assert r.metadata["input_truncated"] is None
