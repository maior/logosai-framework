"""Finding agents by asking the platform registry (the ontology namespace `logos_system`).

Stage 3 of the growth loop. The registry is written by the agent servers; this is the reading side.

What these tests pin down:
  - an agent is 'loaded' when a service serves it (the link), not when an attribute says so
  - the default answer is what a planner may pick: loaded, active, not scoped to another deployment
  - a capability question returns only agents that declare that capability
  - an unreachable or empty registry is an error, never an empty list
  - nothing is asked unless an address is given
"""
import asyncio

import pytest

from logosai import platform_registry as pr
from logosai.orchestration.agent_registry import AgentRegistry


def _agent(aid, status="active", scope="", **attrs):
    base = {"display": aid.title(), "description": f"{aid} 설명", "declared_status": status, "scope": scope,
            "tags": ["t"], "loaded": False, "has_input_schema": False, "input_fields": []}
    base.update(attrs)
    return {"id": f"Agent:{aid}", "type": "Agent", "name": aid, "attrs": base}


NODES = [_agent("calc"), _agent("search"), _agent("draft1", status="draft"), _agent("old", status="retired"),
         _agent("ins_only", scope="ins"), _agent("down"), _agent("grounded", status="undeclared"),
         _agent("stale_flag", loaded=True)]
CAPS = [("calc", "math"), ("search", "web_search"), ("draft1", "math"), ("down", "math"), ("ins_only", "math"),
        ("grounded", "qa"), ("calc", "Unit_Convert")]
SERVED = [("calc", "acp_server"), ("search", "acp_server"), ("draft1", "acp_server"), ("old", "acp_server"),
          ("ins_only", "acp_server"), ("grounded", "ontology_agents")]


class Server:
    def __init__(self, nodes=NODES, page=3, down=False, status=200):
        self.nodes, self.page, self.down, self.status, self.calls = list(nodes), page, down, status, []

    async def send(self, method, path, params=None, json=None):
        if self.down:
            raise ConnectionError("connection refused")
        self.calls.append((method, path, dict(params or {})))
        if self.status != 200:
            return self.status, {"detail": "boom"}
        if path.endswith("/data"):
            off = int(params.get("offset", 0))
            assert params.get("types") == "Agent" and params.get("attrs") == "true"
            return 200, {"total": len(self.nodes), "nodes": self.nodes[off:off + self.page]}     # the server pages
        if path.endswith("/edges"):
            pairs, pred, kind = (CAPS, "hasCapability", "Capability") if params["predicate"] == "hasCapability" \
                else (SERVED, "servedBy", "Service")
            return 200, {"edges": [{"source": f"Agent:{a}", "predicate": pred, "target": f"{kind}:{t}"} for a, t in pairs]}
        return 404, {}


def _reg(server, **kw):
    return pr.PlatformRegistry("http://ontology.test", transport=server.send, **kw)


def _ids(agents):
    return [a.agent_id for a in agents]


def test_default_answer_is_what_a_planner_may_pick():
    got = asyncio.run(_reg(Server()).agents())
    assert _ids(got) == ["calc", "search"]
    calc = got[0]
    assert (calc.name, calc.description, calc.status, calc.served_by) == ("Calc", "calc 설명", "active", ["acp_server"])
    assert calc.capabilities == ["Unit_Convert", "math"] and calc.loaded and calc.selectable


def test_loaded_means_a_service_serves_it_not_that_a_flag_says_so():
    everything = {a.agent_id: a for a in asyncio.run(_reg(Server()).agents(selectable=False))}
    assert len(everything) == len(NODES)                                # all pages were read
    assert not everything["stale_flag"].loaded                          # attribute says loaded, no service serves it
    assert everything["grounded"].loaded and everything["grounded"].served_by == ["ontology_agents"]
    assert not everything["down"].loaded and not everything["down"].selectable
    assert everything["draft1"].loaded and not everything["draft1"].selectable      # callable, not pickable
    assert everything["old"].loaded and not everything["old"].selectable
    assert not everything["grounded"].selectable                        # no declaration: unknown is left out


