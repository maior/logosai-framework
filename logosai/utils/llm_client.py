"""
통합 LLM 클라이언트 모듈

다양한 LLM 프로바이더(OpenAI, Google, Anthropic 등)를 통일된 인터페이스로 호출할 수 있게 해주는 모듈입니다.
에이전트들이 쉽게 LLM을 사용할 수 있도록 간편한 API를 제공합니다.

사용 예시:
    # 기본 사용법
    llm_client = LLMClient(provider="openai", model="gpt-4", temperature=0.7)
    response = await llm_client.invoke("안녕하세요")
    
    # Google Gemini 사용
    llm_client = LLMClient(provider="google", model="gemini-pro", temperature=0.5)
    response = await llm_client.invoke("Hello, world!")
    
    # 메시지 기반 호출
    messages = [
        {"role": "system", "content": "You are a helpful assistant."},
        {"role": "user", "content": "What is the weather like?"}
    ]
    response = await llm_client.invoke_messages(messages)
"""

import os
import asyncio
from typing import Dict, Any, List, Optional, Union, Tuple
from enum import Enum
from dataclasses import dataclass
import json

try:
    from loguru import logger
except ImportError:
    import logging
    logger = logging.getLogger(__name__)

def _get_default_model(provider=None):
    from ..config.llm_defaults import get_default_model
    return get_default_model(provider)


def _get_configured_model():
    """config/env 에 직접 적은 모델. 없으면 None."""
    from ..config import llm_defaults
    return llm_defaults._load_config().get("model")


def _get_default_provider():
    try:
        from ..config.llm_defaults import get_default_provider
        return get_default_provider()
    except Exception:
        return "google"


def _get_base_url():
    """온-프렘 OpenAI-호환 endpoint base_url (config/env). 없으면 None."""
    try:
        from ..config.llm_defaults import get_base_url
        return get_base_url()
    except Exception:
        return None


# 프로바이더별 라이브러리 임포트 (선택적)
_PROVIDERS_AVAILABLE = {}

# OpenAI — native SDK 만 필요 (langchain 미사용, 2026-07-07 전면 native 화)
try:
    from openai import AsyncOpenAI
    _PROVIDERS_AVAILABLE["openai"] = True
except ImportError:
    _PROVIDERS_AVAILABLE["openai"] = False

# Google
try:
    from google import genai
    from google.genai import types
    _PROVIDERS_AVAILABLE["google"] = True
except ImportError:
    _PROVIDERS_AVAILABLE["google"] = False

# Anthropic — native SDK 만 필요
try:
    from anthropic import AsyncAnthropic
    _PROVIDERS_AVAILABLE["anthropic"] = True
except ImportError:
    _PROVIDERS_AVAILABLE["anthropic"] = False

# Ollama (로컬 LLM) — OpenAI-호환 /v1 endpoint 를 openai SDK 로 호출
# (LangChain 커뮤니티 패키지 불필요 — 온-프렘 base_url 설계와 동일 메커니즘)
_PROVIDERS_AVAILABLE["ollama"] = _PROVIDERS_AVAILABLE["openai"]

# ── OpenAI-호환 프로바이더 레지스트리 (2026-07-07 진화) ─────────────────
# 업계 표준이 된 OpenAI-호환 API 를 지렛대로 프로바이더 폭을 흡수한다.
# 항목: base_url + api_key_env (키 불요 로컬 서버는 api_key_env=None).
# config(~/.logosai/config.json llm.providers.<name>)로 코드 수정 없이 확장.
_COMPAT_PROVIDERS: Dict[str, Dict[str, Any]] = {
    "ollama":     {"base_url": "http://localhost:11434/v1", "api_key_env": None},
    "groq":       {"base_url": "https://api.groq.com/openai/v1", "api_key_env": "GROQ_API_KEY"},
    "deepseek":   {"base_url": "https://api.deepseek.com/v1", "api_key_env": "DEEPSEEK_API_KEY"},
    "together":   {"base_url": "https://api.together.xyz/v1", "api_key_env": "TOGETHER_API_KEY"},
    "fireworks":  {"base_url": "https://api.fireworks.ai/inference/v1", "api_key_env": "FIREWORKS_API_KEY"},
    "openrouter": {"base_url": "https://openrouter.ai/api/v1", "api_key_env": "OPENROUTER_API_KEY"},
    "mistral":    {"base_url": "https://api.mistral.ai/v1", "api_key_env": "MISTRAL_API_KEY"},
    "xai":        {"base_url": "https://api.x.ai/v1", "api_key_env": "XAI_API_KEY"},
    "perplexity": {"base_url": "https://api.perplexity.ai", "api_key_env": "PERPLEXITY_API_KEY"},
    # LG AI Research K-EXAONE (2026-11-13 실측). 추론을 끌 수 없고 추론 토큰이 max_tokens 에 포함된다
    # (출력 166 중 141) → 기본 한도를 넉넉히. content 앞에 "\n\n" 이 붙어 온다 → strip.
    # 선택 키: default_model · default_max_tokens · strip_content (없으면 예전 동작 그대로).
    "exaone":     {"base_url": "https://api.exaone.ai/v1", "api_key_env": "EXAONE_API_KEY",
                   "default_model": "k-exaone_v2.5", "default_max_tokens": 4096, "strip_content": True,
                   # 서버 전체 동시 요청 한도 429 가 30초 넘게 이어진다(실측) — 혼잡만 길게 기다린다.
                   "rate_limit_retries": 5,
                   # 추론 + 혼잡 대기 — 에이전트 반복(도구·ReAct·계획)의 LLM 1회 제한(기본 15초)으로는 잘린다(실측).
                   "default_timeout": 180},
}


def _get_extra_providers() -> Dict[str, Dict[str, Any]]:
    """config(llm.providers) 로 정의된 사용자 확장 프로바이더 (없으면 {})."""
    try:
        from ..config.llm_defaults import get_extra_providers
        return get_extra_providers() or {}
    except Exception:
        return {}


def _resolve_compat_provider(name: str) -> Optional[Dict[str, Any]]:
    """내장 ∪ config 레지스트리에서 OpenAI-호환 프로바이더 정의 조회."""
    merged = dict(_COMPAT_PROVIDERS)
    merged.update(_get_extra_providers())
    return merged.get(name)

from .llm_settings import get_provider_settings, get_default_llm_settings, get_api_key


class GoogleLangChainWrapper:
    """Google API를 LangChain 인터페이스로 래핑하는 클래스"""
    
    def __init__(self, llm_client):
        self.llm_client = llm_client
    
    async def ainvoke(self, messages):
        """LangChain 호환 비동기 호출"""
        # LangChain 메시지를 LLMMessage로 변환
        llm_messages = []
        for msg in messages:
            if hasattr(msg, 'type'):
                role = "system" if msg.type == "system" else "user" if msg.type == "human" else "assistant"
                llm_messages.append({"role": role, "content": msg.content})
            else:
                llm_messages.append({"role": "user", "content": str(msg)})
        
        response = await self.llm_client.invoke_messages(llm_messages)
        
        # LangChain 스타일 응답 객체 모방
        class LangChainResponse:
            def __init__(self, content):
                self.content = content
        
        return LangChainResponse(response.content)


class LLMProvider(Enum):
    """지원되는 LLM 프로바이더"""
    OPENAI = "openai"
    GOOGLE = "google"
    ANTHROPIC = "anthropic"
    OLLAMA = "ollama"


@dataclass
class LLMMessage:
    """LLM 메시지 표준 구조"""
    role: str  # system, user, assistant
    content: str
    name: Optional[str] = None
    function_call: Optional[Dict[str, Any]] = None
    # 도구 대화 이력 (2026-11-17): assistant 는 tool_calls=[{name,args,id}], 결과는 role="tool" +
    # name + tool_call_id. raw 는 제공사가 준 모델 턴 그대로(Gemini 서명 보존용) — 같은 제공사만 쓴다.
    tool_calls: Optional[List[Any]] = None
    tool_call_id: Optional[str] = None
    raw: Optional[Any] = None


@dataclass
class ToolCall:
    """LLM이 호출을 요청한 도구 정보."""
    name: str
    args: Dict[str, Any]
    id: str = ""


#: 프로바이더별 "출력 한도에서 멈춤" 표기 (2026-10-05 실측, max_tokens=20)
_LENGTH_STOPS = {"MAX_TOKENS", "LENGTH", "MAX_TOKENS_REACHED"}
_NORMAL_STOPS = {"STOP", "END_TURN", "STOP_SEQUENCE"}


def finish_reason_of(raw: Any) -> Optional[str]:
    """프로바이더 원응답의 종료 사유 → "length"(출력 한도에서 잘림) / "stop" / None(모름).

    google    candidates[0].finish_reason  FinishReason.MAX_TOKENS / STOP
    openai    choices[0].finish_reason     'length' / 'stop'
    anthropic stop_reason                  'max_tokens' / 'end_turn'
    근거가 없으면 None — 모름을 정상으로 바꾸지 않는다.
    """
    try:
        reason = None
        if getattr(raw, "candidates", None):
            reason = getattr(raw.candidates[0], "finish_reason", None)
        elif getattr(raw, "choices", None):
            reason = getattr(raw.choices[0], "finish_reason", None)
        elif hasattr(raw, "stop_reason"):
            reason = raw.stop_reason
        if reason is None:
            return None
        name = str(getattr(reason, "name", reason)).upper()
        if name in _LENGTH_STOPS:
            return "length"
        if name in _NORMAL_STOPS:
            return "stop"
        return name.lower()
    except Exception:
        return None


@dataclass
class LLMResponse:
    """LLM 응답 표준 구조"""
    content: str
    provider: str
    model: str
    usage: Optional[Dict[str, Any]] = None
    metadata: Optional[Dict[str, Any]] = None
    raw_response: Optional[Any] = None
    tool_calls: Optional[List['ToolCall']] = None  # LLM이 호출을 요청한 도구들
    assistant_turn: Optional[Any] = None  # 제공사 원형의 모델 턴 — 도구 이력으로 되돌려 보낼 때 쓴다

    @property
    def has_tool_calls(self) -> bool:
        return bool(self.tool_calls)

    def __str__(self) -> str:
        """문자열 표현 - content를 반환"""
        return self.content


