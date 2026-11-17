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
import time
import uuid
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional

from .agent_outcome import failure_reason

MIN_INTERVAL = 60                 # seconds; a resident is not a polling loop
MAX_GOALS = 50
MAX_TEXT = 2000
ANSWER_IN_JOURNAL = 2000          # characters of the answer kept per entry
GOAL_STATUSES = ("proposed", "active", "paused")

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


def judge(result: Any) -> str:
    """Why this run failed, or "" if it produced an answer. Stricter than ``failure_reason`` alone:
    a result whose own evaluation did not pass, or that carries no answer, is not a completed run."""
    reason = failure_reason(result)
    if reason:
        return reason
    content = getattr(result, "content", result)
    if isinstance(content, dict):
        evaluation = content.get("evaluation")
        if isinstance(evaluation, dict) and evaluation.get("passed") is False:
            return f"evaluation did not pass: {evaluation.get('reason') or 'no reason given'}"[:500]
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
        return entries

    async def _run(self, goal: Goal) -> Dict[str, Any]:
        started = self._clock()
        try:
            result = await self.executor(goal.text)
            reason = judge(result)
            answer = _answer_of(result)
        except asyncio.CancelledError:
            raise
        except Exception as e:                      # an executor that raised is a failed run, not a dead resident
            reason, answer = f"{type(e).__name__}: {e}", ""
        ok = not reason
        failures = 0 if ok else goal.consecutive_failures + 1
        paused = not ok and failures >= self.pause_after_failures
        self.store._update(goal.id, runs=goal.runs + 1, last_ok=ok, last_run=started,
                           consecutive_failures=failures, next_due=started + goal.every_seconds,
                           status="paused" if paused else goal.status)
        entry = {"event": "run", "ts": started, "resident": self.name, "goal_id": goal.id, "goal": goal.text,
                 "ok": ok, "reason": reason, "answer": answer[:ANSWER_IN_JOURNAL],
                 "seconds": round(self._clock() - started, 3)}
        self.store.append_journal(entry)
        await self._tell(entry)
        if paused:
            note = {"event": "goal_paused", "ts": self._clock(), "resident": self.name, "goal_id": goal.id,
                    "goal": goal.text, "ok": False,
                    "reason": f"failed {failures} times in a row; last: {reason}"}
            self.store.append_journal(note)
            await self._tell(note)
        return entry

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

    async def run_forever(self, poll_seconds: float = 30.0, stop: Optional[asyncio.Event] = None) -> None:
        stop = stop or asyncio.Event()
        while not stop.is_set():
            await self.tick()
            try:
                await asyncio.wait_for(stop.wait(), timeout=poll_seconds)
            except asyncio.TimeoutError:
                pass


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
    if isinstance(evaluation, dict) and isinstance(evaluation.get("passed"), bool) and not evaluation.get("skipped"):
        out["evaluation"] = {"passed": evaluation["passed"], "reason": str(evaluation.get("reason") or "")}
    return out


def orchestrator_executor(base_url: str = "http://localhost:8090", email: str = "",
                          timeout: float = 300.0) -> Executor:
    """An executor that sends each goal to a Logos orchestrator (``/api/v1/chat/stream``) — planning,
    agent selection and evaluation happen there. ``email`` identifies the user the runs belong to."""
    async def run(goal_text: str) -> Dict[str, Any]:
        import aiohttp
        payload = {"query": goal_text}
        if email:
            payload["email"] = email
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=timeout)) as session:
            async with session.post(base_url.rstrip("/") + "/api/v1/chat/stream", json=payload) as resp:
                text = await resp.text()
                if resp.status != 200:
                    raise RuntimeError(f"orchestrator returned HTTP {resp.status}: {text[:200]}")
        return parse_orchestrator_stream(text)
    return run
