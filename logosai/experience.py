"""Runs and people's decisions, written to the ontology through declared actions.

The ontology server is not used as a plain store here. It checks classes, relation ends and allowed
values, applies a bundle of edits only when all of it is valid, and logs who applied it. So this
module declares a model once (classes, relations, actions, functions) and then writes only through
those actions:

    record_run        one bundle per finished or waiting tool-loop run   (actor: the agent)
    record_decision   an approval, a rejection, an expiry                (actor: the person)
    recompute         derived counts, stored by declared functions       (actor: functions)

The gap actions (open_gap ... dismiss_gap) are declared here and used by ``logosai.gaps``, which
writes a resident's growth requests as gaps.

Off unless ``LOGOSAI_EXPERIENCE_URL`` names an ontology server. The local checkpoint file is the
original: a run that could not be sent stays there and goes out on the next try. Sending never
fails a run; what could not be sent is counted (``stats()``).

What goes in: the request cut to 200 characters, the agent id, tool names in order, counts, status,
times. Tool arguments and tool results do not go in.

Namespaces cannot be linked to each other on the server, so an agent here is a reference node that
carries the same id the registry (``logos_system``) uses.
"""
import asyncio
import logging
import os
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from .checkpoints import CheckpointStore, Run

__all__ = ["ACTIONS", "CLASSES", "FUNCTIONS", "MODEL_VERSION", "PREDICATES", "ExperienceError",
           "ExperienceGraph", "decision_bundles", "enabled", "export_runs", "period_of", "reset_stats",
           "run_bundle", "stats"]

logger = logging.getLogger(__name__)

MODEL_VERSION = "2"
API_PREFIX = "/api/v1/ontology"
REQUEST_LIMIT = 200
SENT_STATUSES = ("pending", "approved", "rejected", "expired", "done", "failed")

_S, _I, _N, _D = {"type": "string"}, {"type": "integer"}, {"type": "number"}, {"type": "datetime"}

CLASSES: Dict[str, Dict[str, Any]] = {
    "AgentRef": {"description": "An agent, by the id the registry (logos_system) uses",
                 # built_*: where a built agent came from — the gap, the approver, the request
                 "properties": {"agent_id": _S, "registry": _S, "built_for": _S, "built_by": _S,
                                "built_at": _D, "builder": _S, "request_id": _S}},
    "Tool": {"description": "A tool a run called", "properties": {}},
    "Period": {"description": "An ISO week; runs and gaps are counted per period", "properties": {}},
    "Playbook": {"description": "A procedure note; only approved ones reach a prompt",
                 "properties": {"status": {"type": "string", "enum": ["proposed", "approved", "disabled"]},
                                "location": _S, "agent_id": _S}},
    "Run": {"description": "One tool-loop run of an agent",
            "properties": {
                "request": _S, "agent_id": _S,
                "status": {"type": "string", "enum": list(SENT_STATUSES), "required": True},
                # 'done' is not 'passed': the loop ending with an answer says nothing about the answer
                "outcome": {"type": "string", "enum": ["passed", "failed", "unknown"], "required": True},
                "tools": {"type": "list"}, "tool_calls": _I, "tool_errors": _I, "iterations": _I,
                "started_at": _D, "updated_at": _D}},
    "Decision": {"description": "What a person (or the expiry clock) decided about a waiting tool",
                 "properties": {
                     "target": {"type": "string", "enum": ["tool_call", "interrupted_tool"], "required": True},
                     "verdict": {"type": "string", "enum": ["approved", "rejected", "expired"], "required": True},
                     "by": _S, "reason": _S, "tool": _S, "requested_at": _D, "decided_at": _D}},
    "Gap": {"description": "A kind of request the agents could not do, with the failed runs as evidence",
            "properties": {"request_kind": _S,
                           "status": {"type": "string", "enum": ["open", "building", "closed", "dismissed"],
                                      "required": True},
                           "opened_at": _D, "closed_at": _D, "reason": _S}},
}

PREDICATES: Dict[str, Dict[str, str]] = {
    "ranBy": {"domain": "Run", "range": "AgentRef", "description": "the agent that ran it"},
    "called": {"domain": "Run", "range": "Tool", "description": "a tool the run called"},
    "inPeriod": {"domain": "Run", "range": "Period", "description": "the week the run started in"},
    "followed": {"domain": "Run", "range": "Playbook", "description": "a procedure the run was given"},
    "about": {"domain": "Decision", "range": "Run", "description": "the run a decision was made on"},
    "evidencedBy": {"domain": "Gap", "range": "Run", "description": "a failed run that shows the gap"},
    "verifiedBy": {"domain": "Gap", "range": "Run", "description": "the run that passed after the gap was filled"},
    "closes": {"domain": "AgentRef", "range": "Gap", "description": "the agent built for this gap"},
}

