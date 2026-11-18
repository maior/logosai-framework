"""린트(ruff)가 찾은 결함 두 건의 회귀 시험 (2026-11-18).

1. adapters.py 가 정의하지 않은 ``logger`` 를 썼다 — 기존 에이전트의 초기화·종료가
   실패했을 때만 지나는 길이라, 그 실패가 NameError 로 바뀌어 나왔다.
2. agent.py 의 한 클래스에 ``get_capabilities`` 가 두 번 정의돼 있었다 — 앞의 것은 죽은 코드다.
"""
import ast
import asyncio
import pathlib

from logosai.adapters import LegacyAgentWrapper

PKG = pathlib.Path(__file__).resolve().parents[1] / "logosai"


class _Legacy:
    name = "legacy"
    description = "test double"

    def __init__(self, init_error=None, close_error=None, init_result=True):
        self._init_error, self._close_error, self._init_result = init_error, close_error, init_result
        self.closed = False

    async def initialize(self):
        if self._init_error:
            raise self._init_error
        return self._init_result

    async def close(self):
        if self._close_error:
            raise self._close_error
        self.closed = True


def test_wrapper_reports_false_when_legacy_initialize_raises():
    wrapper = LegacyAgentWrapper(_Legacy(init_error=RuntimeError("boom")))
    assert asyncio.run(wrapper.initialize()) is False


def test_wrapper_initializes_when_legacy_initialize_succeeds():
    # 대조군 — 위 시험의 False 가 '언제나 False' 가 아님을 보인다
    wrapper = LegacyAgentWrapper(_Legacy())
    assert asyncio.run(wrapper.initialize()) is True


def test_wrapper_shutdown_survives_legacy_close_error():
    wrapper = LegacyAgentWrapper(_Legacy(close_error=RuntimeError("boom")))
    asyncio.run(wrapper.shutdown())  # NameError 가 나면 여기서 실패한다


def test_wrapper_shutdown_closes_the_legacy_agent():
    legacy = _Legacy()
    asyncio.run(LegacyAgentWrapper(legacy).shutdown())
    assert legacy.closed is True


def _duplicate_methods(path):
    found = []
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if not isinstance(node, ast.ClassDef):
            continue
        seen = {}
        for item in node.body:
            if not isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            if item.decorator_list:  # property setter·overload 는 같은 이름을 다시 쓴다
                continue
            if item.name in seen:
                found.append(f"{path.name}:{item.lineno} {node.name}.{item.name} (앞 정의 {seen[item.name]}행)")
            seen[item.name] = item.lineno
    return found


def test_agent_module_has_no_method_defined_twice():
    assert _duplicate_methods(PKG / "agent.py") == []


def test_duplicate_detector_sees_a_duplicate(tmp_path):
    # 대조군 — 검출기가 실제로 중복을 본다
    sample = tmp_path / "sample.py"
    sample.write_text("class A:\n    def f(self):\n        return 1\n    def f(self):\n        return 2\n")
    assert len(_duplicate_methods(sample)) == 1


def test_base_capabilities_default_is_unchanged():
    from logosai.agent import LogosAIAgent
    from logosai.config import AgentConfig
    from logosai.agent_types import AgentType

    agent = LogosAIAgent(AgentConfig(name="t", agent_type=AgentType.CUSTOM, description="d"))
    assert agent.get_capabilities() == {}