def test_capability_question_returns_only_agents_that_declare_it():
    reg = _reg(Server())
    assert _ids(asyncio.run(reg.agents(capability="math"))) == ["calc"]              # draft/down/scoped ones left out
    assert _ids(asyncio.run(reg.agents(capability="math", selectable=False))) == ["calc", "down", "draft1", "ins_only"]
    assert _ids(asyncio.run(reg.agents(capability="unit_convert"))) == ["calc"]      # case does not matter
    assert _ids(asyncio.run(reg.agents(capability=" MATH "))) == ["calc"]
    assert asyncio.run(reg.agents(capability="no_such_skill")) == []                 # asked and found none


def test_scoped_agents_appear_only_for_a_deployment_that_turned_the_scope_on():
    reg = _reg(Server())
    assert "ins_only" not in _ids(asyncio.run(reg.agents()))
    assert _ids(asyncio.run(reg.agents(scopes=["ins"]))) == ["calc", "ins_only", "search"]


def test_unreachable_registry_is_an_error_not_an_empty_list():
    with pytest.raises(pr.RegistryUnavailable, match="refused"):
        asyncio.run(_reg(Server(down=True)).agents())
    with pytest.raises(pr.RegistryUnavailable, match="500"):
        asyncio.run(_reg(Server(status=500)).agents())


def test_empty_registry_is_an_error_not_no_agents():
    """A missing namespace answers 200 with no nodes. That is 'not synced', not 'there are no agents'."""
    with pytest.raises(pr.RegistryUnavailable, match="no agents"):
        asyncio.run(_reg(Server(nodes=[])).agents())


def test_entries_fill_an_orchestration_registry():
    registry = AgentRegistry()
    n = asyncio.run(_reg(Server()).fill(registry))
    assert n == 2 and sorted(registry.get_agent_ids()) == ["calc", "search"]
    entry = registry.get_agent("calc")
    assert entry.description == "calc 설명" and entry.capabilities == ["Unit_Convert", "math"] and entry.is_available
    assert _ids(registry.get_agents_by_capability("math")) == ["calc"]


def test_off_without_an_address(monkeypatch):
    monkeypatch.delenv("LOGOSAI_REGISTRY_URL", raising=False)
    assert not pr.enabled()
    with pytest.raises(pr.RegistryUnavailable, match="LOGOSAI_REGISTRY_URL"):
        pr.PlatformRegistry()
    monkeypatch.setenv("LOGOSAI_REGISTRY_URL", "http://ontology.test")
    monkeypatch.setenv("LOGOSAI_REGISTRY_NS", "other_ns")
    server = Server()
    reg = pr.PlatformRegistry(transport=server.send)
    asyncio.run(reg.agents())
    assert pr.enabled() and all("/graphs/other_ns/" in path for _, path, _ in server.calls)


def test_cli_lists_agents_for_a_capability(monkeypatch, capsys):
    import sys
    from logosai.cli.main import main
    server = Server()
    monkeypatch.setenv("LOGOSAI_REGISTRY_URL", "http://ontology.test")
    monkeypatch.setattr(pr, "default_transport", lambda url, timeout: server.send)
    monkeypatch.setattr(sys, "argv", ["logosai", "registry", "agents", "--capability", "math"])
    with pytest.raises(SystemExit) as e:
        main()
    out = capsys.readouterr().out
    assert e.value.code == 0 and "calc" in out and "search" not in out and "1 agent" in out


def test_cli_says_so_when_the_registry_cannot_be_read(monkeypatch, capsys):
    import sys
    from logosai.cli.main import main
    monkeypatch.setenv("LOGOSAI_REGISTRY_URL", "http://ontology.test")
    monkeypatch.setattr(pr, "default_transport", lambda url, timeout: Server(down=True).send)
    monkeypatch.setattr(sys, "argv", ["logosai", "registry", "agents"])
    with pytest.raises(SystemExit) as e:
        main()
    assert e.value.code == 1 and "refused" in capsys.readouterr().err