# ── 도구 대화 이력 → 제공사별 구조 ─────────────────────────────────────────────────
# 과거 호출을 "[Tool call: f({...})]" 라는 글로 되먹이면 모델이 다음 호출도 글로 쓴다(실측 2026-11-17:
# 6회 중 3~4회, 루프는 그 글을 최종 답으로 받았다). 호출·결과를 각 제공사의 구조로 되돌려 보낸다.
# 짝이 맞는 것만 구조로 보낸다 — 문맥 정리가 호출만 지우고 결과를 남기면 제공사가 400 을 낸다.

def _tc_fields(tc: Any):
    if isinstance(tc, dict):
        return tc.get("name", ""), tc.get("args") or {}, tc.get("id") or tc.get("name", "")
    return getattr(tc, "name", ""), getattr(tc, "args", None) or {}, getattr(tc, "id", "") or getattr(tc, "name", "")


def _paired_tool_ids(messages: List["LLMMessage"]) -> set:
    """호출과 결과가 둘 다 남아 있는 id. 한 턴의 호출 중 하나라도 답이 없으면 그 턴 전체를 뺀다."""
    called, paired = set(), set()
    for m in messages:
        if m.role == "assistant" and m.tool_calls:
            called.update(_tc_fields(tc)[2] for tc in m.tool_calls)
        elif m.role == "tool" and m.tool_call_id in called:
            paired.add(m.tool_call_id)
    for m in messages:
        if m.role == "assistant" and m.tool_calls:
            ids = {_tc_fields(tc)[2] for tc in m.tool_calls}
            if not ids <= paired:
                paired -= ids
    return paired


def _tool_result_text(m: "LLMMessage") -> str:
    return f"[Tool result: {m.name or 'tool'}] {m.content}"


def _calls_as_text(m: "LLMMessage") -> str:
    """구조로 못 보내는 호출 — 프롬프트 폴백이 모델에게 요구하는 바로 그 JSON 모양으로."""
    import json as _json
    lines = [_json.dumps({"tool_call": {"name": n, "args": a}}, ensure_ascii=False)
             for n, a, _ in (_tc_fields(tc) for tc in m.tool_calls)]
    return "\n".join(lines + ([m.content] if m.content else []))


def tool_history_text(messages: List["LLMMessage"]) -> List["LLMMessage"]:
    """도구 구조를 모르는 호출용: 호출은 폴백 JSON, 결과는 user 글."""
    out = []
    for m in messages:
        if m.role == "tool":
            out.append(LLMMessage(role="user", content=_tool_result_text(m)))
        elif m.role == "assistant" and m.tool_calls:
            out.append(LLMMessage(role="assistant", content=_calls_as_text(m)))
        else:
            out.append(LLMMessage(role=m.role, content=m.content, name=m.name))
    return out


def tool_history_openai(messages: List["LLMMessage"]) -> List[Dict[str, Any]]:
    import json as _json
    paired, out = _paired_tool_ids(messages), []
    for m in messages:
        if m.role == "assistant" and m.tool_calls:
            calls = [_tc_fields(tc) for tc in m.tool_calls]
            if all(i in paired for _, _, i in calls):
                out.append({"role": "assistant", "content": m.content or None, "tool_calls": [
                    {"id": i, "type": "function",
                     "function": {"name": n, "arguments": _json.dumps(a, ensure_ascii=False)}}
                    for n, a, i in calls]})
            else:
                out.append({"role": "assistant", "content": _calls_as_text(m)})
        elif m.role == "tool":
            if m.tool_call_id in paired:
                out.append({"role": "tool", "tool_call_id": m.tool_call_id, "content": m.content})
            else:
                out.append({"role": "user", "content": _tool_result_text(m)})
        else:
            out.append({"role": m.role, "content": m.content})
    return out


def tool_history_responses(messages: List["LLMMessage"]) -> List[Dict[str, Any]]:
    """→ OpenAI Responses API 의 input 항목. 호출은 function_call, 결과는 function_call_output."""
    import json as _json
    paired, out = _paired_tool_ids(messages), []
    for m in messages:
        if m.role == "assistant" and m.tool_calls:
            calls = [_tc_fields(tc) for tc in m.tool_calls]
            if all(i in paired for _, _, i in calls):
                if m.content:
                    out.append({"role": "assistant", "content": m.content})
                out.extend({"type": "function_call", "call_id": i, "name": n,
                            "arguments": _json.dumps(a, ensure_ascii=False)} for n, a, i in calls)
            else:
                out.append({"role": "assistant", "content": _calls_as_text(m)})
        elif m.role == "tool":
            if m.tool_call_id in paired:
                out.append({"type": "function_call_output", "call_id": m.tool_call_id, "output": m.content})
            else:
                out.append({"role": "user", "content": _tool_result_text(m)})
        else:
            out.append({"role": m.role, "content": m.content})
    return out


def tool_history_anthropic(messages: List["LLMMessage"]):
    """→ (system 문자열 또는 None, messages). 연달은 결과는 한 user 턴의 tool_result 블록들."""
    paired, out = _paired_tool_ids(messages), []
    system_parts = [m.content for m in messages if m.role == "system"]
    for m in messages:
        if m.role == "system":
            continue
        if m.role == "assistant" and m.tool_calls:
            calls = [_tc_fields(tc) for tc in m.tool_calls]
            if all(i in paired for _, _, i in calls):
                blocks = ([{"type": "text", "text": m.content}] if m.content else []) + [
                    {"type": "tool_use", "id": i, "name": n, "input": a} for n, a, i in calls]
                out.append({"role": "assistant", "content": blocks})
            else:
                out.append({"role": "assistant", "content": _calls_as_text(m)})
        elif m.role == "tool":
            if m.tool_call_id in paired:
                block = {"type": "tool_result", "tool_use_id": m.tool_call_id, "content": m.content}
                if out and out[-1]["role"] == "user" and isinstance(out[-1]["content"], list):
                    out[-1]["content"].append(block)
                else:
                    out.append({"role": "user", "content": [block]})
            else:
                out.append({"role": "user", "content": _tool_result_text(m)})
        elif m.role in ("user", "assistant"):
            out.append({"role": m.role, "content": m.content})
    return ("\n\n".join(system_parts) if system_parts else None), out


def tool_history_google(messages: List["LLMMessage"]):
    """→ (system_instruction 또는 None, contents). 모델 턴 원형(raw)이 남아 있으면 그대로 돌려보낸다."""
    from google.genai import types
    paired, contents, system = _paired_tool_ids(messages), [], None
    for m in messages:
        if m.role == "system":
            system = m.content
        elif m.role == "assistant" and m.tool_calls:
            calls = [_tc_fields(tc) for tc in m.tool_calls]
            if not all(i in paired for _, _, i in calls):
                contents.append(types.Content(role="model", parts=[types.Part.from_text(text=_calls_as_text(m))]))
            elif isinstance(m.raw, types.Content):
                contents.append(m.raw)
            else:
                parts = ([types.Part.from_text(text=m.content)] if m.content else []) + [
                    types.Part(function_call=types.FunctionCall(name=n, args=a)) for n, a, _ in calls]
                contents.append(types.Content(role="model", parts=parts))
        elif m.role == "tool":
            if m.tool_call_id in paired:
                part = types.Part.from_function_response(name=m.name or "tool", response={"result": m.content})
                last = contents[-1] if contents else None
                if last is not None and last.role == "user" and last.parts and last.parts[-1].function_response:
                    last.parts.append(part)
                else:
                    contents.append(types.Content(role="user", parts=[part]))
            else:
                contents.append(types.Content(role="user", parts=[types.Part.from_text(text=_tool_result_text(m))]))
        elif m.role in ("user", "assistant"):
            contents.append(types.Content(role="user" if m.role == "user" else "model",
                                          parts=[types.Part.from_text(text=m.content or "")]))
    return system, contents


#: 제공사가 거절한 요청 인자 — (provider, base_url, model) 별로 배운 것. 모델 이름 목록을 두지 않는다:
#: 새 모델은 계속 나오고, 목록은 그때마다 샌다. 제공사의 400 이 직접 말해 주는 것만 따른다.
_PARAM_QUIRKS: Dict[tuple, Dict[str, Any]] = {}


def llm_call_timeout(llm: Any, default: float = 15) -> float:
    """에이전트 반복(도구·ReAct·계획)이 LLM 한 번에 기다릴 시간. 클라이언트가 timeout 을 가지면 그것,
    없으면 예전 기본 15초. 다섯 곳에 박혀 있던 15초를 여기 하나로 모았다(2026-11-13 EXAONE)."""
    t = getattr(llm, "timeout", None)
    return float(t) if t else default


