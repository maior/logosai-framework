"""
logosai.knowledge — five reinforcements after the 2026-12-09 measurement (tests first).

R1. The relation tool returns evidence: `Related.passages`, shown by `kb_related` and recorded in the trace.
R2. No tool result is empty, and a relation is never shown without both of its ends.
R3. `judge_grounding()` — one model call says whether the answer is supported by the passages.
    Unknown (unparseable reply, failed call) is None, never "grounded".
R4. `search(min_score=)` drops low-scored passages; a passage with no score is kept.
R5. `knowledge_instruction(language=)` — answer from passages only, cite them, in the asked language.

The server is faked at the transport (see test_knowledge.py). The live `/neighbors` route returns links
as {source, target, predicate} only (ontology/core/graph_store.py:437) — no chunk reference. R1 is
therefore written against the shape the server has to grow: each link carries
`source_chunk: {id, text, source}`.

The judge's reply format is fixed here as JSON `{"grounded": true|false, "reason": "..."}`.
New symbols are imported inside the tests, so a missing one fails that test only.
"""
import dataclasses

from test_knowledge import HIT, FakeServer, _agent, kb

from logosai.knowledge import Passage, grounded

ANCHOR = "InsuranceTerm:경계성종양진단비"
EVIDENCE = [{"id": "c7", "text": "경계성종양진단비는 계약일부터 90일이 지난 뒤에 지급한다.", "source": "약관.pdf"},
            {"id": "c9", "text": "보험계약은 경계성종양진단비를 다음과 같이 정의한다.", "source": "약관.pdf"}]
LOW = {"chunk_id": "c2", "text": "해지환급금은 납입 보험료보다 적을 수 있다.", "source": "약관.pdf",
       "section": "제9조", "index": 40, "score": 0.21}


class EvidenceServer(FakeServer):
    """FakeServer whose /neighbors links can carry the chunk each relation was read from."""

    def __init__(self, evidence=True, relations=True, **kw):
        super().__init__(**kw)
        self.evidence, self.relations = evidence, relations

    async def __call__(self, method, path, params=None, json=None):
        status, body = await super().__call__(method, path, params=params, json=json)
        if path.endswith("/neighbors") and status == 200:
            if not self.relations:
                body = {**body, "links": [], "total_neighbors": 0,
                        "nodes": [n for n in body["nodes"] if n["id"] == ANCHOR]}
            elif self.evidence:
                body = {**body, "links": [{**link, "source_chunk": chunk}
                                          for link, chunk in zip(body["links"], EVIDENCE)]}
        return status, body


class _Reply(str):
    content = property(lambda self: str(self))


class FakeLLM:
    """Answers like the judge calls in orchestration/planner.py (`await llm_invoke(prompt)`) and like
    an LLMClient (`await llm.invoke(prompt)` → `.content`). Either way one call is one prompt."""

    def __init__(self, reply="", error=None):
        self.reply, self.error, self.prompts = reply, error, []

    async def invoke(self, prompt, *args, **kwargs):
        self.prompts.append(str(prompt))
        if self.error:
            raise self.error
        return _Reply(self.reply)

    __call__ = invoke


def _passages():
    return [Passage(chunk_id="c1", text=HIT["text"], source="약관.pdf"),
            Passage(chunk_id="c7", text=EVIDENCE[0]["text"], source="약관.pdf")]


QUESTION, ANSWER = "암진단비는 몇 번 지급되나요?", "최초 1회에 한하여 지급됩니다."


# ── R1: relations come with their evidence ──────────────────────────────────

async def test_related_carries_the_passages_behind_its_relations():
    rel = await kb(EvidenceServer()).related("경계성종양 진단비")
    assert rel.relations == [("경계성종양진단비", "hasCondition", "계약일"),
                             ("보험계약", "definesTerm", "경계성종양진단비")]
    assert all(isinstance(p, Passage) for p in rel.passages)
    assert [(p.chunk_id, p.text, p.source) for p in rel.passages] == [
        (e["id"], e["text"], e["source"]) for e in EVIDENCE]


