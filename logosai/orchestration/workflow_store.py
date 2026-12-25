"""Workflows on disk, so one can stop — for a person, for a failure, for a crash — and carry on.

Every agent's result is written as soon as it is there. ``ExecutionEngine.resume(workflow_id)`` in any
later process calls only the agents that have not finished.

An agent that was running when the process died is ``interrupted``: whether it took effect is unknown,
so ``resume`` refuses until it is told to run it again (``rerun_interrupted=True``).

Statuses: ``running`` · ``waiting`` (a person has to approve) · ``failed`` · ``stopped`` · ``done``.

Location: ``workflows.db`` beside the tool-loop checkpoints (``~/.logosai/checkpoints``;
``LOGOSAI_CHECKPOINTS_DIR`` moves it). The file holds questions and results, so only its owner can read
it. The ``context`` given to ``execute`` is not saved — it may carry tokens; give it to ``resume`` again.
"""
import json
import logging
import os
import socket
import sqlite3
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Set

from ..checkpoints import default_root, keep_seconds
from .models import AgentResult, AgentTask, ExecutionPlan, ExecutionStage

logger = logging.getLogger(__name__)

_RESPONSE = "__agent_response__"


@dataclass
class SavedWorkflow:
    workflow_id: str
    status: str
    plan: ExecutionPlan
    results: Dict[str, AgentResult] = field(default_factory=dict)     # "stage_1.agent" -> its result
    interrupted: List[str] = field(default_factory=list)              # agents that started and never finished
    updated_at: float = 0.0
    alive: bool = False                                               # a process is running it right now

    @property
    def waiting(self) -> Dict[str, str]:
        """run id -> agent id, like ``WorkflowResult.waiting``."""
        return {r.metadata["waiting"]: r.agent_id for r in self.results.values() if r.metadata.get("waiting")}


def _pack(data: Any) -> str:
    from ..agent_types import AgentResponse

    if isinstance(data, AgentResponse):
        data = {_RESPONSE: data.to_dict()}

    def lossy(value):
        logger.warning(f"[WorkflowStore] {type(value).__name__} is not JSON; saved as text")
        return str(value)
    return json.dumps(data, ensure_ascii=False, default=lossy)


def _unpack(text: str) -> Any:
    from ..agent_types import AgentResponse

    data = json.loads(text)
    if isinstance(data, dict) and set(data) == {_RESPONSE}:
        return AgentResponse.from_dict(data[_RESPONSE])
    return data


def _plan_to_json(plan: ExecutionPlan) -> str:
    if any(callable(s.when) for s in plan.stages):
        raise ValueError("a stage's `when` is a function, which cannot be saved; use one of the dict forms")
    return json.dumps(asdict(plan), ensure_ascii=False, default=str)


def _plan_from_json(text: str) -> ExecutionPlan:
    d = json.loads(text)
    d.pop("created_at", None)
    d["stages"] = [ExecutionStage(**{**s, "agents": [AgentTask(**a) for a in s["agents"]]}) for s in d["stages"]]
    return ExecutionPlan(**d)


def _alive(pid: int, host: str) -> bool:
    if host != socket.gethostname():
        return True                       # cannot look: assume it is
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    return True


