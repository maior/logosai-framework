"""자동 관측(auto-observability) — 표준 default 경험 (P0-1, 2026-07-06).

표준 준비도 진단 G3 해소: 평범한 에이전트도 "그냥 만들면" LogosPulse 에
관측 신호가 뜨도록, base process() 를 관측 래퍼로 감싼다.

설계 원칙:
  - fire-and-forget: 관측이 실패해도 에이전트 실행을 절대 막지 않는다.
  - opt-out: env LOGOSAI_AUTO_OBSERVE=false 또는 agent._auto_observe=False.
  - 중첩 정합: TraceSpan 은 ContextVar 로 자동 중첩(ACP root 하위 child /
    standalone 시 root). execution 레코드는 **부모 trace 가 없을 때만** emit
    → ACP 런타임이 이미 execution 을 소유하는 경로에서 이중 emit 방지.
  - 무침습: process() 시그니처·호출부 불변. 서브클래스가 정의한 process 만 1회 래핑.

pulse_client / trace_span 은 지연 import (순환 import·선택 의존성 회피).
"""
from __future__ import annotations

import functools
import os
import time
from typing import Any, Callable, Optional

try:  # 예산 초과 예외 — guardrails 미가용 시에도 except 절이 유효하도록 fallback
    from logosai.utils.guardrails import HarnessBudgetExceeded as _HarnessBudgetExceeded
except Exception:  # noqa: BLE001
    class _HarnessBudgetExceeded(Exception):
        pass


def auto_observe_enabled(agent: Any) -> bool:
    """이 에이전트에 자동 관측을 적용할지. attr opt-out > env(기본 on)."""
    if getattr(agent, "_auto_observe", None) is False:
        return False
    return os.getenv("LOGOSAI_AUTO_OBSERVE", "true").lower() == "true"


def start_agent_span(agent_id: str, query: Any, harness_meta: Optional[dict] = None):
    """에이전트 실행 root/child span 시작. 실패해도 None 반환(비침습).

    harness_meta 를 span metadata 에 실어 보내는 이유(2026-08-03): 하네스 한도는
    **에이전트 프로세스의 env** 로 정해지는데, 관측 쪽(Pulse)은 그 env 를 볼 수 없다.
    한도를 모르면 "실행시간이 한도에 얼마나 근접했나"를 판정할 수 없고, 더 나쁘게는
    '차단 0건'이 정상인지 계측이 죽은 건지 구분할 수 없다. 이미 보내는 payload 에
    필드 몇 개를 얹는 것뿐이라 새 이벤트를 쏟지 않는다.
    """
    try:
        from logosai.utils.trace_span import TraceSpan
        return TraceSpan.start(
            name=f"agent.{agent_id}",
            agent_id=str(agent_id),
            input_text=str(query)[:500],
            stage="agent",
            metadata=dict(harness_meta or {}),
        )
    except Exception:
        return None


def emit_agent_execution(agent_id: str, query: Any, success: bool,
                         duration_ms: float, output: str = "",
                         error: Optional[str] = None) -> None:
    """execution 레코드 fire-and-forget 전송. 절대 raise 안 함."""
    try:
        from logosai.utils.pulse_client import send_execution_bg
        send_execution_bg(
            agent_id=str(agent_id),
            agent_name=str(agent_id),
            query=str(query)[:500],
            success=bool(success),
            duration_ms=float(duration_ms),
            error_message=str(error or ""),
        )
    except Exception:
        pass


#: 에이전트별 한도 재정의 resolver — 호스트(ACP 등)가 꽂는 **운영자 계층** (2026-08-03).
#:
#: 왜 훅인가 — 30일 실측에서 한도에 근접한 상위 4개가 전부 데스크톱·문서 계열이었다
#: (desktop_agent 101.8s = 한도의 84.8%). PowerPoint 를 몰고 Word 를 만드는 일은
#: 본성상 느린데, 1초에 끝나는 calculator 와 같은 120초를 쓰고 있었다. 성격이 다른
#: 121개가 한 한도를 공유하는 것이 문제였다.
#:
#: 그렇다고 `logosai` 가 저장소를 알면 안 된다 — SDK 는 어디서든 돌아야 한다.
#: 그래서 훅만 노출하고 구현은 호스트가 꽂는다(이 저장소의 "Judge ABC = 교체 이음새"
#: 패턴과 같다). 미등록이 기본값이라 꽂지 않으면 동작은 이전과 완전히 동일하다.
_harness_override_resolver: Optional[Any] = None


