"""logosai.connect — use agents built elsewhere (A2A, MCP) in one workflow.

The servers here are small stand-ins that check what is on the wire. Real SDK servers (a2a-sdk,
mcp, LangGraph, Pydantic AI, OpenAI Agents SDK) are exercised by the loan review in loan_connect/.
"""
import json

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from logosai import AgentResponse
from logosai.connect import Connections
from logosai.orchestration import AgentTask, ExecutionEngine, ExecutionPlan, ExecutionStage


class A2AServer:
    def __init__(self, version="1.0", state="completed", polls=0, card_url=None, binding="JSONRPC", reply=None):
        self.version, self.state, self.polls, self.card_url = version, state, polls, card_url
        self.binding, self.reply, self.seen = binding, reply, []

    def task(self, state):
        new = self.version.startswith("1")
        name = "TASK_STATE_" + state.upper().replace("-", "_") if new else state
        parts = [{"text": "hello"}, {"data": {"opinion": "ok"}}]
        if not new:
            parts = [{"kind": k, **p} for k, p in zip(("text", "data"), parts)]
        task = {"id": "t1", "status": {"state": name, "message": {"parts": [{"text": "because"}]}}}
        return {**task, "artifacts": [{"parts": parts}]} if state == "completed" else task

    async def card(self, request):
        url = self.card_url or str(request.url.origin()) + "/rpc"
        if self.version.startswith("1"):
            return web.json_response({"name": "x", "supportedInterfaces": [
                {"url": url, "protocolBinding": self.binding, "protocolVersion": self.version}]})
        return web.json_response({"name": "x", "url": url, "preferredTransport": self.binding})

    async def rpc(self, request):
        body = await request.json()
        self.seen.append((body, dict(request.headers)))
        if self.reply is not None:
            return web.json_response({"jsonrpc": "2.0", "id": body["id"], **self.reply})
        if self.polls:
            self.polls -= 1
            task = self.task("working")
        else:
            task = self.task(self.state)
        wrap = self.version.startswith("1") and body["method"] == "SendMessage"
        return web.json_response({"jsonrpc": "2.0", "id": body["id"], "result": {"task": task} if wrap else task})

    async def __aenter__(self):
        app = web.Application()
        app.router.add_get("/.well-known/agent-card.json", self.card)
        app.router.add_post("/rpc", self.rpc)
        self.server = TestServer(app)
        await self.server.start_server()
        self.url = str(self.server.make_url("/")).rstrip("/")
        return self

    async def __aexit__(self, *exc):
        await self.server.close()


HANDOFF = {"results": [{"agent": "finance", "stage": 1, "ok": True, "answer": "ratio 2.4", "data": {"ratio": 2.4}, "error": ""},
                       {"agent": "industry", "stage": 1, "ok": False, "answer": "", "data": {}, "error": "refused"}],
           "failed": ["industry"], "differences": {}}


@pytest.mark.parametrize("version,method", [("1.0", "SendMessage"), ("0.3.0", "message/send")])
async def test_a2a_call_both_protocol_versions(version, method):
    async with A2AServer(version) as s:
        team = Connections().a2a("opinion", s.url, headers={"Authorization": "Bearer t"})
        out = await team("opinion", "write it", {"handoff": HANDOFF})
    assert out == {"success": True, "answer": "hello", "data": {"opinion": "ok"}}
    body, headers = s.seen[0]
    assert body["method"] == method and headers["Authorization"] == "Bearer t"
    text, data = body["params"]["message"]["parts"]
    for needle in ("write it", "finance", "ratio 2.4", "industry", "refused"):
        assert needle in text["text"]
    assert data["data"]["failed"] == ["industry"]
    assert ("kind" in text) == (version != "1.0")


async def test_a2a_without_a_handoff_sends_only_the_task():
    async with A2AServer() as s:
        await Connections().a2a("x", s.url)("x", "do it", {})
    assert s.seen[0][0]["params"]["message"]["parts"] == [{"text": "do it"}]


