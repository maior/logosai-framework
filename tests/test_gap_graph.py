"""Gaps go into the ontology with their evidence, the agent built for them, and the run that passed.

Stage 4 of the growth loop. The resident's growth request file is the original; what this adds is the
same facts in the graph, written only through the declared gap actions:

    open_gap               a gap with the failed runs as evidence        (actor: the resident)
    register_built_agent   the agent a person approved, and for which gap (actor: the person)
    close_gap              the run that passed after the build            (actor: the resident)
    dismiss_gap            a person set the gap aside                     (actor: the person)

What these tests pin down:
  - nothing is sent without an ontology address, and the resident never fails because of the graph
  - a gap cannot be opened without evidence, registered without a name, or closed without a passed run
  - the evidence reaches the builder
  - what could not be sent goes out later, in order
  - the chain gap → failed runs → built agent → passing run can be read back
"""
import asyncio
import json

import pytest

from logosai import experience, gaps
from logosai.resident import GrowthRequest, Resident, ResidentStore, grow


class Graph:
    """A stand-in for the ontology server that keeps what the actions wrote, and refuses like the real
    one: a link to a node that is not there, a class the action does not name, a value outside the enum."""

    def __init__(self, down=False, reject=None):
        self.down, self.reject = down, reject
        self.nodes, self.edges, self.log = {}, [], []

    async def send(self, method, path, params=None, json=None):
        if self.down:
            raise ConnectionError("connection refused")
        if path.endswith("/model"):
            return 200, {"classes": dict.fromkeys(experience.CLASSES, {}),
                         "actions": dict.fromkeys(experience.ACTIONS, {}),
                         "functions": {n: {"version": experience.MODEL_VERSION} for n in experience.FUNCTIONS}}
        if "/actions/" in path:
            action = path.split("/actions/")[1].split("/")[0]
            errors = self._check(action, json)
            if self.reject == action:
                errors.append("refused by the test")
            self.log.append({"action": action, "actor": json["actor"], "params": json["params"],
                             "status": "rejected" if errors else "applied"})
            if errors:
                return 422, {"detail": {"errors": errors}}
            self._apply(json["edits"])
            return 200, {"status": "applied", "applied": len(json["edits"])}
        if path.endswith("/node"):
            nid = params["id"]
            if nid not in self.nodes:
                return 404, {"detail": "node_not_found"}
            return 200, {"id": nid, "attrs": dict(self.nodes[nid]),
                         "out_edges": [{"predicate": p, "target": t} for s, p, t in self.edges if s == nid]}
        if path.endswith("/edges"):
            return 200, {"edges": [{"source": s, "predicate": p, "target": t} for s, p, t in self.edges
                                   if p == params["predicate"]]}
        if path.endswith("/data"):
            kind = params["types"]
            items = [{"id": k, "name": k.split(":", 1)[1], "attrs": dict(v)} for k, v in self.nodes.items()
                     if k.startswith(kind + ":")]
            return 200, {"nodes": items[params.get("offset", 0):]}
        if path.endswith("/query") and "rel_target" not in params:
            ids = [k for k in self.nodes if k.startswith(params["type"] + ":")]
            return 200, {"total": len(ids), "items": [{"node_id": i} for i in ids][params.get("offset", 0):]}
        if path.endswith("/query"):
            n = sum(1 for s, p, t in self.edges if p == params["rel_predicate"] and t == params["rel_target"])
            return 200, {"total": n, "items": []}
        return 200, {}

    def _check(self, action, body):
        errors, made = [], set()
        affects = experience.ACTIONS[action]["affects"]
        for name, spec in experience.ACTIONS[action]["params"].items():
            if spec.get("required") and body["params"].get(name) in (None, "", []):
                errors.append(f"{name}: required")
        for e in body["edits"]:
            if e["op"] == "upsert":
                if e["type"] not in affects:
                    errors.append(f"{action} may not touch {e['type']}")
                for key, value in e["attrs"].items():
                    spec = experience.CLASSES[e["type"]]["properties"].get(key)
                    if spec is None:
                        errors.append(f"{e['type']}.{key} is not declared")
                    elif spec.get("enum") and value not in spec["enum"]:
                        errors.append(f"{e['type']}.{key}={value} is outside the allowed values")
                made.add(f"{e['type']}:{e['name']}")
            elif e["op"] == "link":
                for end in (e["source"], e["target"]):
                    if end not in self.nodes and end not in made:
                        errors.append(f"link to a node that is not there: {end}")
                p = experience.PREDICATES[e["predicate"]]
                if not e["source"].startswith(p["domain"] + ":") or not e["target"].startswith(p["range"] + ":"):
                    errors.append(f"{e['predicate']} between the wrong classes")
        return errors

    def _apply(self, edits):
        for e in edits:
            if e["op"] == "upsert":
                self.nodes.setdefault(f"{e['type']}:{e['name']}", {}).update(e["attrs"])
            elif e["op"] == "link" and (e["source"], e["predicate"], e["target"]) not in self.edges:
                self.edges.append((e["source"], e["predicate"], e["target"]))
            elif e["op"] == "derive":
                prop = experience.FUNCTIONS[e["function"]]["output"]["property"]
                self.nodes[e["node_id"]][prop] = e["value"]

    def applied(self):
        return [entry["action"] for entry in self.log if entry["status"] == "applied"]

    def actor(self, action):
        return [entry["actor"] for entry in self.log if entry["action"] == action and entry["status"] == "applied"]