class LLMClient:
    """통합 LLM 클라이언트"""
    
    def __init__(
        self,
        provider: Optional[str] = None,
        model: Optional[str] = None,
        api_key: Optional[str] = None,
        temperature: float = 0.7,
        max_tokens: Optional[int] = None,
        top_p: Optional[float] = None,
        timeout: Optional[int] = None,
        base_url: Optional[str] = None,
        **kwargs
    ):
        """
        LLM 클라이언트 초기화
        
        Args:
            provider: LLM 프로바이더 이름 (openai, google, anthropic, ollama)
            model: 모델 이름 (None이면 프로바이더 기본값 사용)
            api_key: API 키 (None이면 환경변수에서 가져옴)
            temperature: 창의성 조절 (0.0-2.0)
            max_tokens: 최대 토큰 수
            top_p: top-p 샘플링
            timeout: 타임아웃(초)
            **kwargs: 기타 프로바이더별 설정
        """
        # 프로바이더 config-driven (2026-07-07): 미지정 시 ~/.logosai/config.json
        # (llm.provider) / env(LOGOSAI_LLM_PROVIDER)에서 결정. 명시 인자는 우선.
        # 온-프렘 등 프로바이더 전환을 설정만으로 가능하게 한다.
        if provider is None:
            provider = _get_default_provider()
        self.provider = provider.lower()
        self.model = model
        # 온-프렘 OpenAI-호환 endpoint (2026-07-07): 미지정 시 config/env 에서.
        # vLLM/LMStudio/Ollama(/v1)/TGI/LocalAI 를 openai 프로바이더로 사용.
        self.base_url = base_url if base_url is not None else _get_base_url()
        self.api_key = api_key
        # 온-프렘 컨텍스트 크기 (2026-11-13): 명시 인자 > env/config. 없으면 보내지 않는다.
        _nc = kwargs.pop("num_ctx", None)
        if _nc is None:
            try:
                from ..config.llm_defaults import get_num_ctx
                _nc = get_num_ctx()
            except Exception:
                _nc = None
        self.num_ctx = int(_nc) if _nc else None
        # 추론 강도 (2026-11-13 EXAONE: low|high|max). 있을 때만 보낸다. 호출 kwargs 가 우선.
        self.reasoning_effort = kwargs.pop("reasoning_effort", None)
        self.temperature = temperature
        self.max_tokens = max_tokens
        self.top_p = top_p
        self.timeout = timeout
        self.extra_params = kwargs
        
        # 프로바이더 해석 (2026-07-07 진화): 1군 native(openai/google/anthropic)
        # → 2군 OpenAI-호환 레지스트리(내장 ∪ config llm.providers)
        # → base_url 단독 generic. enum 제약 제거로 "다양한 LLM 소화".
        self._compat = False
        self._compat_api_key_env: Optional[str] = None
        self._compat_def: Dict[str, Any] = {}
        if self.provider in ("openai", "google", "anthropic"):
            pass  # 1군 native
        else:
            compat_def = _resolve_compat_provider(self.provider)
            if compat_def is not None:
                self._compat = True
                self._compat_def = compat_def
                self._compat_api_key_env = compat_def.get("api_key_env")
                # 명시 base_url > extra_params.base_url > 레지스트리 기본
                # (config llm.base_url 은 기본 프로바이더 온-프렘용 — 여기 미적용)
                self.base_url = (
                    base_url
                    or self.extra_params.get("base_url")
                    or compat_def.get("base_url")
                )
            elif self.base_url:
                self._compat = True  # 이름 없는 generic 호환 서버
            else:
                _known = sorted(
                    {"openai", "google", "anthropic"}
                    | set(_COMPAT_PROVIDERS)
                    | set(_get_extra_providers())
                )
                raise ValueError(
                    f"Unknown LLM provider: {provider}. "
                    f"Known: {', '.join(_known)}. For any other OpenAI-compatible server pass "
                    f"base_url=..., or register it under llm.providers in ~/.logosai/config.json."
                )

        # 프로바이더 라이브러리 사용 가능성 검사 (호환 계열은 openai SDK 필요)
        _lib_key = "openai" if self._compat else self.provider
        if not _PROVIDERS_AVAILABLE.get(_lib_key, False):
            _pkg = {"openai": "openai", "google": "google-genai", "anthropic": "anthropic"}[_lib_key]
            raise ImportError(
                f"The '{provider}' provider needs the '{_pkg}' package, which is not installed.\n"
                f"  Fix:  pip install {_pkg}\n"
                f"  Or install every supported provider SDK:  pip install \"logosai[llm]\"\n"
                f"  Or use a provider you already have:  LLMClient(provider=...) / LOGOSAI_LLM_PROVIDER=..."
            )
        
        # 기본 설정 사용 (설정 로딩 비활성화)
        # self._load_settings()  # 임시로 비활성화
        
        # 기본값 설정 — 모델은 프로바이더 무관 config-driven(2026-07-07).
        # 과거엔 openai 만 "gpt-4.1-mini" 로 하드코딩돼 config/env 모델(온-프렘
        # Qwen 등)이 무시됐다. 이제 미지정 시 항상 _get_default_model()(config/env).
        if not self.model:
            # 레지스트리 기본 모델: 설정 공급자가 이 공급자가 아닐 때만 — 그때 설정 모델은 남의
            # 공급자 것이다(gemini 이름을 exaone 서버에 보내면 안 된다).
            # 1군도 같다(2026-12-25): LOGOSAI_LLM_PROVIDER=openai 만 바꾸면 gemini 이름이 OpenAI 로 갔다.
            self.model = _get_default_model(self.provider) or self._compat_def.get("default_model")
            if not self.model or (self.base_url and self.provider == "openai"):
                self.model = _get_configured_model() or self.model     # 이름을 모르는 내 서버 — 적어 둔 모델이 그 서버 것이다
            if not self.model:
                raise ValueError(
                    f"No model set for the provider '{self.provider}'.\n"
                    f"  Fix:  export LOGOSAI_LLM_MODEL=<model name>   or pass model=... to LLMClient"
                )
        
        if not self.api_key:
            import os
            if self.provider == "openai":
                self.api_key = os.getenv("OPENAI_API_KEY")
            elif self.provider == "google":
                self.api_key = os.getenv("GOOGLE_API_KEY")
            elif self.provider == "anthropic":
                self.api_key = os.getenv("ANTHROPIC_API_KEY")
            elif self._compat and self._compat_api_key_env:
                self.api_key = os.getenv(self._compat_api_key_env)

        # 호환 계열: 키 불요 서버(ollama 등, api_key_env=None)는 placeholder —
        # openai SDK 가 None 키로 실패하는 것 방지 (로컬 서버는 아무 키나 허용)
        if self._compat and not self.api_key and not self._compat_api_key_env:
            self.api_key = "sk-compat-local"

        # 온-프렘: base_url 설정 + openai + 키 없음 → placeholder(로컬 서버는
        # 대개 아무 키나 허용). AsyncOpenAI 가 None 키로 실패하는 것 방지.
        if self.provider == "openai" and self.base_url and not self.api_key:
            self.api_key = "sk-local-onprem"
        
        if self.max_tokens is None:
            # 새 Claude 는 기본으로 생각하고, 생각한 토큰이 이 한도에 든다 — 2000 이면 답 전에 끊길 수 있다.
            self.max_tokens = self._compat_def.get("default_max_tokens", 8000 if self.provider == "anthropic" else 2000)
        if self.timeout is None:
            self.timeout = self._compat_def.get("default_timeout")
        
        self._client = None
        self._langchain_client = None
        self._initialized = False
    
    def _load_settings(self):
        """프로바이더 설정 로드"""
        try:
            # 프로바이더별 설정 가져오기
            provider_settings = get_provider_settings(self.provider)
            default_settings = get_default_llm_settings()
            
            # 모델 설정
            if not self.model:
                self.model = provider_settings.get("default_model") or default_settings.get("default_model", _get_default_model())
            
            # API 키 설정
            if not self.api_key:
                self.api_key = get_api_key(self.provider)
            
            # 기타 설정값들 기본값 적용
            if self.max_tokens is None:
                self.max_tokens = default_settings.get("max_tokens", 2000)
            
            if self.top_p is None:
                self.top_p = default_settings.get("top_p", 0.95)
            
            if self.timeout is None:
                self.timeout = default_settings.get("timeout", 60)
                
        except Exception as e:
            logger.warning(f"Could not read the settings: {e}. Using defaults")
    
    async def initialize(self) -> bool:
        """클라이언트 초기화"""
        if self._initialized:
            return True
        self._init_error = None   # a retry after fixing the key must not report the old failure

        try:
            if self.provider == "openai":
                # native AsyncOpenAI 단일 경로 (base_url 설정 시 온-프렘 endpoint).
                # LangChain 챗 래퍼는 2026-07-07 제거 — 직접 구현이 설계 의도.
                _oai_kwargs = {"api_key": self.api_key}
                if self.base_url:
                    _oai_kwargs["base_url"] = self.base_url
                self._client = AsyncOpenAI(**_oai_kwargs)
                self._langchain_client = None
                if self.base_url:
                    logger.info(f"LLM client: your own server, {self.provider}/{self.model} @ {self.base_url}")

            elif self.provider == "google":
                # API 키가 설정되어 있는지 확인
                if not self.api_key:
                    raise ValueError(
                        "GOOGLE_API_KEY is not set (the provider is Google Gemini).\n"
                        "  Fix:  export GOOGLE_API_KEY=<your key>   (create one at https://aistudio.google.com/apikey)\n"
                        "  Or use the key you have:  export OPENAI_API_KEY=...  or  ANTHROPIC_API_KEY=...\n"
                        "  Or pass api_key=... to LLMClient, or pick one: "
                        "LOGOSAI_LLM_PROVIDER=openai|anthropic|ollama|..."
                    )
                
                self._client = genai.Client(api_key=self.api_key)
                logger.debug("Google genai client created")
                # Google은 별도의 LangChain 클라이언트 초기화 하지 않음 (직접 API 사용)
            
            elif self.provider == "anthropic":
                # native AsyncAnthropic 단일 경로 (LangChain 챗 래퍼 제거)
                self._client = AsyncAnthropic(api_key=self.api_key)
                self._langchain_client = None

            elif self._compat:
                # OpenAI-호환 계열 (ollama/groq/deepseek/... + config 확장 + generic)
                # — 전부 openai SDK 하나로 소화 (레지스트리가 base_url/키 규약 제공)
                self._client = AsyncOpenAI(
                    api_key=self.api_key or "sk-compat-local",
                    base_url=self.base_url,
                )
                self._langchain_client = None
                logger.info(f"LLM client: OpenAI-compatible, {self.provider}/{self.model} @ {self.base_url}")
            
            self._initialized = True
            logger.info(f"LLM client ready: {self.provider}/{self.model}")
            return True
            
        except Exception as e:
            logger.error(f"LLM client initialization failed: {e}")
            self._init_error = e
            return False

    async def _ensure_initialized(self) -> None:
        """Initialize on first use, and fail with the real cause.

        initialize() keeps its bool contract, so a missing key used to surface one step later as
        "'NoneType' object has no attribute 'models'" — the fix was only in a log line.
        """
        if self._initialized:
            return
        await self.initialize()
        # Raise only on a recorded failure. Subclasses and test doubles override initialize() without
        # the bool contract (returning None is common) — those keep working exactly as before.
        cause = getattr(self, "_init_error", None)
        if not self._initialized and cause is not None:
            raise RuntimeError(f"LLM client initialization failed ({self.provider}) — {cause}") from cause
    
    async def invoke(self, message: str, **kwargs) -> LLMResponse:
        """단일 메시지로 LLM 호출"""
        messages = [LLMMessage(role="user", content=message)]
        return await self.invoke_messages(messages, **kwargs)

    async def invoke_stream(self, message: str, system_prompt: str = None):
        """Stream LLM response token by token.

        Yields chunks of text as they arrive from the LLM.

        Args:
            message: User prompt
            system_prompt: Optional system instruction

        Yields:
            str: Text chunk

        Example:
            async for chunk in llm.invoke_stream("Tell me about AI"):
                print(chunk, end="", flush=True)
        """
        await self._ensure_initialized()

        if self.provider == "google":
            async for chunk in self._stream_google(message, system_prompt):
                yield chunk
        elif self.provider == "openai" or self._compat:
            # OpenAI-호환 진짜 토큰 스트리밍 (2026-07-07 — 기존엔 google 전용)
            async for chunk in self._stream_openai_compat(message, system_prompt):
                yield chunk
        elif self.provider == "anthropic":
            # Anthropic native 토큰 스트리밍 (2026-07-19 — 기존엔 전문 1회 폴백)
            async for chunk in self._stream_anthropic(message, system_prompt):
                yield chunk
        else:
            # Fallback: non-streaming (yield full response)
            msgs = []
            if system_prompt:
                msgs.append(LLMMessage(role="system", content=system_prompt))
            msgs.append(LLMMessage(role="user", content=message))
            response = await self.invoke_messages(msgs)
            yield response.content

    async def _stream_openai_compat(self, message: str, system_prompt: str = None):
        """OpenAI-호환 chat.completions 토큰 스트리밍."""
        api_messages = []
        if system_prompt:
            api_messages.append({"role": "system", "content": system_prompt})
        api_messages.append({"role": "user", "content": message})
        stream = await self._adapting(lambda: self._client.chat.completions.create(
            model=self.model,
            messages=api_messages,
            stream=True,
            **self._sampling(tokens=False),
            **self._request_extra(),
        ))
        _lead = bool(self._compat_def.get("strip_content"))   # 앞 공백만 버린다 — 중간 줄바꿈은 내용
        async for chunk in stream:
            try:
                delta = chunk.choices[0].delta.content
            except (AttributeError, IndexError):
                delta = None
            if delta and _lead:
                delta = delta.lstrip()
                _lead = not delta
            if delta:
                yield delta

    async def _stream_anthropic(self, message: str, system_prompt: str = None):
        """Anthropic Messages API 토큰 스트리밍.

        SDK 계약(anthropic>=0.96): `messages.stream(...)` 이 async context
        manager 를 돌려주고 `.text_stream` 이 텍스트 델타를 준다.
        _call_anthropic 과 동일하게 system 은 messages 배열이 아니라 top-level
        파라미터로 보낸다.
        """
        for _attempt in range(3):
            _kwargs = {
                "model": self.model,
                "messages": [{"role": "user", "content": message}],
                **self._sampling(default_tokens=1024),
            }
            if system_prompt:
                _kwargs["system"] = system_prompt
            _sent = False
            try:
                async with self._client.messages.stream(**_kwargs) as stream:
                    async for text in stream.text_stream:
                        if text:
                            _sent = True
                            yield text
                return
            except Exception as e:
                # 이미 내보낸 글이 있으면 다시 시작하지 않는다 — 같은 글이 두 번 나간다
                if _sent or not self._learn_quirk(e):
                    raise

    async def _stream_google(self, message: str, system_prompt: str = None):
        """Google Gemini streaming."""
        import asyncio
        from google.genai import types

        config = types.GenerateContentConfig(
            temperature=self.temperature,
            max_output_tokens=self.max_tokens or 4096,
        )
        if system_prompt:
            config.system_instruction = system_prompt

        def sync_stream():
            chunks = []
            for chunk in self._client.models.generate_content_stream(
                model=self.model,
                config=config,
                contents=message,
            ):
                text = chunk.text if hasattr(chunk, 'text') else ""
                if text:
                    chunks.append(text)
            return chunks

        loop = asyncio.get_event_loop()
        chunks = await loop.run_in_executor(None, sync_stream)
        for chunk in chunks:
            yield chunk
    
    async def ainvoke(self, messages, **kwargs) -> LLMResponse:
        """LangChain 호환 비동기 호출 (메인 클래스에 추가)"""
        # LangChain 메시지를 LLMMessage로 변환
        if hasattr(messages, '__iter__') and not isinstance(messages, str):
            # 메시지 리스트인 경우
            llm_messages = []
            for msg in messages:
                if hasattr(msg, 'type'):
                    # LangChain 메시지 객체
                    role = "system" if msg.type == "system" else "user" if msg.type == "human" else "assistant"
                    llm_messages.append(LLMMessage(role=role, content=msg.content))
                elif isinstance(msg, dict):
                    llm_messages.append(LLMMessage(**msg))
                else:
                    llm_messages.append(msg)
            return await self.invoke_messages(llm_messages, **kwargs)
        else:
            # 단일 메시지인 경우
            return await self.invoke(str(messages), **kwargs)
    
    # Observability: metrics callback (set by ACP server)
    _metrics_callback = None

    async def invoke_messages(self, messages: List[Union[LLMMessage, Dict[str, str]]], **kwargs) -> LLMResponse:
        """메시지 리스트로 LLM 호출"""
        await self._ensure_initialized()

        # 메시지 형식 통일
        formatted_messages = []
        for msg in messages:
            if isinstance(msg, dict):
                formatted_messages.append(LLMMessage(**msg))
            else:
                formatted_messages.append(msg)

        import asyncio as _aio
        import time as _time

        # Guardrails: rate limit + call counter
        try:
            from .guardrails import get_rate_limiter, get_request_counter
            await get_rate_limiter().acquire()
            get_request_counter().increment()
        except ImportError:
            pass  # guardrails not available
        except Exception as guard_err:
            # LLMCallLimitExceeded → propagate
            if "limit exceeded" in str(guard_err).lower():
                raise
            logger.debug(f"Guardrail check: {guard_err}")

        # Harness per-execution budget: 호출 상한 사전 점검 (예산 미활성 시 no-op).
        # HarnessBudgetExceeded 는 상위 하네스 래퍼로 전파되어 graceful error 로.
        try:
            from .guardrails import precheck_llm_call
        except ImportError:
            precheck_llm_call = None
        if precheck_llm_call is not None:
            precheck_llm_call()

        _explicit_retries = "_max_retries" in kwargs
        max_retries = kwargs.pop("_max_retries", 2)
        last_error = None
        _start_time = _time.time()

        # Extract prompt preview for metrics
        _prompt_preview = ""
        for msg in formatted_messages:
            if msg.role == "user":
                _prompt_preview = msg.content[:200] if msg.content else ""
                break

        # while: 혼잡(429)이면 반복 도중 max_retries 가 늘어난다 — range() 는 처음 값에 고정된다.
        attempt = -1
        while attempt < max_retries:
            attempt += 1
            try:
                if self.provider == "openai" or self._compat:
                    # native openai + OpenAI-호환 계열(ollama/groq/... /generic)
                    response = await self._call_openai(formatted_messages, **kwargs)
                elif self.provider == "google":
                    response = await self._call_google(formatted_messages, **kwargs)
                elif self.provider == "anthropic":
                    response = await self._call_anthropic(formatted_messages, **kwargs)
                else:
                    raise ValueError(f"Unknown LLM provider: {self.provider}")

                # 출력 한도 잘림을 드러낸다 — 잘린 응답이 정상 응답처럼 돌아가지 않도록.
                self._mark_truncation(response, kwargs)
                if self.provider == "openai" or self._compat:
                    self._mark_input_truncation(response)

                # Harness per-execution budget: 토큰(비용) 누적 (예산 미활성 시 no-op).
                try:
                    from .guardrails import record_llm_tokens
                    _bt = self._extract_token_usage(response)
                    record_llm_tokens(_bt.get("input", 0), _bt.get("output", 0))
                except Exception:
                    pass  # 예산 계측이 LLM 응답을 절대 훼손하지 않도록

                # Observability: report metrics
                _duration = (_time.time() - _start_time) * 1000
                if LLMClient._metrics_callback:
                    try:
                        tokens = self._extract_token_usage(response)
                        LLMClient._metrics_callback({
                            "model": self.model,
                            "provider": self.provider,
                            "input_tokens": tokens.get("input", 0),
                            "output_tokens": tokens.get("output", 0),
                            "duration_ms": _duration,
                            "success": True,
                            "prompt_preview": _prompt_preview,
                        })
                    except Exception:
                        pass  # Never block on metrics

                # Tracing: LLM 호출 Span (이미 측정된 _duration 사용)
                try:
                    from logosai.utils.trace_span import TraceSpan
                    tokens = self._extract_token_usage(response)
                    _llm_span = TraceSpan.start(
                        name=f"llm.{self.model}",
                        agent_id="",
                        input_text=_prompt_preview,
                        stage="llm",
                    )
                    # start_time을 실제 호출 시작으로 보정
                    _llm_span.start_time = _start_time
                    _llm_span.end(
                        success=True,
                        output=response.content[:200] if hasattr(response, 'content') else "",
                        metadata={
                            "model": self.model,
                            "provider": self.provider,
                            "input_tokens": tokens.get("input", 0),
                            "output_tokens": tokens.get("output", 0),
                        },
                    )
                except Exception:
                    pass

                return response

            except (ValueError, TypeError, NotImplementedError) as e:
                raise  # Non-retryable
            except Exception as e:
                last_error = e
                # 혼잡(429)은 레지스트리가 허용한 만큼 더 길게 기다린다(2·4·8·16·30초). 호출자가
                # 재시도 횟수를 직접 정했으면 그 뜻을 따른다. 다른 오류·다른 공급자는 예전 그대로.
                _rl = self._compat_def.get("rate_limit_retries")
                # 하루 한도 429('day limit')는 혼잡이 아니다 — 길게 기다려도 오늘 풀리지 않는다.
                _busy = (bool(_rl) and getattr(e, "status_code", None) == 429
                         and "day limit" not in str(e).lower())
                if _busy and not _explicit_retries:
                    max_retries = max(max_retries, _rl)
                if attempt < max_retries:
                    delay = min(2.0 * (2 ** attempt), 30.0) if _busy else min(1.0 * (2 ** attempt), 5.0)
                    logger.debug(f"LLM retry {attempt+1}/{max_retries}: {type(e).__name__} (delay={delay:.1f}s)")
                    await _aio.sleep(delay)
                    continue
                logger.error(f"LLM call failed after {max_retries+1} attempts: {e}")
                raise
    
    def _onprem_extra(self) -> Dict[str, Any]:
        """온-프렘(OpenAI-호환) 요청에 실을 컨텍스트 크기. 클라우드 OpenAI 에는 아무것도 싣지 않는다.
        모든 chat.completions.create 호출이 이 도우미를 쓴다 — 경로마다 손으로 붙이면 새 경로가 빠진다."""
        if self.num_ctx and (self.base_url or self._compat):
            return {"extra_body": {"options": {"num_ctx": self.num_ctx}}}
        return {}

    def _quirk_key(self) -> tuple:
        return (self.provider, self.base_url or "", self.model)

    def _sampling(self, kwargs: Optional[Dict[str, Any]] = None, *, tokens: bool = True,
                  default_tokens: Optional[int] = None) -> Dict[str, Any]:
        """요청에 실을 temperature·출력 한도. openai-호환·anthropic 의 모든 호출이 이 하나를 쓴다(AST 검사).
        이 모델이 거절했던 인자는 뺀다/이름을 바꾼다 — `_learn_quirk` 가 배운 대로."""
        quirks = _PARAM_QUIRKS.get(self._quirk_key(), {})
        out: Dict[str, Any] = {}
        if not quirks.get("no_temperature"):
            out["temperature"] = self.temperature
        if tokens:
            out[quirks.get("token_param", "max_tokens")] = \
                (kwargs or {}).get("max_tokens", self.max_tokens) or default_tokens
        return out

    def _learn_quirk(self, err: BaseException) -> bool:
        """제공사의 400 이 인자 하나를 지목하면 기억한다. 새로 배운 것이 있을 때만 True(= 다시 보내 볼 만하다).
        2026-11-17 실측: gpt-6.1-sol 은 max_tokens 를, claude-haiku-5-5 는 temperature 를 거절했다."""
        status = getattr(err, "status_code", None)
        msg = str(err).lower()
        if isinstance(err, TypeError):
            # anthropic 2.x 에는 temperature 인자가 없다(API 2026-10-21 에서 삭제) — 요청 전에 SDK 가 거절한다.
            known = _PARAM_QUIRKS.get(self._quirk_key(), {})
            if "unexpected keyword argument 'temperature'" not in msg or known.get("no_temperature"):
                return False
            _PARAM_QUIRKS[self._quirk_key()] = {**known, "no_temperature": True}
            logger.debug(f"{self.provider}: this SDK takes no temperature, sending requests without it")
            return True
        if status != 400 and not (status is None and "error code: 400" in msg):
            return False
        learned = dict(_PARAM_QUIRKS.get(self._quirk_key(), {}))
        before = dict(learned)
        if "max_tokens" in msg and "max_completion_tokens" in msg:
            learned["token_param"] = "max_completion_tokens"
        if "temperature" in msg and any(w in msg for w in ("deprecated", "unsupported", "not supported",
                                                           "does not support")):
            learned["no_temperature"] = True
        # "Function tools with reasoning_effort are not supported … set reasoning_effort to 'none'" (gpt-6.1-sol)
        import re
        named = re.search(r"set reasoning_effort to '(\w+)'", msg)
        if named and "function tools" in msg:
            learned["tool_reasoning_effort"] = named.group(1)
        if learned == before:
            return False
        _PARAM_QUIRKS[self._quirk_key()] = learned
        logger.warning(f"{self.provider}/{self.model}: request adjusted {learned}, the provider refused: {str(err)[:160]}")
        return True

    async def _adapting(self, call):
        """`call()` 을 부르고, 제공사가 인자를 거절하면 배운 뒤 다시 부른다. 배울 것이 없는 오류는 그대로 올린다."""
        for _ in range(3):
            try:
                return await call()
            except Exception as e:
                if not self._learn_quirk(e):
                    raise
        return await call()

    def _request_extra(self, kwargs: Optional[Dict[str, Any]] = None, for_tools: bool = False) -> Dict[str, Any]:
        """chat.completions.create 에 실을 추가값 전부 — num_ctx(온-프렘) + reasoning_effort.
        모든 create 호출이 이 도우미 하나를 쓴다(AST 검사로 고정). 값이 없으면 아무것도 싣지 않는다."""
        extra = self._onprem_extra()
        effort = (kwargs or {}).get("reasoning_effort") or self.reasoning_effort
        if for_tools:   # 도구와 추론을 함께 못 받는 모델 — 제공사가 일러 준 값으로 (도구 호출에만)
            effort = _PARAM_QUIRKS.get(self._quirk_key(), {}).get("tool_reasoning_effort") or effort
        if effort:
            body = dict(extra.get("extra_body") or {})
            body["reasoning_effort"] = effort
            extra = {**extra, "extra_body": body}
        return extra

    def _clean_content(self, content: Optional[str]) -> Optional[str]:
        """레지스트리가 strip_content 를 요구하는 공급자만 앞뒤 공백을 지운다(EXAONE 의 앞 "\n\n").
        다른 공급자의 공백은 의미가 있을 수 있어(코드 블록 등) 손대지 않는다."""
        if content and self._compat_def.get("strip_content"):
            return content.strip()
        return content

    def _mark_input_truncation(self, response: "LLMResponse") -> None:
        """입력이 컨텍스트 상한에 닿았는지 — Ollama 는 넘는 앞부분을 잘라 버리고 오류를 내지 않는다.
        prompt_tokens >= num_ctx 가 그 지문이다(2026-10-31 실측). 상한을 모르면 None — 모름 ≠ 잘리지 않음."""
        try:
            response.metadata = dict(response.metadata or {})
            if not self.num_ctx:
                response.metadata["input_truncated"] = None
                return
            used = self._extract_token_usage(response).get("input", 0) or 0
            hit = used >= self.num_ctx
            response.metadata["input_truncated"] = hit
            if hit:
                logger.warning(
                    f"LLM 입력이 컨텍스트 상한에 닿았다 — model={self.model}, prompt_tokens={used} >= num_ctx={self.num_ctx}. "
                    f"앞부분이 잘렸을 수 있다. num_ctx 를 늘리거나 입력을 줄여라.")
        except Exception:
            pass

    def _mark_truncation(self, response: "LLMResponse", kwargs: Dict[str, Any]) -> None:
        """metadata 에 finish_reason·truncated 를 싣고, 잘렸으면 경고한다. 응답을 훼손하지 않는다."""
        try:
            reason = finish_reason_of(response.raw_response)
            response.metadata = dict(response.metadata or {})
            response.metadata["finish_reason"] = reason
            response.metadata["truncated"] = None if reason is None else reason == "length"
            if reason == "length":
                logger.warning(
                    f"LLM 응답이 출력 한도에서 잘렸다 — model={self.model}, "
                    f"max_tokens={kwargs.get('max_tokens', self.max_tokens)}. "
                    f"max_tokens 를 늘리거나 출력을 줄여라.")
        except Exception:
            pass

    async def invoke_with_tools(
        self,
        messages: List[Union[LLMMessage, Dict[str, str]]],
        tools: List[Dict[str, Any]],
        **kwargs,
    ) -> LLMResponse:
        """LLM 호출 with function calling (도구 사용) — 응답에 잘림 여부를 싣는다.

        하네스 신규 경로(2026-11-10): 이 경로는 제공자를 직접 불러 예산·레이트리밋·
        메트릭을 전부 건너뛰었다(실측: 상한 3 에 10회가 다 돌았다).
        LOGOSAI_HARNESS_NEW_PATHS 로 다스린다 — enforce(기본)는 invoke_messages 와 같은
        가드레일을 지나고, observe 는 세기만, off 는 예전 그대로다. 스트림이 observe 로
        연 실행 안에서는 observe 로 읽힌다(guardrails.tools_mode).
        """
        import time as _time
        try:
            from . import guardrails as _gr
            _mode = _gr.tools_mode()
        except Exception:  # noqa: BLE001 — guardrails 없으면 예전 동작
            _gr, _mode = None, "off"

        if _mode == "enforce":
            # invoke_messages 와 같은 전역 가드레일. observe 에서 걸지 않는 이유:
            # 분당 한도 대기·요청당 호출 상한이 지금 도는 도구 루프를 느리게/죽게 한다.
            try:
                await _gr.get_rate_limiter().acquire()
                _gr.get_request_counter().increment()
            except Exception as guard_err:
                if "limit exceeded" in str(guard_err).lower():
                    raise
                logger.debug(f"Guardrail check: {guard_err}")
        if _mode != "off":
            # enforce 면 HarnessBudgetExceeded 가 상위 하네스 래퍼로 전파된다.
            _gr.precheck_llm_call("tools")

        _start_time = _time.time()
        response = await self._dispatch_with_tools(messages, tools, **kwargs)
        self._mark_truncation(response, kwargs)

        if _mode != "off":
            try:
                # 프롬프트 폴백이면 invoke_messages 가 이미 세고 보고했다 — 건너뛴다.
                if not getattr(response, "_counted_by_messages", False):
                    _tok = self._extract_token_usage(response)
                    _gr.record_llm_tokens(_tok.get("input", 0), _tok.get("output", 0),
                                          path="tools")
                    # 비용 기록 — 도구 경로의 LLM 호출은 그동안 메트릭에 안 잡혔다.
                    if LLMClient._metrics_callback:
                        _preview = ""
                        for m in messages:
                            _role = m.get("role") if isinstance(m, dict) else getattr(m, "role", "")
                            if _role == "user":
                                _c = m.get("content") if isinstance(m, dict) else getattr(m, "content", "")
                                _preview = (_c or "")[:200]
                                break
                        LLMClient._metrics_callback({
                            "model": self.model,
                            "provider": self.provider,
                            "input_tokens": _tok.get("input", 0),
                            "output_tokens": _tok.get("output", 0),
                            "duration_ms": (_time.time() - _start_time) * 1000,
                            "success": True,
                            "prompt_preview": _preview,
                        })
            except Exception:
                pass  # 계측이 LLM 응답을 절대 훼손하지 않도록

        # Tracing: 도구 경로의 LLM 호출도 span 으로 — 없으면 도구 루프의 trace 에 도구만 보이고 그 사이의
        # 모델 호출이 안 보인다. 프롬프트 폴백은 invoke_messages 가 이미 남겼다.
        if not getattr(response, "_counted_by_messages", False):
            try:
                from logosai.utils.trace_span import TraceSpan
                _tok = self._extract_token_usage(response)
                _first_user = next((
                    (m.get("content") if isinstance(m, dict) else getattr(m, "content", "")) or ""
                    for m in messages
                    if (m.get("role") if isinstance(m, dict) else getattr(m, "role", "")) == "user"), "")
                TraceSpan.record(
                    name=f"llm.{self.model}", started_at=_start_time, input_text=_first_user,
                    output=(response.content or "")[:200], stage="llm",
                    metadata={"model": self.model, "provider": self.provider, "path": "tools",
                              "input_tokens": _tok.get("input", 0), "output_tokens": _tok.get("output", 0),
                              "tool_calls": len(response.tool_calls or [])})
            except Exception:
                pass
        return response

    async def _dispatch_with_tools(
        self,
        messages: List[Union[LLMMessage, Dict[str, str]]],
        tools: List[Dict[str, Any]],
        **kwargs,
    ) -> LLMResponse:
        """LLM 호출 with function calling (도구 사용).

        Args:
            messages: 대화 메시지 리스트
            tools: 도구 정의 리스트. 각 도구는:
                {
                    "name": "calculator",
                    "description": "수학 계산을 수행합니다",
                    "parameters": {
                        "expression": {"type": "string", "description": "계산할 수식"}
                    }
                }

        Returns:
            LLMResponse — content에 텍스트, tool_calls에 호출 요청
        """
        await self._ensure_initialized()

        formatted = [LLMMessage(**m) if isinstance(m, dict) else m for m in messages]

        if self.provider == "google":
            return await self._call_google_with_tools(formatted, tools, **kwargs)
        if self.provider == "openai" or self._compat:
            # OpenAI-호환 native function calling (2026-07-07 — 기존엔 프롬프트 폴백).
            # 일부 호환 서버는 tools 미지원 → 실패 시 기존 폴백으로 강등.
            if _PARAM_QUIRKS.get(self._quirk_key(), {}).get("no_native_tools"):
                return await self._tools_without_chat_api(formatted, tools, **kwargs)
            try:
                return await self._call_openai_with_tools(formatted, tools, **kwargs)
            except Exception as e:
                logger.warning(f"Native tool calling failed, asking in the prompt instead: {e}")
                # 인자를 고쳐 봐도 제공사가 "이 API 에서는 도구+추론이 안 된다"고 하면 다음에도 같다 —
                # 도구 호출마다 거절당할 요청을 먼저 보내지 않게 기억한다(gpt-6.1-sol, 2026-11-17).
                _m = str(e).lower()
                if getattr(e, "status_code", None) == 400 and ("function tools" in _m or "reasoning_effort" in _m):
                    _PARAM_QUIRKS.setdefault(self._quirk_key(), {})["no_native_tools"] = True
                    return await self._tools_without_chat_api(formatted, tools, **kwargs)
                return await self._call_with_tools_fallback(formatted, tools, **kwargs)
        if self.provider == "anthropic":
            # Anthropic native tool use (2026-07-19 — 기존엔 프롬프트 폴백).
            # openai 경로와 동일하게, 실패 시 조용히 폴백으로 강등한다.
            try:
                return await self._call_anthropic_with_tools(formatted, tools, **kwargs)
            except Exception as e:
                logger.warning(f"Anthropic native tool calling failed, asking in the prompt instead: {e}")
                return await self._call_with_tools_fallback(formatted, tools, **kwargs)
        # 그 외: 도구 설명을 시스템 프롬프트에 포함하는 폴백
        return await self._call_with_tools_fallback(formatted, tools, **kwargs)

    async def _tools_without_chat_api(self, messages: List[LLMMessage], tools: List[Dict[str, Any]],
                                      **kwargs) -> LLMResponse:
        """chat.completions 가 도구를 못 받는 모델의 도구 호출. 공식 OpenAI 라면 Responses API 를 먼저 쓴다 —
        거기서는 구조로 된 호출이 온다(gpt-6.1-sol 실측 2026-11-18). 호환 서버에는 그 엔드포인트가 없을 수 있어
        묻지 않는다. Responses 도 실패하면 기억하고 프롬프트 폴백으로 간다."""
        quirks = _PARAM_QUIRKS.setdefault(self._quirk_key(), {})
        if (self.provider == "openai" and not quirks.get("no_responses_tools")
                and hasattr(self._client, "responses")):
            try:
                return await self._call_openai_responses_with_tools(messages, tools, **kwargs)
            except Exception as e:
                quirks["no_responses_tools"] = True
                logger.warning(f"{self.model}: tool call through the Responses API failed, asking in the prompt instead: {str(e)[:160]}")
        return await self._call_with_tools_fallback(messages, tools, **kwargs)

    async def _call_openai_responses_with_tools(self, messages: List[LLMMessage], tools: List[Dict[str, Any]],
                                                **kwargs) -> LLMResponse:
        """OpenAI Responses API 의 function calling. temperature 는 싣지 않는다 — 이 길로 오는 것은 추론 모델이다."""
        import json as _json
        response = await self._client.responses.create(
            model=self.model,
            input=tool_history_responses(messages),
            tools=[{"type": "function", "name": t["name"], "description": t.get("description", ""),
                    "parameters": {"type": "object", "properties": t.get("parameters", {})}} for t in tools],
            max_output_tokens=kwargs.get("max_tokens", self.max_tokens),
        )
        tool_calls = []
        for item in (getattr(response, "output", None) or []):
            if getattr(item, "type", "") != "function_call":
                continue
            try:
                args = _json.loads(getattr(item, "arguments", "") or "{}")
            except (ValueError, TypeError):
                args = {}
            tool_calls.append(ToolCall(name=item.name, args=args, id=getattr(item, "call_id", "") or item.name))
        return LLMResponse(
            content=self._clean_content(getattr(response, "output_text", "") or "") or "",
            provider=self.provider,
            model=self.model,
            tool_calls=tool_calls or None,
            raw_response=response,
        )

    async def _call_openai_with_tools(
        self,
        messages: List[LLMMessage],
        tools: List[Dict[str, Any]],
        **kwargs,
    ) -> LLMResponse:
        """OpenAI-호환 native function calling."""
        import json as _json

        oai_tools = [
            {
                "type": "function",
                "function": {
                    "name": t["name"],
                    "description": t.get("description", ""),
                    "parameters": {
                        "type": "object",
                        "properties": t.get("parameters", {}),
                    },
                },
            }
            for t in tools
        ]
        api_messages = tool_history_openai(messages)
        response = await self._adapting(lambda: self._client.chat.completions.create(
            model=self.model,
            messages=api_messages,
            tools=oai_tools,
            **self._sampling(kwargs),
            **self._request_extra(kwargs, for_tools=True),
        ))
        msg = response.choices[0].message
        tool_calls = []
        for tc in (getattr(msg, "tool_calls", None) or []):
            try:
                args = _json.loads(tc.function.arguments or "{}")
            except (ValueError, TypeError):
                args = {}
            tool_calls.append(ToolCall(name=tc.function.name, args=args, id=getattr(tc, "id", "")))
        return LLMResponse(
            content=self._clean_content(msg.content) or "",
            provider=self.provider,
            model=self.model,
            tool_calls=tool_calls or None,
            raw_response=response,
        )

    async def _call_anthropic_with_tools(
        self,
        messages: List[LLMMessage],
        tools: List[Dict[str, Any]],
        **kwargs,
    ) -> LLMResponse:
        """Anthropic native tool use.

        스키마 차이 주의: OpenAI 는 function.parameters, Anthropic 은
        top-level `input_schema` 를 쓴다. 프레임워크 공통 tools 계약
        (name/description/parameters=properties dict) 을 여기서 변환한다.
        응답의 content 는 블록 배열이며 tool_use 블록에 {id, name, input} 이 온다.
        """
        anthropic_tools = [
            {
                "name": t["name"],
                "description": t.get("description", ""),
                "input_schema": {
                    "type": "object",
                    "properties": t.get("parameters", {}) or {},
                },
            }
            for t in tools
        ]

        _system, api_messages = tool_history_anthropic(messages)
        _kwargs = {
            "model": self.model,
            "messages": api_messages,
            "tools": anthropic_tools,
        }
        if _system:
            _kwargs["system"] = _system

        response = await self._adapting(lambda: self._client.messages.create(
            **_kwargs, **self._sampling(kwargs, default_tokens=1024)))

        text_parts, tool_calls = [], []
        for block in (getattr(response, "content", None) or []):
            btype = getattr(block, "type", None)
            if btype == "tool_use":
                tool_calls.append(ToolCall(
                    name=getattr(block, "name", ""),
                    args=getattr(block, "input", None) or {},
                    id=getattr(block, "id", ""),
                ))
            else:
                text = getattr(block, "text", "")
                if text:
                    text_parts.append(text)

        usage = getattr(response, "usage", None)
        return LLMResponse(
            content="".join(text_parts),
            provider=self.provider,
            model=self.model,
            usage={
                "input_tokens": getattr(usage, "input_tokens", None),
                "output_tokens": getattr(usage, "output_tokens", None),
            } if usage else None,
            tool_calls=tool_calls or None,
            raw_response=response,
        )

    async def _call_google_with_tools(
        self,
        messages: List[LLMMessage],
        tools: List[Dict[str, Any]],
        **kwargs,
    ) -> LLMResponse:
        """Google Gemini function calling."""
        import asyncio
        from google.genai import types

        system_instruction, contents = tool_history_google(messages)

        # Convert tool definitions to Gemini function declarations
        function_declarations = []
        for tool in tools:
            params = tool.get("parameters", {})
            properties = {}
            required = []
            for pname, pdef in params.items():
                properties[pname] = types.Schema(
                    type=pdef.get("type", "STRING").upper(),
                    description=pdef.get("description", ""),
                )
                if pdef.get("required", True):
                    required.append(pname)

            function_declarations.append(types.FunctionDeclaration(
                name=tool["name"],
                description=tool.get("description", ""),
                parameters=types.Schema(
                    type="OBJECT",
                    properties=properties,
                    required=required,
                ) if properties else None,
            ))

        config = types.GenerateContentConfig(
            temperature=kwargs.get("temperature", self.temperature),
            max_output_tokens=kwargs.get("max_tokens", self.max_tokens) or 4096,
            tools=[types.Tool(function_declarations=function_declarations)],
        )
        if system_instruction:
            config.system_instruction = system_instruction

        def sync_call():
            return self._client.models.generate_content(
                model=self.model,
                config=config,
                contents=contents if contents else "Hello",
            )

        loop = asyncio.get_event_loop()

        def parts_of(resp):
            candidates = getattr(resp, 'candidates', None)
            content = getattr(candidates[0], 'content', None) if candidates else None
            return list(getattr(content, 'parts', None) or [])

        # Gemini sometimes ends a tool turn with nothing at all (finish STOP, parts None) — measured
        # 1 of 6 on the call after a tool result. Ask once more; never pass an empty answer on.
        for attempt in (1, 2):
            response = await loop.run_in_executor(None, sync_call)
            parts = parts_of(response)
            if parts or getattr(response, 'text', None):
                break
            if attempt == 2:
                raise RuntimeError(
                    f"{self.model} returned an empty response twice "
                    f"(finish_reason={finish_reason_of(response)})")
            logger.warning(f"{self.model} returned an empty tool turn — asking once more")

        # Parse response — check for function calls
        tool_calls = []
        text_content = ""

        if parts:
            for part in parts:
                if hasattr(part, 'function_call') and part.function_call:
                    fc = part.function_call
                    tool_calls.append(ToolCall(
                        name=fc.name,
                        args=dict(fc.args) if fc.args else {},
                        id=fc.name,
                    ))
                elif hasattr(part, 'text') and part.text:
                    text_content += part.text

        if not text_content and hasattr(response, 'text'):
            text_content = response.text or ""

        return LLMResponse(
            content=text_content,
            provider=self.provider,
            model=self.model,
            tool_calls=tool_calls if tool_calls else None,
            raw_response=response,
            assistant_turn=(response.candidates[0].content
                            if tool_calls and getattr(response, 'candidates', None) else None),
        )

    async def _call_with_tools_fallback(
        self,
        messages: List[LLMMessage],
        tools: List[Dict[str, Any]],
        **kwargs,
    ) -> LLMResponse:
        """Non-Google providers: embed tool descriptions in system prompt."""
        import json

        tools_desc = "\n".join([
            f"- {t['name']}: {t.get('description', '')} "
            f"(params: {json.dumps(t.get('parameters', {}), ensure_ascii=False)})"
            for t in tools
        ])

        tool_prompt = (
            f"\n\nAvailable tools:\n{tools_desc}\n\n"
            f"To use a tool, respond with ONLY this JSON:\n"
            f'{{"tool_call": {{"name": "tool_name", "args": {{"param": "value"}}}}}}\n'
            f"If no tool is needed, respond normally."
        )

        messages = tool_history_text(messages)   # 폴백은 일반 채팅 호출 — 도구 구조를 글로 편다

        # Inject into system message
        for msg in messages:
            if msg.role == "system":
                msg.content += tool_prompt
                break
        else:
            messages.insert(0, LLMMessage(role="system", content=tool_prompt))

        # 이 폴백은 invoke_with_tools → _dispatch_with_tools 로만 들어오고, 거기서
        # 도구 경로로 이미 1건 셌다. 아래 invoke_messages 가 같은 호출을 또 세므로
        # **부르기 전에** 되돌린다 — 뒤에 되돌리면 상한 직전 호출이 2건으로 보여
        # 그 자리에서 잘린다(거짓 차단).
        try:
            from .guardrails import refund_llm_call
            refund_llm_call("tools")
        except Exception:
            pass
        response = await self.invoke_messages(messages, **kwargs)
        # invoke_messages 가 예산·메트릭을 이미 처리했다는 표시 —
        # invoke_with_tools 가 이 호출을 한 번 더 기록하지 않게 한다.
        try:
            response._counted_by_messages = True
        except Exception:
            pass

        # Parse tool_call from JSON response. 정규식으로 끝을 찾으면 args 가 객체일 때 첫 "}}" 에서 끊겨
        # 호출이 글로 돌아갔다(2026-11-17) — JSON 해석기에게 끝을 맡긴다.
        text = response.content or ""
        at = text.find('{"tool_call"')
        while at != -1:
            try:
                data, _ = json.JSONDecoder().raw_decode(text[at:])
                tc_data = data["tool_call"]
                response.tool_calls = [ToolCall(name=tc_data["name"], args=tc_data.get("args") or {})]
                response.content = ""  # Tool call, no text
                break
            except Exception:
                at = text.find('{"tool_call"', at + 1)

        return response

    async def _call_openai(self, messages: List[LLMMessage], **kwargs) -> LLMResponse:
        """OpenAI API 호출 — native chat.completions 단일 경로 (langchain 제거)."""
        try:
            from openai import AsyncOpenAI
            import os

            # 프록시 환경변수 임시 제거
            proxy_env_vars = ['HTTP_PROXY', 'HTTPS_PROXY', 'http_proxy', 'https_proxy', 'ALL_PROXY', 'all_proxy']
            old_proxy_values = {}

            for var in proxy_env_vars:
                if var in os.environ:
                    old_proxy_values[var] = os.environ[var]
                    del os.environ[var]

            try:
                # initialize()의 클라이언트 재사용 (없으면 생성 — 테스트 주입 용이)
                if self._client is not None:
                    direct_client = self._client
                else:
                    _dc_kwargs = {"api_key": self.api_key}
                    if self.base_url:
                        _dc_kwargs["base_url"] = self.base_url
                    direct_client = AsyncOpenAI(**_dc_kwargs)
                
                # 메시지 형식 변환
                api_messages = []
                for msg in messages:
                    api_messages.append({
                        "role": msg.role,
                        "content": msg.content
                    })
                
                # API 호출
                response = await self._adapting(lambda: direct_client.chat.completions.create(
                    model=self.model,
                    messages=api_messages,
                    **self._sampling(kwargs),
                    **self._request_extra(kwargs),
                ))
                
                return LLMResponse(
                    content=self._clean_content(response.choices[0].message.content),
                    provider=self.provider,
                    model=self.model,
                    usage=response.usage.dict() if response.usage else None,
                    raw_response=response
                )
                
            finally:
                # 프록시 환경변수 복원
                for var, value in old_proxy_values.items():
                    os.environ[var] = value
            
        except Exception as e:
            logger.error(f"OpenAI API call failed: {e}")
            raise
    
    async def _call_google(self, messages: List[LLMMessage], **kwargs) -> LLMResponse:
        """Google API 호출"""
        
        try:
            # 시스템 메시지와 사용자 메시지 분리
            system_instruction = None
            contents = []
            
            for msg in messages:
                if msg.role == "system":
                    system_instruction = msg.content
                elif msg.role == "user":
                    contents.append(msg.content)
                elif msg.role == "assistant":
                    # assistant 메시지는 대화 히스토리로 처리 (필요시 구현)
                    contents.append(f"Assistant: {msg.content}")
            
            # 마지막 사용자 메시지만 사용 (Google API는 단일 컨텐츠 전송)
            if contents:
                final_content = contents[-1]
            else:
                final_content = "안녕하세요"
            
            logger.debug(f"Google API call - model: {self.model}, content: {final_content[:100]}...")
            
            # Google Gemini API 호출
            config = types.GenerateContentConfig(
                temperature=self.temperature,
                max_output_tokens=kwargs.get('max_tokens', self.max_tokens) or 8192,  # 기본값 8192
            )
            
            if system_instruction:
                config.system_instruction = system_instruction
                logger.debug(f"System instruction: {system_instruction[:100]}...")
            
            logger.debug(f"max_output_tokens: {config.max_output_tokens}")
            
            # 동기 호출 (Google genai 라이브러리가 현재 비동기를 지원하지 않음)
            import asyncio
            loop = asyncio.get_event_loop()
            
            def sync_call():
                try:
                    return self._client.models.generate_content(
                        model=self.model,
                        config=config,
                        contents=final_content
                    )
                except Exception as e:
                    logger.error(f"Google API call error: {e}")
                    logger.error(f"Error type: {type(e).__name__}")
                    logger.error(f"API key: {'set' if self.api_key else 'not set'}")
                    logger.error(f"Model: {self.model}")
                    raise
            
            response = await loop.run_in_executor(None, sync_call)
            
            # 응답 디버깅
            logger.debug(f"Google API response type: {type(response)}")
            
            # 응답에서 텍스트 추출
            response_text = ""
            
            # 먼저 text 속성 확인
            if hasattr(response, 'text') and response.text:
                response_text = response.text
                logger.debug(f"response.text length: {len(response_text)} chars")
                logger.debug(f"response.text preview: {response_text[:200] if response_text else 'EMPTY'}")
            
            # text가 없으면 candidates 확인
            if not response_text and hasattr(response, 'candidates'):
                # candidates가 있는 경우
                logger.debug("response.text is empty, reading candidates...")
                logger.debug(f"candidates: {len(response.candidates) if response.candidates else 0}")
                if response.candidates and len(response.candidates) > 0:
                    candidate = response.candidates[0]
                    if hasattr(candidate, 'content'):
                        if hasattr(candidate.content, 'parts'):
                            parts = candidate.content.parts
                            if parts and len(parts) > 0:
                                response_text = parts[0].text if hasattr(parts[0], 'text') else str(parts[0])
                        else:
                            response_text = str(candidate.content)
                    elif hasattr(candidate, 'text'):
                        response_text = candidate.text
                    logger.debug(f"from candidates: {len(response_text)} chars")
            
            if not response_text:
                logger.warning(f"No text in the response: {response}")
            else:
                logger.debug(f"Google API answered: {len(response_text)} chars")
            
            return LLMResponse(
                content=response_text or "",
                provider=self.provider,
                model=self.model,
                raw_response=response
            )
            
        except Exception as e:
            # 상세한 오류 정보 로깅
            logger.error("Google API call failed:")
            logger.error(f"  Error type: {type(e).__name__}")
            logger.error(f"  Message: {str(e)}")
            logger.error(f"  Model: {self.model}")
            logger.error(f"  API key: {'set' if self.api_key else 'not set'}")
            
            # 가능한 해결책 제안
            if "authentication" in str(e).lower() or "api_key" in str(e).lower():
                logger.error("  Fix: check the GOOGLE_API_KEY environment variable.")
            elif "quota" in str(e).lower() or "limit" in str(e).lower():
                logger.error("  Fix: you may have hit a rate limit. Try again in a moment.")
            elif "model" in str(e).lower():
                logger.error("  Fix: check the model name.")
            else:
                logger.error("  Fix: check the network, or the key in Google AI Studio.")
            
            raise
    
    @staticmethod
    def _extract_token_usage(response: LLMResponse) -> Dict[str, int]:
        """LLM 응답에서 토큰 사용량 추출.

        Google Gemini: response.raw_response.usage_metadata
        OpenAI: response.raw_response.usage
        Anthropic: response.raw_response.usage
        """
        result = {"input": 0, "output": 0}
        try:
            raw = response.raw_response if hasattr(response, 'raw_response') else None
            if raw is None:
                return result

            # Google Gemini
            if hasattr(raw, 'usage_metadata'):
                um = raw.usage_metadata
                result["input"] = getattr(um, 'prompt_token_count', 0) or 0
                result["output"] = getattr(um, 'candidates_token_count', 0) or 0
                return result

            # OpenAI / Anthropic
            if hasattr(raw, 'usage'):
                usage = raw.usage
                if hasattr(usage, 'prompt_tokens'):
                    result["input"] = usage.prompt_tokens or 0
                    result["output"] = usage.completion_tokens or 0
                elif hasattr(usage, 'input_tokens'):
                    result["input"] = usage.input_tokens or 0
                    result["output"] = usage.output_tokens or 0
                return result

            # Dict fallback
            if isinstance(raw, dict):
                usage = raw.get('usage', {})
                result["input"] = usage.get('prompt_tokens', usage.get('input_tokens', 0))
                result["output"] = usage.get('completion_tokens', usage.get('output_tokens', 0))

        except Exception:
            pass
        return result

    async def _call_anthropic(self, messages: List[LLMMessage], **kwargs) -> LLMResponse:
        """Anthropic API 호출 — native AsyncAnthropic (langchain 제거).

        Anthropic Messages API 계약: system 은 messages 배열이 아니라
        별도 top-level 파라미터로 전달한다.
        """
        system_parts = [m.content for m in messages if m.role == "system"]
        api_messages = [
            {"role": m.role, "content": m.content}
            for m in messages
            if m.role in ("user", "assistant")
        ]
        _kwargs = {
            "model": self.model,
            "messages": api_messages,
        }
        if system_parts:
            _kwargs["system"] = "\n\n".join(system_parts)

        response = await self._adapting(lambda: self._client.messages.create(
            **_kwargs, **self._sampling(kwargs, default_tokens=1024)))
        content = "".join(
            getattr(block, "text", "") for block in (response.content or [])
        )
        usage = getattr(response, "usage", None)
        return LLMResponse(
            content=content,
            provider=self.provider,
            model=self.model,
            usage={
                "input_tokens": getattr(usage, "input_tokens", None),
                "output_tokens": getattr(usage, "output_tokens", None),
            } if usage else None,
            raw_response=response,
        )

    # (구 _call_ollama 는 OpenAI-호환 통합으로 _call_openai 에 흡수 — 2026-07-07)
    
    def get_langchain_client(self):
        """LangChain 호환 래퍼 반환 (deprecated — 하위 호환용).

        2026-07-07 전면 native 화 이후 내부에 langchain 클라이언트는 없다.
        모든 프로바이더에 대해 ainvoke 호환 래퍼(GoogleLangChainWrapper —
        이름과 달리 langchain 미의존 duck-typing)를 반환한다.
        신규 코드는 invoke/invoke_messages 를 직접 사용할 것.
        """
        if not self._initialized:
            raise ValueError("The client is not initialized. Call `await client.initialize()` first.")
        return GoogleLangChainWrapper(self)
    
    @classmethod
    def create_openai(cls, model: str = "gpt-4o-mini", temperature: float = 0.7, **kwargs) -> 'LLMClient':
        """OpenAI 클라이언트 생성 단축 메서드"""
        return cls(provider="openai", model=model, temperature=temperature, **kwargs)
    
    @classmethod
    def create_google(cls, model: str = None, temperature: float = 0.7, **kwargs) -> 'LLMClient':
        """Google 클라이언트 생성 단축 메서드"""
        return cls(provider="google", model=model, temperature=temperature, **kwargs)
    
    @classmethod
    def create_anthropic(cls, model: str = None, temperature: float = 0.7, **kwargs) -> 'LLMClient':
        """Anthropic 클라이언트 생성 단축 메서드"""
        return cls(provider="anthropic", model=model, temperature=temperature, **kwargs)
    
    @classmethod
    def create_ollama(cls, model: str = "llama3.1", temperature: float = 0.7, **kwargs) -> 'LLMClient':
        """Ollama 클라이언트 생성 단축 메서드"""
        return cls(provider="ollama", model=model, temperature=temperature, **kwargs)