async def test_related_without_evidence_keeps_relations_and_has_no_passages():
    rel = await kb(EvidenceServer(evidence=False)).related("경계성종양 진단비")
    assert len(rel.relations) == 2                                # control: relations still come back
    assert rel.passages == []


async def test_related_asks_the_server_for_evidence():
    server = EvidenceServer()
    await kb(server).related("경계성종양 진단비", limit=7)
    method, path, params, _ = server.calls[-1]
    assert (method, path) == ("GET", "/graphs/research/neighbors")
    assert params == {"node_id": ANCHOR, "limit": 7, "evidence": "true"}


async def test_kb_related_shows_evidence_text_with_its_chunk_id():
    agent = _agent()
    agent.use_knowledge(kb(EvidenceServer()))
    text = await agent._tool_executors["kb_related"](entity="경계성종양 진단비")
    assert "hasCondition" in text and "definesTerm" in text      # control: the relations are still there
    for chunk in EVIDENCE:
        assert chunk["text"] in text and chunk["id"] in text


async def test_kb_related_evidence_is_recorded_in_the_trace_like_search_passages():
    bare = _agent()
    bare.use_knowledge(kb(EvidenceServer(evidence=False)))
    await bare._tool_executors["kb_related"](entity="경계성종양 진단비")
    assert grounded(bare.knowledge_trace()) is False             # control: relations alone are not a source

    agent = _agent()
    agent.use_knowledge(kb(EvidenceServer()))
    await agent._tool_executors["kb_related"](entity="경계성종양 진단비")
    await agent._tool_executors["kb_related"](entity="경계성종양 진단비")   # twice is still one source each
    trace = agent.knowledge_trace()
    assert trace["passages"] == [{"chunk_id": "c7", "source": "약관.pdf", "section": ""},
                                 {"chunk_id": "c9", "source": "약관.pdf", "section": ""}]
    assert grounded(trace) is True


# ── R2: no empty tool result ────────────────────────────────────────────────

def _says_nothing_found(text: str) -> bool:
    low = text.lower()
    return bool(text.strip()) and any(w in low for w in ("no ", "not found", "nothing", "없"))


async def test_kb_related_never_answers_with_an_empty_string():
    agent = _agent()
    agent.use_knowledge(kb(EvidenceServer(relations=False)))
    assert _says_nothing_found(await agent._tool_executors["kb_related"](entity="경계성종양 진단비"))
    assert _says_nothing_found(await agent._tool_executors["kb_related"](entity="없는개체"))

    found = _agent()
    found.use_knowledge(kb(EvidenceServer(evidence=False)))
    text = await found._tool_executors["kb_related"](entity="경계성종양 진단비")
    assert "hasCondition" in text and "no recorded relations" not in text.lower()   # control: found ≠ "none"


async def test_kb_search_with_zero_hits_says_so():
    agent = _agent()
    agent.use_knowledge(kb(FakeServer(hits=())))
    assert _says_nothing_found(await agent._tool_executors["kb_search"](query="화성 기후"))

    found = _agent()
    found.use_knowledge(kb(FakeServer()))
    text = await found._tool_executors["kb_search"](query="암 진단비")
    assert HIT["text"] in text and "No passages" not in text      # control


async def test_a_relation_line_names_both_ends_not_just_the_predicate():
    agent = _agent()
    agent.use_knowledge(kb(EvidenceServer(evidence=False)))
    text = await agent._tool_executors["kb_related"](entity="경계성종양 진단비")
    for subject, predicate, obj in [("경계성종양진단비", "hasCondition", "계약일"),
                                    ("보험계약", "definesTerm", "경계성종양진단비")]:
        line = next(ln for ln in text.splitlines() if predicate in ln)
        assert subject in line and obj in line and line.strip() != predicate


