"""Procedure notes in the experience graph: a run says which playbook it followed, and selection reads
how those runs went.

Stage 5 of the growth loop. The model declared ``Playbook``, ``followed`` and ``playbook_pass_rate``
from the start, but nothing wrote the link, so the graph knew nothing about any playbook.

    write   a run that was given a playbook      Run ─followed→ Playbook (named "<agent>:<playbook>")
            a caller that judged the run         Run.outcome = passed | failed
            recompute                            Playbook.runs, .judged, .pass_rate (of judged runs only)
    read    select_playbook                      a playbook with enough judged runs and a low pass rate
                                                 is not offered; the question itself is unchanged

The graph can only take a playbook away from the list a person approved, never add one, and when it
cannot be read nothing is taken away.
"""
import asyncio

import pytest

from logosai import experience
from logosai.checkpoints import CheckpointStore, Run
from logosai.mixins import playbook as pbmixin
from logosai.playbooks import PlaybookStore
from test_gap_graph import Graph, _on
from test_playbook_select import _LLM, _agent, _approved, _run as _loop

PB = "Playbook:currency_agent:fx-fallback"


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("LOGOSAI_CHECKPOINTS_DIR", str(tmp_path / "runs"))
    monkeypatch.setenv("LOGOSAI_TOOL_LOOP_CONFIRM", "false")
    monkeypatch.delenv("LOGOSAI_EXPERIENCE_URL", raising=False)
    experience.reset_stats()


def _done(**kw):
    base = dict(run_id="r1", agent_id="currency_agent", query="환율 알려줘", status="done",
                created_at=1_797_140_000.0, updated_at=1_797_140_005.0)
    base.update(kw)
    return Run(**base)


def _ops(edits, op, **match):
    return [e for e in edits if e["op"] == op and all(e.get(k) == v for k, v in match.items())]


# ── what a run says ──────────────────────────────────────────────────────────────────────────────

def test_a_run_that_followed_a_playbook_links_to_it():
    _, edits = experience.run_bundle(_done(playbook="fx-fallback"))
    [node] = _ops(edits, "upsert", type="Playbook")
    assert node["name"] == "currency_agent:fx-fallback" and node["attrs"]["status"] == "approved"
    assert _ops(edits, "link", predicate="followed") == [
        {"op": "link", "source": "Run:r1", "predicate": "followed", "target": PB}]
    names = [f"{e['type']}:{e['name']}" for e in edits if e["op"] == "upsert"]
    assert names.index(PB) < edits.index(_ops(edits, "link", predicate="followed")[0])   # node before its link


def test_a_run_without_a_playbook_names_none():
    _, edits = experience.run_bundle(_done())
    assert not _ops(edits, "upsert", type="Playbook") and not _ops(edits, "link", predicate="followed")


@pytest.mark.parametrize("status, judged, expected", [
    ("done", "", "unknown"), ("done", "passed", "passed"), ("done", "failed", "failed"),
    ("failed", "passed", "failed"),                      # a run that did not end with an answer did not pass
    ("done", "great", "unknown"),                        # only the declared values go in
])
def test_the_outcome_is_what_a_caller_judged_and_never_guessed(status, judged, expected):
    _, edits = experience.run_bundle(_done(status=status, outcome=judged))
    assert _ops(edits, "upsert", type="Run")[0]["attrs"]["outcome"] == expected


def test_the_store_keeps_the_playbook_and_the_outcome(tmp_path):
    store = CheckpointStore(tmp_path / "s")
    store.create(_done(playbook="fx-fallback"))
    assert store.load("r1").playbook == "fx-fallback" and store.load("r1").outcome == ""
    assert store.judge("r1", True).outcome == "passed" and store.load("r1").outcome == "passed"
    assert store.judge("r1", False).outcome == "failed"
    assert store.judge("nope", True) is None                                  # no such run: nothing to mark