class Clock:
    def __init__(self, t=1_797_140_000.0):
        self.t = t

    def __call__(self):
        return self.t


WRONG = {"answer": "celsius_temperature: -1.1111", "agents": ["f2c_agent"],
         "evaluation": {"passed": False, "reason": "방향이 반대"}}
RIGHT = {"answer": "섭씨 30도는 화씨 86도입니다", "agents": ["c2f_agent"],
         "evaluation": {"passed": True, "reason": ""}}
RIGHT_BY_ANOTHER = {**RIGHT, "agents": ["calculator_agent"]}


@pytest.fixture(autouse=True)
def _quiet(monkeypatch):
    monkeypatch.delenv("LOGOSAI_EXPERIENCE_URL", raising=False)
    experience.reset_stats()


def _on(monkeypatch, server):
    monkeypatch.setenv("LOGOSAI_EXPERIENCE_URL", "http://ontology.test")
    monkeypatch.setattr(experience, "default_transport", lambda url, timeout: server.send)


def _answers(*results):
    calls = []

    async def run(goal_text):
        calls.append(goal_text)
        return results[min(len(calls) - 1, len(results) - 1)]
    return run


def _paused_goal(tmp_path, *results):
    """A resident ("desk") whose one goal was run three times and then paused."""
    clock = Clock()
    store = ResidentStore(tmp_path, clock=clock)
    r = Resident("desk", _answers(*results), store=store, clock=clock)
    goal = store.add_goal("섭씨 30도는 화씨로 몇 도야?", every_seconds=3600, by="owner")
    for _ in range(3):
        asyncio.run(r.tick())
        clock.t += 3600
    return store, store.goal(goal.id)


def _builder(result):
    async def build(goal_text, reason, rejected_agents=()):
        build.calls.append((goal_text, reason, list(rejected_agents)))
        return result
    build.calls = []
    return build


BUILT = {"ok": True, "agent_id": "c2f_agent"}


def _grow(store, after=RIGHT, built=BUILT, by="kim"):
    [req] = store.growth()
    builder = _builder(built)
    out = asyncio.run(grow(store, req.id, by=by, builder=builder, executor=_answers(after), name="desk"))
    return out, builder


