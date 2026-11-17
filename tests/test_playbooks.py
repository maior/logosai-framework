"""Playbooks — procedure notes an agent proposes and a person approves.

An agent that found a working procedure may write it down. Nothing it writes reaches a prompt
until a person approves it; what reaches the prompt first is one line per playbook, and the
body is read only on request. Sizes are capped and a playbook that keeps failing is switched off.
"""
import asyncio
import pytest

from logosai.playbooks import (
    MAX_BODY, MAX_DESCRIPTION, MAX_PER_AGENT, PlaybookRejected, PlaybookStore,
)

BODY = "1. 환율 API 를 먼저 부른다\n2. 실패하면 캐시 값을 쓰고 기준 시각을 답에 적는다"


@pytest.fixture
def store(tmp_path):
    return PlaybookStore(tmp_path)


def _propose(store, name="fx-fallback", **kw):
    args = dict(description="환율 API 실패 시 캐시로 답하는 순서", body=BODY,
                evidence="trace 4f2a: API 503 → 캐시 응답 성공")
    args.update(kw)
    return store.propose("currency_agent", name, **args)


# ── gate: proposed is not approved ────────────────────────────────────────────

def test_a_proposal_is_stored_but_not_visible_to_prompts(store):
    pb = _propose(store)
    assert pb.status == "proposed"
    assert [p.name for p in store.list("currency_agent")] == ["fx-fallback"]   # it exists
    assert store.index("currency_agent") == ""                                 # and is not injected
    assert store.view("currency_agent", "fx-fallback") is None


def test_approval_makes_it_visible_and_records_who(store):
    _propose(store)
    pb = store.approve("currency_agent", "fx-fallback", by="reviewer")
    assert pb.status == "approved" and pb.approved_by == "reviewer"
    assert "- fx-fallback: 환율 API 실패 시 캐시로 답하는 순서" in store.index("currency_agent")
    assert store.view("currency_agent", "fx-fallback") == BODY


def test_approval_needs_a_name(store):
    _propose(store)
    with pytest.raises(PlaybookRejected):
        store.approve("currency_agent", "fx-fallback", by="  ")
    assert store.index("currency_agent") == ""


def test_index_shows_descriptions_only(store):
    _propose(store)
    store.approve("currency_agent", "fx-fallback", by="reviewer")
    assert "캐시 값을 쓰고" not in store.index("currency_agent")     # body stays out until viewed


def test_another_agent_does_not_see_it(store):
    _propose(store)
    store.approve("currency_agent", "fx-fallback", by="reviewer")
    assert store.index("weather_agent") == ""
    assert store.view("weather_agent", "fx-fallback") is None


def test_rewriting_an_approved_playbook_needs_approval_again(store):
    _propose(store)
    store.approve("currency_agent", "fx-fallback", by="reviewer")
    pb = _propose(store, body=BODY + "\n3. 새 단계")
    assert pb.status == "proposed"
    assert store.view("currency_agent", "fx-fallback") is None


# ── caps ──────────────────────────────────────────────────────────────────────

def test_a_valid_proposal_at_the_limits_is_accepted(store):
    pb = _propose(store, description="가" * MAX_DESCRIPTION, body="나" * MAX_BODY)
    assert pb.status == "proposed"


@pytest.mark.parametrize("kw", [
    {"body": "나" * (MAX_BODY + 1)},
    {"description": "가" * (MAX_DESCRIPTION + 1)},
    {"description": "두 줄\n설명"},
    {"body": "   "},
    {"evidence": ""},                      # a procedure nobody saw work is a guess
])
def test_oversized_or_unsupported_proposals_are_refused(store, kw):
    with pytest.raises(PlaybookRejected):
        _propose(store, **kw)
    assert store.list("currency_agent") == []


@pytest.mark.parametrize("name", ["Has Space", "UPPER", "../escape", "a" * 65, "", "-lead"])
def test_names_are_plain_slugs(store, name):
    with pytest.raises(PlaybookRejected):
        _propose(store, name=name)


def test_agent_ids_cannot_leave_the_store(store, tmp_path):
    with pytest.raises(PlaybookRejected):
        store.propose("../outside", "fx-fallback", description="d", body=BODY, evidence="e")
    assert not (tmp_path.parent / "outside").exists()


