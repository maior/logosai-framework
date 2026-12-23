"""A knowledge base an agent can search: passages, and the graph that links them.

``KnowledgeBase`` talks to an ontology server (the ``logosai-ontology`` service). An agent gets three
tools from ``agent.use_knowledge(kb)`` — see ``logosai.mixins.knowledge``.

Two things here are deliberate:

* A failed lookup is never an empty result. The server answers an unknown namespace with 200 and no
  hits, so the namespace is checked once; a server error or a slow server raises ``KnowledgeError``.
* ``graph=True`` (default) asks the graph-conditioned route; ``graph=False`` asks for passages alone.
  The same question can be put both ways, which is how the benefit of the graph is measured.
"""
from __future__ import annotations

import asyncio
import json as _json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

DEFAULT_URL = "http://localhost:9274"
API_PREFIX = "/api/v1/ontology"
TEXT_SUFFIXES = (".txt", ".md", ".markdown", ".csv", ".json", ".jsonl")

Transport = Callable[..., Awaitable[Tuple[int, Any]]]


class KnowledgeError(Exception):
    """The knowledge base could not answer (unknown namespace, server error, timeout)."""


@dataclass(frozen=True)
class Passage:
    chunk_id: str
    text: str
    source: str = ""
    section: str = ""
    index: int = 0
    score: float = 0.0
    matched_via: Tuple[str, ...] = ()      # graph nodes that led to this passage; empty for plain search


@dataclass(frozen=True)
class Related:
    node_id: str
    name: str
    relations: List[Tuple[str, str, str]]  # (subject, predicate, object), by display name
    truncated: bool = False
    passages: List[Passage] = field(default_factory=list)   # distinct passages the relations were read from
    evidence: List[str] = field(default_factory=list)       # chunk id per relation ("" when the server gave none)
    quotes: List[str] = field(default_factory=list)         # the approved quote per relation ("" when there is none)


@dataclass(frozen=True)
class GroundingVerdict:
    grounded: Optional[bool]               # None: the judge could not be asked or its reply could not be read
    reason: str = ""


def default_transport(url: str, timeout: float) -> Transport:
    """One HTTP request per call with aiohttp. Returns ``(status, parsed body)``."""
    base = url.rstrip("/") + API_PREFIX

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


def _passage(hit: Dict[str, Any]) -> Passage:
    return Passage(chunk_id=str(hit.get("chunk_id", "")), text=str(hit.get("text", "")),
                   source=str(hit.get("source") or ""), section=str(hit.get("section") or ""),
                   index=int(hit.get("index") or 0), score=float(hit.get("score") or 0.0),
                   matched_via=tuple(hit.get("matched_via") or ()))


def _evidence(link: Dict[str, Any]) -> Optional[Passage]:
    """The passage a relation was read from, when the server sent one (``evidence=true``)."""
    chunk = link.get("source_chunk")
    if not isinstance(chunk, dict):
        return None
    chunk_id = str(chunk.get("id") or chunk.get("chunk_id") or "")
    if not chunk_id:
        return None
    return Passage(chunk_id=chunk_id, text=str(chunk.get("text") or ""), source=str(chunk.get("source") or ""),
                   section=str(chunk.get("section") or ""))


def _quote(link: Dict[str, Any], passage: Optional[Passage]) -> str:
    """The quote a person approved for this relation — only when it really is in the passage."""
    chunk = link.get("source_chunk")
    quote = str(chunk.get("quote") or "").strip() if isinstance(chunk, dict) else ""
    if not quote or passage is None:
        return ""
    squash = lambda s: "".join(s.split())          # noqa: E731 — the server checks quotes ignoring whitespace
    return quote if squash(quote) in squash(passage.text) else ""


def _above_floor(hit: Dict[str, Any], min_score: Optional[float]) -> bool:
    """A hit with no score is kept: unknown is not low."""
    score = hit.get("score")
    if min_score is None or score is None:
        return True
    try:
        return float(score) >= min_score
    except (TypeError, ValueError):
        return True


