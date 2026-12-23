"""Resident — one long-lived agent that holds goals, runs them on a schedule and keeps a journal.

The pieces that do the work already exist: an orchestrator plans, agents run, generators add
capabilities, an observability service records. What was missing is something that stays —
that knows which goals it has, when each is due and what happened last time. That is all this
module is. Each run is handed to an ``executor`` (any ``async (goal_text) -> result``); the
resident never plans or calls a model itself.

Rules for unattended runs:

  goals      A person adds them (``ResidentStore.add_goal(by=...)``, the CLI). The resident can
             only *propose* one; a proposed goal does not run until a person approves it.
  outcomes   A run counts as done only if the result is not a failure and carries an answer.
             Failure is decided by ``logosai.agent_outcome.failure_reason`` plus two things that
             module does not see: an executor exception, and an evaluation that did not pass.
  bounds     One tick runs at most ``max_runs_per_tick`` goals. A goal that fails
             ``pause_after_failures`` times in a row is paused until a person resumes it.
  record     Every run is appended to ``journal.jsonl``. Nothing is rewritten.

State lives in one directory (default ``~/.logosai/resident/<name>``): ``goals.json`` and
``journal.jsonl``. ``notify`` is optional and outward-facing (a chat channel, mail); it is never
called unless the caller passes one, and its failures do not stop a tick.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional

from .agent_outcome import failure_reason
from .gaps import evidence_brief, sync_growth

MIN_INTERVAL = 60                 # seconds; a resident is not a polling loop
MAX_GOALS = 50
MAX_TEXT = 2000
ANSWER_IN_JOURNAL = 2000          # characters of the answer kept per entry
GOAL_STATUSES = ("proposed", "active", "paused")
GROWTH_STATUSES = ("proposed", "approved", "built", "failed", "rejected")
EVALUATION_FAILED = "evaluation did not pass"    # prefix of the reason for an answer that was judged wrong

Executor = Callable[[str], Awaitable[Any]]
Notify = Callable[[Dict[str, Any]], Awaitable[None]]


class ResidentRejected(ValueError):
    """The request breaks a rule of the resident. The message says which."""


@dataclass
class Goal:
    id: str
    text: str
    every_seconds: int
    status: str = "active"
    next_due: float = 0.0
    added_by: str = ""
    reason: str = ""                  # why the resident proposed it (empty for goals a person added)
    runs: int = 0
    consecutive_failures: int = 0
    last_ok: Optional[bool] = None
    last_run: float = 0.0


@dataclass
class GrowthRequest:
    """A request for a new agent, raised when a goal kept getting answers that failed evaluation."""
    id: str
    goal_id: str
    goal: str
    reason: str
    evidence: List[Dict[str, Any]]    # the failed runs: {"ts", "reason", "answer", "agents"}
    status: str = "proposed"
    decided_by: str = ""
    agent_id: str = ""
    outcome: str = ""
    retry_ok: Optional[bool] = None   # None until the goal has been run again after a build
    built_ts: Optional[float] = None
    retry_ts: Optional[float] = None
    retry_agents: List[str] = field(default_factory=list)   # who answered the run after the build
    graph_state: str = ""             # how far the ontology has been told (logosai.gaps)
    set_aside: List[str] = field(default_factory=list)      # offered back as "already exists" after failing here
    retracted_by: str = ""            # who took back "the goal passed after the build" (retract_growth)

    def rejected_agents(self) -> List[str]:
        """The agents that took part in every failed run. A new agent is being asked for because their
        answers were wrong, so the builder must not hand one of them back as "already exists"
        (2026-11-18: it did — the first approved request returned the converter that had failed).
        Runs recorded without agents name nobody."""
        runs = [[str(a) for a in (e.get("agents") or [])] for e in self.evidence]
        if not runs or not all(runs):
            return []
        return [a for a in dict.fromkeys(runs[0]) if all(a in r for r in runs[1:])]

    def failed_here(self) -> List[str]:
        """Every agent that took part in at least one of the failed runs."""
        return list(dict.fromkeys(str(a) for e in self.evidence for a in (e.get("agents") or [])))


def default_root(name: str) -> Path:
    base = os.environ.get("LOGOSAI_RESIDENT_DIR")
    return Path(base) if base else Path.home() / ".logosai" / "resident" / name


class ResidentStore:
    """Goals and journal on disk. Everything a person does to a goal goes through here."""

    def __init__(self, root: os.PathLike, clock: Callable[[], float] = time.time):
        self.root, self._clock = Path(root), clock

    # ── goals ────────────────────────────────────────────────────────────────

    def goals(self) -> List[Goal]:
        path = self.root / "goals.json"
        if not path.is_file():
            return []
        return [Goal(**g) for g in json.loads(path.read_text(encoding="utf-8"))]

    def goal(self, goal_id: str) -> Goal:
        for g in self.goals():
            if g.id == goal_id:
                return g
        raise ResidentRejected(f"no goal {goal_id!r}")

    def add_goal(self, text: str, every_seconds: int, by: str) -> Goal:
        if not (by or "").strip():
            raise ResidentRejected("a goal needs the name of the person adding it")
        return self._new_goal(text, every_seconds, status="active", added_by=by.strip())

    def propose_goal(self, text: str, every_seconds: int, reason: str) -> Goal:
        if not (reason or "").strip():
            raise ResidentRejected("a proposed goal needs a reason")
        return self._new_goal(text, every_seconds, status="proposed", reason=reason.strip())

    def approve_goal(self, goal_id: str, by: str) -> Goal:
        if not (by or "").strip():
            raise ResidentRejected("approval needs the approver's name")
        return self._update(goal_id, status="active", added_by=by.strip(), next_due=self._clock())

    def pause_goal(self, goal_id: str) -> Goal:
        return self._update(goal_id, status="paused")

    def resume_goal(self, goal_id: str, by: str) -> Goal:
        if not (by or "").strip():
            raise ResidentRejected("resuming needs a name")
        return self._update(goal_id, status="active", consecutive_failures=0, next_due=self._clock())

    def remove_goal(self, goal_id: str) -> None:
        self.goal(goal_id)
        self._save([g for g in self.goals() if g.id != goal_id])

    def _new_goal(self, text: str, every_seconds: int, **fields) -> Goal:
        text = (text or "").strip()
        if not text or len(text) > MAX_TEXT:
            raise ResidentRejected(f"goal text must be 1–{MAX_TEXT} characters")
        if not isinstance(every_seconds, int) or isinstance(every_seconds, bool) or every_seconds < MIN_INTERVAL:
            raise ResidentRejected(f"interval must be at least {MIN_INTERVAL} seconds")
        goals = self.goals()
        if len(goals) >= MAX_GOALS:
            raise ResidentRejected(f"at most {MAX_GOALS} goals")
        goal = Goal(id=uuid.uuid4().hex[:8], text=text, every_seconds=every_seconds,
                    next_due=self._clock(), **fields)
        self._save(goals + [goal])
        return goal

    def _update(self, goal_id: str, **changes) -> Goal:
        goals = self.goals()
        for g in goals:
            if g.id == goal_id:
                for key, value in changes.items():
                    setattr(g, key, value)
                self._save(goals)
                return g
        raise ResidentRejected(f"no goal {goal_id!r}")

    def _save(self, goals: List[Goal]) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        tmp = self.root / "goals.json.tmp"
        tmp.write_text(json.dumps([asdict(g) for g in goals], ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(self.root / "goals.json")

    # ── growth requests ──────────────────────────────────────────────────────

    def growth(self) -> List[GrowthRequest]:
        path = self.root / "growth.json"
        if not path.is_file():
            return []
        return [GrowthRequest(**r) for r in json.loads(path.read_text(encoding="utf-8"))]

    def growth_request(self, request_id: str) -> GrowthRequest:
        for r in self.growth():
            if r.id == request_id:
                return r
        raise ResidentRejected(f"no growth request {request_id!r}")

    def propose_growth(self, goal: Goal, evidence: List[Dict[str, Any]]) -> GrowthRequest:
        """Record that ``goal`` needs an agent that does not exist. Stored as ``proposed``; nothing is
        built from it. A goal has one open request at a time — asking again returns that one."""
        evidence = [e for e in (evidence or []) if str(e.get("reason") or "").strip()]
        if not evidence:
            raise ResidentRejected("a growth request needs the failed runs it is based on")
        requests = self.growth()
        for r in requests:
            if r.goal_id == goal.id and r.status in ("proposed", "approved"):
                return r
        request = GrowthRequest(
            id=uuid.uuid4().hex[:8], goal_id=goal.id, goal=goal.text,
            reason=f"{len(evidence)} answers in a row failed evaluation; last: {evidence[-1]['reason']}"[:500],
            evidence=[{"ts": e.get("ts"), "reason": str(e["reason"])[:500],
                       "answer": str(e.get("answer") or "")[:500],
                       "agents": [str(a) for a in (e.get("agents") or [])][:20]} for e in evidence])
        self._save_growth(requests + [request])
        return request

    def approve_growth(self, request_id: str, by: str) -> GrowthRequest:
        return self._decide_growth(request_id, by, "approved")

    def reject_growth(self, request_id: str, by: str, reason: str = "") -> GrowthRequest:
        request = self._decide_growth(request_id, by, "rejected")
        return self._update_growth(request.id, outcome=reason.strip()[:500]) if reason.strip() else request

    def retract_growth(self, request_id: str, by: str, reason: str) -> GrowthRequest:
        """A person takes back "the goal passed after the build": the run that passed was wrong.

        The request stays built (the agent exists), the retry is recorded as failed, and the goal is
        paused. 2026-12-14: a made-up value passed evaluation and closed a gap; nothing could undo it."""
        by, reason = (by or "").strip(), (reason or "").strip()
        if not by or not reason:
            raise ResidentRejected("taking back a closure needs a name and a reason")
        current = self.growth_request(request_id)
        if current.status != "built" or current.retry_ok is not True:
            raise ResidentRejected(f"growth request {request_id} is not closed on a passed run")
        request = self._update_growth(request_id, retry_ok=False, retracted_by=by,
                                      outcome=f"taken back by {by}: {reason}"[:500])
        if any(g.id == request.goal_id for g in self.goals()):
            self.pause_goal(request.goal_id)
        self.append_journal({"ts": self._clock(), "event": "growth_retracted", "ok": False, "by": by,
                             "goal_id": request.goal_id, "request_id": request.id, "reason": reason[:500]})
        return request

    def _decide_growth(self, request_id: str, by: str, status: str) -> GrowthRequest:
        if not (by or "").strip():
            raise ResidentRejected("a decision on a growth request needs a name")
        current = self.growth_request(request_id).status
        if current != "proposed":
            raise ResidentRejected(f"growth request {request_id} is {current}, not proposed")
        return self._update_growth(request_id, status=status, decided_by=by.strip())

    def _update_growth(self, request_id: str, **changes) -> GrowthRequest:
        requests = self.growth()
        for r in requests:
            if r.id == request_id:
                for key, value in changes.items():
                    setattr(r, key, value)
                self._save_growth(requests)
                return r
        raise ResidentRejected(f"no growth request {request_id!r}")

    def _save_growth(self, requests: List[GrowthRequest]) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        tmp = self.root / "growth.json.tmp"
        tmp.write_text(json.dumps([asdict(r) for r in requests], ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(self.root / "growth.json")

    # ── journal ──────────────────────────────────────────────────────────────

    def append_journal(self, entry: Dict[str, Any]) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        with (self.root / "journal.jsonl").open("a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False, default=str) + "\n")

    def journal(self, last: int = 20) -> List[Dict[str, Any]]:
        path = self.root / "journal.jsonl"
        if not path.is_file():
            return []
        lines = path.read_text(encoding="utf-8").splitlines()
        return [json.loads(line) for line in lines[-last:] if line.strip()]


def _answer_of(result: Any) -> str:
    content = getattr(result, "content", result)
    if isinstance(content, dict):
        for key in ("answer", "result", "content"):
            value = content.get(key)
            if isinstance(value, dict):
                value = value.get("answer") or value.get("content")
            if isinstance(value, str) and value.strip():
                return value.strip()
        return ""
    return content.strip() if isinstance(content, str) else ""


_TAG = re.compile(r"</?[A-Za-z!][^<>]*>")
_LINK = re.compile(r"\[([^\]]+)\]\([^)]*\)")
_HEADING = re.compile(r"(?:^|(?<=\s))#{1,6}\s+")


def plain_preview(text: Any, limit: int = 240) -> str:
    """An answer as one readable line for a terminal: markup tags, link targets, heading marks and
    bold marks removed, whitespace collapsed, cut to ``limit`` with an ellipsis. The journal keeps the
    answer as it came — an agent that answers with an HTML card otherwise shows its styles, not its number."""
    s = _TAG.sub(" ", str(text or ""))
    s = _LINK.sub(r"\1", s)
    s = _HEADING.sub("", s).replace("**", "").replace("`", "")
    s = " ".join(s.split())
    return s if len(s) <= limit else s[: limit - 1] + "…"


def _agents_of(result: Any) -> List[str]:
    """The agents the executor says took part, in order, without repeats. Unknown is an empty list."""
    content = getattr(result, "content", result)
    agents = content.get("agents") if isinstance(content, dict) else None
    return list(dict.fromkeys(str(a) for a in agents if a))[:20] if isinstance(agents, list) else []


def judge(result: Any) -> str:
    """Why this run failed, or "" if it produced an answer. Stricter than ``failure_reason`` alone:
    a result whose own evaluation did not pass, or that carries no answer, is not a completed run."""
    reason = failure_reason(result)
    if reason:
        return reason
    content = getattr(result, "content", result)
    if isinstance(content, dict):
        if content.get("fallback"):
            return f"orchestrator fallback answer, the plan did not run: {content['fallback']}"[:500]
        evaluation = content.get("evaluation")
        if isinstance(evaluation, dict) and evaluation.get("passed") is False:
            return f"{EVALUATION_FAILED}: {evaluation.get('reason') or 'no reason given'}"[:500]
    if not _answer_of(result):
        return "the run returned no answer"
    return ""


class Resident:
    def __init__(self, name: str, executor: Executor, store: Optional[ResidentStore] = None,
                 notify: Optional[Notify] = None, clock: Callable[[], float] = time.time,
                 max_runs_per_tick: int = 3, pause_after_failures: int = 3):
        self.name, self.executor, self.notify, self._clock = name, executor, notify, clock
        self.store = store or ResidentStore(default_root(name), clock=clock)
        self.max_runs_per_tick, self.pause_after_failures = max_runs_per_tick, pause_after_failures

    def propose_goal(self, text: str, every_seconds: int, reason: str) -> Goal:
        """Suggest a standing goal. It is stored as ``proposed`` and does not run until a person approves it."""
        return self.store.propose_goal(text, every_seconds, reason)

    async def tick(self) -> List[Dict[str, Any]]:
        """Run the goals that are due — oldest first, at most ``max_runs_per_tick`` — and journal each."""
        now = self._clock()
        due = sorted((g for g in self.store.goals() if g.status == "active" and g.next_due <= now),
                     key=lambda g: g.next_due)[: self.max_runs_per_tick]
        entries = []
        for goal in due:
            entries.append(await self._run(goal))
        if entries:
            await _flush()
        return entries

    async def _run(self, goal: Goal) -> Dict[str, Any]:
        started = self._clock()
        wall = time.time()
        span = _open_span(self.name, goal)          # the executor runs inside it, so its work joins this trace
        reason, answer, agents = "cancelled", "", []
        try:
            try:
                result = await self.executor(goal.text)
                reason = judge(result)
                answer = _answer_of(result)
                agents = _agents_of(result)
            except asyncio.CancelledError:
                raise
            except Exception as e:                  # an executor that raised is a failed run, not a dead resident
                reason, answer = f"{type(e).__name__}: {e}", ""
        finally:                                    # closed on every path — an open span is a trace with no root
            _close_span(span, ok=not reason, text=reason or answer)
        ok = not reason
        await _report_run(span, self.name, goal, ok, reason, (time.time() - wall) * 1000)
        failures = 0 if ok else goal.consecutive_failures + 1
        paused = not ok and failures >= self.pause_after_failures
        self.store._update(goal.id, runs=goal.runs + 1, last_ok=ok, last_run=started,
                           consecutive_failures=failures, next_due=started + goal.every_seconds,
                           status="paused" if paused else goal.status)
        entry = {"event": "run", "ts": started, "resident": self.name, "goal_id": goal.id, "goal": goal.text,
                 "ok": ok, "reason": reason, "answer": answer[:ANSWER_IN_JOURNAL],
                 "agents": agents, "seconds": round(self._clock() - started, 3)}
        self.store.append_journal(entry)
        await self._tell(entry)
        if paused:
            note = {"event": "goal_paused", "ts": self._clock(), "resident": self.name, "goal_id": goal.id,
                    "goal": goal.text, "ok": False,
                    "reason": f"failed {failures} times in a row; last: {reason}"}
            self.store.append_journal(note)
            await self._tell(note)
            await _report_event("resident.goal_paused", self.name,
                                {"goal_id": goal.id, "goal": goal.text, "failures": failures, "reason": reason})
            await self._ask_for_growth(goal, failures)
        return entry

    async def _ask_for_growth(self, goal: Goal, failures: int) -> None:
        """If every run of the streak produced an answer that failed evaluation, record a growth request.
        A streak with an outage in it is not evidence that an agent is missing."""
        runs = [e for e in self.store.journal(last=500)
                if e.get("event") == "run" and e.get("goal_id") == goal.id][-failures:]
        if len(runs) < failures or not all(str(e.get("reason") or "").startswith(EVALUATION_FAILED) for e in runs):
            return
        before = {r.id for r in self.store.growth()}
        request = self.store.propose_growth(goal, runs)
        if request.id in before:
            return
        note = {"event": "growth_proposed", "ts": self._clock(), "resident": self.name, "goal_id": goal.id,
                "goal": goal.text, "ok": False, "request_id": request.id, "reason": request.reason}
        self.store.append_journal(note)
        await self._tell(note)
        await _report_event("resident.growth_proposed", self.name,
                            {"goal_id": goal.id, "goal": goal.text, "request_id": request.id,
                             "reason": request.reason})
        await _tell_graph(self.store, self.name)

    async def _tell(self, entry: Dict[str, Any]) -> None:
        if self.notify is None:
            return
        try:
            await self.notify(entry)
        except asyncio.CancelledError:
            raise
        except Exception as e:                      # the channel being down must not stop the work or hide it
            self.store.append_journal({"event": "notify_failed", "ts": self._clock(), "resident": self.name,
                                       "goal_id": entry.get("goal_id"), "reason": f"{type(e).__name__}: {e}"})
            await _report_event("resident.notify_failed", self.name,
                                {"goal_id": entry.get("goal_id"), "reason": f"{type(e).__name__}: {e}"})

    async def run_forever(self, poll_seconds: float = 30.0, stop: Optional[asyncio.Event] = None,
                          heartbeat: Optional[os.PathLike] = None) -> None:
        """Tick until stopped. With ``heartbeat``, each cycle rewrites that file with this process's pid —
        a supervisor reads "pid alive and file fresh" as running, so a resident whose loop has stopped
        turning is told apart from one that is merely idle."""
        stop = stop or asyncio.Event()
        while not stop.is_set():
            if heartbeat is not None:
                try:
                    Path(heartbeat).parent.mkdir(parents=True, exist_ok=True)
                    Path(heartbeat).write_text(f"{os.getpid()}\n", encoding="utf-8")
                except OSError:
                    pass                            # being unobservable must not stop the work
            await self.tick()
            try:
                await asyncio.wait_for(stop.wait(), timeout=poll_seconds)
            except asyncio.TimeoutError:
                pass


# ── observability ─────────────────────────────────────────────────────────────
# One span per run (the root of that run's trace), one execution row keyed by the span, and an
# event only where something changed state. All of it goes through pulse_client, which sends
# nothing unless this machine opted in — and none of it may fail or delay a run.

def _agent_id(name: str) -> str:
    return f"resident:{name}"


def _open_span(name: str, goal: Goal):
    try:
        from .utils.trace_span import TraceSpan
        return TraceSpan.start(name="resident.run", agent_id=_agent_id(name), input_text=goal.text,
                               stage="ingress", execution_root=True,      # a stage Pulse's journey view knows
                               metadata={"kind": "resident_run", "resident": name, "goal_id": goal.id,
                                         "every_seconds": goal.every_seconds})
    except Exception:
        return None


def _close_span(span, ok: bool, text: str) -> None:
    if span is None:
        return
    try:
        span.end(success=ok, output=text or "")
    except Exception:
        pass


async def _report_run(span, name: str, goal: Goal, ok: bool, reason: str, duration_ms: float) -> None:
    if span is None:
        return
    try:
        from .utils.pulse_client import send_execution
        await send_execution(agent_id=_agent_id(name), agent_name=name, query=goal.text, success=ok,
                             duration_ms=duration_ms, error_message=reason or "", execution_id=span.id,
                             metadata={"trace_id": span.trace_id, "kind": "resident_run",
                                       "resident": name, "goal_id": goal.id})
    except Exception:
        pass


async def _report_event(event_type: str, name: str, payload: Dict[str, Any]) -> None:
    try:
        from .utils.pulse_client import send_event
        await send_event(event_type, source="resident", agent_id=_agent_id(name), severity="warning",
                         payload={"resident": name, **payload})
    except Exception:
        pass


async def _flush() -> None:
    try:
        from .utils.pulse_client import flush
        await flush()
    except Exception:
        pass


# ── growth ────────────────────────────────────────────────────────────────────

async def _tell_graph(store: "ResidentStore", name: str) -> None:
    """Write the growth requests to the ontology as gaps, if one is configured. Never raises."""
    try:
        await sync_growth(store, name)
    except asyncio.CancelledError:
        raise
    except Exception:
        pass


Builder = Callable[[str, str, List[str]], Awaitable[Dict[str, Any]]]


async def grow(store: ResidentStore, request_id: str, by: str, builder: Builder,
               executor: Executor, name: str = "") -> GrowthRequest:
    """A person approves a growth request: build the agent, run the goal once more, journal both.

    ``builder(goal_text, reason, rejected_agents)`` returns ``{"ok", "agent_id", "error"}``; the third
    argument names the agents whose answers failed, so they are not offered back. The goal is resumed only
    if the run after the build passes; otherwise it stays paused and the request says why."""
    request = store.approve_growth(request_id, by)
    base = {"ts": store._clock(), "resident": name, "goal_id": request.goal_id, "goal": request.goal,
            "request_id": request.id, "by": request.decided_by}
    rejected = request.rejected_agents()
    # every agent that answered a failed run of this goal, in this request or an earlier one
    failed_here = {a for q in store.growth() if q.goal_id == request.goal_id for a in q.failed_here()}
    for _ in range(len(failed_here) + 1):
        try:
            # the builder gets the failed answers themselves, not only their count
            built = await builder(request.goal, f"{request.reason}\n{evidence_brief(request)}".strip(),
                                  list(rejected))
            if not isinstance(built, dict):
                built = {"ok": False, "error": "the builder returned nothing usable"}
        except asyncio.CancelledError:
            raise
        except Exception as e:
            built = {"ok": False, "error": f"{type(e).__name__}: {e}"}
        # "It already exists" naming an agent that answered one of the failed runs is not an answer:
        # that agent was tried on this goal and the run failed. Set it aside and ask once more. An agent
        # that never ran this goal is left alone — nothing here shows it cannot do it.
        offered = str(built.get("reused") or "")
        if built.get("ok") or not offered or offered in rejected or offered not in failed_here:
            break
        rejected.append(offered)
        request = store._update_growth(request.id, set_aside=[*request.set_aside, offered])
        store.append_journal({**base, "event": "growth_set_aside", "agent_id": offered,
                              "reason": "offered as already existing, but it took part in a failed run"})
    agent_id = str(built.get("agent_id") or "")
    if not built.get("ok") or not agent_id:
        error = str(built.get("error") or "no agent was built")[:500]
        request = store._update_growth(request.id, status="failed", outcome=error)
        store.append_journal({**base, "event": "growth_failed", "ok": False, "reason": error})
        await _report_event("resident.growth_failed", name, {"request_id": request.id, "reason": error})
        await _tell_graph(store, name)
        return store.growth_request(request.id)
    built_ts, agents = store._clock(), []
    try:
        result = await executor(request.goal)
        reason, answer, agents = judge(result), _answer_of(result), _agents_of(result)
    except asyncio.CancelledError:
        raise
    except Exception as e:
        reason, answer = f"{type(e).__name__}: {e}", ""
    ok = not reason
    request = store._update_growth(
        request.id, status="built", agent_id=agent_id, retry_ok=ok,
        built_ts=built_ts, retry_ts=store._clock(), retry_agents=agents,
        outcome="the goal passed after the build" if ok else f"the goal still fails: {reason}"[:500])
    store.append_journal({**base, "event": "growth_result", "ok": ok, "agent_id": agent_id,
                          "before": request.reason, "after": (reason or answer)[:ANSWER_IN_JOURNAL],
                          "reason": reason})
    await _report_event("resident.growth_result", name,
                        {"request_id": request.id, "agent_id": agent_id, "ok": ok, "reason": reason})
    if ok and any(g.id == request.goal_id for g in store.goals()):
        store.resume_goal(request.goal_id, by=request.decided_by)
    await _tell_graph(store, name)
    await _flush()
    return store.growth_request(request.id)


def growth_outcome(data: Any) -> Dict[str, Any]:
    """What the orchestrator's reply to a growth request means. Only a newly created agent counts as
    built — if an equivalent agent already exists, a new one would not change the answer."""
    if not isinstance(data, dict):
        return {"ok": False, "agent_id": "", "promoted": False, "error": "unreadable reply", "reused": ""}
    agent_id = str(data.get("agent_id") or "")
    ok = bool(data.get("created")) and bool(agent_id)
    error = ""
    if not ok:
        error = (f"an equivalent agent already exists: {data['reused']}" if data.get("reused")
                 else str(data.get("error") or "no agent was created"))
    return {"ok": ok, "agent_id": agent_id, "promoted": bool(data.get("promoted")), "error": error,
            "reused": "" if ok else str(data.get("reused") or "")}


def orchestrator_builder(base_url: str = "http://localhost:8090", email: str = "",
                         timeout: float = 900.0) -> Builder:
    """A builder that asks a Logos orchestrator to create the agent (``/api/v1/growth/agents``).
    The orchestrator checks that ``email`` may do this; the resident's own identity may not."""
    async def build(goal_text: str, reason: str, rejected_agents: Optional[List[str]] = None) -> Dict[str, Any]:
        import aiohttp
        headers = {"X-User-Email": email} if email else {}
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=timeout)) as session:
            async with session.post(base_url.rstrip("/") + "/api/v1/growth/agents",
                                    json={"query": goal_text, "reason": reason,
                                          "rejected_agents": list(rejected_agents or [])},
                                    headers=headers) as resp:
                text = await resp.text()
                if resp.status != 200:
                    return {"ok": False, "error": f"orchestrator returned HTTP {resp.status}: {text[:200]}"}
        try:
            return growth_outcome(json.loads(text))
        except ValueError:
            return growth_outcome(None)
    return build


