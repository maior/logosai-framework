"""Checkpoints for the tool loop: a run that can stop and carry on.

A run is one ``run_with_tools`` call that was given a ``run_id``. Its whole state is the message
history: on resume the loop finishes the calls of the last tool turn that have no answer yet, so a
tool that already answered cannot be called again.

Two things the history alone cannot say are stored beside it:

``in_flight``   the id of the call that was being executed. If it is still set on resume, the process
                died during that tool. Whether the tool took effect is unknown, so it is not called
                again by itself: the run waits for a person, like an approval (``interrupted``).
``pending``     the call that waits for a person. A tool marked ``requires_approval`` does not run
                until someone approves it by name; approval covers that one call only.

Statuses: ``running`` · ``pending`` · ``approved`` · ``rejected`` · ``expired`` · ``done`` · ``failed``.

Location: ``~/.logosai/checkpoints/runs.db`` (``LOGOSAI_CHECKPOINTS_DIR`` moves it). The file holds
prompts and tool results, so it is created readable by its owner only. Standard library only.
"""
import json
import os
import sqlite3
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

__all__ = ["CheckpointRejected", "CheckpointStore", "Run", "approval_ttl", "default_root", "keep_seconds"]

TERMINAL = ("done", "failed", "rejected", "expired")


class CheckpointRejected(ValueError):
    """The store refused: unknown run, wrong status, no approver name, id already used."""


def default_root() -> Path:
    return Path(os.environ.get("LOGOSAI_CHECKPOINTS_DIR") or Path.home() / ".logosai" / "checkpoints")


def _seconds(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, "") or default)
    except ValueError:
        return default


def approval_ttl() -> float:
    """How long a pending approval waits before it expires (default 24 hours)."""
    return _seconds("LOGOSAI_APPROVAL_TTL", 86400)


def keep_seconds() -> float:
    """How long a finished run is kept (default 7 days)."""
    return _seconds("LOGOSAI_CHECKPOINT_KEEP_DAYS", 7) * 86400


@dataclass
class Run:
    run_id: str
    agent_id: str = ""
    query: str = ""
    status: str = "running"
    messages: List[Dict[str, Any]] = field(default_factory=list)
    iteration: int = 0
    max_iterations: int = 5
    in_flight: str = ""
    pending: Optional[Dict[str, Any]] = None
    decided_by: str = ""
    decision_reason: str = ""
    answer: str = ""
    error: str = ""
    created_at: float = 0.0
    updated_at: float = 0.0
    decisions: List[Dict[str, Any]] = field(default_factory=list)   # 사람이 내린 결정 — pending 이 지워져도 남는다
    exported_at: float = 0.0     # 이 시각의 내용까지 온톨로지에 보냈다 (logosai.experience)
    playbook: str = ""           # 이 실행에 실린 절차 메모의 이름 (없으면 빈 값)
    outcome: str = ""            # 호출자가 판정한 결과: passed | failed. 판정이 없으면 빈 값