def set_harness_override_resolver(fn: Optional[Any]) -> None:
    """에이전트별 한도 재정의 resolver 등록. `None` 이면 해제.

    fn(agent_id: str) -> dict | None
      dict 키(전부 선택): timeout_s(float) · max_llm_calls(int) · max_tokens(int)

    ⚠️ resolver 는 **실행을 막을 권한이 없다.** 예외를 던지든 쓰레기를 주든
    조용히 무시되고 다음 단계(env→기본값)로 간다. 저장소가 죽었다고 에이전트가
    멈추면, 편의를 위해 넣은 계층이 가용성을 떨어뜨리는 셈이 된다.
    """
    global _harness_override_resolver
    _harness_override_resolver = fn


def harness_agent_id(agent: Any) -> str:
    """resolver 조회와 span 기록에 **같은 id** 를 쓰기 위한 단일 출처.

    이게 어긋나면 운영자는 `desktop_agent` 에 재정의를 걸고 resolver 는
    `DesktopAgent` 를 찾는다 — 아무 오류 없이 그냥 안 먹는, 가장 나쁜 실패다.
    """
    return str(getattr(agent, "id", None) or type(agent).__name__)


def _override_for(agent: Any) -> Optional[dict]:
    """등록된 resolver 에게 재정의를 묻는다. 무엇이 잘못되든 None.

    실행당 최대 2회 호출된다(타임아웃 1회 + 예산 1회). 호스트가 캐시할 것을
    전제한다 — resolve_* 는 실행마다 불린다.
    """
    fn = _harness_override_resolver
    if fn is None:
        return None
    try:
        ov = fn(harness_agent_id(agent))
    except Exception:
        return None          # 저장소 장애 → 재정의만 없던 일. 실행은 그대로.
    return ov if isinstance(ov, dict) else None


def _positive(v: Any, cast) -> Optional[Any]:
    """양수만 통과. 쓰레기(문자열·None·bool·0·음수)는 None → 다음 단계로.

    저장소가 오염돼도 실행 한도가 이상해지면 안 된다.
    bool 을 막는 이유: `float(True) == 1.0` 이라 `timeout_s: true` 가 1초가 된다.
    """
    if isinstance(v, bool) or v is None:
        return None
    try:
        n = cast(v)
    except (TypeError, ValueError):
        return None
    return n if n > 0 else None


def resolve_harness(agent: Any):
    """이 에이전트에 하네스(실행 타임아웃)를 적용할지 + 타임아웃 초.

    반환: (enabled, timeout_s). 우선순위(docs/tracks.md §1 동결):
      - agent._harness is False → 미적용.
      - env LOGOSAI_HARNESS in {off,false,0,no} → 미적용.
      - agent._harness=숫자(초) 또는 {"timeout_s": n} → 그 값.  ← 코드가 왕
      - 재정의 resolver 의 timeout_s → 그 값.                   ← 운영자 계층
      - 아니면 env LOGOSAI_HARNESS_TIMEOUT(기본 120초).

    opt-out 두 줄이 재정의보다 **위**인 것은 의도다. 재정의로 하네스를 되살릴 수
    있으면 코드의 명시적 거부(`_harness=False`)가 무의미해진다.
    """
    h = getattr(agent, "_harness", None)
    if h is False:
        return (False, 0.0)
    if os.getenv("LOGOSAI_HARNESS", "on").lower() in ("off", "false", "0", "no"):
        return (False, 0.0)
    timeout: Optional[float] = None
    if isinstance(h, (int, float)) and not isinstance(h, bool) and h > 0:
        timeout = float(h)
    elif isinstance(h, dict) and h.get("timeout_s"):
        timeout = float(h["timeout_s"])
    if timeout is None:
        ov = _override_for(agent)
        if ov is not None:
            timeout = _positive(ov.get("timeout_s"), float)
    if timeout is None:
        try:
            timeout = float(os.getenv("LOGOSAI_HARNESS_TIMEOUT", "120"))
        except (TypeError, ValueError):
            timeout = 120.0
    return (True, timeout)