def _request(**kw):
    base = dict(id="q1", goal_id="g1", goal="섭씨 30도는 화씨로 몇 도야?", reason="3 answers failed",
                evidence=[{"ts": 1_797_140_000.0 + i * 3600, "reason": "evaluation failed: 방향이 반대",
                           "answer": "-1.1111", "agents": ["f2c_agent"]} for i in range(3)])
    base.update(kw)
    return GrowthRequest(**base)


def _built(**kw):
    base = dict(status="built", decided_by="kim", agent_id="c2f_agent", built_ts=1_797_160_000.0,
                retry_ok=True, retry_ts=1_797_160_100.0, retry_agents=["c2f_agent"])
    base.update(kw)
    return _request(**base)


def _ops(edits, op, **match):
    return [e for e in edits if e["op"] == op and all(e.get(k) == v for k, v in match.items())]


# ── which state a request stands for ─────────────────────────────────────────────────────────────

@pytest.mark.parametrize("request_, state", [
    (_request(), "open"),
    (_request(status="approved", decided_by="kim"), "open"),
    (_request(status="failed", decided_by="kim", outcome="no agent was built"), "open"),
    (_built(retry_ok=False), "building"),
    (_built(), "closed"),
    (_request(status="rejected", decided_by="kim"), "dismissed"),
])
def test_a_request_stands_for_one_gap_state(request_, state):
    assert gaps.target_state(request_) == state


# ── the bundles (pure) ───────────────────────────────────────────────────────────────────────────

def test_opening_a_gap_records_the_failed_runs_first_then_links_them():
    steps = gaps.steps(_request(), "desk")
    assert [s.action for s in steps] == ["record_run"] * 3 + ["open_gap"]
    run = _ops(steps[0].edits, "upsert", type="Run")[0]
    assert run["attrs"]["outcome"] == "failed" and run["attrs"]["status"] == "done"
    assert run["attrs"]["request"] == "섭씨 30도는 화씨로 몇 도야?"
    assert _ops(steps[0].edits, "link", predicate="ranBy")[0]["target"] == "AgentRef:f2c_agent"
    opened = steps[-1]
    gap = _ops(opened.edits, "upsert", type="Gap")[0]
    assert gap["name"] == "desk:q1" and gap["attrs"]["status"] == "open"
    links = _ops(opened.edits, "link", predicate="evidencedBy")
    assert len(links) == 3 and {l["source"] for l in links} == {"Gap:desk:q1"}
    assert [l["target"] for l in links] == [f"Run:{n}" for n in opened.params["evidence"]]
    assert opened.actor == "resident:desk" and opened.state == "open"


def test_a_run_nobody_is_named_for_is_attributed_to_the_resident():
    request = _request(evidence=[{"ts": 1_797_140_000.0, "reason": "evaluation failed: x", "answer": "y", "agents": []}])
    run = gaps.steps(request, "desk")[0]
    assert _ops(run.edits, "link", predicate="ranBy")[0]["target"] == "AgentRef:resident:desk"


def test_a_gap_without_a_dated_failed_run_cannot_be_opened():
    assert gaps.steps(_request(), "desk")                               # control: with evidence it can
    with pytest.raises(experience.ExperienceError):
        gaps.steps(_request(evidence=[]), "desk")
    with pytest.raises(experience.ExperienceError):
        gaps.steps(_request(evidence=[{"reason": "x", "answer": "y", "agents": []}]), "desk")


def test_the_built_agent_is_registered_in_the_approvers_name_with_where_it_came_from():
    step = [s for s in gaps.steps(_built(), "desk") if s.action == "register_built_agent"][0]
    assert step.actor == "person:kim" and step.params == {"gap": "desk:q1", "by": "kim", "agent_id": "c2f_agent"}
    agent = _ops(step.edits, "upsert", type="AgentRef")[0]["attrs"]
    assert agent["built_for"] == "desk:q1" and agent["built_by"] == "kim" and agent["request_id"] == "q1"
    assert agent["registry"] == "logos_system" and agent["built_at"].startswith("2026-")
    assert _ops(step.edits, "link", predicate="closes") == [
        {"op": "link", "source": "AgentRef:c2f_agent", "predicate": "closes", "target": "Gap:desk:q1"}]
    assert _ops(step.edits, "upsert", type="Gap")[0]["attrs"] == {"status": "building"}