class WorkflowStore:
    def __init__(self, root: Optional[Path] = None):
        self.root = Path(root) if root else default_root()
        self.path = self.root / "workflows.db"

    def _connect(self, create: bool = False) -> Optional[sqlite3.Connection]:
        if not self.path.exists():
            if not create:
                return None
            self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
            os.close(os.open(self.path, os.O_CREAT | os.O_WRONLY, 0o600))     # owner only, from the first byte
        conn = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("CREATE TABLE IF NOT EXISTS workflows (workflow_id TEXT PRIMARY KEY, status TEXT, plan TEXT,"
                     " pid INTEGER, host TEXT, updated_at REAL)")
        conn.execute("CREATE TABLE IF NOT EXISTS agents (workflow_id TEXT, key TEXT, agent_id TEXT, result TEXT,"
                     " data TEXT, PRIMARY KEY (workflow_id, key))")
        return conn

    # ── the engine's side ─────────────────────────────────────────────

    def begin(self, workflow_id: str, plan: ExecutionPlan, keep: Optional[Set[str]] = None) -> None:
        """Take a workflow for this process. ``keep``: resuming — results to keep; the others are dropped."""
        text, now = _plan_to_json(plan), time.time()
        conn = self._connect(create=True)
        try:
            conn.execute("BEGIN IMMEDIATE")               # two processes cannot both see it free
            row = conn.execute("SELECT * FROM workflows WHERE workflow_id = ?", (workflow_id,)).fetchone()
            if row and keep is None:
                raise ValueError(f"workflow {workflow_id!r} already exists; use resume()")
            if row and row["status"] == "running" and _alive(row["pid"], row["host"]):
                raise ValueError(f"workflow {workflow_id!r} is running in process {row['pid']} on {row['host']}. "
                                 f"If that is not so, call WorkflowStore().release({workflow_id!r})")
            conn.execute("INSERT OR REPLACE INTO workflows VALUES (?, 'running', ?, ?, ?, ?)",
                         (workflow_id, text, os.getpid(), socket.gethostname(), now))
            for r in conn.execute("SELECT key FROM agents WHERE workflow_id = ?", (workflow_id,)).fetchall():
                if r["key"] not in (keep or ()):
                    conn.execute("DELETE FROM agents WHERE workflow_id = ? AND key = ?", (workflow_id, r["key"]))
            old = "SELECT workflow_id FROM workflows WHERE status IN ('done', 'failed') AND updated_at < ?"
            conn.execute(f"DELETE FROM agents WHERE workflow_id IN ({old})", (now - keep_seconds(),))
            conn.execute("DELETE FROM workflows WHERE status IN ('done', 'failed') AND updated_at < ?",
                         (now - keep_seconds(),))
            conn.execute("COMMIT")
        finally:
            conn.close()                                  # closing without COMMIT rolls back

    def _write(self, sql: str, values: tuple) -> None:
        conn = self._connect(create=True)
        try:
            conn.execute(sql, values)
        finally:
            conn.close()

    def started(self, workflow_id: str, key: str, agent_id: str) -> None:
        self._write("INSERT OR REPLACE INTO agents VALUES (?, ?, ?, NULL, NULL)", (workflow_id, key, agent_id))

    def finished(self, workflow_id: str, key: str, result: AgentResult) -> None:
        kept = {k: getattr(result, k) for k in ("agent_id", "stage_id", "success", "error", "execution_time_ms",
                                                "retry_count", "metadata")}
        self._write("INSERT OR REPLACE INTO agents VALUES (?, ?, ?, ?, ?)",
                    (workflow_id, key, result.agent_id, json.dumps(kept, ensure_ascii=False, default=str),
                     _pack(result.data)))

    def end(self, workflow_id: str, status: str) -> None:
        self._write("UPDATE workflows SET status = ?, updated_at = ? WHERE workflow_id = ?",
                    (status, time.time(), workflow_id))

    # ── looking ───────────────────────────────────────────────────────

    def _read(self, where: str = "", values: tuple = ()) -> List[SavedWorkflow]:
        conn = self._connect()
        if conn is None:
            return []
        try:
            out = []
            for w in conn.execute(f"SELECT * FROM workflows {where} ORDER BY updated_at DESC", values).fetchall():
                saved = SavedWorkflow(w["workflow_id"], w["status"], _plan_from_json(w["plan"]),
                                      updated_at=w["updated_at"],
                                      alive=w["status"] == "running" and _alive(w["pid"], w["host"]))
                for a in conn.execute("SELECT * FROM agents WHERE workflow_id = ? ORDER BY rowid", (w["workflow_id"],)):
                    if a["result"] is None:
                        saved.interrupted.append(a["agent_id"])
                    else:
                        saved.results[a["key"]] = AgentResult(**json.loads(a["result"]), data=_unpack(a["data"]))
                out.append(saved)
            return out
        finally:
            conn.close()

    def load(self, workflow_id: str) -> Optional[SavedWorkflow]:
        return next(iter(self._read("WHERE workflow_id = ?", (workflow_id,))), None)

    def list(self, status: Optional[str] = None) -> List[SavedWorkflow]:
        return self._read("WHERE status = ?", (status,)) if status else self._read()

    def release(self, workflow_id: str) -> None:
        """Mark a workflow as not running, when the process that had it is known to be gone."""
        self.end(workflow_id, "stopped")
