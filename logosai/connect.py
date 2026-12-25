"""Use agents built elsewhere together with your own, in one workflow.

    from logosai.connect import Connections
    from logosai.orchestration import ExecutionEngine

    team = (Connections()
            .a2a("finance", "http://localhost:9701", "Reviews the financial statements")      # any A2A agent
            .mcp("collateral", "http://localhost:9705/mcp", "appraise", "Appraises property",
                 args={"property_id": "F-1"})                                                 # any MCP tool
            .add("rules", my_agent))                                                          # a LogosAI agent
    engine = ExecutionEngine(agent_executor=team, registry=team.registry())

Every agent gets its task and all earlier results in full, by agent name, with the values they
disagree on and the agents that failed: a remote agent in the message (text and a data part), a local
one in ``context["handoff"]`` (see ``logosai.handoff.build_handoff``).

An agent that answers "I failed" is recorded as failed and not called again. One that cannot be
reached raises, so the engine retries it (``AgentTask.max_retries``) — set that to 0 for a remote
agent that must not run twice. An A2A agent that asks for more input is a failure here, with its question.

Speaks A2A 1.0 and 0.3 (JSON-RPC) and MCP (streamable HTTP); needs no extra package.
"""
from __future__ import annotations

import asyncio
import json
import uuid
from typing import Any, Callable, Dict, List, Optional, Union

import aiohttp
from yarl import URL

from .orchestration.agent_registry import AgentRegistry
from .orchestration.models import AgentRegistryEntry, AgentSchema

__all__ = ["Connections"]

POLL_SECONDS = 1.0
MCP_VERSION = "2025-06-18"
MCP_ACCEPT = {"Accept": "application/json, text/event-stream"}
_RUNNING = ("submitted", "working")

Args = Union[Dict[str, Any], Callable[[str, Dict[str, Any]], Dict[str, Any]]]


class AgentReportedFailure(Exception):
    """The remote agent answered, and the answer is that it failed."""


class Connections:
    """Names → agents. Pass it to ``ExecutionEngine`` or ``WorkflowOrchestrator`` as ``agent_executor``.

    align: optional ``dict -> dict`` applied to each agent's structured values, to bring field names,
        units and names to one vocabulary before the next agent sees them.
    timeout: seconds for one remote call, including waiting for a long task.
    """

    wants_handoff = True

    def __init__(self, align: Optional[Callable[[Dict[str, Any]], Dict[str, Any]]] = None, timeout: float = 120.0):
        self._align, self._timeout = align, timeout
        self._calls: Dict[str, Callable[..., Any]] = {}
        self._descriptions: Dict[str, str] = {}

    # ── who is on the team ────────────────────────────────────────────

    def a2a(self, name: str, url: str, description: str = "", headers: Optional[Dict[str, str]] = None) -> "Connections":
        """An A2A agent. ``url`` is where its agent card lives; ``headers`` go to that host only."""
        async def call(query, context):
            return await self._remote(_call_a2a, url, headers or {}, query, context.get("handoff"))
        return self._register(name, call, description)

    def mcp(self, name: str, url: str, tool: str, description: str = "", args: Optional[Args] = None,
            headers: Optional[Dict[str, str]] = None) -> "Connections":
        """One tool of an MCP server. ``args``: a dict, or ``(task, handoff) -> dict``; default ``{"query": task}``."""
        async def call(query, context):
            given = {"query": query} if args is None else \
                args(query, context.get("handoff") or {}) if callable(args) else args
            return await self._remote(_call_mcp, url, headers or {}, tool, given)
        return self._register(name, call, description)

    def add(self, name: str, agent: Any, description: str = "") -> "Connections":
        """A LogosAI agent in this process — anything with ``async process(query, context)``."""
        async def call(query, context):
            result = await agent.process(query, context)
            content = getattr(result, "content", None)
            if self._align and isinstance(content, dict) and isinstance(content.get("data"), dict):
                result.content = {**content, "data": self._align(content["data"])}
            return result
        return self._register(name, call, description or str(getattr(agent, "description", "") or ""))

    def _register(self, name: str, call: Callable[..., Any], description: str) -> "Connections":
        if name in self._calls:
            raise ValueError(f"{name!r} is already connected")
        self._calls[name], self._descriptions[name] = call, description
        return self

    def registry(self) -> AgentRegistry:
        """A registry of exactly these agents, for the engine, the validator and the planner."""
        registry = AgentRegistry()
        for name, description in self._descriptions.items():
            registry.register_agent(AgentRegistryEntry(
                agent_id=name, name=name, description=description or name, schema=AgentSchema("any", "any")))
        return registry

    # ── calling them ──────────────────────────────────────────────────

    async def __call__(self, agent_id: str, query: str, context: Optional[Dict[str, Any]] = None) -> Any:
        return await self._calls[agent_id](query, context or {})

    async def _remote(self, call, url, headers, *args) -> Dict[str, Any]:
        try:
            async with asyncio.timeout(self._timeout), aiohttp.ClientSession() as session:
                answer, data = await call(session, url, headers, *args)
        except AgentReportedFailure as e:
            return {"success": False, "error": str(e)}
        return {"success": True, "answer": answer, "data": self._align(data) if self._align else data}


def _as_text(task: str, handoff: Optional[Dict[str, Any]]) -> str:
    """The task and the earlier results as text, for agents that read only text."""
    if not handoff or not handoff.get("results"):
        return task
    parts = [task, "Results from earlier agents:"]
    for r in handoff["results"]:
        if not r["ok"]:
            parts.append(f"## {r['agent']} — FAILED, no result\n{r['error']}")
            continue
        values = json.dumps(r["data"], ensure_ascii=False, default=str) if r["data"] else ""
        parts.append("\n".join(x for x in (f"## {r['agent']}", r["answer"], values) if x))
    if handoff.get("differences"):
        parts.append("## Values the agents gave differently\n"
                     + json.dumps(handoff["differences"], ensure_ascii=False, default=str))
    return "\n\n".join(parts)