def test_an_agent_cannot_be_registered_without_the_approvers_name():
    with pytest.raises(experience.ExperienceError):
        gaps.steps(_built(decided_by=""), "desk")


def test_a_gap_closes_on_the_run_that_passed():
    steps = gaps.steps(_built(), "desk")
    assert [s.action for s in steps][-2:] == ["record_run", "close_gap"]
    retry = _ops(steps[-2].edits, "upsert", type="Run")[0]
    assert retry["attrs"]["outcome"] == "passed"
    assert _ops(steps[-2].edits, "link", predicate="ranBy")[0]["target"] == "AgentRef:c2f_agent"
    close = steps[-1]
    assert _ops(close.edits, "link", predicate="verifiedBy")[0]["target"] == f"Run:{retry['name']}"
    gap = _ops(close.edits, "upsert", type="Gap")[0]["attrs"]
    assert gap["status"] == "closed" and gap["closed_at"].startswith("2026-")
    assert close.actor == "resident:desk"


def test_a_gap_whose_goal_still_fails_is_not_closed():
    actions = [s.action for s in gaps.steps(_built(retry_ok=False), "desk")]
    assert "register_built_agent" in actions                           # control: the build is still recorded
    assert "close_gap" not in actions


def test_a_passed_run_without_a_time_does_not_close_the_gap():
    """A request file written before the retry time was kept: 'passed' alone is not a run to point at."""
    assert gaps.steps(_built(), "desk")[-1].action == "close_gap"       # control
    with pytest.raises(experience.ExperienceError):
        gaps.steps(_built(retry_ts=None), "desk")


def test_dismissing_is_in_the_persons_name_and_carries_the_reason():
    step = gaps.steps(_request(status="rejected", decided_by="kim", outcome="계산 에이전트로 충분"), "desk")[-1]
    assert step.action == "dismiss_gap" and step.actor == "person:kim"
    assert step.params == {"gap": "desk:q1", "by": "kim", "reason": "계산 에이전트로 충분"}
    assert _ops(step.edits, "upsert", type="Gap")[0]["attrs"]["status"] == "dismissed"


def test_every_step_touches_only_what_its_action_declares():
    for request in (_request(), _built(), _request(status="rejected", decided_by="kim")):
        for step in gaps.steps(request, "desk"):
            affects = experience.ACTIONS[step.action]["affects"]
            assert {e["type"] for e in _ops(step.edits, "upsert")} <= set(affects), step.action
            assert set(step.params) == set(experience.ACTIONS[step.action]["params"]), step.action


def test_the_evidence_brief_names_what_was_answered_and_why_it_failed():
    brief = gaps.evidence_brief(_request())
    assert "-1.1111" in brief and "방향이 반대" in brief and "f2c_agent" in brief
    long = _request(evidence=[{"ts": 1.0, "reason": "r" * 500, "answer": "a" * 500, "agents": []}] * 20)
    assert len(gaps.evidence_brief(long)) <= gaps.BRIEF_LIMIT


# ── wiring: the resident and the approval ────────────────────────────────────────────────────────

def test_without_an_address_nothing_is_sent_and_nothing_is_counted(tmp_path):
    store, goal = _paused_goal(tmp_path, WRONG)
    assert goal.status == "paused" and len(store.growth()) == 1         # control: the request was made
    assert asyncio.run(gaps.sync_growth(store, "desk")) == {"sent": 0, "failed": 0}
    assert store.growth()[0].graph_state == "" and experience.stats()["failed"] == 0