def grounded(trace: Dict[str, Any]) -> bool:
    """True when at least one passage was actually returned to the model during the run."""
    return bool(trace.get("passages"))


GROUNDING_PROMPT = """You are checking whether an answer is supported by the passages below.
Judge ONLY against these passages. Do not use anything you know from elsewhere.
If the passages do not contain what the answer claims, the answer is NOT grounded (false),
even when the claim happens to be true. 지문에 없는 내용은 근거가 없는 것입니다.

[Question]
{question}

[Answer]
{answer}

[Passages]
{passages}

Reply with JSON only: {{"grounded": true or false, "reason": "one short sentence"}}"""


def _read_verdict(reply: str) -> GroundingVerdict:
    match = re.search(r"\{.*\}", reply, re.DOTALL)
    try:
        data = _json.loads(match.group(0)) if match else None
    except ValueError:
        data = None
    if not isinstance(data, dict) or not isinstance(data.get("grounded"), bool):
        return GroundingVerdict(None, f"the judge's reply could not be read: {reply.strip()[:200] or '(empty)'}")
    return GroundingVerdict(data["grounded"], str(data.get("reason") or "").strip() or "no reason given")


async def judge_grounding(question: str, answer: str, passages: List[Passage], llm) -> GroundingVerdict:
    """One model call: is ``answer`` supported by ``passages``? Unknown is None, never grounded.

    ``llm`` is an ``LLMClient`` (``await llm.invoke(prompt)``) or an async callable taking the prompt.
    No passages is not grounded, and nobody is asked.
    """
    if not passages:
        return GroundingVerdict(False, "no passages were retrieved, so nothing supports the answer")
    listed = "\n\n".join(f"[{p.chunk_id}] {p.text}" for p in passages)
    prompt = GROUNDING_PROMPT.format(question=question, answer=answer, passages=listed)
    try:
        reply = await (llm.invoke(prompt) if hasattr(llm, "invoke") else llm(prompt))
    except Exception as e:
        return GroundingVerdict(None, f"the judge could not be asked: {e}")
    content = getattr(reply, "content", None)
    return _read_verdict(str(reply if content is None else content))