# ── R3: grounding judge ─────────────────────────────────────────────────────

def test_grounding_verdict_is_a_dataclass_with_grounded_and_reason():
    from logosai.knowledge import GroundingVerdict
    assert dataclasses.is_dataclass(GroundingVerdict)
    assert {f.name for f in dataclasses.fields(GroundingVerdict)} >= {"grounded", "reason"}


async def test_judge_says_grounded_when_the_model_says_supported_with_one_call():
    from logosai.knowledge import GroundingVerdict, judge_grounding
    llm = FakeLLM('```json\n{"grounded": true, "reason": "c1 에 최초 1회라고 적혀 있다"}\n```')
    verdict = await judge_grounding(QUESTION, ANSWER, _passages(), llm)
    assert isinstance(verdict, GroundingVerdict)
    assert verdict.grounded is True and verdict.reason
    assert len(llm.prompts) == 1


async def test_judge_says_not_grounded_when_the_model_says_unsupported():
    from logosai.knowledge import judge_grounding
    llm = FakeLLM('{"grounded": false, "reason": "지문에 횟수가 없다"}')
    verdict = await judge_grounding(QUESTION, "매년 지급됩니다.", _passages(), llm)
    assert verdict.grounded is False and "횟수" in verdict.reason
    assert len(llm.prompts) == 1
    ok = await judge_grounding(QUESTION, ANSWER, _passages(), FakeLLM('{"grounded": true, "reason": "ok"}'))
    assert ok.grounded is True                                    # control: the same judge can say yes


async def test_judge_unknown_is_none_not_grounded():
    from logosai.knowledge import judge_grounding
    vague = await judge_grounding(QUESTION, ANSWER, _passages(), FakeLLM("글쎄요, 잘 모르겠습니다."))
    assert vague.grounded is None and vague.reason
    failing = FakeLLM(error=RuntimeError("503 model unavailable"))
    broken = await judge_grounding(QUESTION, ANSWER, _passages(), failing)
    assert broken.grounded is None and broken.reason
    assert len(failing.prompts) == 1                              # asked once, not retried
    ok = await judge_grounding(QUESTION, ANSWER, _passages(), FakeLLM('{"grounded": true, "reason": "ok"}'))
    assert ok.grounded is True                                    # control: a clear reply is not "unknown"


async def test_judge_without_passages_is_not_grounded_and_asks_nobody():
    from logosai.knowledge import judge_grounding
    llm = FakeLLM('{"grounded": true, "reason": "ok"}')
    verdict = await judge_grounding(QUESTION, ANSWER, [], llm)
    assert verdict.grounded is False and verdict.reason
    assert llm.prompts == []
    await judge_grounding(QUESTION, ANSWER, _passages(), llm)
    assert len(llm.prompts) == 1                                  # control: with passages the model is asked


async def test_judge_prompt_carries_question_answer_and_every_passage():
    from logosai.knowledge import judge_grounding
    llm = FakeLLM('{"grounded": true, "reason": "ok"}')
    await judge_grounding(QUESTION, ANSWER, _passages(), llm)
    prompt = llm.prompts[0]
    assert QUESTION in prompt and ANSWER in prompt
    assert all(p.text in prompt for p in _passages())


def test_grounded_trace_check_keeps_its_behaviour():
    assert grounded({"searches": 1, "passages": [], "errors": []}) is False
    assert grounded({}) is False
    assert grounded({"searches": 1, "passages": [{"chunk_id": "c1", "source": "약관.pdf", "section": ""}],
                     "errors": []}) is True


# ── R4: score floor ─────────────────────────────────────────────────────────

async def test_search_without_min_score_returns_everything_as_before():
    server = FakeServer(hits=(HIT, LOW))
    found = await kb(server).search("암 진단비")
    assert [p.chunk_id for p in found] == ["c1", "c2"]
    assert server.calls[-1][2] == {"query": "암 진단비", "top_k": 5}