_RUN_ID = {"run_id": {"type": "string", "required": True}}
_GAP = {"gap": {"type": "string", "required": True}}
_BY = {"by": {"type": "string", "required": True}}

ACTIONS: Dict[str, Dict[str, Any]] = {
    "record_run": {"description": "Write one run and its links. Sending the same run again overwrites it",
                   "affects": ["Run", "AgentRef", "Tool", "Period", "Playbook"], "params": _RUN_ID},
    "record_decision": {"description": "Write what was decided about a waiting tool, in the decider's name",
                        "affects": ["Decision"], "params": {**_RUN_ID, **_BY}},
    "open_gap": {"description": "Open a gap. Needs at least one failed run as evidence",
                 "affects": ["Gap"], "params": {**_GAP, "evidence": {"type": "list", "required": True}}},
    "add_evidence": {"description": "Add a failed run to an open gap", "affects": ["Gap"],
                     "params": {**_GAP, **_RUN_ID}},
    "register_built_agent": {"description": "Record the agent built for a gap. A person approved the build",
                             "affects": ["AgentRef", "Gap"],
                             "params": {**_GAP, **_BY, "agent_id": {"type": "string", "required": True}}},
    "close_gap": {"description": "Close a gap: the request that failed now passes", "affects": ["Gap"],
                  "params": {**_GAP, **_RUN_ID}},
    "dismiss_gap": {"description": "A person sets a gap aside, with a reason", "affects": ["Gap"],
                    "params": {**_GAP, **_BY, "reason": {"type": "string", "required": True}}},
    "reopen_gap": {"description": "A person takes back a closure: the run that closed the gap was wrong",
                   "affects": ["Gap"],
                   "params": {**_GAP, **_BY, "reason": {"type": "string", "required": True}}},
    "recompute": {"description": "Store the values of the declared functions",
                  "affects": ["Period", "AgentRef", "Tool", "Gap", "Playbook"], "params": {}},
}


def _fn(description: str, input_type: str, prop: str, kind: str) -> Dict[str, Any]:
    return {"description": description, "input_type": input_type, "output": {"property": prop, "type": kind}}


FUNCTIONS: Dict[str, Dict[str, Any]] = {
    # computed by recompute()
    "period_runs": _fn("runs that started in the period", "Period", "runs", "integer"),
    "period_completed": _fn("of those, runs that ended with an answer", "Period", "completed", "integer"),
    "agent_runs": _fn("runs of the agent (the sample size of the rate)", "AgentRef", "runs", "integer"),
    "agent_completion_rate": _fn("share of the agent's runs that ended with an answer — not correctness",
                                 "AgentRef", "completion_rate", "number"),
    "tool_uses": _fn("runs that called the tool", "Tool", "uses", "integer"),
    "period_gaps_opened": _fn("gaps opened in the period", "Period", "gaps_opened", "integer"),
    "period_gaps_closed": _fn("gaps closed in the period", "Period", "gaps_closed", "integer"),
    "gap_evidence_count": _fn("failed runs attached to the gap", "Gap", "evidence_count", "integer"),
    # declared for the stages that produce their inputs
    "agent_pass_rate": _fn("share of judged runs that passed", "AgentRef", "pass_rate", "number"),
    "period_approval_wait_hours": _fn("median hours from request to decision", "Period",
                                      "approval_wait_hours", "number"),
    "gap_age_days": _fn("days since the gap was opened", "Gap", "age_days", "number"),
    "playbook_runs": _fn("runs that followed the playbook", "Playbook", "runs", "integer"),
    "playbook_judged": _fn("of those, runs whose answer somebody judged", "Playbook", "judged", "integer"),
    "playbook_pass_rate": _fn("share of the judged runs that passed", "Playbook", "pass_rate", "number"),
}


class ExperienceError(Exception):
    """The ontology refused the bundle or could not be reached."""


# ── switches and counters ───────────────────────────────────────────────────────────────────────

def url() -> str:
    return (os.environ.get("LOGOSAI_EXPERIENCE_URL") or "").strip()


def enabled() -> bool:
    return bool(url())


def namespace() -> str:
    return (os.environ.get("LOGOSAI_EXPERIENCE_NS") or "").strip() or "logos_experience"


_STATS = {"sent": 0, "failed": 0, "last_error": ""}