@pytest.mark.parametrize("version", ["1.0", "0.3.0"])
async def test_a2a_waits_for_a_long_task(version, monkeypatch):
    monkeypatch.setattr("logosai.connect.POLL_SECONDS", 0.01)
    async with A2AServer(version, polls=2) as s:
        out = await Connections().a2a("x", s.url)("x", "q", {})
    assert out["answer"] == "hello" and len(s.seen) == 3
    assert s.seen[-1][0]["method"] == ("GetTask" if version == "1.0" else "tasks/get")


@pytest.mark.parametrize("state", ["failed", "rejected", "input-required", "auth-required", "canceled"])
async def test_a2a_unfinished_task_is_a_failure_with_its_reason(state):
    async with A2AServer(state=state) as s:
        out = await Connections().a2a("x", s.url)("x", "q", {})
    assert out["success"] is False and state in out["error"] and "because" in out["error"]


async def test_a2a_reads_a_direct_message_and_a_protocol_error():
    async with A2AServer(reply={"result": {"message": {"parts": [{"text": "hi"}]}}}) as s:
        assert (await Connections().a2a("x", s.url)("x", "q", {}))["answer"] == "hi"
    async with A2AServer(reply={"error": {"code": -32600, "message": "bad"}}) as s:
        out = await Connections().a2a("x", s.url)("x", "q", {})
    assert out["success"] is False and "bad" in out["error"]


async def test_a2a_credentials_do_not_follow_the_card_to_another_host():
    async with A2AServer() as other, A2AServer(card_url=None) as s:
        s.card_url = other.url + "/rpc"
        with pytest.raises(ValueError, match="another host"):
            await Connections().a2a("x", s.url, headers={"Authorization": "Bearer t"})("x", "q", {})
        assert other.seen == []
        assert (await Connections().a2a("x", s.url)("x", "q", {}))["success"]        # control: no secret, allowed


async def test_a2a_without_a_jsonrpc_interface_says_so():
    async with A2AServer(binding="GRPC") as s:
        with pytest.raises(ValueError, match="JSONRPC"):
            await Connections().a2a("x", s.url)("x", "q", {})


class MCPServer:
    def __init__(self, sse=False, error=False, structured=True):
        self.sse, self.error, self.structured, self.seen = sse, error, structured, []

    async def rpc(self, request):
        body = await request.json()
        self.seen.append((body, dict(request.headers)))
        if "id" not in body:
            return web.Response(status=202)
        if body["method"] == "initialize":
            result = {"protocolVersion": "2025-06-18", "capabilities": {}, "serverInfo": {"name": "m"}}
        else:
            result = {"content": [{"type": "text", "text": "said"}], "isError": self.error}
            if self.structured:
                result["structuredContent"] = {"answer": "worth 10", "value": 10}
        reply = {"jsonrpc": "2.0", "id": body["id"], "result": result}
        if self.sse:
            note = {"jsonrpc": "2.0", "method": "notifications/progress", "params": {}}
            text = "".join(f"event: message\r\ndata: {json.dumps(m)}\r\n\r\n" for m in (note, reply))
            return web.Response(text=text, content_type="text/event-stream", headers={"Mcp-Session-Id": "s1"})
        return web.json_response(reply, headers={"Mcp-Session-Id": "s1"})

    async def __aenter__(self):
        app = web.Application()
        app.router.add_post("/mcp", self.rpc)
        self.closed = []

        async def close(request):
            self.closed.append(request.headers.get("Mcp-Session-Id"))
            return web.Response()
        app.router.add_delete("/mcp", close)
        self.server = TestServer(app)
        await self.server.start_server()
        self.url = str(self.server.make_url("/mcp"))
        return self

    async def __aexit__(self, *exc):
        await self.server.close()


@pytest.mark.parametrize("sse", [False, True])
async def test_mcp_tool_call(sse):
    async with MCPServer(sse) as s:
        team = Connections().mcp("collateral", s.url, "appraise", args={"id": "F-1"})
        out = await team("collateral", "q", {})
    assert out == {"success": True, "answer": "worth 10", "data": {"value": 10}}
    assert [b["method"] for b, _ in s.seen] == ["initialize", "notifications/initialized", "tools/call"]
    call, headers = s.seen[-1]
    assert call["params"] == {"name": "appraise", "arguments": {"id": "F-1"}}
    assert headers["Mcp-Session-Id"] == "s1" and headers["MCP-Protocol-Version"] == "2025-06-18"
    assert s.closed == ["s1"]


