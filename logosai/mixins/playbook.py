"""PlaybookMixin — the agent's side of logosai.playbooks.

An agent may propose a procedure and may read the ones a person approved for it. It has no way
to approve one: that is done with ``logosai playbook approve``.

Uses: self.id
"""
from __future__ import annotations

from typing import Optional

PLAYBOOK_TOOL = "playbook_view"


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

    def playbook_view(self, name: str) -> str:
        """Body of an approved playbook (counts as one use)."""
        store = self._playbook_store()
        body = store.view(self.id, name)
        if body is None:
            return f"Error: no approved playbook named {name!r}"
        store.record_use(self.id, name)
        return body

    def record_playbook_outcome(self, name: str, success: bool) -> Optional[object]:
        """Tell the store whether a run that followed ``name`` worked. Repeated failures switch it off."""
        return self._playbook_store().record_outcome(self.id, name, success)
