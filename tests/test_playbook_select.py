"""The loop picks the approved playbook that fits the request and puts its body in the prompt.

Listing playbooks and leaving the model to open one did not work on a small model: with one approved
refund procedure, gemini-2.5-flash-lite followed it in 2 of 12 runs (it rarely called the view tool).
Putting every body in the prompt got 12 of 12 but bent unrelated requests — an order-status question
stopped being looked up (0–1 of 6, against 6 of 6 with no playbook). Asking one narrow question first
("is one of these about this kind of task?") and adding only that body got 11 of 12, picked "none"
for 18 of 18 unrelated requests, and left those runs with the same prompt as an agent with no playbooks.

The gate is unchanged: only a playbook a person approved can be picked, and nothing is asked at all
when playbooks are switched off or none is approved.
"""
import asyncio

import pytest

from logosai.mixins.playbook import selection_prompt
from logosai.playbooks import PlaybookStore

BODY = "1. 환율 API 가 실패하면 캐시 값을 쓰고\n2. 답에 기준 시각을 적는다"


def _agent(tmp_path, monkeypatch, enabled=True, mode=None):
    from logosai import LogosAIAgent
    from logosai.agent_types import AgentType
    from logosai.config import AgentConfig
    monkeypatch.setenv("LOGOSAI_PLAYBOOKS_DIR", str(tmp_path))
    monkeypatch.setenv("LOGOSAI_PLAYBOOKS", "true" if enabled else "false")
    if mode is None:
        monkeypatch.delenv("LOGOSAI_PLAYBOOK_MODE", raising=False)
    else:
        monkeypatch.setenv("LOGOSAI_PLAYBOOK_MODE", mode)

    class A(LogosAIAgent):
        async def process(self, query, context=None):
            return None
    agent = A(AgentConfig(name="currency_agent", agent_type=AgentType.CUSTOM, description="d"))
    agent.id = "currency_agent"
    return agent


def _approved(agent, tmp_path, name="fx-fallback", description="환율 실패 시 순서"):
    agent.propose_playbook(name, description, BODY, evidence="trace 4f2a")
    PlaybookStore(tmp_path).approve("currency_agent", name, by="reviewer")


class _LLM:
    def __init__(self, pick="fx-fallback"):
        self.pick, self.asked, self.calls = pick, [], []

    async def invoke(self, prompt):
        self.asked.append(prompt)
        if isinstance(self.pick, Exception):
            raise self.pick

        class R:
            content = self.pick
        return R()

    async def invoke_with_tools(self, messages, tools=None):
        self.calls.append({"messages": [dict(m) for m in messages], "tools": [t["name"] for t in tools]})

        class R:
            has_tool_calls, tool_calls, content = False, [], "답"
        return R()


def _run(agent, llm, query="환율 알려줘"):
    agent._llm = llm
    agent.initialized = True

    async def no_memory(query="", top_k=3):
        return ""
    agent.recall_as_context = no_memory
    return asyncio.run(agent.run_with_tools(query, tools=[], tool_executors={}, system_prompt="SYS"))


def _system(llm):
    return llm.calls[0]["messages"][0]["content"]


# ── the picked playbook reaches the prompt ────────────────────────────────────

def test_the_playbook_that_fits_is_put_in_the_prompt_and_counted(tmp_path, monkeypatch):
    agent = _agent(tmp_path, monkeypatch)
    _approved(agent, tmp_path)
    llm = _LLM("fx-fallback")
    _run(agent, llm)
    system = _system(llm)
    assert system.startswith("SYS") and "캐시 값을 쓰고" in system and "환율 실패 시 순서" in system
    assert llm.calls[0]["tools"] == []                       # no view tool: nothing left for the model to open
    assert PlaybookStore(tmp_path).list("currency_agent")[0].uses == 1


