"""Runs and people's decisions go into the ontology through declared actions.

Stage 2 of the growth loop. The ontology server already checks classes, relation ends and allowed
values, applies a bundle only when all of it is valid, and logs who applied it. So the SDK does not
write nodes and edges: it declares a model once and sends one bundle per run.

What these tests pin down:
  - nothing is sent, and no run gets an id by itself, unless an ontology address is given
  - the bundle for a run carries the request cut to 200 characters and no tool arguments or results
  - a decision is applied with the person's name as the actor
  - a refused or unsent record stays local, is counted, and goes out on the next try
  - the tool loop never fails because the ontology did not answer
"""
import asyncio

import pytest

from logosai import LogosAIAgent, experience
from logosai.agent_types import AgentType
from logosai.checkpoints import CheckpointStore, Run
from logosai.config import AgentConfig


class Server:
    """A stand-in for the ontology server: records calls, answers like the real one."""

    def __init__(self, model_ok=False, down=False, reject=None):
        self.calls, self.model_ok, self.down, self.reject = [], model_ok, down, reject
        self.totals = {}

    async def send(self, method, path, params=None, json=None):
        if self.down:
            raise ConnectionError("connection refused")
        self.calls.append((method, path, params, json))
        if path.endswith("/model"):
            if not self.model_ok:
                return 200, {"classes": {}, "actions": {}, "functions": {}}
            return 200, {"classes": dict.fromkeys(experience.CLASSES, {}),
                         "actions": dict.fromkeys(experience.ACTIONS, {}),
                         "functions": {n: {"version": experience.MODEL_VERSION} for n in experience.FUNCTIONS}}
        if "/actions/" in path:
            action = path.split("/actions/")[1].split("/")[0]
            if self.reject and action == self.reject:
                return 422, {"detail": {"errors": ["#0 upsert: 허용값 밖의 값"]}}
            return 200, {"status": "applied", "applied": len(json["edits"])}
        if path.endswith("/nodes"):                      # like the real one: ignores the class filter
            everything = [{"node_id": f"{k}:{n}"} for k, n in (("Run", "r1"), ("Period", "2026-W50"),
                                                               ("AgentRef", "a1"), ("Tool", "t1"))]
            return 200, {"total": len(everything), "items": everything}
        if path.endswith("/query") and "rel_target" not in params:
            kind = params["type"]
            names = {"Period": ["2026-W50"], "AgentRef": ["a1"], "Tool": ["t1"]}.get(kind, [])
            items = [{"node_id": f"{kind}:{n}", "name": n} for n in names][params.get("offset", 0):]
            return 200, {"total": len(names), "items": items}
        if path.endswith("/query"):
            key = (params.get("rel_target"), params.get("prop_value"))
            return 200, {"total": self.totals.get(key, 0), "items": []}
        return 200, {}

    def applied(self, action=None):
        return [(p.split("/actions/")[1].split("/")[0], j) for m, p, _, j in self.calls
                if "/actions/" in p and (action is None or f"/actions/{action}/" in p)]


@pytest.fixture
def root(tmp_path, monkeypatch):
    monkeypatch.setenv("LOGOSAI_CHECKPOINTS_DIR", str(tmp_path / "ckpt"))
    monkeypatch.setenv("LOGOSAI_PLAYBOOKS", "false")
    monkeypatch.setenv("LOGOSAI_TOOL_LOOP_CONFIRM", "false")
    monkeypatch.delenv("LOGOSAI_EXPERIENCE_URL", raising=False)
    experience.reset_stats()
    return tmp_path / "ckpt"


def _on(monkeypatch, server):
    monkeypatch.setenv("LOGOSAI_EXPERIENCE_URL", "http://ontology.test")
    monkeypatch.setattr(experience, "default_transport", lambda url, timeout: server.send)