async def _post(session, url, headers, body) -> tuple:
    """POST one JSON-RPC message → (its reply, response headers). Reads a JSON or an SSE response."""
    async with session.post(url, json=body, headers=headers) as response:
        response.raise_for_status()
        if "id" not in body:
            return {}, response.headers
        if response.content_type != "text/event-stream":
            return await response.json(content_type=None), response.headers
        data: List[str] = []
        async for raw in response.content:
            line = raw.decode("utf-8").rstrip("\r\n")
            if line.startswith("data:"):
                data.append(line[5:].lstrip())
            elif not line and data:
                message, data = json.loads("\n".join(data)), []
                if message.get("id") == body["id"]:          # progress notes come on the same stream
                    return message, response.headers
    raise ConnectionError(f"{url} closed the stream without a reply")


def _result(reply: Dict[str, Any]) -> Dict[str, Any]:
    if reply.get("error"):
        raise AgentReportedFailure(f"{reply['error'].get('message')} ({reply['error'].get('code')})")
    return reply.get("result") or {}


# ── A2A ───────────────────────────────────────────────────────────────

def _interface(card: Dict[str, Any], url: str) -> tuple:
    """The card's JSON-RPC address and whether it speaks 1.x."""
    offers = [(i.get("url"), i.get("protocolBinding"), i.get("protocolVersion") or "1.0")
              for i in card.get("supportedInterfaces") or []] or \
             [(card.get("url"), card.get("preferredTransport") or "JSONRPC", "0.3")]
    offers = [(u, str(v).startswith("1")) for u, binding, v in offers if u and binding == "JSONRPC"]
    if not offers:
        raise ValueError(f"the agent at {url} offers no JSONRPC interface")
    return max(offers, key=lambda o: o[1])


def _read_parts(parts: List[Dict[str, Any]]) -> tuple:
    text = "\n".join(p["text"] for p in parts if p.get("text"))
    data: Dict[str, Any] = {}
    for p in parts:
        if isinstance(p.get("data"), dict):
            data.update(p["data"])
    return text, data


async def _call_a2a(session, url, headers, task, handoff) -> tuple:
    base = URL(url)
    async with session.get(f"{url.rstrip('/')}/.well-known/agent-card.json", headers=headers) as response:
        response.raise_for_status()
        rpc_url, v1 = _interface(await response.json(content_type=None), url)
    if headers and URL(rpc_url).origin() != base.origin():
        raise ValueError(f"the card of {url} points to another host ({rpc_url}); headers are not sent there")
    headers = {**headers, "A2A-Version": "1.0" if v1 else "0.3"}

    parts: List[Dict[str, Any]] = [{"text": _as_text(task, handoff)}]
    if handoff and handoff.get("results"):
        parts.append({"data": handoff})
    message: Dict[str, Any] = {"messageId": uuid.uuid4().hex, "role": "ROLE_USER" if v1 else "user", "parts": parts}
    if not v1:
        message.update(kind="message", parts=[{"kind": "text" if "text" in p else "data", **p} for p in parts])

    async def rpc(method, params):
        body = {"jsonrpc": "2.0", "id": uuid.uuid4().hex, "method": method, "params": params}
        return _result((await _post(session, rpc_url, headers, body))[0])

    got = await rpc("SendMessage" if v1 else "message/send", {"message": message})
    got = got.get("task") or got.get("message") or got
    while "status" in got:
        state = str(got["status"].get("state", "")).lower().removeprefix("task_state_").replace("_", "-")
        if state == "completed":
            return _read_parts([p for a in got.get("artifacts") or [] for p in a.get("parts") or []]
                               or (got["status"].get("message") or {}).get("parts") or [])
        if state not in _RUNNING:
            why = _read_parts((got["status"].get("message") or {}).get("parts") or [])[0]
            raise AgentReportedFailure(f"{state}: {why}" if why else state or "unknown state")
        await asyncio.sleep(POLL_SECONDS)
        got = await rpc("GetTask" if v1 else "tasks/get", {"id": got["id"]})
    return _read_parts(got.get("parts") or [])


# ── MCP ───────────────────────────────────────────────────────────────

async def _call_mcp(session, url, headers, tool, args) -> tuple:
    headers = {**headers, **MCP_ACCEPT}

    async def rpc(method, params, notify=False):
        body = {"jsonrpc": "2.0", "method": method, "params": params, **({} if notify else {"id": uuid.uuid4().hex})}
        reply, got = await _post(session, url, headers, body)
        return _result(reply), got

    hello, got = await rpc("initialize", {"protocolVersion": MCP_VERSION, "capabilities": {},
                                          "clientInfo": {"name": "logosai", "version": "1"}})
    headers["MCP-Protocol-Version"] = hello.get("protocolVersion") or MCP_VERSION
    opened = got.get("Mcp-Session-Id")
    if opened:
        headers["Mcp-Session-Id"] = opened
    try:
        await rpc("notifications/initialized", {}, notify=True)
        result, _ = await rpc("tools/call", {"name": tool, "arguments": args})
    finally:
        if opened:
            try:
                async with session.delete(url, headers=headers):
                    pass
            except aiohttp.ClientError:
                pass                                          # the server forgets the session by itself
    text = "\n".join(c["text"] for c in result.get("content") or [] if c.get("type") == "text")
    if result.get("isError"):
        raise AgentReportedFailure(text or "the tool reported an error")
    data = dict(result.get("structuredContent") or {})
    return (str(data.pop("answer")) if "answer" in data else text), data