def test_the_question_shows_descriptions_and_the_request_but_no_body(tmp_path, monkeypatch):
    agent = _agent(tmp_path, monkeypatch)
    _approved(agent, tmp_path)
    llm = _LLM("fx-fallback")
    _run(agent, llm, "달러 환율 알려줘")
    [asked] = llm.asked
    assert "달러 환율 알려줘" in asked and "fx-fallback: 환율 실패 시 순서" in asked
    assert "캐시 값을 쓰고" not in asked


@pytest.mark.parametrize("answer", ["`fx-fallback`", "fx-fallback.", " 'fx-fallback' ", "FX-FALLBACK"])
def test_a_decorated_name_is_still_recognised(tmp_path, monkeypatch, answer):
    agent = _agent(tmp_path, monkeypatch)
    _approved(agent, tmp_path)
    llm = _LLM(answer)
    _run(agent, llm)
    assert "캐시 값을 쓰고" in _system(llm)


# ── nothing fits, or nothing may be used ──────────────────────────────────────

@pytest.mark.parametrize("answer", ["none", "None.", "", "fx", "I think fx-fallback might apply", RuntimeError("503")])
def test_anything_but_an_approved_name_leaves_the_prompt_alone(tmp_path, monkeypatch, answer):
    agent = _agent(tmp_path, monkeypatch)
    _approved(agent, tmp_path)
    llm = _LLM(answer)
    _run(agent, llm)
    assert _system(llm) == "SYS" and llm.calls[0]["tools"] == []
    assert PlaybookStore(tmp_path).list("currency_agent")[0].uses == 0


def test_a_playbook_nobody_approved_cannot_be_picked(tmp_path, monkeypatch):
    agent = _agent(tmp_path, monkeypatch)
    _approved(agent, tmp_path)                                               # so that the question is asked
    agent.propose_playbook("fx-draft", "환율 초안 절차", "초안 본문", evidence="trace 9")      # proposed only
    llm = _LLM("fx-draft")
    _run(agent, llm)
    assert "fx-draft" not in llm.asked[0]                    # it is not even offered
    assert _system(llm) == "SYS"


def test_nothing_is_asked_when_no_playbook_is_approved(tmp_path, monkeypatch):
    agent = _agent(tmp_path, monkeypatch)
    agent.propose_playbook("fx-fallback", "환율 실패 시 순서", BODY, evidence="trace 4f2a")
    llm = _LLM("fx-fallback")
    _run(agent, llm)
    assert llm.asked == [] and _system(llm) == "SYS"


def test_nothing_is_asked_when_playbooks_are_switched_off(tmp_path, monkeypatch):
    on = _agent(tmp_path, monkeypatch)
    _approved(on, tmp_path)
    agent = _agent(tmp_path, monkeypatch, enabled=False)
    llm = _LLM("fx-fallback")
    _run(agent, llm)
    assert llm.asked == [] and _system(llm) == "SYS"


# ── the older form is still there ─────────────────────────────────────────────

def test_index_mode_lists_and_offers_the_view_tool_without_asking(tmp_path, monkeypatch):
    agent = _agent(tmp_path, monkeypatch, mode="index")
    _approved(agent, tmp_path)
    llm = _LLM("fx-fallback")
    _run(agent, llm)
    assert llm.asked == [] and "playbook_view" in llm.calls[0]["tools"]
    assert "fx-fallback: 환율 실패 시 순서" in _system(llm) and "캐시 값을 쓰고" not in _system(llm)


def test_an_unknown_mode_means_the_default(tmp_path, monkeypatch):
    agent = _agent(tmp_path, monkeypatch, mode="everything")
    _approved(agent, tmp_path)
    llm = _LLM("fx-fallback")
    _run(agent, llm)
    assert len(llm.asked) == 1 and "캐시 값을 쓰고" in _system(llm)


def test_the_question_covers_both_directions():
    class P:
        name, description = "refund-over-limit", "환불 금액이 한도를 넘을 때 처리 순서"
    q = selection_prompt("주문 A-1001 환불해줘", [P()])
    assert "has to be checked first" in q and "different task" in q and q.rstrip().endswith("none.")