async def test_search_min_score_drops_passages_below_the_floor():
    base = kb(FakeServer(hits=(HIT, LOW)))
    assert [p.chunk_id for p in await base.search("암 진단비", min_score=0.5)] == ["c1"]
    assert [p.chunk_id for p in await base.search("암 진단비", min_score=0.68)] == ["c1"]   # at the floor: kept
    assert [p.chunk_id for p in await base.search("암 진단비", min_score=0.1)] == ["c1", "c2"]
    assert [p.chunk_id for p in await base.search("암 진단비", graph=False, min_score=0.5)] == ["c1"]


async def test_search_min_score_keeps_a_passage_that_has_no_score():
    unscored = {k: v for k, v in HIT.items() if k != "score"} | {"chunk_id": "c3"}
    null_score = {**HIT, "chunk_id": "c4", "score": None}
    found = await kb(FakeServer(hits=(unscored, null_score, LOW))).search("암 진단비", min_score=0.5)
    assert [p.chunk_id for p in found] == ["c3", "c4"]            # unknown is not "low"; c2 (0.21) is dropped


async def test_use_knowledge_passes_min_score_to_the_search_tool():
    plain = _agent()
    plain.use_knowledge(kb(FakeServer(hits=(HIT, LOW))))
    text = await plain._tool_executors["kb_search"](query="암 진단비")
    assert HIT["text"] in text and LOW["text"] in text           # control: no floor, both shown

    agent = _agent()
    agent.use_knowledge(kb(FakeServer(hits=(HIT, LOW))), min_score=0.5)
    text = await agent._tool_executors["kb_search"](query="암 진단비")
    assert HIT["text"] in text and LOW["text"] not in text
    assert [row["chunk_id"] for row in agent.knowledge_trace()["passages"]] == ["c1"]


# ── R5: answer language ─────────────────────────────────────────────────────

def _names_korean(text: str) -> bool:
    return "한국어" in text or "Korean" in text


def _passages_only_and_cited(text: str) -> bool:
    low = text.lower()
    return (any(w in low for w in ("passage", "지문", "구절", "문단"))
            and any(w in low for w in ("cite", "citation", "출처", "인용")))


def test_knowledge_instruction_defaults_to_the_language_of_the_question():
    from logosai.mixins.knowledge import knowledge_instruction
    text = knowledge_instruction()
    assert _passages_only_and_cited(text)
    low = text.lower()
    assert ("language" in low and "question" in low) or ("질문" in text and "언어" in text)
    assert not _names_korean(text)
    assert _names_korean(knowledge_instruction("ko"))            # control: the language can be named


def test_knowledge_instruction_in_korean_says_korean():
    from logosai.mixins.knowledge import knowledge_instruction
    text = knowledge_instruction(language="ko")
    assert _names_korean(text)
    assert _passages_only_and_cited(text)                        # the grounding rule does not go away


def test_use_knowledge_keeps_the_instruction_on_the_agent():
    agent = _agent()
    agent.use_knowledge(kb(FakeServer()), language="ko")
    assert isinstance(agent.knowledge_instruction, str)
    assert "한국어" in agent.knowledge_instruction or "Korean" in agent.knowledge_instruction

    default = _agent()
    default.use_knowledge(kb(FakeServer()))
    assert isinstance(default.knowledge_instruction, str) and default.knowledge_instruction.strip()
    assert not _names_korean(default.knowledge_instruction)


# ── R1b: a relation shows the approved quote, not the whole passage, and never the same text twice ──
# 2026-12-12, live server: one relation carried ~900 characters and three relations read from one
# passage printed that passage three times.

LONG = "앞 문장은 관계와 상관이 없다. " * 20
QUOTED = {"id": "c7", "text": LONG + "경계성종양진단비는 계약일부터 90일이 지난 뒤에 지급한다.",
          "source": "약관.pdf", "quote": "계약일부터 90일이 지난 뒤에 지급한다"}