def test_a_growth_request_opens_a_gap_with_its_failed_runs(tmp_path, monkeypatch):
    server = Graph()
    _on(monkeypatch, server)
    store, _ = _paused_goal(tmp_path, WRONG)
    [req] = store.growth()
    assert server.applied() == ["record_run"] * 3 + ["open_gap"]
    assert server.nodes[f"Gap:desk:{req.id}"]["status"] == "open"
    assert len([e for e in server.edges if e[1] == "evidencedBy"]) == 3
    assert req.graph_state == "open"


def test_the_builder_is_given_the_evidence(tmp_path):
    store, _ = _paused_goal(tmp_path, WRONG)
    _, builder = _grow(store)
    [(goal_text, reason, rejected)] = builder.calls
    assert "-1.1111" in reason and "방향이 반대" in reason               # what was answered, and why it failed
    assert rejected == ["f2c_agent"]


def test_an_approved_build_that_passes_closes_the_gap_and_the_chain_reads_back(tmp_path, monkeypatch):
    server = Graph()
    _on(monkeypatch, server)
    store, _ = _paused_goal(tmp_path, WRONG)
    out, _ = _grow(store)
    assert out.status == "built" and out.retry_ok and out.graph_state == "closed"
    assert server.applied()[4:] == ["register_built_agent", "record_run", "close_gap"]
    assert server.actor("register_built_agent") == ["person:kim"]
    assert server.actor("open_gap") == server.actor("close_gap") == ["resident:desk"]

    chain = asyncio.run(gaps.chain(experience.ExperienceGraph(), f"desk:{out.id}"))
    assert chain["gap"]["status"] == "closed"
    assert len(chain["evidence"]) == 3 and chain["evidence_agents"] == ["f2c_agent"]
    assert chain["built_agent"]["agent_id"] == "c2f_agent" and chain["built_agent"]["built_by"] == "kim"
    assert chain["verified_by"] and chain["verified_agents"] == ["c2f_agent"]
    assert chain["built_agent_ran"] is True


def test_the_chain_says_when_the_passing_run_did_not_use_the_built_agent(tmp_path, monkeypatch):
    _on(monkeypatch, Graph())
    store, _ = _paused_goal(tmp_path, WRONG)
    out, _ = _grow(store, after=RIGHT_BY_ANOTHER)
    chain = asyncio.run(gaps.chain(experience.ExperienceGraph(), f"desk:{out.id}"))
    assert chain["gap"]["status"] == "closed"                           # control: it did pass
    assert chain["verified_agents"] == ["calculator_agent"] and chain["built_agent_ran"] is False


def test_a_build_that_does_not_fix_the_goal_leaves_the_gap_building(tmp_path, monkeypatch):
    server = Graph()
    _on(monkeypatch, server)
    store, _ = _paused_goal(tmp_path, WRONG)
    out, _ = _grow(store, after=WRONG)
    assert out.retry_ok is False and out.graph_state == "building"
    assert "register_built_agent" in server.applied() and "close_gap" not in server.applied()
    assert server.nodes[f"Gap:desk:{out.id}"]["status"] == "building"


def test_a_failed_build_registers_nothing(tmp_path, monkeypatch):
    server = Graph()
    _on(monkeypatch, server)
    store, _ = _paused_goal(tmp_path, WRONG)
    out, _ = _grow(store, built={"ok": False, "error": "an equivalent agent already exists: f2c_agent"})
    assert out.status == "failed" and out.graph_state == "open"
    assert "register_built_agent" not in server.applied()
    assert server.nodes[f"Gap:desk:{out.id}"]["status"] == "open"


def test_a_failed_build_still_tells_the_graph_what_it_missed(tmp_path, monkeypatch):
    server = Graph(down=True)
    _on(monkeypatch, server)
    store, _ = _paused_goal(tmp_path, WRONG)
    assert store.growth()[0].graph_state == ""                          # control: the request was not sent
    server.down = False
    out, _ = _grow(store, built={"ok": False, "error": "no agent was created"})
    assert out.graph_state == "open" and server.applied()[-1] == "open_gap"


