"""Planner agent listing — compact form.

The planner prompt lists every agent. In the full form each agent takes six lines, and four of
them (name, tags, input type, output type) repeat the id or are identical for almost every agent.
The compact form keeps what routing depends on (id, the whole description, capabilities, tags)
and drops the lines that say nothing. The full form must stay byte-for-byte as it was: plans shift when it changes.
"""
from logosai.orchestration.agent_registry import AgentRegistry
from logosai.orchestration.models import AgentRegistryEntry, AgentSchema

EXCLUSION = "환율 조회 전용. 주가·날씨는 대상이 아닙니다."


def _registry():
    return AgentRegistry(defaults=[
        AgentRegistryEntry(agent_id="currency_agent", name="currency_agent", description=EXCLUSION,
                           capabilities=["exchange_rate"], tags=["finance", "fx"], priority=5),
        AgentRegistryEntry(agent_id="chart_agent", name="Chart Maker", description="차트를 그린다",
                           capabilities=[{"name": "chart"}], tags=["viz"],
                           schema=AgentSchema("structured_data", "chart_data")),
        AgentRegistryEntry(agent_id="bare_agent", name="bare_agent", description="설명만 있는 에이전트"),
    ])


def test_full_form_is_unchanged():
    out = _registry().build_prompt_context(include_schema=True)
    assert out.startswith("# 사용 가능한 에이전트 목록\n\n## currency_agent\n- 이름: currency_agent\n")
    assert f"- 설명: {EXCLUSION}\n- 능력: exchange_rate\n- 태그: finance, fx\n" in out
    assert "- 입력 타입: query\n- 출력 타입: text\n" in out


def test_compact_keeps_every_id_and_the_whole_description():
    out = _registry().build_prompt_context(include_schema=True, compact=True)
    for agent_id in ("currency_agent", "chart_agent", "bare_agent"):
        assert f"## {agent_id}" in out
    assert EXCLUSION in out                      # the exclusion clause is a routing rule, never cut
    assert "exchange_rate" in out and "chart" in out


def test_compact_drops_what_repeats():
    reg = _registry()
    full = reg.build_prompt_context(include_schema=True)
    compact = reg.build_prompt_context(include_schema=True, compact=True)
    assert "- 이름: currency_agent" in full and "- 이름: currency_agent" not in compact
    assert "- 입력 타입: query" in full and "- 입력 타입: query" not in compact
    assert len(compact) < len(full) * 0.85


def test_compact_keeps_tags():
    # Tags route. Without them a planner regression run sent a weather comparison to a numeric-analysis agent 7 times in 8.
    out = _registry().build_prompt_context(include_schema=True, compact=True)
    assert "- 태그: finance, fx" in out and "- 태그: viz" in out
    assert "- 태그:" not in out.split("## bare_agent")[1]       # an empty tag line says nothing


def test_compact_keeps_what_differs():
    out = _registry().build_prompt_context(include_schema=True, compact=True)
    assert "- 이름: Chart Maker" in out                       # a name that is not the id says something
    assert "- 입출력: structured_data → chart_data" in out    # a non-default schema says something
    assert out.count("- 입출력:") == 1


def test_compact_omits_an_empty_capability_line():
    out = _registry().build_prompt_context(compact=True)
    block = out.split("## bare_agent")[1]
    assert "- 설명: 설명만 있는 에이전트" in block and "- 능력:" not in block and "- 태그:" not in block


def test_compact_keeps_priority_order():
    out = _registry().build_prompt_context(compact=True)
    assert out.index("## currency_agent") < out.index("## chart_agent")