# 편의 함수들
async def create_llm_client(
    provider: Optional[str] = None,
    model: Optional[str] = None,
    temperature: float = 0.7,
    **kwargs
) -> LLMClient:
    """LLM 클라이언트 생성 및 초기화 (기본값: 설정한 제공사, 없으면 키가 있는 제공사)"""
    client = LLMClient(provider=provider, model=model, temperature=temperature, **kwargs)
    await client.initialize()
    return client


def get_available_providers() -> List[str]:
    """사용 가능한 프로바이더 목록 반환"""
    return [provider for provider, available in _PROVIDERS_AVAILABLE.items() if available]


def is_provider_available(provider: str) -> bool:
    """특정 프로바이더 사용 가능 여부 확인"""
    return _PROVIDERS_AVAILABLE.get(provider.lower(), False)


# 설정 관리 함수들
def register_google_provider(api_key_env: str = "GOOGLE_API_KEY"):
    """Google 프로바이더 등록"""
    from .llm_settings import register_provider
    return register_provider(
        provider_name="google",
        api_key_env=api_key_env,
        default_model=_get_default_model("google"),
        fallback_model=_get_default_model("google")
    )


def register_anthropic_provider(api_key_env: str = "ANTHROPIC_API_KEY"):
    """Anthropic 프로바이더 등록"""
    from .llm_settings import register_provider
    return register_provider(
        provider_name="anthropic",
        api_key_env=api_key_env,
        default_model=_get_default_model("anthropic"),
        fallback_model=_get_default_model("anthropic")
    )