def _timeout_response(agent_id: str, timeout_s: float):
    """하네스 타임아웃 시 graceful AgentResponse.error (매달리지 않음)."""
    from logosai.agent_types import AgentResponse
    return AgentResponse.error(
        f"harness timeout: agent '{agent_id}' exceeded {timeout_s}s budget"
    )


def resolve_harness_budget(agent: Any):
    """실행당 LLM 호출/토큰 상한 결정. (max_calls, max_tokens), 미설정은 None.

    소스: _harness dict(max_llm_calls/max_tokens) > **재정의 resolver** >
    env(LOGOSAI_HARNESS_MAX_CALLS/LOGOSAI_HARNESS_MAX_TOKENS) > 기본(25/200000).
    호출부는 harness enabled 일 때만 부른다(opt-out 은 resolve_harness 가 게이트).

    두 항목을 **따로** 채운다 — 재정의가 `max_llm_calls` 만 줬다면 토큰 상한은
    env·기본값을 그대로 따른다. 부분 재정의가 나머지를 지우면 안 된다.
    """
    max_calls: Optional[int] = None
    max_tokens: Optional[int] = None
    h = getattr(agent, "_harness", None)
    if isinstance(h, dict):
        if h.get("max_llm_calls") is not None:
            max_calls = int(h["max_llm_calls"])
        if h.get("max_tokens") is not None:
            max_tokens = int(h["max_tokens"])
    if max_calls is None or max_tokens is None:
        ov = _override_for(agent)
        if ov is not None:
            if max_calls is None:
                max_calls = _positive(ov.get("max_llm_calls"), int)
            if max_tokens is None:
                max_tokens = _positive(ov.get("max_tokens"), int)
    if max_calls is None:
        try:
            max_calls = int(os.getenv("LOGOSAI_HARNESS_MAX_CALLS", "25"))
        except (TypeError, ValueError):
            max_calls = 25
    if max_tokens is None:
        try:
            max_tokens = int(os.getenv("LOGOSAI_HARNESS_MAX_TOKENS", "200000"))
        except (TypeError, ValueError):
            max_tokens = 200000
    # 0/음수 → 무제한(None)
    max_calls = max_calls if (max_calls and max_calls > 0) else None
    max_tokens = max_tokens if (max_tokens and max_tokens > 0) else None
    return (max_calls, max_tokens)


def _budget_response(agent_id: str, exc: Exception):
    """하네스 예산(호출/토큰) 초과 시 graceful AgentResponse.error."""
    from logosai.agent_types import AgentResponse
    return AgentResponse.error(
        f"harness budget: agent '{agent_id}' {exc}"
    )


def _budget_kind(message: str) -> str:
    """예산 초과 메시지 → 어느 상한에 걸렸나 ('calls' | 'tokens' | 'unknown').

    guardrails 가 내는 문구('LLM call budget exceeded' / 'token budget exceeded')
    를 그대로 분류한다. 문구가 바뀌면 unknown 으로 떨어질 뿐 발행은 유지된다.
    """
    m = str(message or "").lower()
    if "call budget" in m:
        return "calls"
    if "token budget" in m:
        return "tokens"
    return "unknown"


def emit_harness_block(kind: str, agent_id: str, detail: str,
                       payload: Optional[dict] = None) -> None:
    """하네스가 실행을 잘랐다는 사실을 런타임 이벤트로 발행 (2026-08-03).

    이 발행이 없던 동안 하네스는 '보이지 않는 가드레일'이었다 — 타임아웃으로
    잘린 실행이 span 에 status=error 로만 남아 일반 오류와 구분되지 않았고,
    ACP 경로에서는 execution 레코드조차 나가지 않았다(부모 trace 존재 시 미발행).

    **전이에서만 발행**한다: 정상 실행은 이 함수를 지나지 않는다. 차단이 일어난
    순간에만 호출되므로 정상 트래픽마다 이벤트가 쏟아질 여지가 없다.
    fire-and-forget — 발행이 실패해도 에이전트 실행을 절대 막지 않는다.
    """
    try:
        from logosai.utils.pulse_client import send_event_bg
        body = {"agent_id": str(agent_id), "detail": str(detail)[:300]}
        body.update(payload or {})
        send_event_bg(
            f"harness.{kind}",
            source="logosai.harness",
            agent_id=str(agent_id),
            # 차단은 크래시가 아니라 '의도된 절단'이다. 그러나 사용자 요청은
            # 미완으로 끝났으므로 info 가 아닌 warning.
            severity="warning",
            payload=body,
        )
    except Exception:
        pass


