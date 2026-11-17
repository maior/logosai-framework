"""LogosAI CLI — Personal AI agent framework.

Usage:
    logosai init                  Initialize ~/.logosai/ with config and database
    logosai serve [--port 9000]   Start agent server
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
    "version": "0.12.0",
    "llm": {
        "provider": "google",
        "model": "gemini-2.5-flash-lite",
    },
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

    with open(CONFIG_PATH, "w") as f:
        json.dump(DEFAULT_CONFIG, f, indent=2)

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
  1. Set your API key:
     export GOOGLE_API_KEY=your-key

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
    print(f"LogosAI Personal v0.12.0")
    print(f"  Config: {CONFIG_PATH} {'(exists)' if os.path.exists(CONFIG_PATH) else '(not initialized)'}")
    print(f"  Database: {DB_PATH} {'(exists)' if os.path.exists(DB_PATH) else '(not initialized)'}")

    if os.path.exists(CONFIG_PATH):
        with open(CONFIG_PATH) as f:
            config = json.load(f)
        print(f"  Mode: {config.get('mode', 'unknown')}")
        print(f"  LLM: {config.get('llm', {}).get('provider', '?')}/{config.get('llm', {}).get('model', '?')}")

    # Check API keys
    for key_name in ["GOOGLE_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY"]:
        val = os.environ.get(key_name, "")
        status = f"***{val[-4:]}" if val else "(not set)"
        print(f"  {key_name}: {status}")

    if os.path.exists(DB_PATH):
        size = os.path.getsize(DB_PATH)
        print(f"  DB size: {size / 1024:.1f} KB")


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


def _seconds(text: str) -> int:
    """'90', '30m', '2h', '1d' -> seconds."""
    text = (text or "").strip().lower()
    unit = {"s": 1, "m": 60, "h": 3600, "d": 86400}.get(text[-1:], None)
    return int(float(text[:-1]) * unit) if unit else int(text)


def cmd_resident(args):
    """A long-lived agent: standing goals, a schedule, a journal. Goals are yours to add and approve."""
    from logosai.resident import (Resident, ResidentRejected, ResidentStore, default_root, grow,
                                  orchestrator_builder, orchestrator_executor)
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
                      + (f"\n          agent: {r.agent_id}  {r.outcome}" if r.agent_id or r.outcome else ""))
        elif args.action in ("growth-approve", "growth-reject"):
            if not args.value:
                print("a growth request id is required", file=sys.stderr)
                return 2
            if args.action == "growth-reject":
                store.reject_growth(args.value, by=by)
                print(f"rejected: {args.value}")
                return 0
            print(f"building an agent for request {args.value} through {args.url} …", file=sys.stderr)
            r = asyncio.run(grow(store, args.value, by=by, name=args.name,
                                 builder=orchestrator_builder(args.url, email=args.email),
                                 executor=orchestrator_executor(args.url, email=args.email)))
            print(f"{r.status}: {r.agent_id or '-'}  {r.outcome}")
            return 0 if r.status == "built" and r.retry_ok else 1
        elif args.action == "journal":
            for e in store.journal(last=args.last):
                when = datetime.fromtimestamp(e.get("ts", 0)).strftime("%m-%d %H:%M")
                mark = "ok    " if e.get("ok") else "FAILED"
                print(f"{when} {e.get('event', 'run'):12} {mark} {e.get('goal_id', '')}  "
                      f"{(e.get('reason') or e.get('answer') or '')[:120]}".replace("\n", " "))
        elif args.action == "run":
            resident = Resident(args.name, orchestrator_executor(args.url, email=args.email), store=store)
            if args.once:
                entries = asyncio.run(resident.tick())
                for e in entries:
                    print(f"{'ok' if e['ok'] else 'FAILED'} {e['goal_id']}  {(e['reason'] or e['answer'])[:160]}"
                          .replace("\n", " "))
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
                    "  logosai resident growth-approve <id> --email you@example.com   # build, then re-run the goal",
        formatter_class=argparse.RawDescriptionHelpFormatter)
    p_res.add_argument("action", choices=["add", "goals", "approve", "pause", "resume", "remove", "journal", "run",
                                          "growth", "growth-approve", "growth-reject"])
    p_res.add_argument("value", nargs="?", help="goal text (add), goal id, or growth request id")
    p_res.add_argument("--every", help="interval: 30m, 2h, 1d or seconds (minimum 60s)")
    p_res.add_argument("--name", default="default", help="resident name (state directory)")
    p_res.add_argument("--by", help="your name (default: $USER)")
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
    elif args.command == "agents":
        cmd_agents(args)
    elif args.command == "mcp":
        cmd_mcp(args)
    elif args.command == "playbook":
        sys.exit(cmd_playbook(args))
    elif args.command == "resident":
        sys.exit(cmd_resident(args))
    else:
        parser.print_help()


if __name__ == "__main__":
    main()
