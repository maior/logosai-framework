"""Finding agents by asking the platform registry.

The agent servers write what they declare and what they serve into an ontology namespace
(``logos_system``): agents, their capabilities, the service that serves each one. This module is the
reading side — "which agents can do X, and are they up" is asked of that graph instead of a file or
one server's list.

    registry = PlatformRegistry()                       # LOGOSAI_REGISTRY_URL
    agents = await registry.agents(capability="math")   # loaded, active, not scoped elsewhere
    await registry.fill(AgentRegistry())                # the same answer, for a planner

Off unless ``LOGOSAI_REGISTRY_URL`` names an ontology server. Read-only.

Two rules:
  - 'loaded' is the ``servedBy`` link, not the ``loaded`` attribute. Links are removed when an agent
    goes down; an attribute on a node nobody rewrites can stay true forever.
  - A registry that cannot be read, or holds no agents, raises ``RegistryUnavailable``. An empty
    list means "asked, and nothing matches" — it is never used for "could not ask".
"""
import asyncio
import os
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional

from .experience import default_transport

__all__ = ["PlatformRegistry", "RegisteredAgent", "RegistryUnavailable", "enabled"]

PAGE = 500


class RegistryUnavailable(Exception):
    """The registry could not be read, or it holds no agents (not synced)."""


def url() -> str:
    return (os.environ.get("LOGOSAI_REGISTRY_URL") or "").strip()


def enabled() -> bool:
    return bool(url())


def namespace() -> str:
    return (os.environ.get("LOGOSAI_REGISTRY_NS") or "").strip() or "logos_system"


@dataclass(frozen=True)
class RegisteredAgent:
    agent_id: str
    name: str = ""
    description: str = ""
    status: str = ""                       # active | draft | retired | undeclared
    scope: str = ""                        # set when the agent belongs to one deployment only
    capabilities: List[str] = field(default_factory=list)
    tags: List[str] = field(default_factory=list)
    served_by: List[str] = field(default_factory=list)
    input_fields: List[str] = field(default_factory=list)

    @property
    def loaded(self) -> bool:
        return bool(self.served_by)

    @property
    def selectable(self) -> bool:
        """A planner may pick it: up, declared active. A status we do not know is left out."""
        return self.loaded and self.status == "active"

    def to_dict(self) -> Dict[str, Any]:
        return {"agent_id": self.agent_id, "name": self.name, "description": self.description,
                "status": self.status, "scope": self.scope, "capabilities": list(self.capabilities),
                "tags": list(self.tags), "served_by": list(self.served_by), "loaded": self.loaded}


def _name(node_id: str) -> str:
    return node_id.split(":", 1)[1] if ":" in node_id else node_id


class PlatformRegistry:
    def __init__(self, base_url: Optional[str] = None, ns: Optional[str] = None, timeout: float = 10.0,
                 transport=None):
        self.url = base_url or url()
        if not self.url:
            raise RegistryUnavailable("no registry address (LOGOSAI_REGISTRY_URL)")
        self.ns = ns or namespace()
        self.timeout = timeout
        self._send = transport or default_transport(self.url, timeout)

    async def _get(self, tail: str, params: Dict[str, Any]) -> Dict[str, Any]:
        path = f"/graphs/{self.ns}{tail}"
        try:
            status, body = await asyncio.wait_for(self._send("GET", path, params=params), timeout=self.timeout)
        except asyncio.TimeoutError:
            raise RegistryUnavailable(f"GET {path} timed out after {self.timeout:g}s") from None
        except Exception as e:
            raise RegistryUnavailable(f"GET {path} failed: {e}") from e
        if status != 200 or not isinstance(body, dict):
            raise RegistryUnavailable(f"GET {path} returned {status}")
        return body

    async def _edges(self, predicate: str) -> Dict[str, List[str]]:
        out: Dict[str, List[str]] = {}
        for e in (await self._get("/edges", {"predicate": predicate})).get("edges") or []:
            out.setdefault(_name(e["source"]), []).append(_name(e["target"]))
        return out

    async def _all(self) -> List[RegisteredAgent]:
        nodes: List[Dict[str, Any]] = []
        while True:                                   # page by page: one call stops at the server's limit
            page = (await self._get("/data", {"types": "Agent", "attrs": "true", "limit": PAGE,
                                              "offset": len(nodes)})).get("nodes") or []
            nodes += page
            if not page:
                break
        if not nodes:
            raise RegistryUnavailable(f"registry '{self.ns}' holds no agents (not synced, or the wrong namespace)")
        caps, served = await self._edges("hasCapability"), await self._edges("servedBy")
        out = []
        for n in nodes:
            a, aid = n.get("attrs") or {}, n.get("name") or _name(n.get("id", ""))
            out.append(RegisteredAgent(
                agent_id=aid, name=str(a.get("display") or aid), description=str(a.get("description") or ""),
                status=str(a.get("declared_status") or ""), scope=str(a.get("scope") or ""),
                capabilities=sorted(caps.get(aid, [])), tags=[str(t) for t in a.get("tags") or []],
                served_by=sorted(served.get(aid, [])), input_fields=[str(f) for f in a.get("input_fields") or []]))
        return sorted(out, key=lambda r: r.agent_id)

    async def agents(self, capability: Optional[str] = None, *, selectable: bool = True,
                     scopes: Iterable[str] = ()) -> List[RegisteredAgent]:
        """Agents in the registry, by id.

        ``capability``  only agents that declare it (case ignored)
        ``selectable``  True: what a planner may pick. False: everything, whatever its state
        ``scopes``      scopes this deployment turned on; agents of another scope are left out
        """
        got = await self._all()
        if capability:
            want = capability.strip().lower()
            got = [a for a in got if want in (c.lower() for c in a.capabilities)]
        if selectable:
            on = {str(s) for s in scopes}
            got = [a for a in got if a.selectable and (not a.scope or a.scope in on)]
        return got

    async def fill(self, registry, **kw) -> int:
        """Register the answer of ``agents(**kw)`` into a ``logosai.orchestration`` AgentRegistry."""
        from .orchestration.models import AgentRegistryEntry
        agents = await self.agents(**kw)
        for a in agents:
            registry.register_agent(AgentRegistryEntry(
                agent_id=a.agent_id, name=a.name, description=a.description,
                capabilities=list(a.capabilities), tags=list(a.tags), is_available=a.loaded))
        return len(agents)