def _current_trace_id() -> Optional[str]:
    try:
        from logosai.utils.trace_span import get_current_trace_id
        return get_current_trace_id()
    except Exception:
        return None


def _budget_hook(name: str):
    """guardrails 의 예산 함수를 부른다. 예산이 없으면 no-op. 절대 예외를 내지 않는다."""
    try:
        from logosai.utils import guardrails as _gr
        if not _gr.budget_active():
            return None
        return getattr(_gr, name)()
    except Exception:  # noqa: BLE001
        return None


def observe_process(process_fn: Callable) -> Callable:
    """async process(self, query, context=None) 를 관측 래핑.

    이미 래핑된 함수(_logos_observed)는 그대로 반환(이중 래핑 방지).
    """
    if getattr(process_fn, "_logos_observed", False):
        return process_fn

    @functools.wraps(process_fn)
    async def _wrapped(self, query, context=None):
        import asyncio as _aio
        observe = auto_observe_enabled(self)
        h_enabled, h_timeout = resolve_harness(self)
        # 둘 다 off → 원본 그대로 (오버헤드 0).
        if not observe and not h_enabled:
            return await process_fn(self, query, context)

        # resolver 조회와 같은 함수를 쓴다 — 둘이 어긋나면 재정의가 조용히 안 먹는다.
        agent_id = harness_agent_id(self)
        # 부모 trace 유무는 span 시작 '전에' 판정 (start 가 ContextVar 를 세팅하므로).
        had_parent = _current_trace_id() is not None
        # 실행 예산(호출/토큰 상한) — harness 활성 시에만. begin 은 wait_for
        # 태스크 생성 '전' 바깥 컨텍스트에서 (caps 가 복사되어 하위 호출에 보임).
        budget_tok = None
        max_calls = max_tokens = None
        if h_enabled:
            try:
                from logosai.utils.guardrails import begin_execution_budget
                max_calls, max_tokens = resolve_harness_budget(self)
                # agent_id 를 넘기는 이유: 신규 경로의 would_block 이벤트를 guardrails 가
                # 발행하는데, 거기서는 어느 에이전트인지 알 길이 없다.
                budget_tok = begin_execution_budget(max_calls, max_tokens,
                                                    agent_id=agent_id)
            except Exception:
                budget_tok = None
        # 유효 한도를 span 에 실어 관측 쪽이 '한도 대비 실행시간'을 판정할 수 있게.
        # 한도 결정(resolve_harness_budget)이 span 시작보다 앞서야 하므로 순서를 옮겼다.
        h_meta = {}
        if h_enabled:
            h_meta = {"harness_timeout_s": h_timeout,
                      "harness_max_calls": max_calls,
                      "harness_max_tokens": max_tokens}
        span = start_agent_span(agent_id, query, h_meta) if observe else None
        t0 = time.monotonic()
        success, err = True, None
        block_kind = None  # 하네스 차단 종류 — span metadata 로도 남긴다
        usage = {}         # 실행이 끝날 때의 예산 사용량 (span metadata 용)

        async def _run():
            # wait_for 는 본문을 새 태스크에서 돌린다(3.11). 여기서 소유권을 넘겨받지
            # 않으면 본문의 평범한 호출이 '자식 태스크 호출'로 잘못 분류된다.
            # 사용량도 여기서 읽는다 — 바깥 태스크의 정수 계수는 0 인 채다.
            _budget_hook("claim_execution_owner")
            try:
                return await process_fn(self, query, context)
            finally:
                usage.update(_budget_hook("execution_usage") or {})

        try:
            if h_enabled and h_timeout and h_timeout > 0:
                try:
                    return await _aio.wait_for(_run(), timeout=h_timeout)
                except _aio.TimeoutError:
                    # 하네스 타임아웃 — 매달리지 않고 graceful error 반환.
                    success, err = False, f"harness timeout ({h_timeout}s)"
                    block_kind = "timeout"
                    emit_harness_block("timeout", agent_id, err,
                                       {"timeout_s": h_timeout})
                    return _timeout_response(agent_id, h_timeout)
            return await (_run() if budget_tok is not None
                          else process_fn(self, query, context))
        except _HarnessBudgetExceeded as be:  # 호출/토큰 상한 초과 → graceful
            success, err = False, str(be)
            block_kind = "budget"
            emit_harness_block("budget_exceeded", agent_id, err,
                               {"budget_kind": _budget_kind(err),
                                "max_calls": max_calls, "max_tokens": max_tokens})
            return _budget_response(agent_id, be)
        except Exception as e:  # noqa: BLE001 — 성공/실패 관측 후 원래 예외 재전파
            success, err = False, str(e)
            raise
        finally:
            if budget_tok is not None:
                try:
                    from logosai.utils.guardrails import reset_execution_budget
                    reset_execution_budget(budget_tok)
                except Exception:
                    pass
            dur_ms = (time.monotonic() - t0) * 1000.0
            try:
                if span is not None:
                    # 차단이면 사유를 span 본문·metadata 에 남긴다. 예전엔 output=""
                    # 이라 "status=error 인데 왜인지 알 수 없는 span" 만 남았다.
                    meta = {"harness_block": block_kind} if block_kind else {}
                    if usage:
                        meta["harness_usage"] = usage  # 실행당 호출 수가 처음으로 보인다
                    span.end(
                        success=success,
                        output=(err or "") if block_kind else "",
                        metadata=meta or None,
                    )
            except Exception:
                pass
            # execution 레코드는 관측 on + standalone(부모 trace 없음)에서만.
            # (하네스만 on이고 관측 off면 emit 안 함) ACP 이중 emit 방지.
            # emit 자체가 오작동해도 process 결과를 절대 훼손하지 않도록 방어.
            if observe and not had_parent:
                try:
                    emit_agent_execution(agent_id, query, success, dur_ms, error=err)
                except Exception:
                    pass

    _wrapped._logos_observed = True  # type: ignore[attr-defined]
    return _wrapped


