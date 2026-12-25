"""LogosAI CLI — Personal AI agent framework.

Usage:
    logosai init                  Initialize ~/.logosai/ with config and database
    logosai serve [--port 9000]   Start agent server
    logosai demo                  Watch four agents work together, no API key needed
    logosai status                Show agent server status
    logosai agents                List registered agents
    logosai mcp --acp URL         Expose an ACP server to MCP clients (Claude Code, Codex) over stdio
"""

import argparse
from datetime import datetime
import asyncio
import json
import os
import sys
from pathlib import Path

LOGOSAI_DIR = os.path.expanduser("~/.logosai")
CONFIG_PATH = os.path.join(LOGOSAI_DIR, "config.json")
DB_PATH = os.path.join(LOGOSAI_DIR, "logosai.db")

DEFAULT_CONFIG = {
    "mode": "personal",
    "server": {
        "host": "localhost",
        "port": 9000,
    },
    "storage": {
        "type": "sqlite",
        "path": DB_PATH,
    },
}


def cmd_init(args):
    """Initialize LogosAI personal environment."""
    os.makedirs(LOGOSAI_DIR, exist_ok=True)

    if os.path.exists(CONFIG_PATH) and not args.force:
        print(f"Already initialized: {CONFIG_PATH}")
        print("Use --force to reinitialize.")
        return

    from logosai import __version__
    from logosai.config.llm_defaults import PROVIDER_KEYS, get_default_model, get_default_provider
    config = {**DEFAULT_CONFIG, "version": __version__,
              "llm": {"provider": get_default_provider(), "model": get_default_model()}}
    with open(CONFIG_PATH, "w") as f:
        json.dump(config, f, indent=2)

    # Initialize SQLite database
    async def _init_db():
        from logosai.storage import LocalStore
        store = LocalStore(DB_PATH)
        await store.initialize()
        await store.close()

    asyncio.run(_init_db())

    print(f"""
LogosAI initialized!

  Config: {CONFIG_PATH}
  Database: {DB_PATH}

Quick start:
  1. Set the API key you have (GOOGLE_API_KEY, OPENAI_API_KEY or ANTHROPIC_API_KEY):
     export {PROVIDER_KEYS.get(config["llm"]["provider"], "GOOGLE_API_KEY")}=your-key
     The model is {config["llm"]["provider"]}/{config["llm"]["model"]}; change it in the config file above.

  2. Create an agent:
     from logosai import agent, AgentResponse

     @agent(name="My Agent", description="Does something cool")
     async def my_agent(query, context=None, llm=None):
         response = await llm.invoke(f"Help with: {{query}}")
         return AgentResponse.success(content={{"answer": response.content}})

  3. Start server:
     logosai serve
""")


def cmd_serve(args):
    """Start LogosAI agent server."""
    from logosai.cli.serve import main as serve_main
    sys.argv = ["logosai-serve", "--port", str(args.port)]
    serve_main()


def cmd_status(args):
    """Show status."""
    from logosai import __version__
    from logosai.config.llm_defaults import get_default_model, get_default_provider
    print(f"LogosAI v{__version__}")
    print(f"  Model in use: {get_default_provider()}/{get_default_model() or '(none: set LOGOSAI_LLM_MODEL)'}")
    print(f"  Config: {CONFIG_PATH} {'(exists)' if os.path.exists(CONFIG_PATH) else '(not initialized)'}")
    print(f"  Database: {DB_PATH} {'(exists)' if os.path.exists(DB_PATH) else '(not initialized)'}")

    if os.path.exists(CONFIG_PATH):
        with open(CONFIG_PATH) as f:
            config = json.load(f)
        print(f"  Mode: {config.get('mode', 'unknown')}")

    # Check API keys
    for key_name in ["GOOGLE_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY"]:
        val = os.environ.get(key_name, "")
        status = "(set)" if val else "(not set)"
        print(f"  {key_name}: {status}")

    if os.path.exists(DB_PATH):
        size = os.path.getsize(DB_PATH)
        print(f"  DB size: {size / 1024:.1f} KB")


def cmd_demo(args):
    """Four agents, one question."""
    from logosai.demo import main as demo_main
    return demo_main(live=args.live)