def register_ollama_provider():
    """Ollama 프로바이더 등록"""
    from .llm_settings import register_provider
    return register_provider(
        provider_name="ollama",
        api_key_env="",  # Ollama는 API 키가 필요 없음
        default_model="llama2",
        fallback_model="mistral"
    )


# ─── Convenience: one-shot LLM call ─────────────────


async def quick_llm(
    prompt: str,
    provider: Optional[str] = None,
    model: str = None,
    temperature: float = 0.7,
    system_prompt: Optional[str] = None,
    max_tokens: int = 4000,
) -> str:
    """
    One-shot LLM call. Creates client, initializes, calls, returns content string.

    No setup required. Perfect for services that just need a quick LLM call
    without managing client lifecycle.

    Args:
        prompt: User prompt
        provider: LLM provider (google, openai, anthropic, ollama). Default: the configured one, or the one you have a key for
        model: Model name
        temperature: Creativity (0.0-2.0)
        system_prompt: Optional system instruction
        max_tokens: Maximum response tokens

    Returns:
        Response content as string

    Usage:
        from logosai.utils.llm_client import quick_llm

        answer = await quick_llm("What is 2+2?")
        answer = await quick_llm("Translate: hello", provider="openai", model="gpt-4o-mini")
    """
    client = LLMClient(
        provider=provider,
        model=model,
        temperature=temperature,
        max_tokens=max_tokens,
    )
    await client.initialize()

    if system_prompt:
        messages = [
            LLMMessage(role="system", content=system_prompt),
            LLMMessage(role="user", content=prompt),
        ]
        response = await client.invoke_messages(messages)
    else:
        response = await client.invoke(prompt)

    return response.content


# 하위 호환성을 위한 별칭
LLM = LLMClient  # 기존 코드에서 LLM으로 사용하던 경우