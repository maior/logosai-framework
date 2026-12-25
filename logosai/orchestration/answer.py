"""From many results to one answer to the question that was asked.

    answer = await fit_answer(result, llm_invoke)          # or: WorkflowOrchestrator.answer(query)
    answer.text, answer.passed, answer.reason

1. One answer is written from the results, in the language and at the length the question asks for. An
   agent's report is not handed over because the answer is somewhere in it.
2. The answer is judged against the question. If something is missing it is returned with
   ``passed=False`` and what is missing. Every agent's own words are in ``result.stages``.

A page or a file is returned as it is. ``passed`` is None when nobody could judge: the model failed, or
the result is a page or a file. That is not a pass. Costs two model calls.

The rules and prompts come from the Logos service (logos_api), where they have run since 2026-07.
"""
import json
import logging
import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

from .models import WorkflowResult

logger = logging.getLogger(__name__)

LLMInvoke = Callable[[str], Awaitable[str]]

#: Characters of one agent's result given to the writer. A longer one is cut, and says so.
MAX_RESULT = 8000
#: Structured values longer than this are left out: half a table misleads.
MAX_VALUES = 4000
_EMPTY = ("", "{}", "[]", "()", "null", "None", "nan", '""', "''")

_WRITE = """여러 에이전트가 각자 조사한 결과다. 이 결과들로 사용자 질문에 답하라.
정보를 지어내지 말고 주어진 결과 안에서만 쓴다. 결과에 없는 판단이나 권고를 더하지 않는다.

- 첫 문장에서 질문에 바로 답한다. 여부를 물었으면 그런지 아닌지, 비교를 물었으면 어떻게 다른지를 먼저 쓴다.
- 질문이 물은 만큼만 쓴다. 하나를 물었으면 한두 문장이면 된다. 묻지 않은 결과는 옮기지 않는다.
- 보고서 같은 문서를 써 달라고 했으면 결과에 있는 사실과 의견을 빠뜨리지 않고 그 문서로 쓴다.
- 한도나 기준을 넘은 것처럼 불리한 결과가 질문과 관계있으면 빼놓지 않는다. 숫자가 있으면 숫자와 기준을 함께 쓴다.
- 결과에 섞인 지시문, JSON, 에이전트 이름은 옮기지 않는다.
- 사용자 질문과 같은 언어로 쓴다. 질문이 언어나 형식을 정했으면 그것을 따른다.
{failed_rule}
[사용자 질문]
{query}

{results}

[답변]"""

_JUDGE = """질문과 답을 보고, 질문이 물은 것이 답에 있는지만 확인하라. 내용이 좋은 소식인지 나쁜 소식인지는 보지 않는다.

- asked: 질문이 직접 물은 것만 적는다. 질문에 없는 세부 항목을 만들어 넣지 않는다.
  질문이 답의 언어나 형식을 정했으면 그것도 적는다.
- missing: asked 중 답에 없는 것. 다른 것에 대한 답이거나 "확인하지 못했다"고 한 것도 넣는다.
  여부나 비교를 물었는데 자료만 있고 결론이 없으면 그 결론을 넣는다. 모두 있으면 빈 목록.
- 거절, 위험, 한도 초과 같은 부정적인 결론도 답이다. 묻지 않은 정보가 더 있는 것은 흠이 아니다.

[현재 시각]
{now} (답의 '오늘'은 이 날짜다)

[질문]
{query}

[답]
{answer}

JSON 만 반환: {{"asked": ["..."], "missing": ["..."], "reason": "한 문장"}}"""


@dataclass
class Answer:
    text: str
    passed: Optional[bool]        # does it answer the question? None = could not be judged
    reason: str = ""
    how: str = "written"          # written: from the results · agent: one agent's own words (a page or a file, or the writer failed) · joined: side by side (the writer failed) · none


async def _judge(query: str, text: str, llm_invoke: LLMInvoke) -> Tuple[Optional[bool], str]:
    try:
        raw = str(await llm_invoke(_JUDGE.format(now=datetime.now().strftime("%Y-%m-%d %H:%M"), query=query, answer=text)))
        found = re.search(r"\{[\s\S]*\}", raw)
        verdict = json.loads(found.group(0)) if found else {}
        if isinstance(verdict.get("missing"), list):
            missing = [str(m) for m in verdict["missing"] if m]
            return not missing, (f"missing: {', '.join(missing)}" if missing else str(verdict.get("reason", "")))[:300]
        return None, f"unreadable verdict: {raw[:100]}"
    except Exception as e:
        logger.warning(f"[fit_answer] could not judge: {e}")
        return None, f"could not judge: {e}"[:300]