def test_per_agent_count_is_capped(store):
    for i in range(MAX_PER_AGENT):
        _propose(store, name=f"pb-{i}")
    with pytest.raises(PlaybookRejected):
        _propose(store, name="one-too-many")
    _propose(store, name="pb-0", body=BODY + "\n수정")          # replacing an existing one is not a new one


# ── outcomes ──────────────────────────────────────────────────────────────────

def test_a_playbook_that_keeps_failing_is_switched_off(store):
    _propose(store)
    store.approve("currency_agent", "fx-fallback", by="reviewer")
    store.record_outcome("currency_agent", "fx-fallback", success=False)
    assert store.view("currency_agent", "fx-fallback") == BODY      # one failure is not a pattern
    pb = store.record_outcome("currency_agent", "fx-fallback", success=False)
    assert pb.status == "disabled"
    assert store.index("currency_agent") == ""
    assert [p.name for p in store.list("currency_agent")] == ["fx-fallback"]   # kept, not deleted


def test_a_mostly_working_playbook_survives_failures(store):
    _propose(store)
    store.approve("currency_agent", "fx-fallback", by="reviewer")
    for ok in (True, True, True, False, False):
        pb = store.record_outcome("currency_agent", "fx-fallback", success=ok)
    assert pb.status == "approved" and (pb.successes, pb.failures) == (3, 2)


# ── on disk: one folder per playbook, SKILL.md with name + description ─────────

def test_file_layout_and_round_trip(store, tmp_path):
    _propose(store, evidence='trace "4f2a": 503 → 캐시\n둘째 줄')
    path = tmp_path / "currency_agent" / "fx-fallback" / "SKILL.md"
    text = path.read_text(encoding="utf-8")
    assert text.startswith("---\nname: fx-fallback\ndescription: ")
    assert text.rstrip().endswith(BODY.splitlines()[-1])
    pb = PlaybookStore(tmp_path).list("currency_agent")[0]            # a fresh store reads it back
    assert pb.body == BODY and pb.evidence == 'trace "4f2a": 503 → 캐시\n둘째 줄'


def test_a_hand_dropped_file_without_status_is_not_trusted(store, tmp_path):
    folder = tmp_path / "currency_agent" / "dropped"
    folder.mkdir(parents=True)
    (folder / "SKILL.md").write_text("---\nname: dropped\ndescription: 누가 넣은 파일\n---\n\n본문", encoding="utf-8")
    assert [p.status for p in store.list("currency_agent")] == ["proposed"]
    assert store.index("currency_agent") == ""


# ── agent side ────────────────────────────────────────────────────────────────

def _agent(tmp_path, monkeypatch, enabled=True):
    from logosai import LogosAIAgent
    from logosai.config import AgentConfig
    from logosai.agent_types import AgentType
    monkeypatch.setenv("LOGOSAI_PLAYBOOKS_DIR", str(tmp_path))
    if enabled:
        monkeypatch.setenv("LOGOSAI_PLAYBOOKS", "true")
    else:
        monkeypatch.setenv("LOGOSAI_PLAYBOOKS", "false")

    class A(LogosAIAgent):
        async def process(self, query, context=None):
            return None
    agent = A(AgentConfig(name="currency_agent", agent_type=AgentType.CUSTOM, description="d"))
    agent.id = "currency_agent"
    return agent


def test_an_agent_can_propose_but_has_no_way_to_approve(tmp_path, monkeypatch):
    agent = _agent(tmp_path, monkeypatch)
    pb = agent.propose_playbook("fx-fallback", "환율 실패 시 순서", BODY, evidence="trace 4f2a")
    assert pb.status == "proposed"
    assert not any("approve" in n for n in dir(agent) if "playbook" in n)
    assert agent.playbook_context() == ""


def test_context_lists_approved_playbooks_only_when_switched_on(tmp_path, monkeypatch):
    agent = _agent(tmp_path, monkeypatch)
    agent.propose_playbook("fx-fallback", "환율 실패 시 순서", BODY, evidence="trace 4f2a")
    PlaybookStore(tmp_path).approve("currency_agent", "fx-fallback", by="reviewer")
    assert "fx-fallback: 환율 실패 시 순서" in agent.playbook_context()
    off = _agent(tmp_path, monkeypatch, enabled=False)      # "false" must mean off
    assert off.playbook_context() == ""


