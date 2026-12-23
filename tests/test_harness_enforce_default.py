"""하네스 기본값을 '세기'에서 '막기'로 — 그리고 도구 제한 시간을 설정으로.

고정 계약:
  G1/G2  LOGOSAI_HARNESS_NEW_PATHS · LOGOSAI_HARNESS_CHILD_TASKS 가 없으면 enforce.
         명시한 observe · off 는 그대로 존중한다.
  G3/G4  상한 3, 매 턴 도구를 부르는 모델 → run_with_tools 가 상한에서 멈추고 실패로 끝난다.
         대조군: observe 를 명시하면 같은 시나리오가 루프 자체 한도까지 돈다.
  G5     자식 태스크(wait_for · gather) 안의 LLM 호출도 같은 쌍.
  G6     mixins/tool_use.tool_timeout() — LOGOSAI_TOOL_TIMEOUT, 기본 10.0.
  G7     도구 실행 wait_for 에 숫자 리터럴 제한 시간이 남아 있지 않다(tool_use · react).
  G8     스트림은 따로다 — LOGOSAI_HARNESS_STREAM, 기본 observe. 값이 전부 없으면 스트림
         안의 도구 경로 · 자식 태스크 호출도 끊기지 않는다(would_block 만). STREAM=enforce,
         또는 STREAM 없이 NEW_PATHS=enforce 를 명시하면(하위 호환) 끊는다.

네트워크 없음: 제공자 호출은 전부 가짜. 부정 단언마다 대조군을 붙였다.
"""
import ast
import asyncio
import inspect
import time
from types import SimpleNamespace

import pytest

from logosai import AgentConfig, LogosAIAgent
from logosai import observability as obs
from logosai.agent_outcome import failure_reason
from logosai.utils import guardrails as gr
from logosai.utils.llm_client import LLMClient, LLMResponse, ToolCall

MSG = [{"role": "user", "content": "q"}]
TOOLS = [{"name": "probe_tool", "description": "probe",
          "parameters": {"x": {"type": "string", "description": "x"}}}]
LOOP_LIMIT = 8            # run_with_tools 자체 반복 한도 — 예산(3)보다 크다
MODE_VARS = ("LOGOSAI_HARNESS_NEW_PATHS", "LOGOSAI_HARNESS_CHILD_TASKS")


def _cfg(name):
    return AgentConfig(name=name, agent_type="custom", description="probe")


def _resp(calls=None):
    raw = SimpleNamespace(usage=SimpleNamespace(prompt_tokens=0, completion_tokens=0))
    return LLMResponse(content="x", provider="google", model="probe", raw_response=raw,
                       tool_calls=calls)


class _FakeLimiter:
    acquired = 0

    async def acquire(self):
        self.acquired += 1


