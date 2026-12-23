"""A resident's growth requests, written to the ontology as gaps.

The request file (``growth.json``) stays the original. This module says the same thing in the graph,
through the gap actions ``logosai.experience`` declares, so the chain can be followed there:

    Gap ─evidencedBy→ Run (the answers that failed)  ─ranBy→ AgentRef (who gave them)
    AgentRef (built) ─closes→ Gap                      built_for / built_by / built_at on the agent
    Gap ─verifiedBy→ Run (the answer that passed)     ─ranBy→ AgentRef (who gave it)

A request stands for one gap state, and each state is reached by one action:

    proposed, approved, build failed   open        open_gap               actor: the resident
    built, goal still fails            building    register_built_agent   actor: the approver
    built, goal passes                 closed      close_gap              actor: the resident
    rejected                           dismissed   dismiss_gap            actor: the person
    built, the pass was taken back     reopened    reopen_gap             actor: the person
                                       (the gap reads "building" again; the retry run reads "failed")

``graph_state`` on the request remembers how far the graph has been told. ``sync_growth`` sends the
steps that are missing, in order, and never raises: a resident must not stop because the ontology did
not answer. What could not be sent is counted in ``experience.stats()`` and goes out on the next call.

Off unless ``LOGOSAI_EXPERIENCE_URL`` is set. What goes in: the goal cut to 200 characters, agent ids,
times, the approver's name, and the reason a person gave for a dismissal. Answers do not go in.
"""
import logging
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

from . import experience
from .experience import ExperienceError, ExperienceGraph, _iso, _link, _upsert, period_of

__all__ = ["BRIEF_LIMIT", "Step", "chain", "evidence_brief", "gap_name", "steps", "sync_growth", "target_state"]

logger = logging.getLogger(__name__)

BRIEF_LIMIT = 1500
_ORDER = {"open": ["open"], "building": ["open", "building"], "closed": ["open", "building", "closed"],
          "dismissed": ["open", "dismissed"],
          # a request whose pass was taken back sends no "closed" step of its own (steps() makes none),
          # so a closure the graph never heard of is simply not sent
          "reopened": ["open", "building", "closed", "reopened"]}


@dataclass(frozen=True)
class Step:
    state: str                    # the gap state this step belongs to
    action: str
    params: Dict[str, Any]
    edits: List[Dict[str, Any]]
    actor: str


def gap_name(resident: str, request: Any) -> str:
    return f"{resident}:{request.id}"


def target_state(request: Any) -> str:
    if request.status == "rejected":
        return "dismissed"
    if request.status == "built":
        if request.retry_ok is not True and getattr(request, "retracted_by", ""):
            return "reopened"
        return "closed" if request.retry_ok is True else "building"
    return "open"


def evidence_brief(request: Any, limit: int = BRIEF_LIMIT) -> str:
    """The failed runs in words, for whoever builds the agent: what was answered, why it failed, by whom."""
    lines = []
    for i, e in enumerate(request.evidence, 1):
        who = ", ".join(e.get("agents") or []) or "unknown agent"
        lines.append(f"failed run {i} ({who}): answered {str(e.get('answer') or '')[:200]!r} — "
                     f"{str(e.get('reason') or '')[:200]}")
    return "\n".join(lines)[:limit]


def _judged_run(resident: str, request: Any, ts: float, ok: bool, agents: List[str]) -> Step:
    """One resident run as a ``Run``: it ended with an answer, and the answer was judged."""
    name = f"resident:{resident}:{request.goal_id}:{int(float(ts) * 1000)}"
    who = [str(a) for a in agents or []] or [f"resident:{resident}"]
    period = period_of(ts)
    edits = [_upsert("Run", name, request=(request.goal or "")[:experience.REQUEST_LIMIT],
                     agent_id=f"resident:{resident}", status="done", outcome="passed" if ok else "failed",
                     started_at=_iso(ts), updated_at=_iso(ts)),
             _upsert("Period", period)]
    edits += [_upsert("AgentRef", a, agent_id=a, registry="logos_system") for a in who]
    edits += [_link(f"Run:{name}", "inPeriod", f"Period:{period}")]
    edits += [_link(f"Run:{name}", "ranBy", f"AgentRef:{a}") for a in who]
    return Step("", "record_run", {"run_id": name}, edits, f"agent:resident:{resident}")


def _run_id(step: Step) -> str:
    return step.params["run_id"]