def cmd_agents(args):
    """List agents (requires running server)."""
    import requests
    port = args.port
    try:
        resp = requests.post(
            f"http://localhost:{port}/jsonrpc",
            json={"jsonrpc": "2.0", "id": 1, "method": "list_agents"},
            timeout=3,
        )
        data = resp.json()
        agents = data.get("result", {}).get("agents", [])
        print(f"Agents on localhost:{port}: {len(agents)}")
        for a in agents:
            name = a.get("name", a.get("id", "?"))
            desc = a.get("description", "")[:60]
            print(f"  - {name}: {desc}")
    except Exception:
        print(f"Cannot connect to localhost:{port}. Is the server running?")
        print("  Start with: logosai serve")


def cmd_mcp(args):
    """Expose an ACP server as an MCP stdio server (`mcp add` from Claude Code, Codex, etc.)."""
    from logosai.mcp_bridge import HttpAcpTransport, McpBridge, serve_stdio
    token = os.environ.get("LOGOSAI_ACP_TOKEN", "")       # never taken as an argument — it would sit in a config file in plaintext
    allow = [a.strip() for a in (args.agents or "").split(",") if a.strip()]
    bridge = McpBridge(HttpAcpTransport(args.acp, token=token, timeout=args.timeout),
                       mode=args.mode, allow=allow or None)
    print(f"logosai mcp → {args.acp} (mode={args.mode}, allow={allow or 'all'}, "
          f"token={'set' if token else 'none'})", file=sys.stderr)
    asyncio.run(serve_stdio(bridge))


def cmd_playbook(args):
    """Review the procedure notes agents proposed. Approval happens here, by a person."""
    from logosai.playbooks import PlaybookRejected, PlaybookStore
    store = PlaybookStore()
    try:
        if args.action == "list":
            agents = [args.agent] if args.agent else (
                sorted(d.name for d in store.root.iterdir() if d.is_dir()) if store.root.is_dir() else [])
            rows = [pb for a in agents for pb in store.list(a)]
            if not rows:
                print(f"No playbooks in {store.root}")
            for pb in rows:
                print(f"{pb.status:9} {pb.agent_id}/{pb.name}  used {pb.uses}, ok {pb.successes}, failed {pb.failures}"
                      f"  — {pb.description}")
            return 0
        if not (args.agent and args.name):
            print("--agent and a playbook name are required", file=sys.stderr)
            return 2
        if args.action == "show":
            pb = next((p for p in store.list(args.agent) if p.name == args.name), None)
            if pb is None:
                raise PlaybookRejected(f"no playbook {args.name!r} for {args.agent}")
            print(f"{pb.agent_id}/{pb.name}  [{pb.status}]\n{pb.description}\nevidence: {pb.evidence}\n\n{pb.body}")
        elif args.action == "approve":
            by = args.by or os.environ.get("USER", "")
            pb = store.approve(args.agent, args.name, by=by)
            print(f"approved {pb.agent_id}/{pb.name} (by {pb.approved_by}). "
                  "Agents read it only when LOGOSAI_PLAYBOOKS=true.")
        elif args.action == "disable":
            pb = store.disable(args.agent, args.name)
            print(f"disabled {pb.agent_id}/{pb.name}")
        return 0
    except PlaybookRejected as e:
        print(f"Error: {e}", file=sys.stderr)
        return 1


def cmd_registry(args):
    """Ask the platform registry (ontology) which agents exist, by capability."""
    import asyncio
    import json as _json
    from logosai import platform_registry as pr
    if not pr.enabled():
        print("LOGOSAI_REGISTRY_URL is not set: there is no registry to ask", file=sys.stderr)
        return 2
    try:
        agents = asyncio.run(pr.PlatformRegistry().agents(
            capability=args.capability, selectable=not args.all, scopes=args.scope or ()))
    except pr.RegistryUnavailable as e:
        print(f"registry not readable: {e}", file=sys.stderr)
        return 1
    if args.json:
        print(_json.dumps([a.to_dict() for a in agents], ensure_ascii=False, indent=1))
        return 0
    for a in agents:
        state = "up" if a.loaded else "down"
        print(f"{a.agent_id:<40} {a.status or '?':<10} {state:<5} {', '.join(a.capabilities[:4])}")
    what = f" with capability '{args.capability}'" if args.capability else ""
    kind = "in any state" if args.all else "a planner may pick"
    print(f"{len(agents)} agent(s){what}, {kind} ({pr.namespace()})")
    return 0