def test_the_resident_keeps_working_when_the_ontology_is_down_and_catches_up_in_order(tmp_path, monkeypatch):
    server = Graph(down=True)
    _on(monkeypatch, server)
    store, goal = _paused_goal(tmp_path, WRONG)
    out, _ = _grow(store)
    assert goal.status == "paused" and out.status == "built" and out.retry_ok   # the work itself went through
    assert out.graph_state == "" and experience.stats()["failed"] >= 1
    assert "connection refused" in experience.stats()["last_error"]

    server.down = False
    assert asyncio.run(gaps.sync_growth(store, "desk")) == {"sent": 1, "failed": 0}
    assert server.applied() == ["record_run"] * 3 + ["open_gap", "register_built_agent", "record_run", "close_gap"]
    assert store.growth()[0].graph_state == "closed"


def test_what_is_already_in_the_graph_is_not_sent_again(tmp_path, monkeypatch):
    server = Graph()
    _on(monkeypatch, server)
    store, _ = _paused_goal(tmp_path, WRONG)
    before = len(server.log)
    assert before > 0                                                   # control: the first send happened
    assert asyncio.run(gaps.sync_growth(store, "desk")) == {"sent": 0, "failed": 0}
    assert len(server.log) == before


def test_a_refused_step_stops_there_and_the_earlier_steps_stay(tmp_path, monkeypatch):
    server = Graph(reject="register_built_agent")
    _on(monkeypatch, server)
    store, _ = _paused_goal(tmp_path, WRONG)
    out, _ = _grow(store)
    assert out.graph_state == "open"                                    # opened earlier, not moved past the refusal
    assert "close_gap" not in server.applied()
    assert experience.stats()["failed"] == 1 and "refused by the test" in experience.stats()["last_error"]


def test_the_server_refuses_a_gap_whose_evidence_run_is_missing(monkeypatch):
    """The stand-in behaves like the real server here; the live check repeats this against the real one."""
    server = Graph()
    _on(monkeypatch, server)
    step = gaps.steps(_request(), "desk")[-1]                           # open_gap without its record_run steps
    with pytest.raises(experience.ExperienceError):
        asyncio.run(experience.ExperienceGraph().apply(step.action, step.params, step.edits, actor=step.actor))
    assert server.nodes == {}


def test_a_rejected_request_dismisses_its_gap(tmp_path, monkeypatch):
    server = Graph()
    _on(monkeypatch, server)
    store, _ = _paused_goal(tmp_path, WRONG)
    [req] = store.growth()
    store.reject_growth(req.id, by="kim", reason="계산 에이전트로 충분")
    assert asyncio.run(gaps.sync_growth(store, "desk")) == {"sent": 1, "failed": 0}
    assert server.nodes[f"Gap:desk:{req.id}"]["status"] == "dismissed"
    assert server.nodes[f"Gap:desk:{req.id}"]["reason"] == "계산 에이전트로 충분"
    assert server.actor("dismiss_gap") == ["person:kim"]


def test_an_older_request_file_still_loads(tmp_path):
    store = ResidentStore(tmp_path)
    tmp_path.joinpath("growth.json").write_text(json.dumps([{
        "id": "old1", "goal_id": "g", "goal": "x", "reason": "r", "evidence": [], "status": "proposed",
        "decided_by": "", "agent_id": "", "outcome": "", "retry_ok": None}]), encoding="utf-8")
    [req] = store.growth()
    assert req.graph_state == "" and req.retry_agents == [] and req.retry_ts is None


# ── derived counts ───────────────────────────────────────────────────────────────────────────────