def steps(request: Any, resident: str) -> List[Step]:
    """Every step from nothing to the state the request stands for, in the order they must be applied.
    Raises ``ExperienceError`` for a request the graph must not accept."""
    gap, node, me = gap_name(resident, request), f"Gap:{gap_name(resident, request)}", f"resident:{resident}"
    dated = [e for e in request.evidence if e.get("ts")]
    if not dated:
        raise ExperienceError(f"gap {gap}: no dated failed run to open it with")
    runs = [_judged_run(resident, request, e["ts"], False, e.get("agents") or []) for e in dated]
    out = [Step("open", r.action, r.params, r.edits, r.actor) for r in runs]
    out.append(Step("open", "open_gap", {"gap": gap, "evidence": [_run_id(r) for r in runs]},
                    [_upsert("Gap", gap, request_kind=(request.goal or "")[:experience.REQUEST_LIMIT],
                             status="open", opened_at=_iso(dated[-1]["ts"]), reason=(request.reason or "")[:500])]
                    + [_link(node, "evidencedBy", f"Run:{_run_id(r)}") for r in runs], me))
    state = target_state(request)
    by = (request.decided_by or "").strip()
    if state == "dismissed":
        if not by:
            raise ExperienceError(f"gap {gap}: a dismissal needs the name of the person")
        reason = (request.outcome or "").strip() or "no reason given"
        out.append(Step("dismissed", "dismiss_gap", {"gap": gap, "by": by, "reason": reason},
                        [_upsert("Gap", gap, status="dismissed", reason=reason[:500])], f"person:{by}"))
    if state in ("building", "closed", "reopened"):
        if not by or not request.agent_id:
            raise ExperienceError(f"gap {gap}: a built agent needs its id and the approver's name")
        agent = request.agent_id
        out.append(Step("building", "register_built_agent", {"gap": gap, "by": by, "agent_id": agent},
                        [_upsert("AgentRef", agent, agent_id=agent, registry="logos_system", built_for=gap,
                                 built_by=by, built_at=_iso(request.built_ts or request.retry_ts or dated[-1]["ts"]),
                                 builder="forge", request_id=request.id),
                         _upsert("Gap", gap, status="building"),
                         _link(f"AgentRef:{agent}", "closes", node)], f"person:{by}"))
    if state == "closed":
        if request.retry_ok is not True or not request.retry_ts:
            raise ExperienceError(f"gap {gap}: it closes only on a run that passed")
        retry = _judged_run(resident, request, request.retry_ts, True, request.retry_agents)
        out.append(Step("closed", retry.action, retry.params, retry.edits, retry.actor))
        out.append(Step("closed", "close_gap", {"gap": gap, "run_id": _run_id(retry)},
                        [_upsert("Gap", gap, status="closed", closed_at=_iso(request.retry_ts)),
                         _link(node, "verifiedBy", f"Run:{_run_id(retry)}")], me))
    if state == "reopened":
        who = request.retracted_by.strip()
        reason = (request.outcome or "").strip() or "no reason given"
        if request.retry_ts:                         # the run that closed it: the same run, now failed
            retry = _judged_run(resident, request, request.retry_ts, False, request.retry_agents)
            out.append(Step("reopened", retry.action, retry.params, retry.edits, retry.actor))
        out.append(Step("reopened", "reopen_gap", {"gap": gap, "by": who, "reason": reason},
                        [_upsert("Gap", gap, status="building", reason=reason[:500])], f"person:{who}"))
    return out


async def sync_growth(store: Any, resident: str, graph: Optional[ExperienceGraph] = None) -> Dict[str, int]:
    """Tell the graph what the request file says and it does not know yet. Never raises.
    ``sent`` counts requests brought up to date, ``failed`` requests that stopped on the way."""
    out = {"sent": 0, "failed": 0}
    if graph is None and not experience.enabled():
        return out
    for request in store.growth():
        want = _ORDER[target_state(request)]
        if request.graph_state == want[-1]:
            continue
        done = want.index(request.graph_state) + 1 if request.graph_state in want else 0
        try:
            graph = graph or ExperienceGraph()
            plan = steps(request, resident)
            for state in want[done:]:
                for step in (s for s in plan if s.state == state):
                    await graph.apply(step.action, step.params, step.edits, actor=step.actor)
                store._update_growth(request.id, graph_state=state)
            out["sent"] += 1
            experience._STATS["sent"] += 1
        except Exception as e:                       # the request file is the original; the graph catches up later
            out["failed"] += 1
            experience._STATS["failed"] += 1
            experience._STATS["last_error"] = str(e)[:300]
            logger.warning("gaps: request %s not written to the graph (%s); it stays in %s",
                           request.id, e, store.root)
    return out


def _name(node_id: str) -> str:
    return node_id.split(":", 1)[1]


async def chain(graph: ExperienceGraph, gap: str) -> Dict[str, Any]:
    """Read one gap back with what hangs on it: the failed runs and who gave them, the agent built for
    it, the run that passed and who gave that. ``built_agent_ran`` is None until a run has passed."""
    await graph.ensure_model()
    node = f"Gap:{gap}"
    found = await graph._call("GET", graph._g("/node"), params={"id": node})
    ran: Dict[str, List[str]] = {}
    for run, agent in await graph.links("ranBy"):
        ran.setdefault(run, []).append(_name(agent))
    evidence = [t for s, t in await graph.links("evidencedBy") if s == node]
    verified = [t for s, t in await graph.links("verifiedBy") if s == node]
    if (found.get("attrs") or {}).get("status") != "closed":
        verified = []                                # a closure that was taken back verifies nothing
    builders = [s for s, t in await graph.links("closes") if t == node]
    built = {}
    if builders:
        built = (await graph._call("GET", graph._g("/node"), params={"id": builders[0]})).get("attrs") or {}
    verified_agents = sorted({a for r in verified for a in ran.get(r, [])})
    return {"gap": found.get("attrs") or {}, "evidence": [_name(r) for r in evidence],
            "evidence_agents": sorted({a for r in evidence for a in ran.get(r, [])}),
            "built_agent": built, "verified_by": _name(verified[0]) if verified else "",
            "verified_agents": verified_agents,
            "built_agent_ran": (built.get("agent_id") in verified_agents) if verified and built else None}