def cmd_runs(args):
    """Checkpointed tool-loop runs: see what is waiting, approve or reject the tool it waits on."""
    import time
    from logosai.checkpoints import CheckpointRejected, CheckpointStore
    store = CheckpointStore()
    try:
        if args.action == "list":
            runs = store.list()
            if not runs:
                print(f"No runs in {store.path}")
            for r in runs:
                waiting = ""
                if r.status in ("pending", "approved", "rejected") and r.pending:
                    left = float(r.pending.get("expires_at") or 0) - time.time()
                    waiting = f"  waits on {r.pending.get('tool')}({r.pending.get('args')})"
                    if r.pending.get("interrupted"):
                        waiting += " [was running when the run stopped: approve = run it again]"
                    if r.status == "pending":
                        waiting += f", expires in {max(left, 0) / 3600:.1f}h"
                who = f" by {r.decided_by}" if r.decided_by else ""
                print(f"{r.status:9} {r.run_id}  {r.agent_id}  step {r.iteration}/{r.max_iterations}{who}{waiting}"
                      f"  — {r.query[:60]}")
            return 0
        if args.action == "purge":
            print(f"removed {store.purge()} finished run(s)")
            return 0
        if args.action == "sync":
            import asyncio
            from logosai import experience
            if not experience.enabled():
                print("LOGOSAI_EXPERIENCE_URL is not set: runs stay in the local file", file=sys.stderr)
                return 2
            out = asyncio.run(experience.export_runs(store))
            derived = 0
            if not out["failed"]:
                try:
                    derived = asyncio.run(experience.ExperienceGraph().recompute())
                except experience.ExperienceError as e:
                    print(f"sent {out['sent']} run(s); derived values not stored: {e}", file=sys.stderr)
                    return 1
            print(f"sent {out['sent']} run(s), {out['failed']} not sent, {len(store.unexported())} waiting; "
                  f"{derived} derived value(s) stored in {experience.namespace()}")
            if out["failed"]:
                print(f"last error: {experience.stats()['last_error']}", file=sys.stderr)
            return 1 if out["failed"] else 0
        if not args.run_id:
            print("a run id is required", file=sys.stderr)
            return 2
        if args.action == "show":
            r = store.load(args.run_id)
            if r is None:
                raise CheckpointRejected(f"no run {args.run_id!r}")
            print(f"{r.run_id}  [{r.status}]  {r.agent_id}  step {r.iteration}/{r.max_iterations}\n{r.query}")
            for m in r.messages:
                calls = ", ".join(f"{c['name']}({c['args']})" for c in (m.get("tool_calls") or []))
                print(f"  {m.get('role'):9} {calls or str(m.get('content') or '')[:200]}")
            if r.pending:
                print(f"waits on: {r.pending.get('tool')}({r.pending.get('args')})")
            if r.answer or r.error:
                print(f"result: {r.answer or r.error}")
        elif args.action == "approve":
            r = store.approve(args.run_id, by=args.by or os.environ.get("USER", ""))
            print(f"approved {r.pending.get('tool')} for run {r.run_id} (by {r.decided_by}). "
                  "The run continues when the agent calls resume().")
        elif args.action == "reject":
            r = store.reject(args.run_id, by=args.by or os.environ.get("USER", ""), reason=args.reason or "")
            print(f"rejected {r.pending.get('tool')} for run {r.run_id} (by {r.decided_by})")
        return 0
    except CheckpointRejected as e:
        print(f"Error: {e}", file=sys.stderr)
        return 1


def _seconds(text: str) -> int:
    """'90', '30m', '2h', '1d' -> seconds."""
    text = (text or "").strip().lower()
    unit = {"s": 1, "m": 60, "h": 3600, "d": 86400}.get(text[-1:], None)
    return int(float(text[:-1]) * unit) if unit else int(text)