def _run(**kw):
    messages = [
        {"role": "user", "content": "주문 A-1 환불"},
        {"role": "assistant", "content": "", "tool_calls": [{"name": "lookup", "args": {"card": "4111-secret"}, "id": "c1"},
                                                            {"name": "refund", "args": {"x": 1}, "id": "c2"}]},
        {"role": "tool", "name": "lookup", "tool_call_id": "c1", "content": "금액 72,000원 비밀메모"},
        {"role": "tool", "name": "refund", "tool_call_id": "c2", "content": "[Tool error: boom. Try a different approach]"},
    ]
    base = dict(run_id="r1", agent_id="order_agent", query="주문 A-1 환불", status="done", messages=messages,
                iteration=2, created_at=1797140000.0, updated_at=1797140060.0)
    base.update(kw)
    return Run(**base)


# ── the bundle (pure) ────────────────────────────────────────────────────────────────────────────

def _ops(edits, op, **match):
    return [e for e in edits if e["op"] == op and all(e.get(k) == v for k, v in match.items())]


def test_run_bundle_describes_the_run():
    params, edits = experience.run_bundle(_run())
    assert params == {"run_id": "r1"}
    run = _ops(edits, "upsert", type="Run")[0]
    assert run["name"] == "r1"
    a = run["attrs"]
    assert (a["status"], a["outcome"], a["agent_id"]) == ("done", "unknown", "order_agent")
    assert (a["tool_calls"], a["tool_errors"], a["tools"]) == (2, 1, ["lookup", "refund"])
    assert a["started_at"].startswith("20") and "T" in a["started_at"]
    links = {(e["source"], e["predicate"], e["target"]) for e in _ops(edits, "link")}
    period = experience.period_of(1797140000.0)
    assert links == {("Run:r1", "ranBy", "AgentRef:order_agent"), ("Run:r1", "called", "Tool:lookup"),
                     ("Run:r1", "called", "Tool:refund"), ("Run:r1", "inPeriod", f"Period:{period}")}


def test_bundle_declares_nodes_before_linking_them():
    _, edits = experience.run_bundle(_run())
    first_link = next(i for i, e in enumerate(edits) if e["op"] == "link")
    assert all(e["op"] == "upsert" for e in edits[:first_link])
    assert {e["type"] for e in edits[:first_link]} == {"Run", "AgentRef", "Tool", "Period"}


def test_bundle_carries_no_tool_arguments_or_results():
    _, edits = experience.run_bundle(_run(query="가" * 500))
    text = repr(edits)
    assert "4111-secret" not in text and "비밀메모" not in text and "boom" not in text
    request = _ops(edits, "upsert", type="Run")[0]["attrs"]["request"]
    assert request == "가" * 200                        # the request itself is there, cut to 200


def test_failed_run_has_a_failed_outcome():
    for status in ("failed", "rejected", "expired"):
        _, edits = experience.run_bundle(_run(status=status))
        assert _ops(edits, "upsert", type="Run")[0]["attrs"]["outcome"] == "failed"


def test_bundle_values_fit_the_declared_classes():
    """Every attribute sent is declared, and enum values are inside the declared lists."""
    for run in (_run(), _run(status="pending"), _run(status="rejected")):
        for bundle in [experience.run_bundle(run)[1]] + [b[2] for b in experience.decision_bundles(run)]:
            for e in _ops(bundle, "upsert"):
                props = experience.CLASSES[e["type"]]["properties"]
                for key, value in e["attrs"].items():
                    assert key in props, (e["type"], key)
                    if "enum" in props[key]:
                        assert value in props[key]["enum"], (key, value)
            for e in _ops(bundle, "link"):
                decl = experience.PREDICATES[e["predicate"]]
                assert e["source"].startswith(decl["domain"] + ":") and e["target"].startswith(decl["range"] + ":")


def test_every_action_names_declared_classes():
    for name, a in experience.ACTIONS.items():
        assert a["affects"] and set(a["affects"]) <= set(experience.CLASSES), name
    for name, f in experience.FUNCTIONS.items():
        assert f["input_type"] in experience.CLASSES and f["output"]["property"], name