def test_an_older_runs_file_gains_the_two_columns(tmp_path):
    import sqlite3
    root = tmp_path / "old"
    root.mkdir()
    conn = sqlite3.connect(root / "runs.db")
    conn.execute("CREATE TABLE runs (run_id TEXT PRIMARY KEY, agent_id TEXT, query TEXT, status TEXT,"
                 " messages TEXT, iteration INTEGER, max_iterations INTEGER, in_flight TEXT, pending TEXT,"
                 " decided_by TEXT, decision_reason TEXT, answer TEXT, error TEXT, created_at REAL, updated_at REAL)")
    conn.execute("INSERT INTO runs (run_id, status, messages) VALUES ('old1', 'done', '[]')")
    conn.commit()
    conn.close()
    run = CheckpointStore(root).load("old1")
    assert run.playbook == "" and run.outcome == ""


# ── the loop writes it ───────────────────────────────────────────────────────────────────────────

def test_a_loop_that_was_given_a_playbook_sends_the_link(tmp_path, monkeypatch):
    server = Graph()
    _on(monkeypatch, server)
    agent = _agent(tmp_path, monkeypatch)
    _approved(agent, tmp_path)
    out = _loop(agent, _LLM("fx-fallback"))
    assert PB in server.nodes
    [(run, target)] = [(s, t) for s, p, t in server.edges if p == "followed"]
    assert target == PB and run == f"Run:{out.content['run_id']}"


def test_a_loop_that_picked_nothing_sends_no_link(tmp_path, monkeypatch):
    server = Graph()
    _on(monkeypatch, server)
    agent = _agent(tmp_path, monkeypatch)
    _approved(agent, tmp_path)
    _loop(agent, _LLM("none"))
    assert any(k.startswith("Run:") for k in server.nodes)                    # control: the run did go out
    assert not [e for e in server.edges if e[1] == "followed"]


def test_judging_a_run_reaches_the_graph_and_still_counts_locally(tmp_path, monkeypatch):
    server = Graph()
    _on(monkeypatch, server)
    agent = _agent(tmp_path, monkeypatch)
    _approved(agent, tmp_path)
    run_id = _loop(agent, _LLM("fx-fallback")).content["run_id"]
    assert server.nodes[f"Run:{run_id}"]["outcome"] == "unknown"              # control: not judged yet
    agent.record_playbook_outcome("fx-fallback", True, run_id=run_id)
    asyncio.run(experience.export_runs())
    assert server.nodes[f"Run:{run_id}"]["outcome"] == "passed"
    assert PlaybookStore(tmp_path).list("currency_agent")[0].successes == 1
    agent.record_playbook_outcome("fx-fallback", False)                       # the older call, no run named
    assert PlaybookStore(tmp_path).list("currency_agent")[0].failures == 1


# ── the counts ───────────────────────────────────────────────────────────────────────────────────

def _history(server, outcomes, name="fx-fallback"):
    """Runs that followed the playbook, written the way a loop writes them."""
    async def go():
        graph = experience.ExperienceGraph()
        for i, outcome in enumerate(outcomes):
            params, edits = experience.run_bundle(_done(run_id=f"{name}-{i}", playbook=name, outcome=outcome))
            await graph.apply("record_run", params, edits, actor="agent:currency_agent")
        await graph.recompute()
    asyncio.run(go())


def test_recompute_counts_followed_runs_and_rates_only_the_judged_ones(monkeypatch):
    server = Graph()
    _on(monkeypatch, server)
    _history(server, ["passed", "passed", "failed", ""])
    node = server.nodes[PB]
    assert (node["runs"], node["judged"], node["pass_rate"]) == (4, 3, 0.6667)


def test_a_playbook_nobody_judged_has_no_rate(monkeypatch):
    server = Graph()
    _on(monkeypatch, server)
    _history(server, ["", ""])
    assert server.nodes[PB]["runs"] == 2 and server.nodes[PB]["judged"] == 0
    assert "pass_rate" not in server.nodes[PB]                                # 0 of 0 is not 0%


# ── selection reads it ───────────────────────────────────────────────────────────────────────────

def _pick(agent, llm, query="환율 알려줘"):
    return asyncio.run(agent.select_playbook(query, llm))


def test_a_playbook_that_kept_failing_is_not_offered(tmp_path, monkeypatch):
    server = Graph()
    _on(monkeypatch, server)
    agent = _agent(tmp_path, monkeypatch)
    _approved(agent, tmp_path)
    _history(server, ["failed"] * 4 + ["passed"])                             # 5 judged, 20% passed
    llm = _LLM("fx-fallback")
    assert _pick(agent, llm) is None
    assert llm.asked == [], "the only playbook was taken out, so there is nothing to ask"


