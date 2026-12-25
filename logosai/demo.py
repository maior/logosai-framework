"""logosai demo — four agents answer one question together, on your machine, without an API key.

Three agents and a report writer. Three of them are small A2A servers on local ports, the same as an
agent built with LangGraph or Pydantic AI would be; one is a LogosAI agent in this process. The agents
are plain functions with made-up figures. The planner, the checks, the calls and the hand-over of
results are the real ones.

Without a key the model's part (the plan and the final wording) is scripted. ``logosai demo --live``
gives that part to your model.
"""
import asyncio
import json
import os
import time
import uuid
from contextlib import asynccontextmanager
from typing import Any, Callable, Dict, List

from aiohttp import web

QUESTION = "Can we approve this loan?"
PAUSE = 0.4       # stands in for the agents' work, so you can see who runs at the same time


# ── the agents: (earlier results by name) -> (words, values) ──────────
def finance(earlier):
    profit, interest = 480, 200
    cover = profit / interest
    return f"Profit covers the interest {cover:.1f} times. Opinion: yes.", {"interest_cover": cover, "opinion": "yes"}


def market(earlier):
    return "Orders in this industry fell 8% this year. Opinion: risky.", {"orders_change": -0.08, "opinion": "risky"}


def collateral(earlier):
    loan, property_value = 780, 1000
    ratio = loan / property_value
    return f"The loan is {ratio:.1%} of the property's value.", {"loan_to_value": ratio}


def report(earlier):
    opinions = {name: r["data"]["opinion"] for name, r in earlier.items() if "opinion" in r["data"]}
    said = ", ".join(f"{name} says {o}" for name, o in opinions.items())
    ratio = earlier["collateral"]["data"]["loan_to_value"] if "collateral" in earlier else None
    first = "Not automatically." if len(set(opinions.values())) > 1 else "The agents agree."
    return f"{first} {said[:1].upper()}{said[1:]}" + (f", and the loan is {ratio:.1%} of the collateral." if ratio else "."), \
           {"opinions": opinions}


ABOUT = {"finance": "Reviews the company's books", "market": "Reviews the company's market",
         "collateral": "Compares the loan with the property's value",
         "report": "Writes one report from the other agents' results"}


class _Team:
    """Runs the functions above and keeps a record of who was called."""

    def __init__(self) -> None:
        self.calls: List[Dict[str, Any]] = []

    async def work(self, name: str, fn: Callable, handoff: Dict[str, Any]) -> tuple:
        earlier = {r["agent"]: r for r in (handoff or {}).get("results") or [] if r["ok"]}
        call = {"agent": name, "received": list(earlier), "start": time.monotonic()}
        self.calls.append(call)
        await asyncio.sleep(PAUSE)
        call["said"], values = fn(earlier)
        call["end"] = time.monotonic()
        return call["said"], values

    async def process(self, query: str, context: Dict[str, Any]):
        """The one agent that lives in this process, called as any LogosAI agent is."""
        from logosai import AgentResponse
        words, values = await self.work("collateral", collateral, context.get("handoff"))
        return AgentResponse.success(content={"answer": words, "data": values})

    @asynccontextmanager
    async def serve(self, name: str, fn: Callable):
        """`fn` as an A2A 1.0 agent on a free local port. Yields its address."""
        address = {}

        async def card(_):
            return web.json_response({"name": name, "description": ABOUT[name], "version": "1.0.0", "supportedInterfaces": [
                {"url": address["url"], "protocolBinding": "JSONRPC", "protocolVersion": "1.0"}]})

        async def rpc(request):
            body = await request.json()
            handoff = next((p["data"] for p in body["params"]["message"]["parts"] if "data" in p), {})
            words, values = await self.work(name, fn, handoff)
            return web.json_response({"jsonrpc": "2.0", "id": body["id"], "result": {"message": {
                "messageId": uuid.uuid4().hex, "role": "ROLE_AGENT", "parts": [{"text": words}, {"data": values}]}}})

        app = web.Application()
        app.add_routes([web.get("/.well-known/agent-card.json", card), web.post("/", rpc)])
        runner = web.AppRunner(app)
        await runner.setup()
        try:
            site = web.TCPSite(runner, "127.0.0.1", 0)
            await site.start()
            address["url"] = f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}/"
            yield address["url"].rstrip("/")
        finally:
            await runner.cleanup()


# ── the model's part, scripted ────────────────────────────────────────
def _plan(last: str) -> Dict[str, Any]:
    return {"workflow_strategy": "hybrid", "reasoning": "scripted", "stages": [
        {"stage_id": 1, "execution_type": "parallel",
         "agents": [{"agent_id": a, "sub_query": QUESTION} for a in ("finance", "market", "collateral")]},
        {"stage_id": 2, "execution_type": "sequential",
         "agents": [{"agent_id": last, "sub_query": QUESTION, "input_from": ["stage_1"]}]}]}