class KnowledgeBase:
    def __init__(self, namespace: str, url: Optional[str] = None, graph: bool = True,
                 timeout: float = 60.0, transport: Optional[Transport] = None):
        if not namespace or not str(namespace).strip():
            raise KnowledgeError("a namespace is required")
        self.namespace = str(namespace).strip()
        self.url = url or os.environ.get("LOGOSAI_KB_URL") or DEFAULT_URL
        self.graph = graph
        self.timeout = timeout
        self._send = transport or default_transport(self.url, timeout)
        self._known = False

    # ── transport ───────────────────────────────────────────────────────────

    async def _call(self, method: str, path: str, params: Optional[dict] = None,
                    json: Optional[dict] = None, missing_ok: bool = False):
        try:
            status, body = await asyncio.wait_for(self._send(method, path, params=params, json=json),
                                                  timeout=self.timeout)
        except asyncio.TimeoutError:
            raise KnowledgeError(f"{method} {path} timed out after {self.timeout}s") from None
        except KnowledgeError:
            raise
        except Exception as e:
            raise KnowledgeError(f"{method} {path} failed: {e}") from e
        if status == 404 and missing_ok:
            return None
        if status >= 400:
            detail = body.get("detail") if isinstance(body, dict) else body
            raise KnowledgeError(f"{method} {path} returned {status}: {detail}")
        return body

    async def _require_namespace(self) -> None:
        if self._known:
            return
        body = await self._call("GET", "/namespaces")
        names = {str(n.get("namespace")) if isinstance(n, dict) else str(n)
                 for n in (body or {}).get("namespaces", [])}
        if self.namespace not in names:
            raise KnowledgeError(f"unknown namespace '{self.namespace}' on {self.url}")
        self._known = True

    def _path(self, tail: str) -> str:
        return f"/graphs/{self.namespace}{tail}"

    # ── reading ─────────────────────────────────────────────────────────────

    async def search(self, query: str, top_k: int = 5, graph: Optional[bool] = None,
                     min_score: Optional[float] = None) -> List[Passage]:
        """``min_score`` drops hits scored below it; a hit with no score is kept."""
        if not query or not query.strip():
            raise KnowledgeError("an empty query cannot be searched")
        await self._require_namespace()
        use_graph = self.graph if graph is None else graph
        body = await self._call("GET", self._path("/retrieve" if use_graph else "/chunks"),
                                params={"query": query, "top_k": top_k})
        return [_passage(h) for h in (body or {}).get("hits", []) if _above_floor(h, min_score)]

    async def related(self, entity: str, limit: int = 20) -> Optional[Related]:
        """Relations of the graph node closest to ``entity``. None when no node matches.

        Asks for the passage behind each relation (``evidence=true``); a server that does not send
        them leaves ``passages`` empty."""
        if not entity or not entity.strip():
            raise KnowledgeError("an empty entity cannot be looked up")
        await self._require_namespace()
        found = await self._call("POST", self._path("/search"), json={"query": entity, "top_k": 1})
        results = (found or {}).get("results", [])
        if not results:
            return None
        node_id = results[0]["node_id"]
        body = await self._call("GET", self._path("/neighbors"), missing_ok=True,
                                params={"node_id": node_id, "limit": limit, "evidence": "true"})
        if body is None:
            return None
        names = {n["id"]: n.get("name") or n["id"] for n in body.get("nodes", [])}
        links = body.get("links", [])
        relations = [(names.get(link["source"], link["source"]), link.get("predicate", ""),
                      names.get(link["target"], link["target"])) for link in links]
        behind = [_evidence(link) for link in links]
        passages: List[Passage] = []
        for p in behind:
            if p is not None and all(p.chunk_id != q.chunk_id for q in passages):
                passages.append(p)
        return Related(node_id=node_id, name=names.get(node_id, node_id), relations=relations,
                       truncated=bool(body.get("truncated")), passages=passages,
                       evidence=[p.chunk_id if p else "" for p in behind] if passages else [],
                       quotes=[_quote(link, p) for link, p in zip(links, behind)] if passages else [])

    async def source(self, chunk_id: str) -> Optional[Passage]:
        await self._require_namespace()
        body = await self._call("GET", self._path(f"/chunks/{chunk_id}"), missing_ok=True)
        return _passage(body) if body else None

    async def status(self) -> Dict[str, Any]:
        await self._require_namespace()
        body = await self._call("GET", self._path("/stats")) or {}
        return {"namespace": self.namespace, "nodes": body.get("nodes", 0), "edges": body.get("edges", 0),
                "chunks": body.get("chunks", 0)}

    # ── writing ─────────────────────────────────────────────────────────────

    async def add_text(self, source: str, text: str) -> Dict[str, Any]:
        """Store a document as searchable passages. No model call; the graph is not built from it."""
        body = await self._call("POST", self._path("/documents/text"),
                                json={"source": source, "text": text, "actor": "logosai"})
        self._known = True
        return body or {}

    async def add_path(self, path) -> List[Dict[str, Any]]:
        """Add a text file, or every file directly inside a folder. One row per file, skipped ones included."""
        root = Path(path)
        files = sorted(p for p in root.iterdir() if p.is_file()) if root.is_dir() else [root]
        rows: List[Dict[str, Any]] = []
        for file in files:
            if file.suffix.lower() not in TEXT_SUFFIXES:
                rows.append({"source": file.name, "skipped": f"unsupported file type {file.suffix or '(none)'}"})
                continue
            text = file.read_text(encoding="utf-8", errors="replace")
            if not text.strip():
                rows.append({"source": file.name, "skipped": "empty file"})
                continue
            out = await self.add_text(file.name, text)
            rows.append({"source": file.name, "chunks": out.get("chunks", 0)})
        return rows
