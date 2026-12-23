"""
logosai.knowledge — an agent's way into a knowledge base (passages + graph).

What these tests pin down:
1. search() asks the graph-conditioned route by default and the plain passage route when graph=False
   — the two measurement conditions are one switch.
2. An unknown namespace is an error, not an empty result (the server answers 200 with no hits).
3. A server error or a slow server raises KnowledgeError — it is never an empty list.
4. related() resolves a name to a node and returns its relations with readable names.
5. The three tools reach an agent through use_knowledge(), and what they returned is recorded:
   an answer with no passage behind it is not grounded.
6. `logosai kb` is wired to these calls.

The server is faked at the transport. Its response shapes were copied from the live ontology server
on 2026-12-09 (routes /retrieve, /chunks, /search, /neighbors, /stats, /namespaces, /documents/text).
"""
import asyncio

import pytest

from logosai.knowledge import KnowledgeBase, KnowledgeError, Passage, grounded

HIT = {"chunk_id": "c1", "text": "암진단비는 최초 1회에 한하여 지급한다.", "source": "약관.pdf", "index": 16,
       "section": "제3조", "char_start": 10, "char_end": 40, "node_ids": ["InsuranceTerm:암진단비"],
       "score": 0.68}


class FakeServer:
    """Answers like the ontology server. Records every call."""

    def __init__(self, namespaces=("research",), hits=(HIT,)):
        self.namespaces = list(namespaces)
        self.hits = list(hits)
        self.calls = []
        self.fail_with = None          # (status, body) for every graph route
        self.delay = 0.0

    async def __call__(self, method, path, params=None, json=None):
        self.calls.append((method, path, params or {}, json or {}))
        if self.delay:
            await asyncio.sleep(self.delay)
        if path == "/namespaces":
            return 200, {"namespaces": [{"namespace": n} for n in self.namespaces]}
        if self.fail_with:
            return self.fail_with
        ns = path.split("/")[2]
        if path.endswith("/retrieve"):
            return 200, {"namespace": ns, "hits": [{**h, "matched_via": ["InsuranceTerm:암진단비"],
                                                    "channels": ["chunk", "node"]} for h in self.hits]}
        if path.endswith("/chunks"):
            return 200, {"namespace": ns, "hits": self.hits}
        if "/chunks/" in path:
            cid = path.rsplit("/", 1)[1]
            found = [h for h in self.hits if h["chunk_id"] == cid]
            return (200, found[0]) if found else (404, {"detail": f"chunk not found: {cid}"})
        if path.endswith("/search"):
            if json["query"] == "없는개체":
                return 200, {"results": []}
            return 200, {"results": [{"node_id": "InsuranceTerm:경계성종양진단비", "node_type": "InsuranceTerm",
                                      "score": 0.77}]}
        if path.endswith("/neighbors"):
            return 200, {"anchor": params["node_id"], "truncated": False, "total_neighbors": 2,
                         "nodes": [{"id": "InsuranceTerm:경계성종양진단비", "name": "경계성종양진단비"},
                                   {"id": "InsuranceTerm:계약일", "name": "계약일"},
                                   {"id": "InsuranceContract:보험계약", "name": "보험계약"}],
                         "links": [{"source": "InsuranceTerm:경계성종양진단비", "target": "InsuranceTerm:계약일",
                                    "predicate": "hasCondition"},
                                   {"source": "InsuranceContract:보험계약",
                                    "target": "InsuranceTerm:경계성종양진단비", "predicate": "definesTerm"}]}
        if path.endswith("/stats"):
            return 200, {"namespace": ns, "nodes": 191, "edges": 145, "chunks": 92, "files": []}
        if path.endswith("/documents/text"):
            self.namespaces.append(ns)
            return 200, {"source": json["source"], "chunks": 3}
        return 404, {"detail": "no route"}

    def paths(self):
        return [c[1] for c in self.calls]


def kb(server, **kw):
    return KnowledgeBase(namespace=kw.pop("namespace", "research"), transport=server, **kw)


# ── search ──────────────────────────────────────────────────────────────────