def test_decision_bundle_is_applied_in_the_persons_name():
    run = _run(status="approved", decisions=[{
        "call_id": "c2", "tool": "refund", "target": "tool_call", "verdict": "approved", "by": "kim",
        "reason": "", "requested_at": 1797140010.0, "decided_at": 1797140050.0}])
    (actor, params, edits), = experience.decision_bundles(run)
    assert actor == "person:kim" and params == {"run_id": "r1", "by": "kim"}
    d = _ops(edits, "upsert", type="Decision")[0]
    assert d["name"] == "r1:c2"
    assert (d["attrs"]["verdict"], d["attrs"]["target"], d["attrs"]["tool"]) == ("approved", "tool_call", "refund")
    assert _ops(edits, "link")[0] == {"op": "link", "source": "Decision:r1:c2", "predicate": "about",
                                      "target": "Run:r1"}


def test_expired_decision_has_no_person():
    run = _run(status="expired", decisions=[{"call_id": "c2", "tool": "refund", "target": "tool_call",
                                             "verdict": "expired", "by": "", "reason": "",
                                             "requested_at": 1.0, "decided_at": 2.0}])
    (actor, params, _), = experience.decision_bundles(run)
    assert actor == "system:expiry" and params["by"] == "system:expiry"


# ── the store keeps what a person decided ────────────────────────────────────────────────────────

def _pending(store, run_id="r1", interrupted=False):
    pending = {"tool": "refund", "args": {"x": 1}, "call_id": "c2", "requested_at": 1797140010.0,
               "expires_at": 1e12}
    if interrupted:
        pending["interrupted"] = True
    return store.create(_run(run_id=run_id, status="pending", pending=pending))


def test_decisions_are_kept_on_the_run(root):
    store = CheckpointStore()
    _pending(store)
    store.approve("r1", by="kim")
    d, = store.load("r1").decisions
    assert (d["verdict"], d["by"], d["tool"], d["call_id"], d["target"]) == ("approved", "kim", "refund", "c2", "tool_call")
    _pending(store, "r2", interrupted=True)
    store.reject("r2", by="lee", reason="이미 처리됨")
    d, = store.load("r2").decisions
    assert (d["verdict"], d["reason"], d["target"]) == ("rejected", "이미 처리됨", "interrupted_tool")


def test_expiry_is_kept_as_a_decision(root, monkeypatch):
    import time
    store = CheckpointStore()
    store.create(_run(status="pending", pending={"tool": "refund", "args": {}, "call_id": "c2",
                                                 "requested_at": 1.0, "expires_at": time.time() - 1}))
    run = store.load("r1")
    assert run.status == "expired" and run.decisions[0]["verdict"] == "expired"


def test_old_checkpoint_file_gains_the_new_columns(root):
    import sqlite3
    root.mkdir(parents=True)
    conn = sqlite3.connect(root / "runs.db")
    conn.execute("CREATE TABLE runs (run_id TEXT PRIMARY KEY, agent_id TEXT, query TEXT, status TEXT, messages TEXT,"
                 " iteration INTEGER, max_iterations INTEGER, in_flight TEXT, pending TEXT, decided_by TEXT,"
                 " decision_reason TEXT, answer TEXT, error TEXT, created_at REAL, updated_at REAL)")
    conn.execute("INSERT INTO runs (run_id, status, messages, updated_at) VALUES ('old', 'done', '[]', 5.0)")
    conn.commit(); conn.close()
    run = CheckpointStore().load("old")
    assert run.status == "done" and run.decisions == [] and run.exported_at == 0


# ── sending ──────────────────────────────────────────────────────────────────────────────────────