def cmd_resident(args):
    """A long-lived agent: standing goals, a schedule, a journal. Goals are yours to add and approve."""
    from logosai.resident import (Resident, ResidentRejected, ResidentStore, default_root, grow,
                                  orchestrator_builder, orchestrator_executor, plain_preview)
    from logosai import experience
    from logosai.gaps import chain, sync_growth
    store = ResidentStore(default_root(args.name))
    by = args.by or os.environ.get("USER", "")
    try:
        if args.action == "add":
            if not args.value or not args.every:
                print('usage: logosai resident add "goal text" --every 1h', file=sys.stderr)
                return 2
            g = store.add_goal(args.value, _seconds(args.every), by=by)
            print(f"added {g.id}: every {g.every_seconds}s — {g.text}")
        elif args.action == "goals":
            goals = store.goals()
            if not goals:
                print(f"No goals in {store.root}")
            for g in goals:
                last = "-" if g.last_ok is None else ("ok" if g.last_ok else "failed")
                print(f"{g.status:8} {g.id}  every {g.every_seconds}s  runs {g.runs}  last {last}"
                      f"  failures in a row {g.consecutive_failures}  — {g.text}"
                      + (f"  (proposed: {g.reason})" if g.status == "proposed" else ""))
        elif args.action in ("approve", "pause", "resume", "remove"):
            if not args.value:
                print("a goal id is required", file=sys.stderr)
                return 2
            if args.action == "approve":
                store.approve_goal(args.value, by=by)
            elif args.action == "pause":
                store.pause_goal(args.value)
            elif args.action == "resume":
                store.resume_goal(args.value, by=by)
            else:
                store.remove_goal(args.value)
            print(f"{args.action}: {args.value}")
        elif args.action == "growth":
            requests = store.growth()
            if not requests:
                print(f"No growth requests in {store.root}")
            for r in requests:
                print(f"{r.status:9} {r.id}  goal {r.goal_id}  — {r.goal}\n"
                      f"          why: {r.reason}"
                      + (f"\n          graph: {r.graph_state}" if r.graph_state else "")
                      + (f"\n          agent: {r.agent_id}  {r.outcome}" if r.agent_id or r.outcome else ""))
        elif args.action in ("growth-approve", "growth-reject"):
            if not args.value:
                print("a growth request id is required", file=sys.stderr)
                return 2
            if args.action == "growth-reject":
                store.reject_growth(args.value, by=by, reason=args.reason or "")
                asyncio.run(sync_growth(store, args.name))
                print(f"rejected: {args.value}")
                return 0
            print(f"building an agent for request {args.value} through {args.url} …", file=sys.stderr)
            r = asyncio.run(grow(store, args.value, by=by, name=args.name,
                                 builder=orchestrator_builder(args.url, email=args.email),
                                 executor=orchestrator_executor(args.url, email=args.email)))
            print(f"{r.status}: {r.agent_id or '-'}  {r.outcome}")
            return 0 if r.status == "built" and r.retry_ok else 1
        elif args.action == "growth-retract":
            if not args.value or not (args.reason or "").strip():
                print("a growth request id and --reason are required", file=sys.stderr)
                return 2
            r = store.retract_growth(args.value, by=by, reason=args.reason)
            asyncio.run(sync_growth(store, args.name))
            print(f"taken back: {r.id}  {r.outcome}")
            return 0
        elif args.action in ("growth-sync", "growth-chain"):
            if not experience.enabled():
                print("no ontology address (LOGOSAI_EXPERIENCE_URL)", file=sys.stderr)
                return 2
            if args.action == "growth-sync":
                done = asyncio.run(sync_growth(store, args.name))
                print(f"sent {done['sent']}, failed {done['failed']}"
                      + (f" — {experience.stats()['last_error']}" if done["failed"] else ""))
                return 1 if done["failed"] else 0
            if not args.value:
                print("a growth request id is required", file=sys.stderr)
                return 2
            try:
                c = asyncio.run(chain(experience.ExperienceGraph(), f"{args.name}:{args.value}"))
            except experience.ExperienceError as e:
                print(f"gap not readable: {e}", file=sys.stderr)
                return 1
            gap, built = c["gap"], c["built_agent"]
            print(f"gap {args.name}:{args.value}  {gap.get('status')}  — {gap.get('request_kind')}")
            print(f"  failed runs: {len(c['evidence'])}  answered by: {', '.join(c['evidence_agents']) or '-'}")
            if built:
                print(f"  built agent: {built.get('agent_id')}  approved by {built.get('built_by')} "
                      f"at {built.get('built_at')}")
            if c["verified_by"]:
                print(f"  passing run: {c['verified_by']}  answered by: {', '.join(c['verified_agents']) or '-'}")
                print(f"  the built agent answered it: {'yes' if c['built_agent_ran'] else 'no'}")
            return 0
        elif args.action == "journal":
            for e in store.journal(last=args.last):
                when = datetime.fromtimestamp(e.get("ts", 0)).strftime("%m-%d %H:%M")
                mark = "ok    " if e.get("ok") else "FAILED"
                print(f"{when} {e.get('event', 'run'):12} {mark} {e.get('goal_id', '')}  "
                      f"{plain_preview(e.get('reason') or e.get('answer'))}")
        elif args.action == "run":
            resident = Resident(args.name, orchestrator_executor(args.url, email=args.email), store=store)
            if args.once:
                entries = asyncio.run(resident.tick())
                for e in entries:
                    print(f"{'ok' if e['ok'] else 'FAILED'} {e['goal_id']}  {plain_preview(e['reason'] or e['answer'])}")
                print(f"{len(entries)} goal(s) run")
                return 0 if all(e["ok"] for e in entries) else 1
            print(f"resident '{args.name}' → {args.url}  (goals in {store.root}; Ctrl-C to stop)", file=sys.stderr)
            try:
                asyncio.run(resident.run_forever(poll_seconds=args.poll, heartbeat=args.heartbeat or None))
            except KeyboardInterrupt:
                pass
        return 0
    except (ResidentRejected, ValueError) as e:
        print(f"Error: {e}", file=sys.stderr)
        return 1