async def test_search_uses_graph_route_by_default_and_returns_passages():
    server = FakeServer()
    found = await kb(server).search("암 진단비", top_k=3)
    assert server.paths()[-1] == "/graphs/research/retrieve"
    assert server.calls[-1][2] == {"query": "암 진단비", "top_k": 3}
    assert found == [Passage(chunk_id="c1", text=HIT["text"], source="약관.pdf", section="제3조", index=16,
                             score=0.68, matched_via=("InsuranceTerm:암진단비",))]


async def test_search_without_graph_uses_plain_passage_route():
    server = FakeServer()
    found = await kb(server, graph=False).search("암 진단비")
    assert server.paths()[-1] == "/graphs/research/chunks"
    assert found[0].chunk_id == "c1" and found[0].matched_via == ()
    await kb(server).search("암 진단비", graph=False)            # per-call switch wins over the default
    assert server.paths()[-1] == "/graphs/research/chunks"


async def test_unknown_namespace_is_an_error_not_an_empty_result():
    server = FakeServer(namespaces=("research",))
    with pytest.raises(KnowledgeError, match="nope"):
        await kb(server, namespace="nope").search("암 진단비")
    assert await kb(server).search("암 진단비")                  # control: a known namespace answers


async def test_namespace_is_checked_once():
    server = FakeServer()
    base = kb(server)
    await base.search("a")
    await base.search("b")
    assert server.paths().count("/namespaces") == 1


async def test_server_error_raises_instead_of_returning_nothing():
    server = FakeServer()
    server.fail_with = (500, {"detail": "boom"})
    with pytest.raises(KnowledgeError, match="500"):
        await kb(server).search("암 진단비")


async def test_slow_server_raises_within_the_timeout():
    server = FakeServer()
    server.delay = 0.5
    with pytest.raises(KnowledgeError, match="timed out"):
        await kb(server, timeout=0.05).search("암 진단비")
    server.delay = 0.0
    assert await kb(server, timeout=0.05).search("암 진단비")    # control: a fast server is not cut off


async def test_blank_query_is_rejected_before_any_call():
    server = FakeServer()
    with pytest.raises(KnowledgeError):
        await kb(server).search("   ")
    assert server.calls == []


# ── related / source / status / add ─────────────────────────────────────────

async def test_related_resolves_the_name_and_names_both_ends():
    server = FakeServer()
    rel = await kb(server).related("경계성종양 진단비")
    assert rel.node_id == "InsuranceTerm:경계성종양진단비" and rel.name == "경계성종양진단비"
    assert rel.relations == [("경계성종양진단비", "hasCondition", "계약일"),
                             ("보험계약", "definesTerm", "경계성종양진단비")]
    assert rel.truncated is False


async def test_related_returns_none_when_no_node_matches():
    assert await kb(FakeServer()).related("없는개체") is None


async def test_source_returns_the_passage_or_none():
    base = kb(FakeServer())
    assert (await base.source("c1")).text == HIT["text"]
    assert await base.source("missing") is None


async def test_status_reports_counts():
    assert await kb(FakeServer()).status() == {"namespace": "research", "nodes": 191, "edges": 145, "chunks": 92}


async def test_add_text_posts_the_document_and_needs_no_existing_namespace():
    server = FakeServer(namespaces=())
    out = await kb(server, namespace="fresh").add_text("note.md", "본문")
    assert server.calls[-1] == ("POST", "/graphs/fresh/documents/text", {}, {"source": "note.md", "text": "본문",
                                                                           "actor": "logosai"})
    assert out["chunks"] == 3


async def test_add_path_reads_text_files_and_reports_what_it_skipped(tmp_path):
    (tmp_path / "a.md").write_text("# 제목\n본문", encoding="utf-8")
    (tmp_path / "b.txt").write_text("", encoding="utf-8")            # empty: nothing to add
    (tmp_path / "c.xyz").write_text("?", encoding="utf-8")           # unknown type
    server = FakeServer(namespaces=())
    rows = await kb(server, namespace="fresh").add_path(tmp_path)
    by_name = {r["source"]: r for r in rows}
    assert by_name["a.md"]["chunks"] == 3
    assert "empty" in by_name["b.txt"]["skipped"]
    assert "unsupported" in by_name["c.xyz"]["skipped"]
    assert [c[3]["source"] for c in server.calls if c[0] == "POST"] == ["a.md"]


# ── tools on an agent ───────────────────────────────────────────────────────