def test_export_declares_the_model_once_then_sends_the_run(root, monkeypatch):
    server = Server()
    _on(monkeypatch, server)
    store = CheckpointStore()
    store.create(_run())
    out = asyncio.run(experience.export_runs(store))
    assert out == {"sent": 1, "failed": 0}
    paths = [p for _, p, _, _ in server.calls]
    assert any(p.endswith("/admin/projects") for p in paths)
    assert sum(p.endswith("/schema/type") for p in paths) == len(experience.CLASSES)
    assert sum(p.endswith("/schema/action") for p in paths) == len(experience.ACTIONS)
    assert sum(p.endswith("/schema/function") for p in paths) == len(experience.FUNCTIONS)
    (action, body), = server.applied()
    assert action == "record_run" and body["actor"] == "agent:order_agent" and body["params"] == {"run_id": "r1"}
    assert asyncio.run(experience.export_runs(store)) == {"sent": 0, "failed": 0}      # nothing left


def test_model_is_not_declared_again_when_the_server_has_it(root, monkeypatch):
    server = Server(model_ok=True)
    _on(monkeypatch, server)
    store = CheckpointStore()
    store.create(_run())
    asyncio.run(experience.export_runs(store))
    assert not [p for _, p, _, _ in server.calls if "/schema/" in p]
    assert len(server.applied("record_run")) == 1


def test_running_runs_are_not_sent(root, monkeypatch):
    server = Server(model_ok=True)
    _on(monkeypatch, server)
    store = CheckpointStore()
    store.create(_run(status="running"))
    assert asyncio.run(experience.export_runs(store)) == {"sent": 0, "failed": 0}
    assert server.applied() == []


def test_decision_goes_out_with_the_persons_name(root, monkeypatch):
    server = Server(model_ok=True)
    _on(monkeypatch, server)
    store = CheckpointStore()
    _pending(store)
    store.approve("r1", by="kim")
    asyncio.run(experience.export_runs(store))
    (action, body), = server.applied("record_decision")
    assert body["actor"] == "person:kim"


def test_server_down_keeps_the_run_and_counts_it(root, monkeypatch):
    server = Server(down=True)
    _on(monkeypatch, server)
    store = CheckpointStore()
    store.create(_run())
    assert asyncio.run(experience.export_runs(store)) == {"sent": 0, "failed": 1}
    assert experience.stats()["failed"] == 1 and "refused" in experience.stats()["last_error"]
    server.down = False
    assert asyncio.run(experience.export_runs(store)) == {"sent": 1, "failed": 0}       # goes out later
    assert experience.stats()["sent"] == 1


def test_refused_bundle_stays_unsent(root, monkeypatch):
    server = Server(model_ok=True, reject="record_run")
    _on(monkeypatch, server)
    store = CheckpointStore()
    store.create(_run())
    assert asyncio.run(experience.export_runs(store)) == {"sent": 0, "failed": 1}
    assert "허용값" in experience.stats()["last_error"]
    assert [r.run_id for r in store.unexported()] == ["r1"]


def test_changed_run_is_sent_again(root, monkeypatch):
    server = Server(model_ok=True)
    _on(monkeypatch, server)
    store = CheckpointStore()
    _pending(store)
    asyncio.run(experience.export_runs(store))
    assert store.unexported() == []
    store.approve("r1", by="kim")
    assert [r.run_id for r in store.unexported()] == ["r1"]


def test_recompute_derives_the_counts(root, monkeypatch):
    server = Server(model_ok=True)
    server.totals = {("Period:2026-W50", None): 4, ("Period:2026-W50", "done"): 3,
                     ("AgentRef:a1", None): 4, ("AgentRef:a1", "done"): 1, ("Tool:t1", None): 7}
    _on(monkeypatch, server)
    asyncio.run(experience.ExperienceGraph().recompute())
    (action, body), = server.applied("recompute")
    got = {(e["node_id"], e["function"]): e["value"] for e in body["edits"]}
    assert body["actor"] == "functions" and all(e["op"] == "derive" for e in body["edits"])
    assert got == {("Period:2026-W50", "period_runs"): 4, ("Period:2026-W50", "period_completed"): 3,
                   ("AgentRef:a1", "agent_runs"): 4, ("AgentRef:a1", "agent_completion_rate"): 0.25,
                   ("Tool:t1", "tool_uses"): 7}