class _FakeLLM:
    """Records what the tool loop sends; asks for the playbook once, then answers."""
    max_tokens = 4000

    def __init__(self):
        self.calls = []

    async def invoke_with_tools(self, messages, tools=None):
        self.calls.append({"messages": [dict(m) for m in messages], "tools": [t["name"] for t in tools]})

        class R:
            pass
        r = R()
        if len(self.calls) == 1 and "playbook_view" in self.calls[0]["tools"]:
            class TC:
                name, args = "playbook_view", {"name": "fx-fallback"}
            r.has_tool_calls, r.tool_calls, r.content = True, [TC()], ""
        else:
            r.has_tool_calls, r.tool_calls, r.content = False, [], "답"
        return r


def _run(agent, llm):
    agent._llm = llm
    agent.initialized = True

    async def no_memory(query="", top_k=3):
        return ""
    agent.recall_as_context = no_memory
    return asyncio.run(agent.run_with_tools("환율 알려줘", tools=[], tool_executors={}, system_prompt="SYS"))


def test_tool_loop_offers_the_index_and_serves_the_body_on_request(tmp_path, monkeypatch):
    monkeypatch.setenv("LOGOSAI_PLAYBOOK_MODE", "index")     # the older form; the default picks one (test_playbook_select.py)
    agent = _agent(tmp_path, monkeypatch)
    agent.propose_playbook("fx-fallback", "환율 실패 시 순서", BODY, evidence="trace 4f2a")
    PlaybookStore(tmp_path).approve("currency_agent", "fx-fallback", by="reviewer")
    llm = _FakeLLM()
    _run(agent, llm)
    first, second = llm.calls[0], llm.calls[1]
    system = first["messages"][0]["content"]
    assert system.startswith("SYS") and "fx-fallback: 환율 실패 시 순서" in system
    assert "캐시 값을 쓰고" not in system                              # body not in the first prompt
    assert "playbook_view" in first["tools"]
    assert any("캐시 값을 쓰고" in m["content"] for m in second["messages"])   # served after the call
    assert PlaybookStore(tmp_path).list("currency_agent")[0].uses == 1


def test_tool_loop_is_untouched_without_approved_playbooks(tmp_path, monkeypatch):
    agent = _agent(tmp_path, monkeypatch)
    agent.propose_playbook("fx-fallback", "환율 실패 시 순서", BODY, evidence="trace 4f2a")   # proposed only
    llm = _FakeLLM()
    _run(agent, llm)
    assert llm.calls[0]["messages"][0]["content"] == "SYS"
    assert llm.calls[0]["tools"] == []


def test_tool_loop_is_untouched_when_switched_off(tmp_path, monkeypatch):
    on = _agent(tmp_path, monkeypatch)
    on.propose_playbook("fx-fallback", "환율 실패 시 순서", BODY, evidence="trace 4f2a")
    PlaybookStore(tmp_path).approve("currency_agent", "fx-fallback", by="reviewer")
    agent = _agent(tmp_path, monkeypatch, enabled=False)
    llm = _FakeLLM()
    _run(agent, llm)
    assert llm.calls[0]["messages"][0]["content"] == "SYS" and llm.calls[0]["tools"] == []


# ── CLI: where a person approves ──────────────────────────────────────────────

def _cli(monkeypatch, tmp_path, *argv):
    from logosai.cli import main as cli
    monkeypatch.setenv("LOGOSAI_PLAYBOOKS_DIR", str(tmp_path))
    monkeypatch.setattr("sys.argv", ["logosai", "playbook", *argv])
    try:
        cli.main()
    except SystemExit as e:
        return e.code
    return 0


def test_cli_approves_and_lists(tmp_path, monkeypatch, capsys):
    _propose(PlaybookStore(tmp_path))
    assert _cli(monkeypatch, tmp_path, "list") == 0
    assert "proposed  currency_agent/fx-fallback" in capsys.readouterr().out
    assert _cli(monkeypatch, tmp_path, "approve", "fx-fallback", "--agent", "currency_agent", "--by", "reviewer") == 0
    assert PlaybookStore(tmp_path).view("currency_agent", "fx-fallback") == BODY
    assert _cli(monkeypatch, tmp_path, "disable", "fx-fallback", "--agent", "currency_agent") == 0
    assert PlaybookStore(tmp_path).view("currency_agent", "fx-fallback") is None


def test_cli_reports_a_missing_playbook(tmp_path, monkeypatch, capsys):
    assert _cli(monkeypatch, tmp_path, "approve", "nope", "--agent", "currency_agent", "--by", "r") == 1
    assert "no playbook" in capsys.readouterr().err