def cmd_kb(args):
    """logosai kb — a knowledge base agents can search (served by an ontology server)."""
    from logosai import knowledge
    kb = knowledge.KnowledgeBase(args.namespace, url=args.url, graph=not args.no_graph)
    try:
        if args.action == "status":
            s = asyncio.run(kb.status())
            print(f"{s['namespace']}  passages {s['chunks']}  nodes {s['nodes']}  relations {s['edges']}  ({kb.url})")
            return 0
        if args.action == "add":
            if not args.target:
                print("usage: logosai kb add <file or folder> --namespace NAME", file=sys.stderr)
                return 1
            rows = asyncio.run(kb.add_path(args.target))
            for r in rows:
                print(f"  {r['source']}: " + (f"skipped ({r['skipped']})" if "skipped" in r else f"{r['chunks']} passages"))
            added = [r for r in rows if "skipped" not in r]
            print(f"added {len(added)} of {len(rows)} file(s) to '{args.namespace}' — passages only, no graph")
            return 0 if added else 1
        if args.action == "search":
            if not args.target:
                print('usage: logosai kb search "question" --namespace NAME', file=sys.stderr)
                return 1
            found = asyncio.run(kb.search(args.target, top_k=args.top_k))
            if not found:
                print("no passages found", file=sys.stderr)
                return 1
            for i, p in enumerate(found, 1):
                via = f"  via {', '.join(p.matched_via)}" if p.matched_via else ""
                print(f"[{i}] {p.score:.3f}  {p.source} · {p.section}{via}\n    {p.text[:300]}")
            return 0
    except (knowledge.KnowledgeError, OSError) as e:
        print(f"kb: {e}", file=sys.stderr)
        return 1
    return 1