# ── executors ─────────────────────────────────────────────────────────────────

def parse_orchestrator_stream(text: str) -> Dict[str, Any]:
    """Read an orchestrator SSE transcript into ``{"answer", "evaluation", "agents"}``.

    The answer and the orchestrator's own evaluation come from the ``final_result`` event; a
    separate ``result_evaluation`` event is used when the final event carries none. A transcript
    without ``final_result`` yields an empty answer, which ``judge`` reports as a failed run.
    """
    event, final, evaluation, agents = "", None, None, []
    for line in text.splitlines():
        if line.startswith("event:"):
            event = line[6:].strip()
        elif line.startswith("data:") and event in ("final_result", "result_evaluation", "agent_start"):
            try:
                data = json.loads(line[5:])
            except ValueError:
                continue
            if event == "final_result":
                final = data
            elif event == "result_evaluation":
                evaluation = data
            elif isinstance(data, dict) and data.get("agent_id"):
                agents.append(data["agent_id"])
    out: Dict[str, Any] = {"answer": "", "agents": agents}
    if isinstance(final, dict):
        body = final.get("data") if isinstance(final.get("data"), dict) else final
        result = body.get("result")
        if isinstance(result, dict):
            if result.get("error"):
                out["error"] = str(result["error"])
            result = result.get("answer") or result.get("content") or ""
        out["answer"] = result if isinstance(result, str) else ""
        if body.get("error"):
            out["error"] = str(body["error"])
        meta = body.get("metadata") if isinstance(body.get("metadata"), dict) else {}
        if isinstance(meta.get("result_evaluation"), dict):
            evaluation = meta["result_evaluation"]
        if meta.get("fallback") is True:        # the plan never ran: a plain model answered instead of the agents
            out["fallback"] = str(meta.get("reason") or "no reason given")
    if isinstance(evaluation, dict) and isinstance(evaluation.get("passed"), bool) and not evaluation.get("skipped"):
        out["evaluation"] = {"passed": evaluation["passed"], "reason": str(evaluation.get("reason") or "")}
    return out