class QuoteServer(EvidenceServer):
    def __init__(self, chunks, **kw):
        super().__init__(**kw)
        self.chunks = chunks

    async def __call__(self, method, path, params=None, json=None):
        status, body = await FakeServer.__call__(self, method, path, params=params, json=json)
        if path.endswith("/neighbors") and status == 200:
            body = {**body, "links": [{**link, "source_chunk": chunk} if chunk else link
                                      for link, chunk in zip(body["links"], self.chunks)]}
        return status, body


async def test_related_keeps_the_quote_next_to_the_full_passage():
    rel = await kb(QuoteServer([QUOTED, EVIDENCE[1]])).related("경계성종양 진단비")
    assert rel.quotes == [QUOTED["quote"], ""]
    assert rel.passages[0].text == QUOTED["text"]                 # the full passage is still there


async def test_kb_related_prints_the_quote_instead_of_the_whole_passage():
    agent = _agent()
    agent.use_knowledge(kb(QuoteServer([QUOTED, EVIDENCE[1]])))
    text = await agent._tool_executors["kb_related"](entity="경계성종양 진단비")
    assert QUOTED["quote"] in text and "c7" in text
    assert "앞 문장은 관계와 상관이 없다" not in text
    assert EVIDENCE[1]["text"] in text                            # control: no quote → the passage, as before


async def test_kb_related_prints_a_shared_passage_once():
    shared = EVIDENCE[0]
    agent = _agent()
    agent.use_knowledge(kb(QuoteServer([shared, shared])))
    text = await agent._tool_executors["kb_related"](entity="경계성종양 진단비")
    assert text.count(shared["text"]) == 1
    assert text.count("c7") == 2                                  # both relations still name their passage
    assert agent.knowledge_trace()["passages"] == [{"chunk_id": "c7", "source": "약관.pdf", "section": ""}]


async def test_a_quote_that_is_not_in_the_passage_is_not_shown():
    forged = {**EVIDENCE[0], "quote": "이 문장은 문단에 없다"}
    agent = _agent()
    agent.use_knowledge(kb(QuoteServer([forged, None])))
    text = await agent._tool_executors["kb_related"](entity="경계성종양 진단비")
    assert "이 문장은 문단에 없다" not in text
    assert EVIDENCE[0]["text"] in text                            # falls back to the passage itself


# ── R5b: the instruction reaches the tool loop ──────────────────────────────

class _LoopLLM:
    def __init__(self):
        self.calls = []

    async def invoke_with_tools(self, messages, tools=None):
        self.calls.append([dict(m) for m in messages])

        class R:
            has_tool_calls, tool_calls, content = False, [], "답"
        return R()


async def _loop_system(agent, system_prompt="SYS"):
    llm = _LoopLLM()
    agent._llm = llm
    agent.initialized = True

    async def no_memory(query="", top_k=3):
        return ""
    agent.recall_as_context = no_memory
    await agent.run_with_tools("암진단비는?", tools=[], tool_executors={}, system_prompt=system_prompt)
    return llm.calls[0][0]["content"]


async def test_run_with_tools_carries_the_knowledge_instruction():
    from logosai.mixins.knowledge import knowledge_instruction
    agent = _agent()
    agent.use_knowledge(kb(FakeServer()), language="ko")
    system = await _loop_system(agent)
    assert system.startswith("SYS") and knowledge_instruction("ko") in system


async def test_run_with_tools_without_knowledge_is_unchanged():
    assert await _loop_system(_agent()) == "SYS"                  # control for the test above


async def test_the_instruction_is_not_added_twice():
    from logosai.mixins.knowledge import knowledge_instruction
    agent = _agent()
    agent.use_knowledge(kb(FakeServer()))
    system = await _loop_system(agent, system_prompt="SYS\n\n" + knowledge_instruction())
    assert system.count(knowledge_instruction()) == 1