def test_recompute_counts_the_evidence_and_the_gaps_per_week(tmp_path, monkeypatch):
    server = Graph()
    _on(monkeypatch, server)
    store, _ = _paused_goal(tmp_path / "a", WRONG)
    out, _ = _grow(store)
    other, _ = _paused_goal(tmp_path / "b", WRONG)                      # a second gap, left open
    asyncio.run(experience.ExperienceGraph().recompute())
    assert server.nodes[f"Gap:desk:{out.id}"]["evidence_count"] == 3
    assert server.nodes[f"Gap:desk:{other.growth()[0].id}"]["evidence_count"] == 3
    week = server.nodes[f"Period:{experience.period_of(1_797_140_000.0)}"]
    assert week["gaps_opened"] == 2 and week["gaps_closed"] == 1


# ── the command line ─────────────────────────────────────────────────────────────────────────────

def _cli(monkeypatch, tmp_path, *argv):
    from logosai.cli import main as cli
    monkeypatch.setenv("LOGOSAI_RESIDENT_DIR", str(tmp_path))
    monkeypatch.setattr("sys.argv", ["logosai", "resident", *argv, "--name", "desk", "--by", "kim"])
    with pytest.raises(SystemExit) as done:
        cli.main()
    return done.value.code


def test_cli_reject_takes_a_reason_and_sends_the_dismissal(tmp_path, monkeypatch, capsys):
    server = Graph()
    _on(monkeypatch, server)
    store, _ = _paused_goal(tmp_path, WRONG)
    [req] = store.growth()
    assert _cli(monkeypatch, tmp_path, "growth-reject", req.id, "--reason", "계산 에이전트로 충분") == 0
    assert server.nodes[f"Gap:desk:{req.id}"]["status"] == "dismissed"
    assert server.nodes[f"Gap:desk:{req.id}"]["reason"] == "계산 에이전트로 충분"


def test_cli_sync_sends_what_is_waiting_and_says_how_many(tmp_path, monkeypatch, capsys):
    server = Graph(down=True)
    _on(monkeypatch, server)
    store, _ = _paused_goal(tmp_path, WRONG)
    server.down = False
    assert _cli(monkeypatch, tmp_path, "growth-sync") == 0
    assert "sent 1" in capsys.readouterr().out and store.growth()[0].graph_state == "open"


def test_cli_sync_without_an_address_says_so(tmp_path, monkeypatch, capsys):
    _paused_goal(tmp_path, WRONG)
    assert _cli(monkeypatch, tmp_path, "growth-sync") == 2
    assert "LOGOSAI_EXPERIENCE_URL" in capsys.readouterr().err


def test_cli_chain_prints_the_chain(tmp_path, monkeypatch, capsys):
    _on(monkeypatch, Graph())
    store, _ = _paused_goal(tmp_path, WRONG)
    out, _ = _grow(store)
    assert _cli(monkeypatch, tmp_path, "growth-chain", out.id) == 0
    printed = capsys.readouterr().out
    assert "closed" in printed and "c2f_agent" in printed and "f2c_agent" in printed and "kim" in printed


# ── taking back a closure ────────────────────────────────────────────────────────────────────────
# 2026-12-14: a gap was closed on a run whose answer was wrong (a made-up hash passed evaluation, and
# the run was credited to the built agent although another agent answered). Nothing could take it back.