def _agent():
    from logosai import LogosAIAgent
    from logosai.agent_types import AgentType
    from logosai.config import AgentConfig

    class A(LogosAIAgent):
        async def process(self, query, context=None):
            return None
    return A(AgentConfig(name="kb_agent", agent_type=AgentType.CUSTOM, description="d"))


async def test_use_knowledge_registers_three_tools_that_call_the_knowledge_base():
    server, agent = FakeServer(), _agent()
    agent.use_knowledge(kb(server))
    names = [t["name"] for t in agent._tools]
    assert names == ["kb_search", "kb_related", "kb_source"]

    text = await agent._tool_executors["kb_search"](query="암 진단비")
    assert "[1]" in text and HIT["text"] in text and "약관.pdf" in text and "c1" in text
    assert "hasCondition" in await agent._tool_executors["kb_related"](entity="경계성종양 진단비")
    assert HIT["text"] in await agent._tool_executors["kb_source"](chunk_id="c1")


async def test_trace_records_passages_and_an_empty_search_is_not_grounded():
    agent = _agent()
    agent.use_knowledge(kb(FakeServer(hits=())))
    text = await agent._tool_executors["kb_search"](query="화성 기후")
    assert "No passages" in text
    assert agent.knowledge_trace() == {"searches": 1, "passages": [], "errors": []}
    assert grounded(agent.knowledge_trace()) is False

    agent2 = _agent()
    agent2.use_knowledge(kb(FakeServer()))
    await agent2._tool_executors["kb_search"](query="암 진단비")
    await agent2._tool_executors["kb_search"](query="암 진단비")       # the same passage twice is one source
    trace = agent2.knowledge_trace()
    assert trace["searches"] == 2
    assert trace["passages"] == [{"chunk_id": "c1", "source": "약관.pdf", "section": "제3조"}]
    assert grounded(trace) is True


async def test_tool_failure_is_told_to_the_model_and_recorded():
    server, agent = FakeServer(), _agent()
    server.fail_with = (500, {"detail": "boom"})
    agent.use_knowledge(kb(server))
    text = await agent._tool_executors["kb_search"](query="암 진단비")
    assert "failed" in text and "500" in text
    assert len(agent.knowledge_trace()["errors"]) == 1
    assert grounded(agent.knowledge_trace()) is False


def test_an_agent_without_knowledge_has_no_kb_tools():
    assert [t["name"] for t in _agent()._tools if t["name"].startswith("kb_")] == []


# ── CLI wiring ──────────────────────────────────────────────────────────────

def _run_cli(monkeypatch, argv, server):
    import sys
    from logosai import knowledge
    from logosai.cli import main as cli
    monkeypatch.setattr(knowledge, "default_transport", lambda url, timeout: server)
    monkeypatch.setattr(sys, "argv", ["logosai"] + argv)
    with pytest.raises(SystemExit) as done:
        cli.main()
    return done.value.code


def test_cli_status_reaches_the_namespace(monkeypatch, capsys):
    server = FakeServer()
    assert _run_cli(monkeypatch, ["kb", "status", "--namespace", "research"], server) == 0
    assert "/graphs/research/stats" in server.paths()
    assert "92" in capsys.readouterr().out


def test_cli_add_sends_each_file(monkeypatch, capsys, tmp_path):
    (tmp_path / "a.md").write_text("본문", encoding="utf-8")
    server = FakeServer(namespaces=())
    assert _run_cli(monkeypatch, ["kb", "add", str(tmp_path), "--namespace", "fresh"], server) == 0
    assert "/graphs/fresh/documents/text" in server.paths()
    assert "a.md" in capsys.readouterr().out


def test_cli_search_prints_passages_and_fails_when_there_are_none(monkeypatch, capsys):
    assert _run_cli(monkeypatch, ["kb", "search", "암 진단비", "--namespace", "research"], FakeServer()) == 0
    assert "약관.pdf" in capsys.readouterr().out
    assert _run_cli(monkeypatch, ["kb", "search", "암 진단비", "--namespace", "research", "--no-graph"],
                    FakeServer(hits=())) == 1


def test_cli_unknown_namespace_exits_with_an_error(monkeypatch, capsys):
    assert _run_cli(monkeypatch, ["kb", "status", "--namespace", "nope"], FakeServer()) == 1
    assert "nope" in capsys.readouterr().err