async def test_mcp_arguments_can_come_from_earlier_results():
    async with MCPServer(structured=False) as s:
        team = Connections().mcp("m", s.url, "t", args=lambda q, given: {"q": q, "from": given["results"][0]["agent"]})
        out = await team("m", "ask", {"handoff": HANDOFF})
        await Connections().mcp("m", s.url, "t")("m", "ask", {})
    assert out == {"success": True, "answer": "said", "data": {}}
    calls = [b["params"]["arguments"] for b, _ in s.seen if b["method"] == "tools/call"]
    assert calls == [{"q": "ask", "from": "finance"}, {"query": "ask"}]


async def test_mcp_tool_error_is_a_failure():
    async with MCPServer(error=True) as s:
        out = await Connections().mcp("m", s.url, "t")("m", "q", {})
    assert out["success"] is False and "said" in out["error"]


class Local:
    description = "local"

    async def process(self, query, context=None):
        self.got = query, context
        return AgentResponse.success(content={"answer": "done", "data": {"borrower": "HB"}})


async def test_one_workflow_over_local_and_remote_agents_with_a_dead_one():
    local = Local()
    async with A2AServer() as s:
        team = (Connections(align=lambda d: {k.upper(): v for k, v in d.items()})
                .a2a("finance", s.url, "checks finances")
                .a2a("industry", "http://127.0.0.1:9", "checks the industry")
                .add("rules", local, "checks the rules").a2a("opinion", s.url))
        plan = ExecutionPlan(query="review", workflow_strategy="hybrid", stages=[
            ExecutionStage(1, "parallel", [AgentTask(a, f"{a} task", max_retries=0) for a in ("finance", "industry")]),
            ExecutionStage(2, "sequential", [AgentTask("rules", "rules task")]),
            ExecutionStage(3, "sequential", [AgentTask("opinion", "write")])])
        result = await ExecutionEngine(agent_executor=team, registry=team.registry()).execute(plan)
    query, context = local.got
    assert query == "rules task" and context["handoff"]["failed"] == ["industry"]
    given = {r["agent"]: r["data"] for r in context["handoff"]["results"]}
    assert given["finance"] == {"OPINION": "ok"}
    last = s.seen[-1][0]["params"]["message"]["parts"]
    assert "industry" in last[0]["text"] and "rules" in last[0]["text"]
    assert {r["agent"]: r["data"] for r in last[1]["data"]["results"]}["rules"] == {"BORROWER": "HB"}
    assert result.failed_agents == 1


def test_registry_and_names():
    team = Connections().a2a("finance", "http://x", "checks finances").add("rules", Local())
    entries = {a.agent_id: a.description for a in team.registry().get_all_agents()}
    assert entries == {"finance": "checks finances", "rules": "local"}
    with pytest.raises(ValueError):
        team.add("rules", Local())


async def test_an_unknown_name_is_an_error():
    with pytest.raises(KeyError):
        await Connections()("nobody", "q", {})


async def test_an_orchestrator_can_resume_too():
    from logosai import AgentResponseType
    from logosai.orchestration import WorkflowOrchestrator
    ran = []

    class Agent(Local):
        def __init__(self, name, result):
            self.name, self.result = name, result

        async def process(self, query, context=None):
            ran.append(self.name)
            return self.result
    wait = AgentResponse(type=AgentResponseType.PENDING, content={"answer": "", "run_id": "r1"}, message="waiting")
    team = Connections().add("pay", Agent("pay", wait)).add("tell", Agent("tell", AgentResponse.success(content={"answer": "told"})))
    plan = ExecutionPlan(query="q", workflow_strategy="sequential", stages=[
        ExecutionStage(i, "sequential", [AgentTask(a, a)]) for i, a in enumerate(("pay", "tell"), 1)])
    stopped = await ExecutionEngine(agent_executor=team, registry=team.registry()).execute(plan)
    done = await WorkflowOrchestrator(agent_executor=team, registry=team.registry()).resume(stopped, {"r1": "paid"})
    assert ran == ["pay", "tell"] and done.success
