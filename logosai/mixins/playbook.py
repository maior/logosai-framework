"""PlaybookMixin — the agent's side of logosai.playbooks.

An agent may propose a procedure and may read the ones a person approved for it. It has no way
to approve one: that is done with ``logosai playbook approve``.

Uses: self.id
"""
from __future__ import annotations

from typing import Optional

import os

PLAYBOOK_TOOL = "playbook_view"
MIN_JUDGED = 5          # judged runs before the graph's record of a playbook counts
MIN_PASS_RATE = 0.5     # below this share of judged runs passing, the playbook is not offered
GRAPH_TIMEOUT = 2.0     # seconds; a slow ontology must not hold a run up


def playbook_mode() -> str:
    """How approved playbooks reach the tool loop. ``select`` (default): one narrow question picks the
    playbook that fits the request and its body goes into the prompt. ``index``: the older form — one
    line each, body only if the model opens it. Set with ``LOGOSAI_PLAYBOOK_MODE``."""
    return "index" if os.environ.get("LOGOSAI_PLAYBOOK_MODE", "").strip().lower() == "index" else "select"


def selection_prompt(query: str, playbooks) -> str:
    """The narrow question. Both edges are stated: a condition that still has to be checked does not rule
    a playbook out (asked for "exactly this request", the model said none 12 times of 12), and a
    different task does not count (measured 2026-11-18)."""
    listing = "\n".join(f"- {p.name}: {p.description}" for p in playbooks)
    return (f"Request: {query}\n\nApproved procedures:\n{listing}\n\n"
            "Is one of these procedures about the kind of task this request asks for? It still counts if a "
            "condition in it (an amount, a status) has to be checked first. A request about a different task "
            "does not count. Answer with the procedure's name only, or the word none.")


def playbook_instructions(playbook) -> str:
    return ("An approved procedure applies to this request. Follow it step by step:\n"
            f"## {playbook.name} — {playbook.description}\n{playbook.body}")


class PlaybookMixin:
    def _playbook_store(self):
        from ..playbooks import PlaybookStore
        return PlaybookStore()

    def propose_playbook(self, name: str, description: str, body: str, evidence: str):
        """Write down a procedure that worked. Stored as ``proposed``; it reaches no prompt
        until a person approves it. Raises ``PlaybookRejected`` when it breaks a size rule."""
        return self._playbook_store().propose(self.id, name, description, body, evidence)

    def playbook_context(self) -> str:
        """One line per approved playbook, for a system prompt. Empty unless ``LOGOSAI_PLAYBOOKS``
        is on and something is approved."""
        from ..playbooks import enabled
        if not enabled():
            return ""
        index = self._playbook_store().index(self.id)
        if not index:
            return ""
        return ("Approved playbooks (procedures that worked before). "
                f"Call {PLAYBOOK_TOOL}(name) to read one before following it:\n{index}")

    async def select_playbook(self, query: str, llm) -> Optional[object]:
        """The approved playbook that fits ``query``, or None. Asks nothing when playbooks are off or
        none is approved; an answer that is not exactly an approved name — or a failed call — is None."""
        from ..playbooks import enabled
        if not enabled():
            return None
        approved = await self._without_failing(self._playbook_store().list(self.id, "approved"))
        if not approved:
            return None
        try:
            answer = getattr(await llm.invoke(selection_prompt(query, approved)), "content", "") or ""
        except Exception:
            return None
        name = str(answer).strip().strip("`'\" .").lower()
        return next((p for p in approved if p.name == name), None)

    async def _without_failing(self, approved):
        """``approved`` without the playbooks the experience graph says kept failing: at least
        ``MIN_JUDGED`` judged runs and fewer than ``MIN_PASS_RATE`` of them passed. The graph can only
        take one away. No address, or a graph that does not answer: the list comes back as it was."""
        from .. import experience
        if not approved or not experience.enabled():
            return approved
        try:
            records = await experience.ExperienceGraph(timeout=GRAPH_TIMEOUT).nodes("Playbook")
        except Exception:
            return approved

        def failing(p) -> bool:
            r = records.get(experience.playbook_name(self.id, p.name)) or {}
            try:
                return int(r.get("judged") or 0) >= MIN_JUDGED and float(r.get("pass_rate") or 0) < MIN_PASS_RATE
            except (TypeError, ValueError):
                return False
        return [p for p in approved if not failing(p)]

    def playbook_view(self, name: str) -> str:
        """Body of an approved playbook (counts as one use)."""
        store = self._playbook_store()
        body = store.view(self.id, name)
        if body is None:
            return f"Error: no approved playbook named {name!r}"
        store.record_use(self.id, name)
        return body

    def record_playbook_outcome(self, name: str, success: bool, run_id: Optional[str] = None) -> Optional[object]:
        """Tell the store whether a run that followed ``name`` worked. Repeated failures switch it off.
        With ``run_id`` (in the loop's answer) the verdict is also kept on that run, and goes to the
        experience graph with it."""
        if run_id:
            from ..checkpoints import CheckpointStore
            CheckpointStore().judge(run_id, success)
        return self._playbook_store().record_outcome(self.id, name, success)
