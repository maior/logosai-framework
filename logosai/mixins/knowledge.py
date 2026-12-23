"""KnowledgeMixin — gives an agent three tools over a ``logosai.knowledge.KnowledgeBase``.

Nothing is registered until ``use_knowledge(kb)`` is called. Every passage the tools hand to the
model is recorded, so the caller can tell an answer that had sources from one that had none
(``knowledge_trace()`` with ``logosai.knowledge.grounded``).

Uses: self.register_tool
"""
from __future__ import annotations

from typing import Any, Dict, Optional

LANGUAGE_NAMES = {"ko": "Korean", "en": "English", "ja": "Japanese", "zh": "Chinese"}


def knowledge_instruction(language: Optional[str] = None) -> str:
    """System-prompt text for an agent that answers from a knowledge base. Not applied automatically."""
    tongue = (f"Answer in {LANGUAGE_NAMES.get(language.lower(), language)}." if language
              else "Answer in the language of the question.")
    return ("Answer only from the passages the knowledge tools return. "
            "Cite the passage id for each claim. "
            "If the tools return nothing relevant, say it was not found; do not answer from memory. "
            + tongue)


class KnowledgeMixin:

    def use_knowledge(self, kb, top_k: int = 5, min_score: Optional[float] = None,
                      language: Optional[str] = None) -> None:
        self._kb = kb
        self.knowledge_instruction = knowledge_instruction(language)
        self._kb_trace: Dict[str, Any] = {"searches": 0, "passages": [], "errors": []}
        trace = self._kb_trace

        def seen(passage) -> None:
            row = {"chunk_id": passage.chunk_id, "source": passage.source, "section": passage.section}
            if row not in trace["passages"]:
                trace["passages"].append(row)

        def failed(what: str, error: Exception) -> str:
            trace["errors"].append(f"{what}: {error}")
            return f"Knowledge {what} failed: {error}. Say that the knowledge base could not be read."

        async def kb_search(query: str) -> str:
            from ..knowledge import KnowledgeError
            trace["searches"] += 1
            try:
                found = await kb.search(query, top_k=top_k, min_score=min_score)
            except KnowledgeError as e:
                return failed("search", e)
            if not found:
                return "No passages found for this query. Do not answer from memory; say it was not found."
            lines = []
            for i, p in enumerate(found, 1):
                seen(p)
                where = " · ".join(x for x in (p.source, p.section) if x)
                lines.append(f"[{i}] {p.text}\n(source: {where} · id {p.chunk_id})")
            return "\n\n".join(lines)

        async def kb_related(entity: str) -> str:
            from ..knowledge import KnowledgeError
            try:
                rel = await kb.related(entity)
            except KnowledgeError as e:
                return failed("relation lookup", e)
            if rel is None:
                return f"No entity matching '{entity}' in the knowledge graph."
            if not rel.relations:
                return f"{rel.name} has no recorded relations."
            more = "\n(more relations exist; only the first are shown)" if rel.truncated else ""
            behind = {p.chunk_id: p for p in rel.passages}
            lines, printed = [], set()
            for i, (s, p, o) in enumerate(rel.relations):
                lines.append(f"- {s} —{p}→ {o}")
                proof = behind.get(rel.evidence[i]) if i < len(rel.evidence) else None
                if proof is None:
                    continue
                seen(proof)
                quote = rel.quotes[i] if i < len(rel.quotes) else ""
                if quote:                                   # the sentence a person approved, not ~900 characters
                    lines.append(f'  evidence: "{quote}" (id {proof.chunk_id})')
                elif proof.chunk_id in printed:             # one passage behind several relations: print it once
                    lines.append(f"  evidence: same passage as above (id {proof.chunk_id})")
                else:
                    printed.add(proof.chunk_id)
                    lines.append(f"  evidence: {proof.text} (id {proof.chunk_id})")
            return f"Relations of {rel.name}:\n" + "\n".join(lines) + more

        async def kb_source(chunk_id: str) -> str:
            from ..knowledge import KnowledgeError
            try:
                passage = await kb.source(chunk_id)
            except KnowledgeError as e:
                return failed("source lookup", e)
            if passage is None:
                return f"No passage with id {chunk_id}."
            seen(passage)
            where = " · ".join(x for x in (passage.source, passage.section) if x)
            return f"{passage.text}\n(source: {where} · id {passage.chunk_id})"

        self.register_tool("kb_search", "Search the knowledge base. Returns numbered passages with their source. "
                           "Use it before answering any question about the documents.", kb_search,
                           {"query": {"type": "string", "description": "what to look for"}})
        self.register_tool("kb_related", "List how an entity is related to others in the knowledge graph "
                           "(conditions, definitions, parts). Use it for questions about relations.", kb_related,
                           {"entity": {"type": "string", "description": "entity name"}})
        self.register_tool("kb_source", "Read one passage in full by the id shown in a search result.", kb_source,
                           {"chunk_id": {"type": "string", "description": "passage id"}})

    def knowledge_trace(self) -> Dict[str, Any]:
        """What the knowledge tools returned so far: search count, distinct passages, errors."""
        return getattr(self, "_kb_trace", {"searches": 0, "passages": [], "errors": []})