def stats() -> Dict[str, Any]:
    """Records sent and records that could not be sent in this process, with the last reason."""
    return dict(_STATS)


def reset_stats() -> None:
    _STATS.update(sent=0, failed=0, last_error="")


# ── bundles (pure) ──────────────────────────────────────────────────────────────────────────────

def _iso(ts: float) -> str:
    return datetime.fromtimestamp(float(ts or 0), tz=timezone.utc).replace(tzinfo=None).isoformat(timespec="seconds")


def period_of(ts: float) -> str:
    """The ISO week a time falls in, as ``2026-W50``."""
    year, week, _ = datetime.fromtimestamp(float(ts or 0), tz=timezone.utc).isocalendar()
    return f"{year}-W{week:02d}"


def _week_of(iso: Any) -> str:
    """The week of a stored time; "" when there is none (an open gap has no closing time)."""
    try:
        return period_of(datetime.fromisoformat(str(iso)).replace(tzinfo=timezone.utc).timestamp())
    except ValueError:
        return ""


def _upsert(kind: str, name: str, **attrs) -> Dict[str, Any]:
    return {"op": "upsert", "type": kind, "name": name, "attrs": attrs}


def _link(source: str, predicate: str, target: str) -> Dict[str, Any]:
    return {"op": "link", "source": source, "predicate": predicate, "target": target}


def playbook_name(agent_id: str, name: str) -> str:
    """A playbook belongs to one agent; two agents may use the same name."""
    return f"{agent_id}:{name}"


def _tool_use(messages: List[Dict[str, Any]]) -> Tuple[List[str], int]:
    """Tool names in call order, and how many tool answers were errors. Names only."""
    names = [c["name"] for m in messages for c in (m.get("tool_calls") or [])]
    errors = sum(1 for m in messages if m.get("role") == "tool"
                 and str(m.get("content") or "").startswith(("[Tool error", "[Tool returned invalid")))
    return names, errors


def run_bundle(run: Run) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    """(params, edits) of ``record_run`` for one run. Nodes first, then the links between them."""
    tools, errors = _tool_use(run.messages)
    agent = run.agent_id or "unknown"
    period = period_of(run.created_at)
    judged = getattr(run, "outcome", "")
    outcome = ("failed" if run.status in ("failed", "rejected", "expired")
               else judged if judged in ("passed", "failed") else "unknown")
    edits = [_upsert("Run", run.run_id, request=(run.query or "")[:REQUEST_LIMIT], agent_id=agent,
                     status=run.status, outcome=outcome, tools=tools, tool_calls=len(tools),
                     tool_errors=errors, iterations=int(run.iteration or 0),
                     started_at=_iso(run.created_at), updated_at=_iso(run.updated_at)),
             _upsert("AgentRef", agent, agent_id=agent, registry="logos_system"),
             _upsert("Period", period)]
    edits += [_upsert("Tool", name) for name in dict.fromkeys(tools)]
    node = f"Run:{run.run_id}"
    edits += [_link(node, "ranBy", f"AgentRef:{agent}"), _link(node, "inPeriod", f"Period:{period}")]
    edits += [_link(node, "called", f"Tool:{name}") for name in dict.fromkeys(tools)]
    followed = getattr(run, "playbook", "")
    if followed:                                         # only an approved playbook is ever put in a prompt
        edits += [_upsert("Playbook", playbook_name(agent, followed), status="approved", agent_id=agent),
                  _link(node, "followed", f"Playbook:{playbook_name(agent, followed)}")]
    return {"run_id": run.run_id}, edits


def decision_bundles(run: Run) -> List[Tuple[str, Dict[str, Any], List[Dict[str, Any]]]]:
    """One (actor, params, edits) of ``record_decision`` per decision kept on the run."""
    out = []
    for d in run.decisions or []:
        by = (d.get("by") or "").strip()
        actor = f"person:{by}" if by else "system:expiry"
        name = f"{run.run_id}:{d.get('call_id')}"
        edits = [_upsert("Decision", name, target=d.get("target") or "tool_call", verdict=d.get("verdict"),
                         by=by, reason=d.get("reason") or "", tool=d.get("tool") or "",
                         requested_at=_iso(d.get("requested_at")), decided_at=_iso(d.get("decided_at"))),
                 _link(f"Decision:{name}", "about", f"Run:{run.run_id}")]
        out.append((actor, {"run_id": run.run_id, "by": by or actor}, edits))
    return out


# ── the server ──────────────────────────────────────────────────────────────────────────────────