@pytest.fixture
def env(monkeypatch):
    """가짜 제공자(도구 경로는 매 턴 도구를 부른다) + 이벤트 수집 + 전역 가드레일 격리."""
    for k in (*MODE_VARS, "LOGOSAI_HARNESS_STREAM", "LOGOSAI_HARNESS",
              "LOGOSAI_HARNESS_MAX_TOKENS", "LOGOSAI_TOOL_TIMEOUT"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("LOGOSAI_HARNESS_MAX_CALLS", "3")
    monkeypatch.setenv("LOGOSAI_HARNESS_TIMEOUT", "30")
    monkeypatch.setenv("LOGOSAI_PLAYBOOKS", "false")
    st = SimpleNamespace(tools=0, plain=0, events=[], limiter=None)

    async def fake_tools(self, messages, tools, **kw):
        st.tools += 1
        return _resp([ToolCall(name="probe_tool", args={"x": str(st.tools)}, id=f"c{st.tools}")])

    async def fake_plain(self, messages, **kw):
        st.plain += 1
        return _resp()

    async def noop_init(self):
        self._initialized = True

    monkeypatch.setattr(LLMClient, "_dispatch_with_tools", fake_tools)
    monkeypatch.setattr(LLMClient, "_call_google", fake_plain)
    monkeypatch.setattr(LLMClient, "initialize", noop_init)
    monkeypatch.setattr(LLMClient, "_metrics_callback", None)
    limiter, counter = _FakeLimiter(), gr.RequestCallCounter(max_calls=10_000)
    st.limiter = limiter
    monkeypatch.setattr(gr, "get_rate_limiter", lambda: limiter)
    monkeypatch.setattr(gr, "get_request_counter", lambda: counter)
    monkeypatch.setattr(obs, "emit_harness_block",
                        lambda kind, agent_id, detail, payload=None: st.events.append(kind))
    return st


def _llm():
    return LLMClient(provider="google", model="probe")


# ── G1 · G2: 기본값 ──────────────────────────────────────────────────────

@pytest.mark.parametrize("var,fn", zip(MODE_VARS, ("new_paths_mode", "child_tasks_mode")))
def test_mode_defaults_to_enforce_when_unset(monkeypatch, var, fn):
    monkeypatch.delenv(var, raising=False)
    assert getattr(gr, fn)() == "enforce"


@pytest.mark.parametrize("var,fn", zip(MODE_VARS, ("new_paths_mode", "child_tasks_mode")))
@pytest.mark.parametrize("value", ["observe", "off", "enforce", " Observe "])
def test_explicit_mode_is_still_honoured(monkeypatch, var, fn, value):
    """대조군 — 기본값을 바꿔도 명시한 값은 그대로 읽힌다(오늘도 통과)."""
    monkeypatch.setenv(var, value)
    assert getattr(gr, fn)() == value.strip().lower()


# ── G3 · G4: 도구 경로 (실제 run_with_tools) ─────────────────────────────

def _tool_loop_agent(ran):
    async def probe_tool(x):
        ran.append(x)
        return f"value {x}"

    class Loop(LogosAIAgent):
        async def process(self, query, context=None):
            return await self.run_with_tools(query, TOOLS, {"probe_tool": probe_tool},
                                             max_iterations=LOOP_LIMIT)

        async def recall_as_context(self, query="", top_k=3):
            return ""

    a = Loop(_cfg("enforce_default_tools"))
    a.initialized, a._llm = True, _llm()
    return a


async def test_tool_loop_stops_at_budget_when_env_unset(env):
    ran = []
    r = await _tool_loop_agent(ran).process("q")
    assert 1 <= env.tools <= 3               # 4번째 호출은 제공자에 닿지 못했다
    assert failure_reason(r)                 # 성공으로 나가지 않는다
    assert "harness budget" in str(r.message)
    assert "budget_exceeded" in env.events and "would_block" not in env.events


async def test_tool_loop_runs_to_its_own_limit_when_observe_is_explicit(env, monkeypatch):
    """대조군 — 이 시나리오는 실제로 예산(3)을 넘는다. observe 는 끊지 않는다."""
    monkeypatch.setenv("LOGOSAI_HARNESS_NEW_PATHS", "observe")
    ran = []
    r = await _tool_loop_agent(ran).process("q")
    assert env.tools == LOOP_LIMIT and len(ran) == LOOP_LIMIT
    assert "harness budget" not in str(r.message)
    assert f"no final answer within {LOOP_LIMIT} iterations" in failure_reason(r)
    assert "would_block" in env.events and "budget_exceeded" not in env.events


# ── G5: 자식 태스크 경로 ─────────────────────────────────────────────────

def _child_agent(shape):
    class Kids(LogosAIAgent):
        async def process(self, query, context=None):
            llm = _llm()
            if shape == "wait_for":
                for _ in range(10):
                    await asyncio.wait_for(llm.invoke_messages(MSG, _max_retries=0), 5)
            else:
                await asyncio.gather(*[llm.invoke_messages(MSG, _max_retries=0) for _ in range(10)])
            return "done"
    return Kids(_cfg("enforce_default_children"))


@pytest.mark.parametrize("shape", ["wait_for", "gather"])
async def test_child_task_calls_stop_at_budget_when_env_unset(env, shape):
    r = await _child_agent(shape).process("q")
    assert 1 <= env.plain <= 3
    assert failure_reason(r)
    assert "harness budget" in str(getattr(r, "message", r))
    assert "budget_exceeded" in env.events


@pytest.mark.parametrize("shape", ["wait_for", "gather"])
async def test_child_task_calls_all_run_when_observe_is_explicit(env, monkeypatch, shape):
    """대조군 — 같은 본문이 상한을 넘긴다(10회). observe 는 세기만 한다."""
    monkeypatch.setenv("LOGOSAI_HARNESS_CHILD_TASKS", "observe")
    r = await _child_agent(shape).process("q")
    assert r == "done" and env.plain == 10
    assert not failure_reason(r)
    assert "would_block" in env.events and "budget_exceeded" not in env.events


# ── G6: 도구 제한 시간 ───────────────────────────────────────────────────

@pytest.mark.parametrize("value,expected", [
    (None, 10.0), ("0.1", 0.1), ("45", 45.0), (" 2.5 ", 2.5),
    ("", 10.0), ("abc", 10.0), ("0", 10.0), ("-3", 10.0),
])
def test_tool_timeout_reads_env_with_safe_fallback(monkeypatch, value, expected):
    from logosai.mixins import tool_use
    if value is None:
        monkeypatch.delenv("LOGOSAI_TOOL_TIMEOUT", raising=False)
    else:
        monkeypatch.setenv("LOGOSAI_TOOL_TIMEOUT", value)
    got = tool_use.tool_timeout()            # 지금은 AttributeError — 아직 없는 함수
    assert isinstance(got, float) and got == expected


class _Reply:
    def __init__(self, content="", calls=()):
        self.content, self.tool_calls, self.has_tool_calls = content, list(calls), bool(calls)


class _ScriptLLM:
    """한 번 도구를 부르고, 그다음 최종 답을 낸다. 모델이 본 메시지를 남긴다."""
    max_tokens = 4000

    def __init__(self):
        self.seen = []

    async def invoke_with_tools(self, messages, tools=None):
        self.seen.append([dict(m) for m in messages])
        if len(self.seen) == 1:
            return _Reply("", [ToolCall(name="probe_tool", args={"x": "1"}, id="c1")])
        return _Reply("final answer")


async def _run_sleepy_tool(sleep_s):
    async def probe_tool(x):
        await asyncio.sleep(sleep_s)
        return "slept fine"

    class A(LogosAIAgent):
        async def process(self, query, context=None):
            return None

        async def recall_as_context(self, query="", top_k=3):
            return ""

    a = A(_cfg("tool_timeout_probe"))
    a.initialized, a._llm = True, _ScriptLLM()
    t0 = time.monotonic()
    r = await a.run_with_tools("q", TOOLS, {"probe_tool": probe_tool})
    told = [m["content"] for m in a._llm.seen[-1] if m.get("role") == "tool"]
    return r, told, a._tool_metrics["probe_tool"], time.monotonic() - t0


async def test_slow_tool_is_reported_as_timeout_under_configured_limit(env, monkeypatch):
    monkeypatch.setenv("LOGOSAI_TOOL_TIMEOUT", "0.1")
    r, told, metrics, elapsed = await _run_sleepy_tool(0.5)
    assert len(told) == 1                    # 대조군: 도구 결과 한 건이 모델에 전달됐다
    # 루프가 도구 예외(제한 시간 포함)를 모델에 알리는 기존 모양 그대로.
    assert told[0].startswith("[Tool error:") and "slept fine" not in told[0]
    assert told[0].endswith("Try a different approach or answer without this tool.]")
    assert "'probe_tool' timed out after 0.1 seconds" in told[0]   # 빈 사유가 아니다
    assert (metrics["failures"], metrics["successes"]) == (1, 0)
    assert elapsed < 0.45                    # 0.5초를 다 기다리지 않았다
    assert not failure_reason(r)             # 한 도구의 시간 초과가 실행 전체를 죽이지 않는다


async def test_tool_within_default_limit_succeeds_when_env_unset(env):
    """대조군 — 기본 한도(10초) 안의 도구는 결과가 그대로 전달된다(오늘도 통과)."""
    r, told, metrics, _ = await _run_sleepy_tool(0.2)
    assert told == ["slept fine"]
    assert (metrics["failures"], metrics["successes"]) == (0, 1)
    assert not failure_reason(r)


# ── G7: 결선 — 도구 실행 wait_for 에 숫자 리터럴이 없다 ──────────────────

def _wait_fors(module):
    """모듈의 모든 asyncio.wait_for 호출 → (도구 실행인가, 제한 시간 식, 줄)."""
    src = inspect.getsource(module)
    out = []
    for node in ast.walk(ast.parse(src)):
        if not (isinstance(node, ast.Call) and getattr(node.func, "attr", None) == "wait_for"):
            continue
        limit = next((k.value for k in node.keywords if k.arg == "timeout"),
                     node.args[1] if len(node.args) > 1 else None)
        target = ast.get_source_segment(src, node.args[0]) or ""
        out.append(("executor" in target, limit, node.lineno))
    return out


@pytest.mark.parametrize("modname", ["tool_use", "react"])
def test_tool_execution_timeout_is_not_a_literal(modname):
    import importlib
    module = importlib.import_module(f"logosai.mixins.{modname}")
    calls = _wait_fors(module)
    tool_calls = [c for c in calls if c[0]]
    assert len(tool_calls) == 1, calls       # 대조군: 도구 실행 호출을 실제로 찾았다
    literal = [(line, limit.value) for _, limit, line in calls
               if isinstance(limit, ast.Constant) and isinstance(limit.value, (int, float))]
    assert literal == [], f"{modname}.py 에 숫자 리터럴 제한 시간: {literal}"
    _, limit, line = tool_calls[0]
    names = {getattr(n, "id", None) or getattr(n, "attr", None) for n in ast.walk(limit)}
    assert "tool_timeout" in names, f"{modname}.py:{line} 의 제한 시간이 tool_timeout 을 쓰지 않는다"


# ── G8: 스트림 — 기본은 observe, 도구 경로 기본값(enforce)과 별개 ────────

STREAM_ITEMS = 6


@pytest.mark.parametrize("stream,new_paths,expected", [
    (None, None, "observe"),             # 전부 없음 — 스트림은 세기만
    ("enforce", None, "enforce"),
    ("off", None, "off"),
    (" Observe ", "enforce", "observe"),  # STREAM 이 있으면 그것이 이긴다
    ("enforc", "enforce", "observe"),    # 오타는 observe
    (None, "enforce", "enforce"),        # 하위 호환 — 한 변수였던 때의 설정
    (None, "off", "off"),
    (None, "observe", "observe"),
    ("", "enforce", "enforce"),          # 빈 값은 없는 것으로 본다
])
def test_stream_mode_reads_its_own_env_then_explicit_new_paths(monkeypatch, stream, new_paths,
                                                               expected):
    for var, value in (("LOGOSAI_HARNESS_STREAM", stream),
                       ("LOGOSAI_HARNESS_NEW_PATHS", new_paths)):
        if value is None:
            monkeypatch.delenv(var, raising=False)
        else:
            monkeypatch.setenv(var, value)
    assert gr.stream_mode() == expected


def _stream_agent(children=True):
    """항목마다 도구 경로 1회(+ 자식 태스크 메시지 1회) — 6항목이면 상한 3을 넘는다."""
    class Chatty(LogosAIAgent):
        async def process(self, query, context=None):
            return "ok"

        async def process_stream(self, query, context=None):
            llm = _llm()
            for i in range(STREAM_ITEMS):
                await llm.invoke_with_tools(MSG, tools=[])
                if children:
                    await asyncio.wait_for(llm.invoke_messages(MSG, _max_retries=0), 5)
                yield i
    return Chatty(_cfg("enforce_default_stream"))


async def _drain(agent):
    return [x async for x in agent.process_stream("q")]


async def test_stream_is_not_cut_when_env_unset(env):
    """값이 전부 없으면 스트림 안의 도구 경로 · 자식 태스크 호출은 세기만 한다."""
    out = await _drain(_stream_agent())
    assert out == list(range(STREAM_ITEMS))
    assert (env.tools, env.plain) == (STREAM_ITEMS, STREAM_ITEMS)   # 대조군: 실제로 상한을 넘겼다
    assert "would_block" in env.events and "budget_exceeded" not in env.events


@pytest.mark.parametrize("var", ["LOGOSAI_HARNESS_STREAM", "LOGOSAI_HARNESS_NEW_PATHS"])
async def test_stream_is_cut_at_budget_when_enforce_is_explicit(env, monkeypatch, var):
    """대조군 — 같은 스트림을 STREAM=enforce, 또는 STREAM 없이 NEW_PATHS=enforce(하위 호환)가 끊는다."""
    monkeypatch.setenv(var, "enforce")
    out = await _drain(_stream_agent())
    assert out[:-1] == list(range(len(out) - 1)) and len(out) < STREAM_ITEMS
    assert out[-1]["type"] == "error" and "harness budget" in out[-1]["data"]["error"]
    assert env.tools + env.plain <= 3
    assert "budget_exceeded" in env.events and "would_block" not in env.events


async def test_explicit_stream_observe_wins_over_new_paths_enforce(env, monkeypatch):
    monkeypatch.setenv("LOGOSAI_HARNESS_NEW_PATHS", "enforce")
    monkeypatch.setenv("LOGOSAI_HARNESS_STREAM", "observe")
    assert await _drain(_stream_agent()) == list(range(STREAM_ITEMS))
    assert "would_block" in env.events and "budget_exceeded" not in env.events


async def test_default_stream_tool_calls_skip_global_rate_limit(env):
    """도구 경로의 enforce 기본값이 기본 설정의 스트림을 전역 레이트리밋에 세우지 않는다."""
    out = await _drain(_stream_agent(children=False))
    assert out == list(range(STREAM_ITEMS)) and env.tools == STREAM_ITEMS
    assert env.limiter.acquired == 0


async def test_enforced_stream_tool_calls_pass_global_rate_limit(env, monkeypatch):
    """대조군 — 스트림을 enforce 로 두면 같은 호출이 레이트리밋을 지난다(계수기가 실제로 센다)."""
    monkeypatch.setenv("LOGOSAI_HARNESS_STREAM", "enforce")
    out = await _drain(_stream_agent(children=False))
    assert out[-1]["type"] == "error" and env.limiter.acquired >= 3


async def test_default_stream_timeout_only_warns(env, monkeypatch):
    monkeypatch.setenv("LOGOSAI_HARNESS_TIMEOUT", "0.1")

    class Slow(LogosAIAgent):
        async def process(self, query, context=None):
            return "ok"

        async def process_stream(self, query, context=None):
            yield "first"
            await asyncio.sleep(0.3)
            yield "late"

    assert [x async for x in Slow(_cfg("slow_default")).process_stream("q")] == ["first", "late"]
    assert env.events == ["would_block"]

    monkeypatch.setenv("LOGOSAI_HARNESS_STREAM", "enforce")       # 대조군: 같은 스트림이 끊긴다
    out = [x async for x in Slow(_cfg("slow_enforce")).process_stream("q")]
    assert out[0] == "first" and out[-1]["type"] == "error" and "late" not in out
    assert "timeout" in env.events