# ── the loop ─────────────────────────────────────────────────────────────────────────────────────

class _Reply:
    def __init__(self, content="", calls=()):
        self.content, self.tool_calls, self.has_tool_calls = content, list(calls), bool(calls)


class _Call:
    def __init__(self, name, **args):
        self.name, self.args = name, args


class _LLM:
    max_tokens = 4000

    def __init__(self, script):
        self.script = list(script)

    async def invoke_with_tools(self, messages, tools=None):
        return self.script.pop(0)


def _agent(llm):
    class A(LogosAIAgent):
        async def process(self, query, context=None):
            return None
    a = A(AgentConfig(name="t", agent_type=AgentType.CUSTOM, description="d"))
    a._llm, a.initialized = llm, True

    async def no_memory(query="", top_k=3):
        return ""
    a.recall_as_context = no_memory
    return a


TOOLS = [{"name": "t1", "description": "t1", "parameters": {"x": {"type": "string"}}}]


async def _t1(x=""):
    return f"ok {x}"


def _loop(**kw):
    agent = _agent(_LLM([_Reply(calls=[_Call("t1", x="a")]), _Reply("끝")]))
    return asyncio.run(agent.run_with_tools("일", tools=TOOLS, tool_executors={"t1": _t1}, **kw))


def test_off_by_default_nothing_is_sent_and_no_id_is_made(root, monkeypatch):
    server = Server()
    monkeypatch.setattr(experience, "default_transport", lambda url, timeout: server.send)
    r = _loop()
    assert "run_id" not in r.content and not root.exists() and server.calls == []


def test_without_an_address_a_checkpointed_run_is_not_a_failed_send(root, monkeypatch):
    server = Server()
    monkeypatch.setattr(experience, "default_transport", lambda url, timeout: server.send)
    r = _loop(run_id="mine")
    assert r.content["run_id"] == "mine" and server.calls == []
    assert asyncio.run(experience.export_runs()) == {"sent": 0, "failed": 0}
    assert experience.stats()["failed"] == 0


def test_with_an_address_every_run_is_recorded(root, monkeypatch):
    server = Server(model_ok=True)
    _on(monkeypatch, server)
    r = _loop()
    assert r.content["answer"] == "끝" and r.content["run_id"]
    (action, body), = server.applied("record_run")
    run = next(e for e in body["edits"] if e["op"] == "upsert" and e["type"] == "Run")
    assert run["name"] == r.content["run_id"] and run["attrs"]["status"] == "done"
    assert run["attrs"]["tools"] == ["t1"]
    assert CheckpointStore().unexported() == []


def test_loop_finishes_when_the_ontology_is_down(root, monkeypatch):
    server = Server(down=True)
    _on(monkeypatch, server)
    r = _loop()
    assert str(getattr(r.type, "value", r.type)).upper() == "SUCCESS" and r.content["answer"] == "끝"
    assert experience.stats()["failed"] == 1
    assert len(CheckpointStore().unexported()) == 1


def test_cli_sync_sends_what_is_waiting(root, monkeypatch, capsys):
    import sys
    from logosai.cli.main import main
    server = Server(down=True)
    _on(monkeypatch, server)
    _loop()
    server.down, server.model_ok = False, True
    monkeypatch.setattr(sys, "argv", ["logosai", "runs", "sync"])
    with pytest.raises(SystemExit) as e:
        main()
    assert e.value.code == 0
    assert "sent 1" in capsys.readouterr().out
    assert len(server.applied("record_run")) == 1 and len(server.applied("recompute")) == 1