def default_transport(base_url: str, timeout: float):
    """One HTTP request per call with aiohttp. Returns ``(status, parsed body)``."""
    base = base_url.rstrip("/") + API_PREFIX

    async def send(method: str, path: str, params: Optional[dict] = None, json: Optional[dict] = None):
        import aiohttp
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=timeout)) as session:
            async with session.request(method, base + path, params=params, json=json) as resp:
                try:
                    body = await resp.json(content_type=None)
                except ValueError:
                    body = {"detail": (await resp.text())[:200]}
                return resp.status, body
    return send


class ExperienceGraph:
    def __init__(self, base_url: Optional[str] = None, ns: Optional[str] = None, timeout: float = 10.0,
                 transport=None):
        self.url = base_url or url()
        if not self.url:
            raise ExperienceError("no ontology address (LOGOSAI_EXPERIENCE_URL)")
        self.ns = ns or namespace()
        self.timeout = timeout
        self._send = transport or default_transport(self.url, timeout)
        self._model_ready = False

    def _g(self, tail: str) -> str:
        return f"/graphs/{self.ns}{tail}"

    async def _call(self, method: str, path: str, params: Optional[dict] = None, json: Optional[dict] = None,
                    ok: Tuple[int, ...] = (200,)) -> Any:
        try:
            status, body = await asyncio.wait_for(self._send(method, path, params=params, json=json),
                                                  timeout=self.timeout)
        except asyncio.TimeoutError:
            raise ExperienceError(f"{method} {path} timed out after {self.timeout:g}s") from None
        except Exception as e:
            raise ExperienceError(f"{method} {path} failed: {e}") from e
        if status not in ok:
            detail = body.get("detail") if isinstance(body, dict) else body
            raise ExperienceError(f"{method} {path} returned {status}: {detail}")
        return body

    async def ensure_model(self) -> None:
        """Declare the model if the server does not have this version of it. Declaring twice is harmless."""
        if self._model_ready:
            return
        try:
            have = await self._call("GET", self._g("/model"))
        except ExperienceError:
            have = {}                                    # no namespace yet
        functions = (have or {}).get("functions") or {}
        current = (set(CLASSES) <= set((have or {}).get("classes") or {})
                   and set(ACTIONS) <= set((have or {}).get("actions") or {})
                   and all((functions.get(n) or {}).get("version") == MODEL_VERSION for n in FUNCTIONS))
        if not current:
            who = "logosai.experience"
            await self._call("POST", "/admin/projects", ok=(200, 400, 409), json={
                "name": self.ns, "description": "Runs, decisions and gaps of LogosAI agents", "domain": "agents"})
            for name, c in CLASSES.items():
                await self._call("PUT", self._g("/schema/type"), json={
                    "type": name, "description": c["description"], "parent": "",
                    "properties": c["properties"], "actor": who})
            for name, p in PREDICATES.items():
                await self._call("PUT", self._g("/schema/predicate"), json={"predicate": name, **p, "actor": who})
            for name, f in FUNCTIONS.items():
                await self._call("PUT", self._g("/schema/function"), json={
                    "name": name, **f, "version": MODEL_VERSION, "actor": who})
            for name, a in ACTIONS.items():
                await self._call("PUT", self._g("/schema/action"), json={"name": name, **a, "actor": who})
        self._model_ready = True

    async def apply(self, action: str, params: Dict[str, Any], edits: List[Dict[str, Any]], actor: str) -> Any:
        """Apply one action. The server checks the whole bundle first; a refusal changes nothing."""
        await self.ensure_model()
        return await self._call("POST", self._g(f"/actions/{action}/apply"),
                                json={"params": params, "edits": edits, "actor": actor, "dry_run": False})

    async def _names(self, kind: str) -> List[str]:
        """Every node id of a class. Read page by page: one call stops at the server's limit.
        ``/query`` and not ``/nodes``: the node list ignores a class filter and returns everything
        (the server's own check on function inputs caught that, 2026-12-13)."""
        ids: List[str] = []
        while True:
            page = await self._call("GET", self._g("/query"), params={"type": kind, "offset": len(ids), "limit": 200})
            items = page.get("items") or []
            ids += [i["node_id"] for i in items]
            if not items or len(ids) >= int(page.get("total") or 0):
                return [i for i in ids if i.startswith(kind + ":")]   # 다른 클래스가 섞여 오면 버린다

    async def _count(self, predicate: str, target: str, status: Optional[str] = None) -> int:
        params = {"type": "Run", "rel_predicate": predicate, "rel_target": target, "limit": 1}
        if status:
            params.update(prop_key="status", prop_value=status)
        return int((await self._call("GET", self._g("/query"), params=params)).get("total") or 0)

    async def nodes(self, kind: str) -> Dict[str, Dict[str, Any]]:
        """Every node of a class with its attributes, by name. Read page by page."""
        out: Dict[str, Dict[str, Any]] = {}
        seen = 0
        while True:
            page = (await self._call("GET", self._g("/data"), params={
                "types": kind, "attrs": "true", "limit": 500, "offset": seen})).get("nodes") or []
            seen += len(page)
            out.update({n["name"]: n.get("attrs") or {} for n in page if str(n.get("id", "")).startswith(kind + ":")})
            if not page:
                return out

    async def links(self, predicate: str) -> List[Tuple[str, str]]:
        """(source id, target id) of every edge with the predicate."""
        body = await self._call("GET", self._g("/edges"), params={"predicate": predicate})
        return [(e["source"], e["target"]) for e in body.get("edges") or []]

    async def recompute(self) -> int:
        """Count runs per period, agent and tool, and store the counts through the declared functions."""
        await self.ensure_model()
        edits: List[Dict[str, Any]] = []

        def derive(node_id: str, function: str, value) -> None:
            edits.append({"op": "derive", "node_id": node_id, "function": function, "value": value})

        for period in await self._names("Period"):
            derive(period, "period_runs", await self._count("inPeriod", period))
            derive(period, "period_completed", await self._count("inPeriod", period, "done"))
        for agent in await self._names("AgentRef"):
            runs = await self._count("ranBy", agent)
            derive(agent, "agent_runs", runs)
            if runs:                                     # no runs, no rate: 0 of 0 is not 0%
                derive(agent, "agent_completion_rate", round(await self._count("ranBy", agent, "done") / runs, 4))
        for tool in await self._names("Tool"):
            derive(tool, "tool_uses", await self._count("called", tool))
        playbooks = await self._names("Playbook")
        if playbooks:
            outcome = {f"Run:{name}": attrs.get("outcome") for name, attrs in (await self.nodes("Run")).items()}
            followed = await self.links("followed")
            for playbook in playbooks:
                results = [outcome.get(run) for run, target in followed if target == playbook]
                judged = [r for r in results if r in ("passed", "failed")]
                derive(playbook, "playbook_runs", len(results))
                derive(playbook, "playbook_judged", len(judged))
                if judged:                               # nobody judged, no rate
                    derive(playbook, "playbook_pass_rate", round(judged.count("passed") / len(judged), 4))
        gaps = await self.nodes("Gap")
        if gaps:
            evidence = [source for source, _ in await self.links("evidencedBy")]
            for name in gaps:
                derive(f"Gap:{name}", "gap_evidence_count", evidence.count(f"Gap:{name}"))
            for period in await self._names("Period"):   # only weeks that are in the graph can hold a count
                week = period.split(":", 1)[1]
                derive(period, "period_gaps_opened",
                       sum(1 for g in gaps.values() if _week_of(g.get("opened_at")) == week))
                # only a gap that is closed now: a closure that was taken back keeps its closed_at
                # (the server does not take an empty date), and must not be counted
                derive(period, "period_gaps_closed", sum(1 for g in gaps.values() if g.get("status") == "closed"
                                                         and _week_of(g.get("closed_at")) == week))
        if edits:
            await self.apply("recompute", {}, edits, actor="functions")
        return len(edits)


# ── sending what the checkpoint file holds ──────────────────────────────────────────────────────

async def export_runs(store: Optional[CheckpointStore] = None, graph: Optional[ExperienceGraph] = None) -> Dict[str, int]:
    """Send every run that changed since it was last sent. Never raises: a run that could not be
    sent stays where it is and is counted."""
    out = {"sent": 0, "failed": 0}
    if graph is None and not enabled():
        return out
    store = store or CheckpointStore()
    for run in store.unexported():
        try:
            graph = graph or ExperienceGraph()
            params, edits = run_bundle(run)
            await graph.apply("record_run", params, edits, actor=f"agent:{run.agent_id or 'unknown'}")
            for actor, d_params, d_edits in decision_bundles(run):
                await graph.apply("record_decision", d_params, d_edits, actor=actor)
            store.mark_exported(run.run_id, run.updated_at)
            out["sent"] += 1
            _STATS["sent"] += 1
        except Exception as e:                           # the run matters more than its record
            out["failed"] += 1
            _STATS["failed"] += 1
            _STATS["last_error"] = str(e)[:300]
            logger.warning("experience: run %s not sent (%s); it stays in %s", run.run_id, e, store.path)
    return out