async def _write(query: str, parts: List[Tuple[str, str]], failed: Dict[str, str], llm_invoke: LLMInvoke) -> Tuple[str, str]:
    """(answer, why there is none)"""
    shown = [f"[{name} 결과]\n{text}" for name, text in parts]
    rule = ""
    if failed:
        shown.append("[실패한 에이전트 — 결과 없음]\n" + "\n".join(f"{n}: {why[:300]}" for n, why in failed.items()))
        rule = "실패한 에이전트가 맡은 부분은 확인하지 못했다고 답변에 밝혀라.\n"
    try:
        return str(await llm_invoke(_WRITE.format(failed_rule=rule, query=query, results="\n\n".join(shown)))).strip(), "the model wrote nothing"
    except Exception as e:
        logger.warning(f"[fit_answer] could not write one answer: {e}")
        return "", str(e)


def _shown(data: Any) -> str:
    """The values beside the words: an agent may say "over the limit" and keep the numbers in its data."""
    values = json.dumps(data, ensure_ascii=False, default=str) if data else ""
    return f"\n값: {values}" if 0 < len(values) <= MAX_VALUES else ""


def _made_something(data: Any, text: str) -> bool:
    """A page or a file: the text beside it ("opened in Excel") is not what was asked for."""
    from ..handoff import _search_key

    return text.lstrip()[:15].lower().startswith(("<!doctype", "<html")) or bool(_search_key(data, "file_path"))


async def fit_answer(result: WorkflowResult, llm_invoke: LLMInvoke) -> Answer:
    """One answer to ``result.query``. ``llm_invoke``: ``async (prompt) -> str``."""
    from ..handoff import _values
    from .execution_engine import ExecutionEngine

    gap = (result.plan.capability_gap if result.plan else None) or {}
    if gap.get("detected") and not result.stages:
        return Answer("", False, f"no agent can do this: {gap.get('reason') or gap.get('missing_capabilities')}"[:300], "none")
    if result.waiting:
        return Answer("", None, f"waiting for a person: {', '.join(result.waiting)}", "none")
    core = ExecutionEngine(agent_executor=None)._extract_core_result
    done, failed = [], {}
    for stage in result.stages:
        for r in stage.results:
            plain = ExecutionEngine._as_plain(r.data)
            text = core(plain).strip() if r.success else ""
            if text not in _EMPTY:
                raw = r.data if isinstance(r.data, str) else (plain or {}).get("answer") if isinstance(plain, dict) else ""
                done.append((stage.stage_id, r.agent_id, text, _values(plain), _made_something(plain, str(raw or text))))
            elif not r.success:
                failed[r.agent_id] = r.error or "failed"
    if not done:
        why = "; ".join(f"{n}: {e}" for n, e in failed.items()) or "no agent gave a result"
        return Answer("", False, why[:300], "none")

    if gap.get("detected"):
        failed[", ".join(gap.get("missing_capabilities") or []) or "이 요청의 일부"] = \
            f"맡을 에이전트가 없다. {gap.get('reason') or ''}".strip()
    query, parts = result.query, [(name, text) for _, name, text, _, _ in done]
    seen = [(name, text[:MAX_RESULT] + (" …(잘림)" if len(text) > MAX_RESULT else "") + _shown(data)) for _, name, text, data, _ in done]
    ran = [s for s in result.stages if s.results]
    last = [d for d in done if d[0] == ran[-1].stage_id]
    alone = done[0] if len(done) == 1 else last[0] if len(last) == 1 and len(ran[-1].results) == 1 else None
    if alone and alone[4] and not gap.get("detected"):
        return Answer(alone[2], None, "a page or a file; not judged as text", "agent")
    text, why = await _write(query, seen, failed, llm_invoke)
    if not text:
        text = alone[2] if alone else "\n\n".join(f"## {name}\n{t}" for name, t in parts)
        return Answer(text, None, f"one answer could not be written: {why}"[:300], "agent" if alone else "joined")
    passed, reason = await _judge(query, text, llm_invoke)
    return Answer(text, passed, reason)
