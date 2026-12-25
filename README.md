# LogosAI

[![PyPI](https://img.shields.io/pypi/v/logosai.svg)](https://pypi.org/project/logosai/)
[![Python](https://img.shields.io/badge/python-3.11%2B-blue.svg)](https://www.python.org/downloads/)
[![License](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)
[![GitHub](https://img.shields.io/badge/GitHub-logosai--framework-181717?logo=github)](https://github.com/maior/logosai-framework)

**Check the plan, then run it. Ask a person before a tool does something you cannot undo.**

LogosAI is a Python framework for AI agents. Write one agent in 4 lines, or register several and let an LLM plan which ones to use.
Code checks that plan before anything runs, tools you mark wait for a named person, and a run with an ID can resume after a crash.

```bash
pip install "logosai[llm]"        # Python 3.11+; includes the OpenAI, Anthropic and Gemini SDKs
logosai demo                      # four agents answer one question together. No API key needed
```

Then set the one key you have. LogosAI uses that provider:

```bash
export GOOGLE_API_KEY=...         # or OPENAI_API_KEY=...  or ANTHROPIC_API_KEY=...
logosai status                    # shows the provider and model in use
logosai demo --live               # the same question, planned and answered by your model (about 4 calls)
```

| Provider | Key | Model used by default |
|---|---|---|
| Gemini | `GOOGLE_API_KEY` | `gemini-2.5-flash-lite` |
| OpenAI | `OPENAI_API_KEY` | `gpt-4.1-mini` |
| Anthropic | `ANTHROPIC_API_KEY` | `claude-haiku-5-5` |
| Ollama (local) | none, set `LOGOSAI_LLM_PROVIDER=ollama` | `llama3.1` |

With several keys set, Gemini comes first. Choose with `LOGOSAI_LLM_PROVIDER` and `LOGOSAI_LLM_MODEL`.
Logs go to the terminal; `export LOGURU_LEVEL=WARNING` keeps only problems.

Runnable scripts for everything below are in [`samples/`](samples/).

> **Writing code with an LLM?** Give it the bundled guide: `python -m logosai.guide`
> (source: [`logosai/llms.txt`](logosai/llms.txt)). Every example in it is executed by the test suite.

## Architecture

<p align="center">
  <img src="https://raw.githubusercontent.com/maior/logosai-framework/main/docs/architecture.png" alt="An LLM plans, code checks the plan, and agents run only if it passes. Inside an agent, a marked tool waits for a named person and the run resumes from the saved step." width="720"/>
</p>

- **Plan, check, run** is [`logosai.orchestration`](#multi-agent-orchestration). A plan that names a missing agent, has a circular dependency or an input that does not resolve is refused, and no agent starts.
- **Approval and resume** belong to an agent's tool loop: see [Resume and tool approval](#resume-and-tool-approval--a-run-that-can-stop-and-carry-on). A whole multi-agent workflow is saved and resumed separately, with `WorkflowOrchestrator(store=WorkflowStore())`.

## What is in this package

Everything in this table ships with `pip install logosai` and is covered by the test suite (about 1,700 tests).
The last column says what we know from running it against real models, including what does not work well yet.

| Area | What you get | Status and limits |
|---|---|---|
| **First run** | `logosai demo`, `logosai status` | The demo's plan and final wording are scripted unless you add `--live`; its agents are plain functions with made-up figures |
| **Agent creation** | `@agent` decorator (4 lines), `SimpleAgent`, `LogosAIAgent` | Stable |
| **LLM client** | One client for OpenAI, Anthropic, Gemini, Ollama and OpenAI-compatible servers, picked by the key you have; streaming; structured output | Adapts to a provider's rejected request parameter and remembers it. A model that refuses tools on chat.completions is asked through the Responses API (OpenAI only) |
| **Tool use** | `register_tool()`, `run_with_tools()` | A loop that ends with no answer is an error, not a success. Small models still skip tools sometimes |
| **Resume and approval** | `run_id`, `resume()`, `requires_approval`, `logosai runs` | Tool loops only, not `react()`. A multi-agent workflow has its own store, see Orchestration. Approval is on the command line, no web screen |
| **Knowledge** | `KnowledgeBase`, `use_knowledge()`, `logosai kb` — search, relations and source lookup as agent tools | Needs a running [logosai-ontology](https://github.com/maior/logosai-ontology) server |
| **ReAct** | `react()` — think, act, observe | On gemini-2.5-flash-lite: lookups answered correctly in 8 of 10 runs (small sample) |
| **Memory** | `memorize()`, `recall()` — PostgreSQL with an in-memory fallback; SQLite store for personal mode; embedding search | Embedding search needs an embedding provider |
| **Planning** | `plan()`, `plan_stream()` — goal decomposition | — |
| **Multi-agent** | `call_agent()`, `delegate()`, `spawn_agent()`, debate, message bus | — |
| **Orchestration** | `logosai.orchestration` — plan, validate, run (sequential, parallel, hybrid), then one answer checked against the question; saved to disk, resumed after a restart, only failed agents called again; stages with conditions; streaming progress | The planner is an LLM: on our 35-scenario set it scores about 261 of 280, and unrelated prompt changes move which scenarios fail |
| **Connect** | `logosai.connect` — put A2A agents, MCP tools and your own agents in one workflow; full results by agent name, failures and disagreements passed on, stop and resume for approval | Tested against agents built with LangGraph, Pydantic AI, OpenAI Agents SDK and an MCP server, with fixed answers instead of live models |
| **Resident** | `logosai resident` — standing goals, schedule, journal, requests for new agents | A person adds or approves every goal and every new agent |
| **Playbooks** | Procedures an agent proposes and a person approves | With one approved playbook, flash-lite followed it in 11 of 12 runs; not measured with many playbooks |
| **Observability** | Trace spans, executions and LLM calls sent to [LogosPulse](https://github.com/maior/logosai-pulse) | Opt-in — nothing is sent until you enable it |
| **MCP bridge** | `logosai mcp` — use your agents from Claude Code or Codex | — |
| **Self-evolution** | `logosai.evolution` — detect failures, propose fixes | Off by default. Automatic repair and deploy need an agent runtime and [FORGE](#forge-agent-builder-optional) |

**Not in this package.** The desktop, document-generation, maps and scheduled-report agents run in the authors' reference deployment (an ACP server with about 90 registered agents). That deployment is
not published. This repository ships the framework, the server (`SimpleACPServer`) and two sample agents; the
agents of that deployment are described in [a section of their own](#agents-of-the-reference-deployment).

## Which framework fits

LogosAI covers the whole path of a multi-agent system: writing agents, planning and running them together, and approving
what they do. Its companion projects add knowledge with sources ([logosai-ontology](https://github.com/maior/logosai-ontology)),
run tracing ([LogosPulse](https://github.com/maior/logosai-pulse)), an API server ([logosai-api](https://github.com/maior/logosai-api))
and a chat web app ([logosai-web](https://github.com/maior/logosai-web)). The table shows where it fits next to other frameworks.

| If you need | Look at | Why |
|---|---|---|
| To draw the workflow yourself and save, replay or fork it at each step | [LangGraph](https://github.com/langchain-ai/langgraph) | Low-level graph runtime with [checkpoints](https://docs.langchain.com/oss/python/langgraph/persistence), [interrupts](https://docs.langchain.com/oss/python/langgraph/interrupts) and [time travel](https://docs.langchain.com/oss/python/langgraph/use-time-travel) |
| Typed inputs and outputs, and evaluation next to the agent code | [Pydantic AI](https://github.com/pydantic/pydantic-ai) | Typed tools, dependencies and outputs; [Pydantic Evals](https://pydantic.dev/docs/ai/evals/evals/); durable execution on external engines |
| An LLM to plan over a set of agents you registered, with the plan checked before it runs | **LogosAI** | `logosai.orchestration` plans, validates (agents exist, dependencies, cycles) and then runs in sequence or in parallel |
| A tool loop that waits for a named person and then carries on, stored in one local file | **LogosAI**, or either of the above | `run_id`, `requires_approval` and `logosai runs approve`. LogosAI saves tool loops, and multi-agent workflows with `store=WorkflowStore()`; there is no replay or fork of past steps |

Checked against each project's public documentation on 2026-12-23. If something is out of date, please open an issue.

## Quick Start

### 1. One-Line LLM Call

```python
import asyncio
from logosai import quick_llm

async def main():
    answer = await quick_llm("What is the capital of France?")
    print(answer)  # "The capital of France is Paris."

asyncio.run(main())
```

### 2. Build an Agent (4 Lines)

```python
import asyncio
from logosai import agent, AgentResponse

@agent(name="Joke Agent", description="Tells jokes about any topic")
async def joke_agent(query, context=None, llm=None):
    response = await llm.invoke(f"Tell a short joke about: {query}")
    return AgentResponse.success(content={"answer": response.content})

async def main():
    instance = joke_agent()              # @agent returns a factory — create an instance
    result = await instance.process("cats")
    print(result.content.get("answer") or result.message)   # message says what went wrong

asyncio.run(main())
```

### 3. Build an Agent (Class-Based)

```python
from logosai import SimpleAgent, AgentResponse

class TranslatorAgent(SimpleAgent):
    agent_name = "Translator"
    agent_description = "Translates text between languages"

    async def handle(self, query, context=None):
        translation = await self.ask_llm(f"Translate to English: {query}")
        return AgentResponse.success(content={"answer": translation})
```

### 4. Run a Multi-Agent Server

```python
from logosai import SimpleAgent, AgentResponse
from logosai.acp import SimpleACPServer

class MathAgent(SimpleAgent):
    agent_name = "Math Agent"
    agent_description = "Solves math problems"

    async def handle(self, query, context=None):
        answer = await self.ask_llm(f"Calculate: {query}")
        return AgentResponse.success(content={"answer": answer})

server = SimpleACPServer(port=9000)
server.add(MathAgent())
server.run()
```

```bash
# List agents
curl localhost:9000/jsonrpc -H "Content-Type: application/json" \
  -d '{"jsonrpc":"2.0","id":1,"method":"list_agents"}'

# SSE streaming
curl -N "localhost:9000/stream?query=3%2B5&agent_id=math_agent"
```

### 5. Connect Agents You Already Have

Agents built with LangGraph, Pydantic AI, the OpenAI Agents SDK or anything else that speaks
[A2A](https://a2a-protocol.org), and tools on an MCP server, join by address. They stay as they are.

```python
import asyncio
from logosai.connect import Connections
from logosai.orchestration import WorkflowOrchestrator

team = (Connections()
        .a2a("finance", "http://localhost:9701", "Reviews the books")
        .a2a("industry", "http://localhost:9702", "Reviews the market")
        .mcp("collateral", "http://localhost:9705/mcp", "appraise", "Appraises the property",
             args={"property_id": "F-1"})
        .a2a("report", "http://localhost:9704", "Writes one report"))

async def main():
    app = WorkflowOrchestrator(agent_executor=team, registry=team.registry())
    result = await app.answer("Can we approve this loan?")
    print(result.answer.text, result.answer.passed)

asyncio.run(main())
```

A model plans who works and in what order, and code checks the plan before anyone is called. Agents in
the same stage start together. Each later agent gets the earlier results in full, with the values they
disagree on and the agents that failed. `passed` is `True` only when the answer covers the question.

The addresses are examples: start your own agents first. The planner needs a provider key.

### 6. Use Your Agents from Claude Code · Codex (MCP)

`logosai mcp` exposes any ACP server — `logosai serve` or a full ACP deployment — to MCP
clients over stdio. The bridge speaks ACP (`list_agents` + `POST /stream`), so the server
needs no extra endpoint.

```bash
# Claude Code
claude mcp add logosai -- logosai mcp --acp http://localhost:9000
# Codex
codex mcp add logosai -- logosai mcp --acp http://localhost:9000
```

| Option | Meaning |
|---|---|
| `--mode router` (default) | Two tools: `logosai_agents` (list) and `logosai_ask(query, agent_id?)`. Without `agent_id` the server picks the agent |
| `--mode direct` | One tool per agent |
| `--agents a,b` | Allowlist. Anything else is refused **before** it reaches the server; with an allowlist, `logosai_ask` requires `agent_id` |
| `--timeout 300` | Seconds per agent run |
| `LOGOSAI_ACP_TOKEN` (env) | Bearer token. Not accepted as a flag — flags end up in plaintext in the client's config file |

**Claude Code plugin** — installs the bridge, two commands and a usage skill in one step:

```text
/plugin marketplace add maior/logosai-framework
/plugin install logosai-acp@logosai
```

On install Claude Code asks for the `logosai` executable path, the ACP URL and the agent
allowlist (change them later with `/plugin configure logosai-acp`). Commands:
`/logosai-acp:ask [agent_id] <question>` and `/logosai-acp:agents`.

Keep agents that touch files, mail or the desktop out of the allowlist unless you mean to
let an external AI call them. Codex asks for approval on each MCP tool call; in
non-interactive `codex exec` use `--approve-for-me`.

### 7. LLM Client (Multi-Provider)

```python
import asyncio
from logosai import LLMClient

async def main():
    client = LLMClient(provider="google", model="gemini-2.5-flash-lite")
    response = await client.invoke("Explain async/await in Python")   # initializes on first use
    print(response.content)

asyncio.run(main())
```

Supported: `openai`, `anthropic`, `google` (Gemini), `ollama`

## Installation

There are two ways to install, and most people only need the first.

| | What you get | When to use it |
|---|---|---|
| **pip** (below) | The `logosai` Python package and the `logosai` command | You want to write and run agents in your own project |
| **Install script** ([Full Stack Quick Start](#full-stack-quick-start)) | Four repositories, a virtual environment, a database, and start/stop scripts | You want the chat web app, the API server and an agent server running on one machine |

### pip

Requires Python 3.11 or newer. The package is pure Python, so the same command works on macOS and Linux.

```bash
python3 -m venv .venv && source .venv/bin/activate   # recommended — keeps it out of the system Python
pip install "logosai[llm]"   # framework + OpenAI, Anthropic and Gemini SDKs — start here
```

Other variants:

```bash
pip install logosai          # core only — bring your own provider SDK (e.g. `pip install openai`)
pip install "logosai[all]"   # every optional dependency
```

Check that it worked:

```bash
python -c "import logosai; print(logosai.__version__)"
logosai --help
```

Then run `logosai demo`, set one provider key (see the table at the top) and run the first example in [Quick Start](#quick-start).

On Ubuntu, `python3 -m venv` needs the `python3-venv` package (`sudo apt install python3-venv`). Ubuntu 22.04 ships Python 3.10, which is too old — install 3.11 or newer first.

## Features

### Core
- **`@agent` decorator** — 4-line agent creation
- **`SimpleAgent`** — Class-based with `ask_llm()` helper
- **`quick_llm()`** — One-shot LLM call
- **`LLMClient`** — Unified multi-provider client (OpenAI, Anthropic, Gemini, Ollama)
- **`LogosAIAgent`** — Full-featured base with async lifecycle and mixin composition

### Multi-Agent Orchestration
- **SimpleACPServer** — Host agents with JSON-RPC + SSE streaming
- **Message Bus** — Pub/sub with topic routing and priorities
- **Workflow Orchestrator** — `logosai.orchestration.WorkflowOrchestrator`: query → plan → validate → run (sequential, parallel, hybrid) → one answer checked against the query (`answer()`), with streaming progress
- **Workflow Engine** — `logosai.workflow.WorkflowEngine`: hand compound queries off from your own agent router (`total_tasks == 0` = handle it yourself)
- **Dynamic Routing** — Tag-based auto-discovery, no hardcoded routes
- **Data Flow** — Previous agent results automatically injected into next agent's query
- **Document Search** — Semantic search across project docs (LLM-indexed, "where is this info?")

### Agent Communication (4 Levels)

```
L1: call_agent()      — Data passing (query → result)
L2: Debate System     — 5-phase workflow negotiation (propose → vote → consensus)
L3: Collaboration     — ask_opinion(), share_finding(), request_help()
L4: Learning          — share_learning(), get_learnings() (persisted across sessions)
```

```python
# L1: Call another agent
result = await self.call_agent("internet_agent", "Seoul weather")

# L3: Ask for opinion (not just data — shares reasoning)
opinion = await self.ask_opinion("analysis_agent",
    "Is this a seasonal pattern?",
    my_analysis={"pattern": "March spike", "confidence": 0.6})

# L4: Share what you learned (persisted for all agents)
await self.share_learning(
    pattern="Gmail compose overlay breaks JS selectors",
    solution="Add &fs=1 to compose URL",
    tags=["gmail", "chrome"])

# L4: Learn from others
learnings = await self.get_learnings(tags=["gmail"])
```

### Agentic AI — Mixin Architecture

`LogosAIAgent` is built from composable mixins, each independently usable:

| Mixin | File | Capabilities |
|-------|------|--------------|
| **ToolUseMixin** | `mixins/tool_use.py` | `register_tool()`, `run_with_tools()`, `register_tool_object()` |
| **MemoryMixin** | `mixins/memory.py` | `memorize()`, `recall()`, `forget()` — embedding hybrid search |
| **ReActMixin** | `mixins/react.py` | `react()` — Think→Act→Observe loop |
| **PlanningMixin** | `mixins/planning.py` | `plan()`, `plan_stream()` — Goal decomposition tree |
| **MultiAgentMixin** | `mixins/multi_agent.py` | `call_agent()`, `delegate()`, `spawn_agent()` |
| **PlaybookMixin** | `mixins/playbook.py` | `propose_playbook()`, `select_playbook()` — procedure notes; a person approves them |
| **HttpToolMixin** | `mixins/http_tool.py` | call an external HTTP tool and use only what it returns |

```python
# Tool Use — 3 ways to register tools
agent.register_tool("calc", "Calculator", calc_func, params)          # existing
agent.register_tool_object(Tool(name="calc", category="math", ...))   # new: Tool dataclass
agent.register_tool_object(@tool_decorator(...))                       # new: auto-parse signature

# ReAct — Think → Act → Observe loop
result = await agent.react(
    "Calculate compound interest: $10K at 8% for 5 years, then convert to KRW",
    tools=BUILTIN_TOOLS, tool_executors=BUILTIN_EXECUTORS,
)
# → Thought: "Need to calculate compound interest"
# → Action: calculator(10000 * 1.08**5) → $14,693
# → Thought: "Now convert to KRW"
# → Action: calculator(14693 * 1380) → ₩20,276,340
# → Final Answer: "₩20,276,340"

# Persistent Memory — embedding hybrid search
await agent.memorize("user_pref", "User prefers Korean", importance=0.9)
memories = await agent.recall("user")  # Auto-injected into LLM context
# Semantic: query "수도 날씨" finds memory "서울 기온" via cosine similarity

# Goal Decomposition
plan = await agent.plan("Build a web scraper for news articles")
# → Sub-goals: fetch → parse → store → deduplicate → schedule
async for step in agent.plan_stream("Build a web scraper"):
    print(step)  # Streams decomposition steps in real-time

# Structured Output — enforce JSON schema (`ask_llm_structured` and `ask_llm_stream` are `SimpleAgent` methods)
from pydantic import BaseModel
class Weather(BaseModel):
    city: str
    temperature: float

result = await agent.ask_llm_structured("Seoul weather", Weather)
# → Weather(city="Seoul", temperature=22.5)

# Dynamic Sub-Agent — create specialists at runtime
translator = agent.spawn_agent("translator", "Translates text", my_func)
results = await agent.delegate([
    {"agent_id": "translator", "query": "Hello"},
    {"agent_id": "calculator", "query": "1+1"},
], parallel=True)

# LLM Streaming — token-by-token
async for chunk in agent.ask_llm_stream("Tell me about AI"):
    print(chunk, end="")
```

### Resume and tool approval — a run that can stop and carry on

Give `run_with_tools` a `run_id` and the run is saved after every tool call. If the process dies,
`resume(run_id)` carries on from the saved history: a tool that already answered is not called again.

```python
agent.register_tool("send_refund", "Refund an order", send_refund,
                    parameters={"order_id": {"type": "string", "description": "order number"}},
                    requires_approval=True)          # cannot be undone, so a person decides

r = await agent.run_with_tools("refund order A-17", tools=agent._tools,
                               tool_executors=agent._tool_executors, run_id="order-A-17")
r.type                    # PENDING: neither success nor failure
r.content["pending"]      # {"tool": "send_refund", "args": {...}, "expires_at": ..., "interrupted": False}
```

```bash
logosai runs list                                   # what is waiting
logosai runs show order-A-17                        # the history and the call it waits on
logosai runs approve order-A-17 --by kim            # or: reject ... --reason "wrong recipient"
```

```python
r = await agent.resume("order-A-17")                # runs the approved call, then finishes the loop
```

- **Approval is per call and by name.** It covers the one waiting call, the approver's name is required,
  and the decision is kept on the run. A rejected or expired run ends as an error.
- **A tool that was running when the process died is not run again by itself.** Whether it took effect
  is unknown, so the run waits for a person, the same way as an approval (`interrupted: True`).
- **A waiting approval expires** after 24 hours (`LOGOSAI_APPROVAL_TTL`, seconds). Finished runs are
  kept 7 days (`LOGOSAI_CHECKPOINT_KEEP_DAYS`).
- **Where it is stored:** `~/.logosai/checkpoints/runs.db` (`LOGOSAI_CHECKPOINTS_DIR` moves it), readable
  by its owner only because it holds prompts and tool results.
- Without a `run_id` and without an approval tool, nothing is written.
- Not covered: `react()` has no checkpoints, and there is no web screen for approvals — the command line only.

### Knowledge — answers from your documents

With a [logosai-ontology](https://github.com/maior/logosai-ontology) server running, an agent gets three tools:
search passages, list how an entity is related to others, and read a passage by its id.

```bash
API=http://localhost:9274/api/v1/ontology            # once: create the namespace
curl -H 'Content-Type: application/json' $API/admin/projects -d '{"name": "handbook"}'

logosai kb add ./docs --namespace handbook          # .txt .md .csv .json; no model call
logosai kb search "Why does sulfide need a dry room?" --namespace handbook
```

```python
from logosai.knowledge import KnowledgeBase

agent.use_knowledge(KnowledgeBase("handbook"))      # LOGOSAI_KB_URL, default http://localhost:9274
r = await agent.run_with_tools("Why does sulfide need a dry room?", tools=agent._tools,
                               tool_executors=agent._tool_executors,
                               system_prompt=agent.knowledge_instruction)
agent.knowledge_trace()["passages"]                 # which passages the model was given
```

- **Documents are enough.** Search works on passages before any graph exists (logosai-ontology 2.0.5 or later).
- **A failed lookup is not an empty result.** If the server is down or the namespace is unknown, the agent is told so.
- `knowledge_instruction` asks the model to answer only from the passages and to cite them. It is an instruction, not a guarantee.

### Resident — one agent that stays

`logosai resident` keeps standing goals, runs each when it is due through an orchestrator, and
journals every run. It never plans or calls a model itself.

```bash
logosai resident add "Summarize today's USD/KRW rate in one line" --every 1d
logosai resident run --once          # run what is due now; `run` keeps going
logosai resident goals               # status, runs, failures in a row
logosai resident journal
```

- You add goals. The agent can only propose one (`Resident.propose_goal`), and a proposed goal
  does not run until `logosai resident approve <id>`.
- A run counts as done only if it is not a failure, its evaluation (when the orchestrator gives
  one) passed, and it carries an answer. An executor exception is a failed run, not a crash.
- One tick runs at most 3 goals; a goal that fails 3 times in a row is paused until
  `logosai resident resume <id>`. Minimum interval 60 seconds.
- State: `~/.logosai/resident/<name>/goals.json` and `journal.jsonl` (`LOGOSAI_RESIDENT_DIR`).
- From code, pass any `async (goal_text) -> result` as the executor:
  `Resident("desk", executor=my_agent.process)`. `notify=` is optional and off by default.
- When a goal is paused because every run of the streak gave an answer that failed evaluation, the resident
  records a request for a new agent with those runs as evidence (`logosai resident growth`). Nothing is built
  until you run `logosai resident growth-approve <id>`; the goal is then run once more and resumed only if it passes.
  Outages do not produce a request.

### Playbooks — procedures an agent proposes and you approve

An agent that found a working procedure can write it down. The note changes nothing until
you approve it:

```python
agent.propose_playbook(
    "fx-fallback", "What to do when the rate API fails",
    "1. Call the rate API\n2. On failure use the cached rate and state its timestamp",
    evidence="trace 4f2a: API 503, cached answer accepted",
)
```

```bash
logosai playbook list
logosai playbook show fx-fallback --agent currency_agent
logosai playbook approve fx-fallback --agent currency_agent
export LOGOSAI_PLAYBOOKS=true      # agents read approved playbooks only when this is on
```

With the switch on, `run_with_tools` asks the model one narrow question — is one of the approved
playbooks about this kind of task — and puts the body of that playbook in the system prompt. When
none fits, nothing is added and no tool is offered. (Listing the playbooks and leaving the model to
open one worked in 2 of 12 runs on a small model; picking first worked in 11 of 12. The older form is
`LOGOSAI_PLAYBOOK_MODE=index`.) Limits: body
2,000 characters, description 200, 30 playbooks per agent, 3,000 characters of index. A playbook
that fails twice and succeeds in fewer than half of its recorded outcomes is switched off
(`agent.record_playbook_outcome(name, success)` — the tool loop does not record outcomes for you).
Files live in `~/.logosai/playbooks/<agent_id>/<name>/SKILL.md` (`LOGOSAI_PLAYBOOKS_DIR` to move
them), with `name` and `description` front matter. The store does not check that a procedure is
correct; approval is your judgement.


**Capabilities**: Tool Use · ReAct · Memory (embedding search) · Goal Decomposition · Streaming · Structured Output · Error Recovery · Context Management

### Observability — LogosPulse

OpenTelemetry-style tracing and metrics for every agent execution. **Opt-in** — nothing is sent
(and nothing is written to `~/.logosai/`) until you point the SDK at a LogosPulse server:

```bash
export LOGOS_PULSE_ENABLED=1                      # send to http://localhost:8095
export LOGOS_PULSE_URL=http://pulse.internal:8095 # or name the server (this alone enables sending)
# or, per machine: ~/.logosai/config.json  →  {"pulse": {"enabled": true}}
```

```
Root Span (agent.process)
├── LLM Span (llm.gemini-2.5-flash-lite) — intent extraction      ~120ms
└── LLM Span (llm.gemini-2.5-flash-lite) — response generation    ~1.8s
```

```python
from logosai.utils import pulse_client as pulse

# Requires the opt-in above. Endpoint: LOGOS_PULSE_URL (default http://localhost:8095)
# Spans from TraceSpan are sent automatically — call these for your own records.
# Failed execution/LLM-call sends are spooled to ~/.logosai/pulse_spool.jsonl
# and retried later (spans are not — they are not idempotent yet).
await pulse.send_execution(agent_id="my_agent", query=query, success=True, duration_ms=120)
await pulse.send_llm_call(agent_id="my_agent", model="gemini-2.5-flash-lite",
                          input_tokens=812, output_tokens=164, duration_ms=1800)
await pulse.send_span(trace_id=trace_id, parent_id=parent_id, name="tool.search", duration_ms=40)
```

**Dashboard** (port 8096): Execution history · LLM cost tracking · Span tree visualization · User feedback (👍/👎) · Adaptive learning loop

### Self-Evolution

Off by default. Automatic repair and deploy need an agent runtime and FORGE.

<p align="center">
  <img src="https://raw.githubusercontent.com/maior/logosai-framework/main/docs/self-evolution-flow.svg" alt="Self-Evolution Flow" width="100%"/>
</p>

```python
from logosai.evolution import EvolutionSystem, EvolutionConfig

config = EvolutionConfig(enabled=True, llm_provider="google")
evolution = EvolutionSystem(agent, config)
await evolution.enable()
```

**Capabilities**: Self-Healing · Self-Growing · Self-Evaluation

**Safety**: Circuit breaker · Confidence gates · Fix history. `EvolutionConfig.enabled` is `False` by default.

### FORGE Agent Builder (Optional)

```bash
pip install logosai-forge
```

```python
from logosai_forge import ForgeClient

forge = ForgeClient()
result = await forge.create_agent("Calculate BMI from weight and height")
result = await forge.improve_agent(code, failure_log)      # Fix bugs
result = await forge.enhance_agent(code, "add caching")    # Add features
```

Autonomous evolution loop, as it runs in the reference deployment's agent runtime (opt-in there too):
```
Agent fails → FailureLogger → 30% threshold → FORGE improves
→ Confidence Gate (≥0.95) → RollbackManager backup
→ hot_register (zero-downtime deploy) → EvolutionMonitor tracks
```

## Testing

About 1,700 tests. They run without API keys or network — model calls are faked:

```bash
pip install -e ".[dev]"
pytest tests/ -q
```

Every code example in the bundled LLM guide (`logosai/llms.txt`) is executed by the suite.
Numbers quoted in this README that come from real models are small samples; each says which model.

## Documentation

| Guide | Description |
|-------|-------------|
| [LLM guide](logosai/llms.txt) | For code-generating LLMs — entry points, contracts, pitfalls; examples are tested (`python -m logosai.guide`) |
| [ACP Protocol](docs/ACP_PROTOCOL.md) | Agent Communication Protocol — endpoints, call_agent(), Auto Reports |
| [Building Agentic AI](docs/BUILDING_AGENTIC_AI.md) | LLM integration, collaboration, debate, evolution |
| [Building an ACP Server](docs/BUILDING_ACP_SERVER.md) | Deploy multi-agent servers with JSON-RPC + SSE |
| [Samples](samples/) | Runnable examples — hello world, calculator, decorator agent, ACP server |

## Full Stack Quick Start

The install script sets up the whole platform on one machine: the web app, the API server, and an agent server with sample agents. You do not need it to use the `logosai` package — for that, `pip install` above is enough.

> **Status, checked 2026-11-30 on macOS:** a fresh install runs to the end, the migrations create the database tables, and the API server, agent server and web app start. Answering chat requests needs an LLM API key, which this check did not use. The Ubuntu script has been reviewed but not run.

### Before you start

Install these first. The script checks for them and stops with instructions if one is missing; it does not install them for you.

| | macOS | Ubuntu / Debian |
|---|---|---|
| Python 3.11+ | `brew install python@3.11` | 24.04 or newer: `sudo apt install python3 python3-venv` · 22.04: `sudo apt install python3.11 python3.11-venv` |
| Node.js 18+ | `brew install node` | `curl -fsSL https://deb.nodesource.com/setup_18.x \| sudo -E bash - && sudo apt install -y nodejs` |
| PostgreSQL 14+ | `brew install postgresql@15 && brew services start postgresql@15` | `sudo apt install postgresql && sudo systemctl start postgresql` |
| Git | `brew install git` | `sudo apt install git` |
| Also needed | Homebrew | `sudo` rights |

Docker can stand in for PostgreSQL: if `psql` is not installed but `docker` is, the script starts a `postgres:15-alpine` container named `logosai-pg`.

The script uses the first of `python3.13`, `python3.12`, `python3.11` and `python3` that is 3.11 or newer, so a `python3` that is older (3.10 on Ubuntu 22.04, 3.9 on macOS without Homebrew Python) is fine as long as a newer one is installed beside it.

### Run it

Run the script from a terminal to answer its questions. Without a terminal (CI, a Dockerfile, `ssh host command`) it asks nothing and uses the defaults: Personal mode, database `logosai` on `localhost:5432` as user `postgres` (no password for an existing PostgreSQL, `postgres` for the Docker one), and no API keys — add those to `logosai-api/.env` afterwards.

**macOS:**
```bash
curl -fsSL https://raw.githubusercontent.com/maior/logosai-framework/main/install-macos.sh | bash
```

**Ubuntu / Debian:**
```bash
curl -fsSL https://raw.githubusercontent.com/maior/logosai-framework/main/install-ubuntu.sh | bash
```

It installs into `~/logosai`. To use another folder, set `LOGOSAI_DIR`:

```bash
curl -fsSL https://raw.githubusercontent.com/maior/logosai-framework/main/install-macos.sh | LOGOSAI_DIR=~/work/logosai bash
```

### What the script does

1. **Checks prerequisites** — Python, Node.js, npm, Git, PostgreSQL (or Docker).
2. **Clones four repositories** into the install folder: `logosai-framework`, `logosai-ontology`, `logosai-api`, `logosai-web`. Running the script again updates them instead.
3. **Installs dependencies** — creates `.venv`, installs the Python packages into it, and runs `npm install` for the web app.
4. **Sets up the database and configuration** — creates the `logosai` database, writes `logosai-api/.env` and `logosai-web/.env.local`, runs the migrations, and builds the web app.
5. **Writes the management scripts** — `start.sh`, `stop.sh`, `status.sh`, `monitor.sh`, `update.sh`.

It takes a few minutes, most of it downloading packages.

### What it asks you

Press Enter to accept a default or skip an optional item. Everything can be changed later in `logosai-api/.env`.

| Question | Default | Notes |
|---|---|---|
| Proceed with installation? | yes | |
| Database host, port, user, password, name | `localhost`, `5432`, `postgres`, none, `logosai` | The script tests the connection and asks again if it fails |
| Mode | 1 (personal) | Personal mode is for one user and uses the email you give as the login. Team mode uses Google sign-in and asks for a Google client ID and secret |
| Your email | none | Used as the personal-mode login |
| Google API key (Gemini) | none | Needed for the agents to answer. Get one at https://aistudio.google.com/apikey |
| OpenAI, Anthropic, Tavily keys, Telegram bot token | none | Optional |
| Server URL | `http://<this machine's address>:8010` | The address you will open in the browser |

### What it changes outside the install folder

- **macOS:** installs [Peekaboo](https://github.com/steipete/peekaboo) with Homebrew if it is missing (used by the desktop agents).
- **Ubuntu:** runs `sudo apt-get install xdotool xclip scrot python3-tk python3-dev`. If PostgreSQL only accepts local "peer" logins, it also sets a password for the database user, adds a password-login line for `127.0.0.1` to `pg_hba.conf`, and restarts PostgreSQL.
- **Both:** creates a database named `logosai` on the PostgreSQL server you point it at.

### After it finishes

```bash
cd ~/logosai
./start.sh       # start everything
./status.sh      # see what is running
./stop.sh        # stop everything
./monitor.sh     # live view of services and logs
./update.sh      # pull the latest code and reinstall dependencies
```

`start.sh` first stops whatever is listening on ports 8888, 8090 and 8010, then starts the three services. Logs go to `~/logosai/logs/`.

| Service | Port | Description |
|---------|------|-------------|
| logos_web | 8010 | Next.js web app — chat and admin pages |
| logos_api | 8090 | FastAPI backend — sign-in, streaming, memory, Telegram bot |
| ACP server | 8888 | Agent runtime — starts with the sample agents; add your own |
| PostgreSQL | 5432 | Database |

Open `http://localhost:8010` in a browser. To check the agent server on its own:

```bash
curl http://localhost:8888/jsonrpc -d '{"jsonrpc":"2.0","method":"list_agents","id":1}'
```

[LogosPulse](https://github.com/maior/logosai-pulse) (observability, ports 8095 and 8096) is a separate repository and is not installed by this script.

### Known problems

Measured on 2026-11-30 with a fresh install on macOS.

| Problem | What you see | What to do |
|---|---|---|
| `import logosai` fails inside the install folder | `module 'logosai' has no attribute ...` when you start Python in `~/logosai` | Start Python from another folder, or from `~/logosai/logosai-framework` — the folder contains a link named `logosai` that Python picks up first |
| macOS: "PostgreSQL installed but not running" although it is running | A warning during the prerequisite check | Ignore it if the connection test in step 4 succeeds |

## Agents of the reference deployment

These agents run in the authors' own deployment. They are **not in the public repositories** and do not come
with `pip install logosai`. They show what has been built on the framework.

<details>
<summary>Document generation, desktop control and scheduled reports</summary>

### Document Generation — Desktop Native

Generate professional documents through natural language:

```
"SpaceX 회사 정보를 PPT로 만들어줘"
→ internet_agent (search) → pptx_generator_agent (generate)
→ PowerPoint opens and builds slides in real-time

"Docker 매뉴얼을 워드로 만들어줘"
→ docx_generator_agent → Word document with tables, charts, metrics
```

| Feature | Details |
|---------|---------|
| **PPT Generation** | 101 themes × 15 layouts, Desktop Native (AppleScript) + python-pptx fallback |
| **DOCX Generation** | 8 doc_types × 8 themes, Hybrid mode (python-docx tables + Desktop Native text) |
| **Google Maps** | Place search + directions + interactive map rendering |
| **File Search** | Spotlight + find + grep — local filesystem search with content matching |
| **Capability Protocol** | Agent auto-composition via DAG (Level B composite + Level C autonomous) |

### Desktop Agent

Control your desktop through natural language — each agent independent:

```
desktop_agent (dynamic LLM router — no hardcoded routes)
├── call_agent("kakaotalk_agent")       → KakaoTalk messaging
├── call_agent("mail_desktop_agent")    → Gmail read/compose/attach
├── call_agent("notion_desktop_agent")  → Notion pages/todos
├── call_agent("multi_ai_inquiry_agent") → ChatGPT/Claude/Gemini compare
├── call_agent("auto_report_agent")     → Scheduled search + delivery
└── screen_analyzer (lightweight 0.1s + Vision 3s fallback)
```

| Feature | macOS | Ubuntu |
|---------|-------|--------|
| Gmail read/compose/reply/attach | ✅ | ✅ Chrome CDP |
| KakaoTalk messaging | ✅ AppleScript | ❌ |
| Notion read/create/todos | ✅ Keyboard + Vision | ✅ |
| Multi-AI Inquiry | ✅ App + Chrome | ✅ Chrome |
| Auto Reports (scheduled) | ✅ | ✅ |
| ScreenAnalyzer (lightweight + Vision) | ✅ | ✅ |
| Intent Verification | ✅ | ✅ |

**ScreenAnalyzer**: Lightweight check first (~0.1s AppleScript/JS) → Vision fallback only when needed (~3s). **Intent Verification**: verifies all preconditions before irreversible actions. **No Trace**: closes windows and restores previous app after completion (Cmd+W, not Cmd+Q).

### Auto Reports

```
"Every morning at 8am, search Seoul weather and send via KakaoTalk"
"If Bitcoin exceeds $80,000, notify me by email"
```

Conditional execution · AI summary · Multi-channel (KakaoTalk/Gmail/Telegram)

Web management: `http://localhost:8010/auto-reports`

</details>

## Requirements

**Core**: Python 3.11+, aiohttp, pydantic, loguru

**LLM** (`pip install "logosai[llm]"`): openai, anthropic, google-genai — native SDKs, no langchain

**LangChain** (`pip install "logosai[langchain]"`): opt-in only, for legacy integrations

**Desktop Agent**: macOS: Peekaboo + Accessibility · Ubuntu: xdotool, xclip, scrot

**Full Stack** (install script only): Node.js 18+, PostgreSQL 14+ or Docker, Git; Homebrew on macOS

## Related Repositories

| Repository | Description |
|-----------|-------------|
| [logosai-ontology](https://github.com/maior/logosai-ontology) | Knowledge graph, grounded retrieval, and the Logos planner (knowledge graph + LLM; a learned selector is optional and off by default) |
| [logosai-api](https://github.com/maior/logosai-api) | FastAPI backend server |
| [logosai-web](https://github.com/maior/logosai-web) | Next.js frontend |
| [logosai-pulse](https://github.com/maior/logosai-pulse) | Agent Observability (traces, metrics, feedback) |

## License

[MIT](LICENSE) — Copyright (c) 2023-2026 LogosAI

---

[PyPI](https://pypi.org/project/logosai/) · [GitHub](https://github.com/maior/logosai-framework) · [Issues](https://github.com/maior/logosai-framework/issues) · [Samples](samples/)