def test_a_person_can_take_back_a_closure_and_the_gap_goes_back_to_building(tmp_path, monkeypatch):
    server = Graph()
    _on(monkeypatch, server)
    store, goal = _paused_goal(tmp_path, WRONG)
    out, _ = _grow(store)
    assert server.nodes[f"Gap:desk:{out.id}"]["status"] == "closed"          # control: it was closed
    assert store.goal(goal.id).status == "active"

    back = store.retract_growth(out.id, by="lee", reason="the answer was a made-up value")
    assert back.status == "built" and back.retry_ok is False and back.retracted_by == "lee"
    assert "lee" in back.outcome and "made-up value" in back.outcome
    assert store.goal(goal.id).status == "paused", "a goal that does not pass must not keep running as fixed"
    assert gaps.target_state(back) == "reopened"

    asyncio.run(gaps.sync_growth(store, "desk"))
    gap = server.nodes[f"Gap:desk:{out.id}"]
    assert gap["status"] == "building" and "made-up value" in gap["reason"]
    assert server.applied()[-2:] == ["record_run", "reopen_gap"]
    assert server.actor("reopen_gap") == ["person:lee"]
    retry = [n for k, n in server.nodes.items() if k.startswith("Run:") and n.get("outcome") == "passed"]
    assert retry == [], "the run that closed it is no longer recorded as passed"
    assert store.growth_request(out.id).graph_state == "reopened"

    chain = asyncio.run(gaps.chain(experience.ExperienceGraph(), f"desk:{out.id}"))
    assert chain["verified_by"] == "" and chain["built_agent_ran"] is None
    assert chain["built_agent"]["agent_id"] == "c2f_agent"                   # the agent is still what was built
    asyncio.run(experience.ExperienceGraph().recompute())                    # its week no longer counts it as closed
    assert [n.get("gaps_closed") for k, n in server.nodes.items() if k.startswith("Period:")] == [0]


def test_taking_back_needs_a_name_a_reason_and_a_closure(tmp_path, monkeypatch):
    _on(monkeypatch, Graph())
    store, _ = _paused_goal(tmp_path, WRONG)
    [req] = store.growth()
    with pytest.raises(Exception, match="not closed"):
        store.retract_growth(req.id, by="lee", reason="x")                   # still proposed
    out, _ = _grow(store)
    for by, reason in (("", "wrong"), ("lee", " ")):
        with pytest.raises(Exception, match="name and a reason"):
            store.retract_growth(out.id, by=by, reason=reason)
    assert store.growth_request(out.id).retry_ok is True                     # refused: nothing changed
    store.retract_growth(out.id, by="lee", reason="wrong answer")
    with pytest.raises(Exception, match="not closed"):
        store.retract_growth(out.id, by="lee", reason="again")               # only once


def test_a_closure_the_graph_never_heard_of_is_taken_back_without_closing_it_first(tmp_path, monkeypatch):
    server = Graph(down=True)
    _on(monkeypatch, server)
    store, _ = _paused_goal(tmp_path, WRONG)
    out, _ = _grow(store)
    store.retract_growth(out.id, by="lee", reason="wrong answer")
    server.down = False
    assert asyncio.run(gaps.sync_growth(store, "desk")) == {"sent": 1, "failed": 0}
    assert "close_gap" not in server.applied()
    assert server.nodes[f"Gap:desk:{out.id}"]["status"] == "building"


def test_a_closed_gap_that_nobody_took_back_is_left_alone(tmp_path, monkeypatch):
    """Control — the new state does not touch ordinary closures."""
    server = Graph()
    _on(monkeypatch, server)
    store, _ = _paused_goal(tmp_path, WRONG)
    out, _ = _grow(store)
    before = list(server.applied())
    asyncio.run(gaps.sync_growth(store, "desk"))
    assert server.applied() == before and "reopen_gap" not in before
    assert gaps.target_state(store.growth_request(out.id)) == "closed"


def test_cli_retract_takes_back_a_closure(tmp_path, monkeypatch, capsys):
    server = Graph()
    _on(monkeypatch, server)
    store, _ = _paused_goal(tmp_path, WRONG)
    out, _ = _grow(store)
    assert _cli(monkeypatch, tmp_path, "growth-retract", out.id) == 2        # no reason
    assert _cli(monkeypatch, tmp_path, "growth-retract", out.id, "--reason", "지어낸 값이었다") == 0
    assert server.nodes[f"Gap:desk:{out.id}"]["status"] == "building"
    assert "taken back" in capsys.readouterr().out