def test_a_playbook_that_mostly_passed_is_offered(tmp_path, monkeypatch):
    """Control — same amount of history, the other way round."""
    server = Graph()
    _on(monkeypatch, server)
    agent = _agent(tmp_path, monkeypatch)
    _approved(agent, tmp_path)
    _history(server, ["passed"] * 4 + ["failed"])
    assert _pick(agent, _LLM("fx-fallback")).name == "fx-fallback"


def test_too_few_judged_runs_take_nothing_away(tmp_path, monkeypatch):
    server = Graph()
    _on(monkeypatch, server)
    agent = _agent(tmp_path, monkeypatch)
    _approved(agent, tmp_path)
    _history(server, ["failed"] * (pbmixin.MIN_JUDGED - 1) + [""] * 3)
    assert _pick(agent, _LLM("fx-fallback")).name == "fx-fallback"


def test_only_the_failing_one_leaves_the_list_and_the_question_is_the_same(tmp_path, monkeypatch):
    server = Graph()
    _on(monkeypatch, server)
    agent = _agent(tmp_path, monkeypatch)
    _approved(agent, tmp_path)
    _approved(agent, tmp_path, name="fx-rounding", description="환율 반올림 규칙")
    _history(server, ["failed"] * 5)
    llm = _LLM("fx-rounding")
    assert _pick(agent, llm).name == "fx-rounding"
    [good] = [p for p in PlaybookStore(tmp_path).list("currency_agent", "approved") if p.name == "fx-rounding"]
    assert llm.asked == [pbmixin.selection_prompt("환율 알려줘", [good])]
    assert PlaybookStore(tmp_path).list("currency_agent", "approved")[0].status == "approved"   # the file is not touched


def test_another_agents_playbook_of_the_same_name_does_not_count(tmp_path, monkeypatch):
    server = Graph()
    _on(monkeypatch, server)
    agent = _agent(tmp_path, monkeypatch)
    _approved(agent, tmp_path)

    async def go():
        graph = experience.ExperienceGraph()
        for i in range(5):
            params, edits = experience.run_bundle(
                _done(run_id=f"o{i}", agent_id="other_agent", playbook="fx-fallback", outcome="failed"))
            await graph.apply("record_run", params, edits, actor="agent:other_agent")
        await graph.recompute()
    asyncio.run(go())
    assert server.nodes["Playbook:other_agent:fx-fallback"]["pass_rate"] == 0     # control: it did fail there
    assert _pick(agent, _LLM("fx-fallback")).name == "fx-fallback"


def test_a_graph_that_cannot_be_read_takes_nothing_away(tmp_path, monkeypatch):
    server = Graph()
    _on(monkeypatch, server)
    agent = _agent(tmp_path, monkeypatch)
    _approved(agent, tmp_path)
    _history(server, ["failed"] * 5)
    server.down = True
    assert _pick(agent, _LLM("fx-fallback")).name == "fx-fallback"


def test_without_an_address_the_graph_is_not_asked(tmp_path, monkeypatch):
    agent = _agent(tmp_path, monkeypatch)
    _approved(agent, tmp_path)
    made = []
    monkeypatch.setattr(experience, "ExperienceGraph", lambda *a, **kw: made.append(1) or (_ for _ in ()).throw(RuntimeError))
    assert _pick(agent, _LLM("fx-fallback")).name == "fx-fallback"
    assert made == []


def test_the_older_index_mode_still_records_its_run(tmp_path, monkeypatch):
    """The link is written only when the loop itself put a playbook in the prompt; in index mode the
    model opens one by itself, and the run goes out without a link."""
    server = Graph()
    _on(monkeypatch, server)
    agent = _agent(tmp_path, monkeypatch, mode="index")
    _approved(agent, tmp_path)
    out = _loop(agent, _LLM("fx-fallback"))
    assert f"Run:{out.content['run_id']}" in server.nodes
    assert not [e for e in server.edges if e[1] == "followed"]