def _stream_mode() -> str:
    """LOGOSAI_HARNESS_STREAM — 판정은 guardrails 한 곳. 못 읽으면 off(예전 동작)."""
    try:
        from logosai.utils.guardrails import stream_mode
        return stream_mode()
    except Exception:  # noqa: BLE001
        return "off"


def observe_stream(stream_fn: Callable) -> Callable:
    """async generator process_stream(self, query, context=None) 를 하네스로 감싼다.

    실측(2026-11-10): 타임아웃 2초에 4초짜리 스트림이 끝까지 돌았다 —
    `__init_subclass__` 가 process 만 감쌌기 때문이다. 스트림 안의 LLM 호출도
    예산 밖이었다.

    LOGOSAI_HARNESS_STREAM 을 따른다(없으면 observe. 없고 LOGOSAI_HARNESS_NEW_PATHS 를
    명시했으면 그 값 — 하위 호환). 도구 경로의 기본값(enforce)과는 별개다:
      - off / 하네스 비활성 → 원본을 그대로 흘린다.
      - observe(기본) → 세고, 넘으면 `harness.would_block` 1회. 끊지 않는다.
      - enforce → 타임아웃·예산 초과에서 끊고 error 이벤트 하나로 끝낸다.

    이미 감싼 함수(_logos_stream_observed)는 그대로 반환(이중 래핑 방지).
    래퍼도 async generator **함수**다 — 호출부가 inspect.isasyncgenfunction 으로
    스트리밍 지원을 판정해도 결과가 바뀌지 않게.
    """
    if getattr(stream_fn, "_logos_stream_observed", False):
        return stream_fn

    @functools.wraps(stream_fn)
    async def _wrapped(self, query, context=None):
        import asyncio as _aio
        h_enabled, h_timeout = resolve_harness(self)
        mode = _stream_mode()
        if not h_enabled or mode == "off":
            async for item in stream_fn(self, query, context):
                yield item
            return

        from logosai.utils import guardrails as _gr
        enforce = mode == "enforce"
        agent_id = harness_agent_id(self)
        has_timeout = bool(h_timeout and h_timeout > 0)
        # 이미 예산이 열려 있으면(process 안에서 부른 스트림) 두 번째를 열지 않는다 —
        # 열면 바깥 실행의 계수가 0 으로 가려진다.
        own_budget = not _gr.budget_active()
        max_calls = max_tokens = None
        if own_budget:
            max_calls, max_tokens = resolve_harness_budget(self)
        resume = None       # 항목 사이에 내려 둔 예산 계수
        warned = False      # observe: 타임아웃 would_block 은 1회
        cut = None          # enforce: ("timeout"|"budget", 메시지)
        inner = stream_fn(self, query, context)
        t0 = time.monotonic()
        try:
            while True:
                # 예산은 **다음 항목을 기다리는 동안에만** 연다. 제너레이터 본문에서
                # 세운 ContextVar 는 소비자 컨텍스트에 남으므로, yield 를 걸쳐 열어 두면
                # 소비자가 항목 사이에 한 LLM 호출까지 이 스트림의 예산에 걸린다.
                # (제너레이터가 다른 컨텍스트에서 정리되면 reset 도 실패해 영영 남는다.)
                tok = None
                if own_budget:
                    try:
                        tok = _gr.begin_execution_budget(
                            max_calls, max_tokens, agent_id=agent_id,
                            observe_only=not enforce, resume=resume)
                    except Exception:  # noqa: BLE001
                        tok = None
                try:
                    if enforce and has_timeout:
                        remaining = h_timeout - (time.monotonic() - t0)
                        if remaining <= 0:
                            cut = ("timeout", f"harness timeout ({h_timeout}s)")
                            break
                        # wait_for 가 아니라 timeout(): 태스크를 갈아타지 않는다.
                        # 스트림이 yield 를 걸쳐 쥔 것(cancel scope 등)이 깨지지 않게.
                        cm = _aio.timeout(remaining)
                        try:
                            async with cm:
                                item = await inner.__anext__()
                        except TimeoutError:
                            if not cm.expired():
                                raise  # 스트림 자신의 TimeoutError — 하네스 차단이 아니다
                            cut = ("timeout", f"harness timeout ({h_timeout}s)")
                            break
                    else:
                        item = await inner.__anext__()
                except StopAsyncIteration:
                    break
                except _HarnessBudgetExceeded as be:
                    if not enforce:
                        raise  # 바깥(process) 예산이 던진 것 — 예전처럼 그쪽 래퍼가 받는다
                    cut = ("budget", str(be))
                    break
                finally:
                    if tok is not None:
                        try:
                            resume = _gr.execution_snapshot()
                            _gr.reset_execution_budget(tok)
                        except Exception:  # noqa: BLE001
                            pass
                if (not enforce and has_timeout and not warned
                        and time.monotonic() - t0 > h_timeout):
                    warned = True
                    emit_harness_block(
                        "would_block", agent_id, f"harness timeout ({h_timeout}s)",
                        {"path": "stream", "budget_kind": "timeout",
                         "timeout_s": h_timeout, "mode": "observe"})
                yield item
        finally:
            try:
                await inner.aclose()
            except BaseException:  # noqa: BLE001 — 정리 실패가 원래 결과를 가리지 않게
                pass
        if cut is None:
            return
        kind, msg = cut
        if kind == "timeout":
            emit_harness_block("timeout", agent_id, msg,
                               {"path": "stream", "timeout_s": h_timeout,
                                "mode": "enforce"})
            text = _timeout_response(agent_id, h_timeout).message
        else:
            emit_harness_block("budget_exceeded", agent_id, msg,
                               {"path": "stream", "budget_kind": _budget_kind(msg),
                                "max_calls": max_calls, "max_tokens": max_tokens,
                                "mode": "enforce"})
            text = f"harness budget: agent '{agent_id}' {msg}"
        # 예외가 아니라 이벤트로 끝낸다 — 스트림 소비자는 type=error 를 이미 다룬다.
        yield {"type": "error", "data": {"error": text}}

    _wrapped._logos_stream_observed = True  # type: ignore[attr-defined]
    return _wrapped
