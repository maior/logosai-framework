"""Playbooks — procedure notes an agent proposes and a person approves.

An agent that found a working procedure can write it down as a short Markdown note. The note
changes nothing until a person approves it:

    proposed ──(a person: ``logosai playbook approve``)──▶ approved ──(keeps failing)──▶ disabled

Only approved playbooks reach a prompt, and they reach it in two steps: first one line each
(``index``), then the body of the one the model asks for (``view``). Everything is size-capped,
so a store that grows cannot grow a prompt without bound.

Why the gate: text injected into a prompt changes every later run of that agent. A wrong note
that is injected automatically keeps producing wrong runs with nothing recording why. So agents
get ``propose`` and nothing else; ``approve`` lives here and in the CLI.

On disk, one folder per playbook — ``<root>/<agent_id>/<name>/SKILL.md`` — with ``name`` and
``description`` in the front matter and the procedure as the Markdown body. That is the layout
agent-skill tools read, so a playbook can be copied out and used elsewhere. The store's own
bookkeeping (status, evidence, counts) sits under ``metadata``.

This module does not call a model and does not judge whether a procedure is correct. Approval
is a person's judgement; ``record_outcome`` is the only feedback it acts on.
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Optional

MAX_BODY = 2000            # characters of procedure text
MAX_DESCRIPTION = 200      # the one line shown before the body is asked for
MAX_NAME = 64
MAX_PER_AGENT = 30
MAX_INDEX = 3000           # characters the index may add to a prompt
DISABLE_AFTER_FAILURES = 2  # ...when fewer than half of the recorded outcomes succeeded

STATUSES = ("proposed", "approved", "disabled")
_SLUG = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")
_AGENT_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]*$")
_META_KEYS = ("status", "evidence", "created_at", "approved_by", "uses", "successes", "failures")


class PlaybookRejected(ValueError):
    """The proposal or the request breaks a rule of the store. The message says which."""


@dataclass
class Playbook:
    agent_id: str
    name: str
    description: str
    body: str
    status: str = "proposed"
    evidence: str = ""
    created_at: str = ""
    approved_by: str = ""
    uses: int = 0
    successes: int = 0
    failures: int = 0


def default_root() -> Path:
    return Path(os.environ.get("LOGOSAI_PLAYBOOKS_DIR") or Path.home() / ".logosai" / "playbooks")


def enabled() -> bool:
    """Injection into agent prompts is opt-in; only an affirmative value turns it on."""
    return str(os.environ.get("LOGOSAI_PLAYBOOKS", "")).strip().lower() in ("1", "true", "yes", "on")


class PlaybookStore:
    def __init__(self, root: Optional[os.PathLike] = None):
        self.root = Path(root) if root is not None else default_root()

    # ── writing ───────────────────────────────────────────────────────────────

    def propose(self, agent_id: str, name: str, description: str, body: str, evidence: str) -> Playbook:
        """Store a procedure as ``proposed``. Proposing over an existing name replaces it and
        sends it back to ``proposed`` — an approval covers the text that was approved."""
        self._check_ids(agent_id, name)
        description, body, evidence = (description or "").strip(), (body or "").strip(), (evidence or "").strip()
        if not description or "\n" in description or len(description) > MAX_DESCRIPTION:
            raise PlaybookRejected(f"description must be one line of 1–{MAX_DESCRIPTION} characters")
        if not body or len(body) > MAX_BODY:
            raise PlaybookRejected(f"body must be 1–{MAX_BODY} characters (got {len(body)})")
        if not evidence:
            raise PlaybookRejected("evidence is required: say which run showed this procedure working")
        existing = {p.name for p in self.list(agent_id)}
        if name not in existing and len(existing) >= MAX_PER_AGENT:
            raise PlaybookRejected(f"{agent_id} already has {MAX_PER_AGENT} playbooks; disable or delete one first")
        pb = Playbook(agent_id, name, description, body, "proposed", evidence,
                      datetime.now(timezone.utc).isoformat(timespec="seconds"))
        self._write(pb)
        return pb

    def approve(self, agent_id: str, name: str, by: str) -> Playbook:
        if not (by or "").strip():
            raise PlaybookRejected("approval needs the approver's name")
        pb = self._require(agent_id, name)
        pb.status, pb.approved_by = "approved", by.strip()
        self._write(pb)
        return pb

    def disable(self, agent_id: str, name: str) -> Playbook:
        pb = self._require(agent_id, name)
        pb.status = "disabled"
        self._write(pb)
        return pb

    def record_use(self, agent_id: str, name: str) -> Optional[Playbook]:
        pb = self._read(agent_id, name)
        if pb is not None:
            pb.uses += 1
            self._write(pb)
        return pb

    def record_outcome(self, agent_id: str, name: str, success: bool) -> Playbook:
        """Count a run that followed this playbook. It is switched off (kept on disk) once it has
        failed ``DISABLE_AFTER_FAILURES`` times and succeeded in fewer than half of its outcomes."""
        pb = self._require(agent_id, name)
        if success:
            pb.successes += 1
        else:
            pb.failures += 1
        total = pb.successes + pb.failures
        if pb.status == "approved" and pb.failures >= DISABLE_AFTER_FAILURES and pb.successes * 2 < total:
            pb.status = "disabled"
        self._write(pb)
        return pb

    # ── reading ───────────────────────────────────────────────────────────────

    def list(self, agent_id: str, status: Optional[str] = None) -> List[Playbook]:
        folder = self._agent_dir(agent_id)
        if not folder.is_dir():
            return []
        found = [self._read(agent_id, d.name) for d in sorted(folder.iterdir()) if d.is_dir()]
        return [p for p in found if p is not None and (status is None or p.status == status)]

    def index(self, agent_id: str) -> str:
        """One line per approved playbook, within ``MAX_INDEX`` characters. Empty when there is none."""
        lines, used = [], 0
        for pb in self.list(agent_id, "approved"):
            line = f"- {pb.name}: {pb.description}"
            if used + len(line) + 1 > MAX_INDEX:
                break
            lines.append(line)
            used += len(line) + 1
        return "\n".join(lines)

    def view(self, agent_id: str, name: str) -> Optional[str]:
        """The body of an approved playbook; ``None`` for anything else."""
        try:
            pb = self._read(agent_id, name)
        except PlaybookRejected:
            return None
        return pb.body if pb is not None and pb.status == "approved" else None

    # ── files ─────────────────────────────────────────────────────────────────

    @staticmethod
    def _check_ids(agent_id: str, name: str) -> None:
        if not _AGENT_ID.match(agent_id or "") or ".." in agent_id:
            raise PlaybookRejected(f"invalid agent id: {agent_id!r}")
        if not _SLUG.match(name or "") or len(name) > MAX_NAME:
            raise PlaybookRejected(f"name must be lowercase letters, digits and hyphens, at most {MAX_NAME}: {name!r}")

    def _agent_dir(self, agent_id: str) -> Path:
        if not _AGENT_ID.match(agent_id or "") or ".." in agent_id:
            raise PlaybookRejected(f"invalid agent id: {agent_id!r}")
        return self.root / agent_id

    def _path(self, agent_id: str, name: str) -> Path:
        self._check_ids(agent_id, name)
        return self.root / agent_id / name / "SKILL.md"

    def _require(self, agent_id: str, name: str) -> Playbook:
        pb = self._read(agent_id, name)
        if pb is None:
            raise PlaybookRejected(f"no playbook {name!r} for {agent_id}")
        return pb

    def _write(self, pb: Playbook) -> None:
        path = self._path(pb.agent_id, pb.name)
        path.parent.mkdir(parents=True, exist_ok=True)
        head = ["---", f"name: {pb.name}", f"description: {json.dumps(pb.description, ensure_ascii=False)}", "metadata:"]
        head += [f"  {k}: {json.dumps(getattr(pb, k), ensure_ascii=False)}" for k in _META_KEYS]
        tmp = path.with_suffix(".tmp")
        tmp.write_text("\n".join(head + ["---", "", pb.body, ""]), encoding="utf-8")
        tmp.replace(path)

    def _read(self, agent_id: str, name: str) -> Optional[Playbook]:
        try:
            path = self._path(agent_id, name)
        except PlaybookRejected:
            if not _AGENT_ID.match(agent_id or ""):
                raise
            return None                      # a folder in the store that is not a playbook name
        if not path.is_file():
            return None
        text = path.read_text(encoding="utf-8")
        if not text.startswith("---\n") or "\n---" not in text[4:]:
            return None
        front, body = text[4:].split("\n---", 1)
        fields = {}
        for line in front.splitlines():
            key, sep, value = line.strip().partition(":")
            if sep and value.strip():
                fields[key.strip()] = _scalar(value.strip())
        status = fields.get("status")
        return Playbook(
            agent_id=agent_id, name=name,
            description=str(fields.get("description", "")), body=body.strip(),
            # a file that does not say it was approved here was not approved here
            status=status if status in STATUSES else "proposed",
            evidence=str(fields.get("evidence", "")), created_at=str(fields.get("created_at", "")),
            approved_by=str(fields.get("approved_by", "")),
            uses=_count(fields.get("uses")), successes=_count(fields.get("successes")),
            failures=_count(fields.get("failures")),
        )


def _scalar(value: str):
    try:
        return json.loads(value)
    except ValueError:
        return value


def _count(value) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0