def main():
    parser = argparse.ArgumentParser(
        prog="logosai",
        description="LogosAI — Personal AI agent framework",
    )
    sub = parser.add_subparsers(dest="command")

    # init
    p_init = sub.add_parser("init", help="Initialize personal environment")
    p_init.add_argument("--force", action="store_true", help="Reinitialize")

    # serve
    p_serve = sub.add_parser("serve", help="Start agent server")
    p_serve.add_argument("--port", type=int, default=9000)

    # status
    sub.add_parser("status", help="Show status")

    # demo
    p_demo = sub.add_parser("demo", help="Watch four agents work together, no API key needed")
    p_demo.add_argument("--live", action="store_true", help="Let your model plan and answer (needs an API key, about 4 model calls)")

    # agents
    p_agents = sub.add_parser("agents", help="List registered agents")
    p_agents.add_argument("--port", type=int, default=9000)

    # mcp
    p_mcp = sub.add_parser(
        "mcp", help="Expose an ACP server as an MCP stdio server",
        description="Expose an ACP server (Logos ACP or logosai serve) to MCP clients over stdio.\n"
                    "  claude mcp add logosai -- logosai mcp --acp http://localhost:8888\n"
                    "  codex  mcp add logosai -- logosai mcp --acp http://localhost:8888\n"
                    "The auth token is read only from the LOGOSAI_ACP_TOKEN environment variable.",
        formatter_class=argparse.RawDescriptionHelpFormatter)
    p_mcp.add_argument("--acp", default=os.environ.get("LOGOSAI_ACP_URL", "http://localhost:9000"),
                       help="ACP server URL (default: $LOGOSAI_ACP_URL or http://localhost:9000)")
    p_mcp.add_argument("--mode", choices=["router", "direct"], default="router",
                       help="router: two tools, logosai_agents+logosai_ask (default) / direct: one tool per agent")
    p_mcp.add_argument("--agents", default="", help="Comma-separated agent ids to allow. Empty allows all")
    p_mcp.add_argument("--timeout", type=float, default=300.0, help="Agent execution timeout (seconds)")

    # playbook
    p_pb = sub.add_parser(
        "playbook", help="Review procedure notes proposed by agents",
        description="Agents can propose a procedure that worked; it reaches no prompt until you approve it here.\n"
                    "  logosai playbook list\n"
                    "  logosai playbook show fx-fallback --agent currency_agent\n"
                    "  logosai playbook approve fx-fallback --agent currency_agent",
        formatter_class=argparse.RawDescriptionHelpFormatter)
    p_pb.add_argument("action", choices=["list", "show", "approve", "disable"])
    p_pb.add_argument("name", nargs="?", help="playbook name")
    p_pb.add_argument("--agent", help="agent id")
    p_pb.add_argument("--by", help="approver name (default: $USER)")

    # runs
    p_runs = sub.add_parser(
        "runs", help="Checkpointed tool-loop runs: list, approve or reject a waiting tool",
        description="A tool marked requires_approval stops its run until a person decides here.\n"
                    "  logosai runs list\n"
                    "  logosai runs show order-4812\n"
                    "  logosai runs approve order-4812 --by kim\n"
                    "  logosai runs reject order-4812 --by kim --reason 'wrong recipient'\n"
                    "  logosai runs sync      send waiting runs to the ontology (LOGOSAI_EXPERIENCE_URL)",
        formatter_class=argparse.RawDescriptionHelpFormatter)
    p_runs.add_argument("action", choices=["list", "show", "approve", "reject", "purge", "sync"])
    p_runs.add_argument("run_id", nargs="?", help="run id")
    p_runs.add_argument("--by", help="name of the person deciding (default: $USER)")
    p_runs.add_argument("--reason", help="why it was rejected")

    # registry
    p_reg = sub.add_parser(
        "registry", help="Ask the platform registry (ontology) which agents exist",
        description="Reads the registry the agent servers keep in the ontology (LOGOSAI_REGISTRY_URL).\n"
                    "  logosai registry agents --capability math\n"
                    "  logosai registry agents --all --json",
        formatter_class=argparse.RawDescriptionHelpFormatter)
    p_reg.add_argument("action", choices=["agents"])
    p_reg.add_argument("--capability", help="only agents that declare this capability")
    p_reg.add_argument("--all", action="store_true", help="every agent, whatever its state (default: what a planner may pick)")
    p_reg.add_argument("--scope", action="append", help="a scope this deployment turned on (repeatable)")
    p_reg.add_argument("--json", action="store_true")

    # kb
    p_kb = sub.add_parser("kb", help="A knowledge base agents can search (needs an ontology server)")
    p_kb.add_argument("action", choices=["add", "search", "status"])
    p_kb.add_argument("target", nargs="?", help="file or folder (add) / question (search)")
    p_kb.add_argument("--namespace", required=True, help="knowledge base name")
    p_kb.add_argument("--url", default=None, help="ontology server (default: LOGOSAI_KB_URL or http://localhost:9274)")
    p_kb.add_argument("--no-graph", action="store_true", help="search passages only, without the graph")
    p_kb.add_argument("--top-k", type=int, default=5)

    # resident
    p_res = sub.add_parser(
        "resident", help="A long-lived agent with standing goals and a journal",
        description="One agent that stays: it holds your goals, runs each when due through an orchestrator,\n"
                    "and journals every run. It proposes goals; only you add or approve them.\n"
                    '  logosai resident add "Summarize today\'s USD/KRW rate" --every 1d\n'
                    "  logosai resident goals\n"
                    "  logosai resident run --once        # run what is due now\n"
                    "  logosai resident run               # keep running\n"
                    "  logosai resident journal\n"
                    "  logosai resident growth            # agents it asked for after repeated wrong answers\n"
                    "  logosai resident growth-approve <id> --email you@example.com   # build, then re-run the goal\n"
                    "  logosai resident growth-sync       # write the requests to the ontology as gaps\n"
                    "  logosai resident growth-chain <id> # gap → failed runs → built agent → passing run\n"
                    "  logosai resident growth-retract <id> --reason … # take back 'the goal passed' (the run was wrong)",
        formatter_class=argparse.RawDescriptionHelpFormatter)
    p_res.add_argument("action", choices=["add", "goals", "approve", "pause", "resume", "remove", "journal", "run",
                                          "growth", "growth-approve", "growth-reject", "growth-sync",
                                          "growth-chain", "growth-retract"])
    p_res.add_argument("value", nargs="?", help="goal text (add), goal id, or growth request id")
    p_res.add_argument("--every", help="interval: 30m, 2h, 1d or seconds (minimum 60s)")
    p_res.add_argument("--name", default="default", help="resident name (state directory)")
    p_res.add_argument("--by", help="your name (default: $USER)")
    p_res.add_argument("--reason", help="why (growth-reject, growth-retract)")
    p_res.add_argument("--url", default=os.environ.get("LOGOSAI_ORCHESTRATOR_URL", "http://localhost:8090"),
                       help="orchestrator URL (default: $LOGOSAI_ORCHESTRATOR_URL or http://localhost:8090)")
    p_res.add_argument("--email", default=os.environ.get("LOGOSAI_RESIDENT_EMAIL", ""),
                       help="user the runs belong to; for growth-approve, the admin who approves "
                            "(default: $LOGOSAI_RESIDENT_EMAIL)")
    p_res.add_argument("--once", action="store_true", help="run what is due and exit")
    p_res.add_argument("--poll", type=float, default=30.0, help="seconds between checks")
    p_res.add_argument("--heartbeat", default="", help="file rewritten with the pid every cycle (for a supervisor)")
    p_res.add_argument("--last", type=int, default=20, help="journal entries to show")

    args = parser.parse_args()

    if args.command == "init":
        cmd_init(args)
    elif args.command == "serve":
        cmd_serve(args)
    elif args.command == "status":
        cmd_status(args)
    elif args.command == "demo":
        sys.exit(cmd_demo(args))
    elif args.command == "agents":
        cmd_agents(args)
    elif args.command == "mcp":
        cmd_mcp(args)
    elif args.command == "playbook":
        sys.exit(cmd_playbook(args))
    elif args.command == "resident":
        sys.exit(cmd_resident(args))
    elif args.command == "runs":
        sys.exit(cmd_runs(args))
    elif args.command == "registry":
        sys.exit(cmd_registry(args))
    elif args.command == "kb":
        sys.exit(cmd_kb(args))
    else:
        parser.print_help()


if __name__ == "__main__":
    main()