def _scripted(team: _Team, last: str = "report"):
    async def llm(prompt: str) -> str:
        if "unnecessary_agents" in prompt:
            return '{"unnecessary_agents": [], "broken_chain": false}'
        if '"missing"' in prompt:
            return '{"asked": ["approve or not"], "missing": [], "reason": "scripted"}'
        if '"stages"' in prompt:
            return json.dumps(_plan(last))
        return team.calls[-1]["said"]           # the report agent's own words
    return llm


# ── the demo ──────────────────────────────────────────────────────────
async def run(live: bool = False, say: Callable[..., None] = print) -> Dict[str, Any]:
    from logosai.connect import Connections
    from logosai.orchestration import WorkflowOrchestrator
    from logosai.orchestration.exceptions import PlanValidationError

    team = _Team()
    async with team.serve("finance", finance) as f, team.serve("market", market) as m, team.serve("report", report) as r:
        agents = (Connections()
                  .a2a("finance", f, ABOUT["finance"])
                  .a2a("market", m, ABOUT["market"])
                  .add("collateral", team, ABOUT["collateral"])
                  .a2a("report", r, ABOUT["report"]))

        say("Connected")
        for name, where in (("finance", f), ("market", m), ("collateral", "in this process"), ("report", r)):
            say(f"  {name:<12}{ABOUT[name]:<50}{where}")

        who = "your model" if live else "scripted, a model writes this when you use --live"
        say(f"\nQuestion\n  {QUESTION}")

        app = WorkflowOrchestrator(agent_executor=agents, registry=agents.registry(),
                                   llm_invoke=None if live else _scripted(team))
        began = time.monotonic()
        result = await app.answer(QUESTION)
        say(f"\nPlan ({who})")
        for i, stage in enumerate(result.plan.stages if result.plan else [], 1):
            names = [a.agent_id for a in stage.agents]
            say(f"  {i}. {', '.join(names)}{'  at the same time' if len(names) > 1 else ''}")
        say("\nWhat happened")
        for c in team.calls:
            got = f"  (was given {', '.join(c['received'])})" if c["received"] else ""
            say(f"  {c['start'] - began:4.1f}s  {c['agent']:<12}{c.get('said', 'failed')}{got}")
        say(f"\nAnswer ({'your model' if live else 'scripted, from the report above'})\n  {result.answer.text}")
        if live:
            say(f"  Does it answer the question? {({True: 'yes', False: 'no', None: 'could not be judged'})[result.answer.passed]}"
                f"{'' if result.answer.passed else ' - ' + result.answer.reason}")

        # A plan with an agent nobody connected. No agent may be called.
        before = len(team.calls)
        try:
            await WorkflowOrchestrator(agent_executor=agents, registry=agents.registry(),
                                       llm_invoke=_scripted(team, last="credit_bureau")).run(QUESTION)
            verdict = "was not refused"
        except PlanValidationError:
            verdict = "refused"
        refused_calls = len(team.calls) - before
        say(f"\nA wrong plan (it names credit_bureau, which nobody connected)\n  {verdict}, {refused_calls} agents called")
    return {"result": result, "calls": team.calls[:before], "refused": verdict == "refused", "refused_calls": refused_calls}


def main(live: bool = False) -> int:
    import logging

    from loguru import logger

    from .config.llm_defaults import PROVIDER_KEYS, get_default_model, get_default_provider
    logger.disable("logosai")                                   # only the demo on the screen
    logging.getLogger("logosai").setLevel(logging.CRITICAL + 1)

    if live:
        provider = get_default_provider()
        key = PROVIDER_KEYS.get(provider)
        if key and not os.environ.get(key):
            print(f"--live needs an API key. Set one of {', '.join(PROVIDER_KEYS.values())} and run it again.\n"
                  "Without a key:  logosai demo")
            return 1
        print(f"LogosAI demo with {provider}/{get_default_model()}, about 4 model calls. The figures are made up.\n")
    else:
        print("LogosAI demo: four agents, one question. No API key, no model call. The figures are made up.\n")
    try:
        asyncio.run(run(live))
    except Exception as e:
        print(f"\nThe demo stopped: {e}")
        return 1
    print(f"\nNext\n  The code         {os.path.abspath(__file__)}")
    if not live:
        print("  With your model  logosai demo --live       (set GOOGLE_API_KEY, OPENAI_API_KEY or ANTHROPIC_API_KEY)")
    print("  Your agents      https://github.com/maior/logosai-framework#5-connect-agents-you-already-have")
    return 0