def _storable(messages: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Messages without the provider's own turn object (``raw``): it is an SDK object, not data.
    The structured calls beside it carry everything a resumed turn needs."""
    return [{k: (None if k == "raw" else v) for k, v in m.items()} for m in messages]


_COLUMNS = ("run_id", "agent_id", "query", "status", "messages", "iteration", "max_iterations", "in_flight",
            "pending", "decided_by", "decision_reason", "answer", "error", "created_at", "updated_at",
            "decisions", "exported_at", "playbook", "outcome")


class CheckpointStore:
    def __init__(self, root: Optional[Path] = None):
        self.root = Path(root) if root else default_root()
        self.path = self.root / "runs.db"

    # ── plumbing ────────────────────────────────────────────────────────────────────────────────
    def _connect(self, create: bool = True) -> Optional[sqlite3.Connection]:
        if not self.path.exists():
            if not create:
                return None
            self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
            fd = os.open(self.path, os.O_CREAT | os.O_WRONLY, 0o600)   # owner only, from the first byte
            os.close(fd)
        conn = sqlite3.connect(self.path, timeout=10)
        conn.row_factory = sqlite3.Row
        conn.execute(
            "CREATE TABLE IF NOT EXISTS runs (run_id TEXT PRIMARY KEY, agent_id TEXT, query TEXT, status TEXT,"
            " messages TEXT, iteration INTEGER, max_iterations INTEGER, in_flight TEXT, pending TEXT,"
            " decided_by TEXT, decision_reason TEXT, answer TEXT, error TEXT, created_at REAL, updated_at REAL)")
        have = {row[1] for row in conn.execute("PRAGMA table_info(runs)")}
        for column, kind in (("decisions", "TEXT"), ("exported_at", "REAL DEFAULT 0"),
                             ("playbook", "TEXT"), ("outcome", "TEXT")):                   # 앞 판의 파일
            if column not in have:
                conn.execute(f"ALTER TABLE runs ADD COLUMN {column} {kind}")
        return conn

    @staticmethod
    def _run(row: sqlite3.Row) -> Run:
        d = dict(row)
        d["messages"] = json.loads(d["messages"] or "[]")
        d["pending"] = json.loads(d["pending"]) if d["pending"] else None
        d["decisions"] = json.loads(d["decisions"]) if d.get("decisions") else []
        d["exported_at"] = float(d.get("exported_at") or 0)
        d = {k: ("" if v is None and k not in ("pending",) else v) for k, v in d.items()}
        for key in ("iteration", "max_iterations", "created_at", "updated_at"):
            d[key] = d[key] or 0
        return Run(**d)

    def _write(self, conn: sqlite3.Connection, run: Run) -> None:
        run.updated_at = time.time()
        values = [getattr(run, c) for c in _COLUMNS]
        values[_COLUMNS.index("messages")] = json.dumps(_storable(run.messages), ensure_ascii=False, default=str)
        values[_COLUMNS.index("pending")] = json.dumps(run.pending, ensure_ascii=False, default=str) \
            if run.pending else None
        values[_COLUMNS.index("decisions")] = json.dumps(run.decisions or [], ensure_ascii=False, default=str)
        conn.execute(f"INSERT OR REPLACE INTO runs ({', '.join(_COLUMNS)}) VALUES ({', '.join('?' * len(_COLUMNS))})",
                     values)

    def _expire_if_due(self, conn: sqlite3.Connection, run: Run) -> Run:
        if run.status == "pending" and run.pending and time.time() > float(run.pending.get("expires_at") or 0):
            run.status, run.error = "expired", f"approval for '{run.pending.get('tool')}' expired"
            run.decisions = (run.decisions or []) + [self._decision(run, "expired", "", "")]
            self._write(conn, run)
        return run

    # ── the loop's side ─────────────────────────────────────────────────────────────────────────
    def create(self, run: Run) -> Run:
        """A new run. An id that is already there is refused: starting it again would repeat its tools."""
        with self._connect() as conn:
            if conn.execute("SELECT 1 FROM runs WHERE run_id = ?", (run.run_id,)).fetchone():
                raise CheckpointRejected(f"run {run.run_id!r} already exists; use resume()")
            conn.execute("DELETE FROM runs WHERE status IN (?, ?, ?, ?) AND updated_at < ?",
                         (*TERMINAL, time.time() - keep_seconds()))
            run.created_at = time.time()
            self._write(conn, run)
        return run

    def save(self, run: Run) -> Run:
        with self._connect() as conn:
            self._write(conn, run)
        return run

    def load(self, run_id: str) -> Optional[Run]:
        conn = self._connect(create=False)
        if conn is None:
            return None
        with conn:
            row = conn.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
            return self._expire_if_due(conn, self._run(row)) if row else None

    def list(self, status: Optional[str] = None) -> List[Run]:
        conn = self._connect(create=False)
        if conn is None:
            return []
        with conn:
            runs = [self._expire_if_due(conn, self._run(r))
                    for r in conn.execute("SELECT * FROM runs ORDER BY updated_at DESC")]
        return [r for r in runs if not status or r.status == status]

    @staticmethod
    def _decision(run: Run, verdict: str, by: str, reason: str) -> Dict[str, Any]:
        waiting = run.pending or {}
        return {"call_id": waiting.get("call_id"), "tool": waiting.get("tool"),
                "target": "interrupted_tool" if waiting.get("interrupted") else "tool_call",
                "verdict": verdict, "by": by, "reason": reason,
                "requested_at": waiting.get("requested_at"), "decided_at": time.time()}

    # ── what has not reached the ontology yet (logosai.experience) ──────────────────────────────
    def unexported(self) -> List[Run]:
        """Runs that changed since they were last sent. A run that is still running is not sent."""
        return [r for r in self.list() if r.status != "running" and r.exported_at < r.updated_at]

    def judge(self, run_id: str, passed: bool) -> Optional[Run]:
        """A caller's verdict on a run's answer. Saved like any change, so it is sent again."""
        run = self.load(run_id)
        if run is None:
            return None
        run.outcome = "passed" if passed else "failed"
        return self.save(run)

    def mark_exported(self, run_id: str, at: float) -> None:
        with self._connect() as conn:                 # not through save(): that would move updated_at
            conn.execute("UPDATE runs SET exported_at = ? WHERE run_id = ?", (at, run_id))

    # ── a person's side ─────────────────────────────────────────────────────────────────────────
    def _decide(self, run_id: str, by: str, status: str, reason: str = "") -> Run:
        by = (by or "").strip()
        if not by:
            raise CheckpointRejected("a decision needs the name of the person making it")
        run = self.load(run_id)
        if run is None:
            raise CheckpointRejected(f"no run {run_id!r}")
        if run.status != "pending":
            raise CheckpointRejected(f"run {run_id!r} is {run.status}, not pending")
        run.status, run.decided_by, run.decision_reason = status, by, (reason or "").strip()
        run.decisions = (run.decisions or []) + [self._decision(run, status, by, run.decision_reason)]
        return self.save(run)

    def approve(self, run_id: str, by: str) -> Run:
        """Approve the one call this run is waiting on. Needs a name; works once, on a pending run."""
        return self._decide(run_id, by, "approved")

    def reject(self, run_id: str, by: str, reason: str = "") -> Run:
        return self._decide(run_id, by, "rejected", reason)

    def purge(self, older_than: Optional[float] = None) -> int:
        """Delete finished runs last touched more than ``older_than`` seconds ago. Waiting runs stay."""
        conn = self._connect(create=False)
        if conn is None:
            return 0
        with conn:
            cur = conn.execute("DELETE FROM runs WHERE status IN (?, ?, ?, ?) AND updated_at < ?",
                               (*TERMINAL, time.time() - (keep_seconds() if older_than is None else older_than)))
            return cur.rowcount