def orchestrator_request(goal_text: str, email: str = "") -> Dict[str, Any]:
    """The request body for one goal. Inside a run it names the run's trace, so the orchestrator's
    planning and agent spans hang under the resident's span instead of starting a trace of their own."""
    body: Dict[str, Any] = {"query": goal_text}
    if email:
        body["email"] = email
    try:
        from .utils.trace_span import get_current_span_id, get_current_trace_id
        trace_id, span_id = get_current_trace_id(), get_current_span_id()
        if trace_id and span_id:
            body["context"] = {"trace": {"trace_id": trace_id, "parent_id": span_id}}
    except Exception:
        pass
    return body


def orchestrator_executor(base_url: str = "http://localhost:8090", email: str = "",
                          timeout: float = 300.0) -> Executor:
    """An executor that sends each goal to a Logos orchestrator (``/api/v1/chat/stream``) — planning,
    agent selection and evaluation happen there. ``email`` identifies the user the runs belong to."""
    async def run(goal_text: str) -> Dict[str, Any]:
        import aiohttp
        payload = orchestrator_request(goal_text, email)
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=timeout)) as session:
            async with session.post(base_url.rstrip("/") + "/api/v1/chat/stream", json=payload) as resp:
                text = await resp.text()
                if resp.status != 200:
                    raise RuntimeError(f"orchestrator returned HTTP {resp.status}: {text[:200]}")
        return parse_orchestrator_stream(text)
    return run
