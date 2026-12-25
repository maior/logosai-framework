"""계획 수립 — 사용자 쿼리를 stage 계획(ExecutionPlan)으로 바꾼다.

메커니즘만 담는다: 계획 흐름, 응답 파싱, 실행 계획 구성, 계획 비평, gap 백필·정규화,
단계 병합. 특정 조직의 에이전트 지식(라우팅 규칙, 예시, 배제 표식, 키워드)은 없다.

조직별 플래너는 이 클래스를 상속해 훅을 재정의한다:
  _build_planning_prompt  계획 프롬프트            (기본: 등록된 에이전트로 만든 일반 프롬프트)
  _call_llm               LLM 호출                 (기본: 주입한 llm_invoke, 없으면 LLMClient)
  _recommend              선택기 힌트              (기본: 없음)
  _apply_exclusion_gate   에이전트 배제 규칙 집행   (기본: 없음)
  _apply_fit_gate         단일 에이전트 적합 판정   (기본: 없음)
  _explicit_gap           코드 수준 gap 안전망      (기본: 없음)
Logos 운영 플래너가 그 예다: ontology.orchestrator.query_planner.QueryPlanner.

정본 이전 (2026-10-04, orchestrator-unify P2): 이 흐름은 ontology/orchestrator/
query_planner.py 에 있었다. 동작을 바꾸지 않고 옮겼다 — ontology 의 황금 기록 테스트가
LLM 에 보내는 프롬프트 전부와 최종 계획이 이전과 바이트 단위로 같음을 확인한다.
"""

import json
import logging
import re
import time
import uuid
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

from .agent_registry import AgentRegistry, get_registry
from .exceptions import PlanningError
from .models import AgentTask, ExecutionPlan, ExecutionStage
from .progress_streamer import ProgressStreamer

logger = logging.getLogger(__name__)

LLMInvoke = Callable[[str], Awaitable[str]]


async def critique_plan(
    query: str,
    plan_data: Dict[str, Any],
    agent_descriptions: Dict[str, str],
    llm_invoke,
) -> tuple:
    """Plan Critique 관문 (Agentic Upgrade Phase 5, 2026-07-15).

    멀티스테이지 계획을 좁은 판정 1콜로 검증 — 배제 관문 패턴의 일반화.
    실측 근거: 직접 데이터 차트 요청에 불필요한 analysis 가 삽입돼 그 단계가
    데이터를 오염시킨 사례 (2026-07-14). 프롬프트 규칙만으로는 flash-lite 가
    무시하므로 코드 레벨 관문으로 집행한다.

    안전핀(과교정 방지): ① 단일 에이전트 계획은 발동 안 함(콜 0)
    ② 마지막(최종 표현) 스테이지는 제거 금지 ③ 제거로 계획이 비면 원본 유지
    ④ LLM 에러/비JSON → fail-open (계획을 막지 않는다)

    Returns:
        (plan_data, verdict) — verdict={"unnecessary_agents": [...],
        "broken_chain": bool, "reason": str} 또는 {} (미발동/실패).
        broken_chain 에 대한 재계획 판단은 호출측(create_plan) 몫.
    """
    stages = plan_data.get("stages") or []
    total_agents = sum(len(st.get("agents", [])) for st in stages)
    if total_agents < 2:
        return plan_data, {}

    lines = []
    for i, st in enumerate(stages):
        for ag in st.get("agents", []):
            aid = ag.get("agent_id", "")
            desc = (agent_descriptions.get(aid) or "")[:80]
            lines.append(f"{i + 1}단계 {aid}: {ag.get('sub_query', '')} (역할: {desc})")
    prompt = (
        "다음은 사용자 요청을 처리하기 위한 멀티스테이지 실행 계획이다.\n\n"
        f"[사용자 요청]\n{query[:800]}\n\n"
        "[계획]\n" + "\n".join(lines) + "\n\n"
        "두 가지만 판정하라:\n"
        "1. unnecessary_agents: 없어도 요청이 충족되는 스테이지의 에이전트 목록 "
        "(예1: 사용자가 데이터를 이미 제공했는데 별도 조회 단계가 있음. "
        "예2: 단순 계산·인사처럼 담당 에이전트가 자체 처리 가능한 요청에 웹 검색 단계가 있음. "
        "예3: 요청과 무관한 작업의 스테이지). "
        "확실한 경우에만 넣고, 애매하면 빈 목록.\n"
        "2. broken_chain: 어떤 스테이지가 앞 단계 산출물로는 입력을 얻을 수 없어 "
        "실행 불가능한가. 확실한 경우에만 true.\n\n"
        'JSON 만 반환: {"unnecessary_agents": [], "broken_chain": false, "reason": "한 줄"}'
    )
    try:
        answer = str(await llm_invoke(prompt))
        s, e = answer.find("{"), answer.rfind("}") + 1
        verdict = json.loads(answer[s:e]) if s >= 0 and e > s else None
        if not isinstance(verdict, dict):
            raise ValueError(f"Non-JSON response: {answer[:120]}")
    except Exception as ex:  # 관문 실패는 계획을 막지 않는다 (fail-open)
        logger.warning(f"[PlanCritique] 판정 실패 (fail-open): {ex}")
        return plan_data, {}

    unnecessary = [str(a) for a in (verdict.get("unnecessary_agents") or [])]
    if unnecessary and len(unnecessary) * 2 > total_agents:
        # 과반 지목 = 판정 자체를 불신 (계획 대부분이 불필요하다는 판정은
        # 판정 오류일 가능성이 더 높다) → 원본 유지
        logger.warning(f"[PlanCritique] 과반 지목({unnecessary}) → 판정 불신, 원계획 유지")
        unnecessary = []
    if unnecessary:
        # 마지막 스테이지(최종 표현 담당)는 제거 금지 — 결정적 가드
        last_stage_agents = {a.get("agent_id") for a in stages[-1].get("agents", [])}
        removable = [a for a in unnecessary if a not in last_stage_agents]
        skipped = set(unnecessary) - set(removable)
        if skipped:
            logger.info(f"[PlanCritique] 마지막 스테이지 에이전트 제거 거부: {sorted(skipped)}")
        if removable:
            new_stages = []
            for st in stages:
                kept = [a for a in st.get("agents", []) if a.get("agent_id") not in removable]
                if kept:
                    new_stages.append({**st, "agents": kept})
            if new_stages:  # 전부 제거되면 원본 유지 (fail-open)
                plan_data["stages"] = new_stages
                logger.info(
                    f"[PlanCritique] 불필요 스테이지 제거: {removable} "
                    f"(사유: {verdict.get('reason', '')[:80]})")
            else:
                logger.warning(f"[PlanCritique] 과잉 제거({removable}) → 원계획 유지")

    if verdict.get("broken_chain"):
        logger.info(f"[PlanCritique] 입력 사슬 단절 판정: {verdict.get('reason', '')[:80]}")
    return plan_data, verdict


FIT_PROMPT = (
    "에이전트 설명: {description}\n\n"
    "요청: {query}\n\n"
    "이 에이전트가 이 요청을 맡아도 됩니까?\n"
    "- 설명이 넓은 범용 기능(검색·질의응답·분석·요약 등)이고 요청이 그 범위 안이면 '가능'.\n"
    "- 설명이 특정 입력·출력·방향을 정해 두었는데 요청이 그와 다르면 '불가' "
    "(예: A→B 변환기에 B→A 변환 요청).\n"
    "반드시 '가능' 또는 '불가' 한 단어로만 답하세요."
)


def _planned_agents(plan_data: Dict[str, Any]) -> List[str]:
    return [str(a.get("agent_id") or "") for st in (plan_data.get("stages") or [])
            for a in (st.get("agents") or [])]


def _gap_declared(plan_data: Dict[str, Any]) -> bool:
    gap = plan_data.get("capability_gap")
    return isinstance(gap, dict) and bool(gap.get("detected"))


async def check_single_agent_fit(
    query: str,
    plan_data: Dict[str, Any],
    agent_descriptions: Dict[str, str],
    llm_invoke,
    exempt: frozenset = frozenset(),
) -> Optional[str]:
    """The agent of a one-agent plan if it is judged unable to do the request, else None.

    One-agent plans are the ones neither the exclusion gate (marker only) nor the plan critique
    (two or more agents) looks at. The question is narrow on purpose: the planner, asked to plan,
    picks the nearest agent; asked only "can this agent do this", the same model is steady
    (measured 2026-11-17 on flash-lite: 72/72 fitting pairs kept, 42/48 near-miss pairs refused).

    Not judged: plans with no agent or several, a declared gap, an exempt agent (general agents
    that take whatever nothing else fits), an agent without a description. A verdict that is not
    plainly '불가' — including a failed call — counts as no objection.
    """
    agents = _planned_agents(plan_data)
    if len(agents) != 1 or _gap_declared(plan_data) or agents[0] in exempt:
        return None
    description = (agent_descriptions.get(agents[0]) or "").strip()
    if not description:
        return None
    try:
        answer = str(await llm_invoke(FIT_PROMPT.format(description=description[:600], query=query[:800]))).strip()
    except Exception as e:  # the gate never blocks a plan it could not judge
        logger.warning(f"[FitGate] 판정 실패 ({agents[0]}): {e}")
        return None
    return agents[0] if answer.startswith("불가") else None


async def enforce_fit_gate(
    query: str,
    plan_data: Dict[str, Any],
    agent_descriptions: Dict[str, str],
    llm_invoke,
    replan: Callable[[str], Awaitable[Dict[str, Any]]],
    exempt: frozenset = frozenset(),
) -> tuple:
    """Apply the fit judgement to a one-agent plan. Returns ``(plan_data, verdict)``.

    Fit, or not judged → the plan itself and ``{}``. Unfit → ``replan(agent_id)`` is asked once for
    a plan without that agent; it is taken if it has stages, does not use the agent, and (when it is
    again a one-agent plan) passes the same judgement. Otherwise the plan becomes a declared gap —
    a wrong agent's answer looks like success, a gap is at least true.
    ``verdict`` is ``{"unfit": agent_id, "outcome": "replanned" | "gap"}``.
    """
    unfit = await check_single_agent_fit(query, plan_data, agent_descriptions, llm_invoke, exempt)
    if not unfit:
        return plan_data, {}
    try:
        second = await replan(unfit)
    except Exception as e:
        logger.warning(f"[FitGate] 재계획 실패 ({unfit}): {e}")
        second = None
    if isinstance(second, dict):
        if _gap_declared(second):
            return second, {"unfit": unfit, "outcome": "gap"}
        agents = _planned_agents(second)
        if agents and unfit not in agents and not await check_single_agent_fit(
                query, second, agent_descriptions, llm_invoke, exempt):
            logger.info(f"[FitGate] {unfit} 부적합 → 재계획 채택: {agents}")
            return second, {"unfit": unfit, "outcome": "replanned"}
    logger.info(f"[FitGate] {unfit} 부적합, 대체 없음 → gap 선언 (query: {query[:40]})")
    return {**plan_data, "stages": [], "capability_gap": {
        "detected": True,
        "missing_capabilities": ["no_fitting_agent"],
        "required_resources": [],
        "suggested_agent_description": query,
        "reason": f"선택된 에이전트 {unfit} 는 설명상 이 요청을 수행할 수 없고 대체 에이전트가 없음",
        # 이 요청을 못 한다고 판정된 에이전트 — 생성 전 '같은 기능이 이미 있나' 확인이 이걸 되돌려 주면 안 된다
        "rejected_agents": [unfit],
    }}, {"unfit": unfit, "outcome": "gap"}


GAP_ABSORB_PROMPT = """사용자 요청을 처리할 전문 에이전트가 없다는 판정이 나왔습니다. 새 에이전트를 만들기 전에,
아래 범용 에이전트가 이 요청의 답을 스스로 답을 낼 수 있는지 확인합니다.

사용자 요청: {query}

범용 에이전트:
{candidates}

할 수 있는 경우: 답이 글이나 숫자로 끝나는 요청 — 계산, 단위·형식·부호 변환, 규칙에 따른 판정·검증, 설명, 글쓰기.
할 수 없는 경우: 무엇을 보내거나 저장하거나 조작해야 하는 요청(메일·메신저·파일·캘린더·앱), 지금 시점의 외부 데이터를
가져와야 하는 요청(시세·날씨·검색·특정 서비스의 내 정보), 에이전트나 프로그램을 만들어 달라는 요청.

이 요청의 답을 스스로 답을 낼 수 있는 에이전트가 있으면 그 agent_id 하나만, 없으면 NONE 이라고만 답하세요."""


async def absorb_gap_with_general_agent(
    query: str,
    plan_data: Dict[str, Any],
    general_agents: Dict[str, str],
    llm_invoke,
) -> tuple:
    """A declared gap is checked once against the general agents. Returns ``(plan_data, agent_id)``.

    A gap opens the path that builds a new agent. Measured 2026-11-19: with narrow agents registered,
    15 of 48 neighbouring questions ("150 pounds in kilograms", next to a kg→lb agent) ended in a gap,
    while a general agent asked directly answered 21 of 22 correctly — the capability was there and
    nobody asked. If one of ``general_agents`` (id → description) is named, the plan becomes that
    agent alone and the gap is lifted; ``agent_id`` is "" when nothing changed.

    Left alone: no gap; a gap that needs an outside resource (``required_resources``); agents the gap
    already lists as unable (``rejected_agents``); an answer that is not exactly a candidate's id; a
    failed call. Requests that explicitly ask for an agent to be made are the caller's to exclude.
    """
    gap = plan_data.get("capability_gap")
    if not _gap_declared(plan_data) or not isinstance(gap, dict) or gap.get("required_resources"):
        return plan_data, ""
    rejected = {str(a) for a in (gap.get("rejected_agents") or [])}
    candidates = {a: d for a, d in (general_agents or {}).items() if a not in rejected}
    if not candidates:
        return plan_data, ""
    listing = "\n".join(f"- {a}: {(d or '').strip()[:300]}" for a, d in candidates.items())
    asked_at = time.time()

    def seen(outcome: str, agent: str = "", ok: bool = True) -> None:
        """물을 때마다 span 한 줄 — 걷힌 것·남은 것·묻지 못한 것을 로그가 아니라 관측에서 센다."""
        try:
            from ..utils.trace_span import TraceSpan
            TraceSpan.record(name="plan.gap_check", started_at=asked_at, input_text=query[:200],
                             output=agent or "NONE", success=ok, stage="plan",
                             metadata={"outcome": outcome, "agent": agent, "candidates": len(candidates)})
        except Exception:
            pass

    try:
        answer = str(await llm_invoke(GAP_ABSORB_PROMPT.format(query=query[:800], candidates=listing)))
    except Exception as e:  # an unanswered question leaves the gap as it was
        logger.warning(f"[GapAbsorb] 판정 실패: {e}")
        seen("failed", ok=False)
        return plan_data, ""
    chosen = answer.strip().strip("`\"' ")
    if chosen not in candidates:
        seen("kept")
        return plan_data, ""
    seen("absorbed", chosen)
    logger.info(f"[GapAbsorb] gap → {chosen} (query: {query[:40]})")
    return {**plan_data,
            "workflow_strategy": "sequential",
            "stages": [{"stage_id": 1, "execution_type": "sequential", "agents": [
                {"agent_id": chosen, "sub_query": query, "input_from": None}]}],
            "capability_gap": None,
            "reasoning": f"{plan_data.get('reasoning') or ''} [gap 선언을 범용 에이전트 {chosen} 가 받음: "
                         f"{str(gap.get('reason') or '')[:120]}]".strip()}, chosen


def backfill_gap_for_empty_plan(query: str, plan_data: Dict[str, Any]) -> Dict[str, Any]:
    """빈 stages + capability_gap 미선언 → gap 백필 (2026-07-11).

    LLM 이 '처리할 에이전트가 없다'는 판단을 gap 필드 대신 **빈 계획**으로만
    표현하는 케이스 (라이브 실측: 점자 쿼리 PLAN=[] gap=None → Validator 가
    빈 계획을 거부하며 재시도 3회 낭비 후 사과 답변). 무능력의 유일한 정직한
    출구는 capability_gap 이므로 코드가 백필한다 — schema 강제 부재 교훈의 구현.
    """
    stages = plan_data.get("stages") or []
    existing = plan_data.get("capability_gap")
    if stages or (isinstance(existing, dict) and existing.get("detected")):
        return plan_data
    plan_data["capability_gap"] = {
        "detected": True,
        "missing_capabilities": ["unhandled_by_registered_agents"],
        "required_resources": [],
        "suggested_agent_description": query,
        "reason": "플래너가 처리 가능한 에이전트를 찾지 못해 빈 계획 반환 (gap 백필)",
    }
    return plan_data


def normalize_capability_gap(cap_gap: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Ensure a capability_gap dict carries a clean list ``required_resources``.

    ``required_resources`` are resource tags the new agent will need at runtime
    (e.g. ``desktop:kakaotalk``, ``region:kr``, ``api:mastodon``). logos_api uses
    them for affinity-based placement onto the right ACP node. Missing or
    malformed values normalize to an empty list. ``None`` passes through.
    """
    if not isinstance(cap_gap, dict):
        return cap_gap
    raw = cap_gap.get("required_resources")
    if not isinstance(raw, list):
        raw = []
    cap_gap["required_resources"] = [str(x).strip() for x in raw if str(x).strip()]
    return cap_gap


def merge_independent_stages(stages: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """LLM 이 만든 stages 에서 데이터 의존성 없는 1-agent stages 를 parallel 로 병합.

    flash-lite 의 흔한 실수 (독립적 multi-domain 쿼리를 1-agent-per-stage 로 분리) 의 backstop.

    Rules:
      - 인접한 stages 들이 모두 1 agent 이고 input_from 이 모두 null 이면 → 같은 parallel stage 로 병합
      - 데이터 의존성 (input_from 에 stage_X 참조) 있으면 그 자리에서 분리 유지
      - 이미 parallel 인 stage 는 건드리지 않음

    Args:
        stages: LLM 이 만든 raw stages list (각 dict: stage_id, execution_type, agents)

    Returns:
        Post-processed stages with stage_ids renumbered.
    """
    if not stages or len(stages) < 2:
        return stages

    def _is_independent_singleton(stage: Dict[str, Any]) -> bool:
        agents = stage.get("agents", [])
        if len(agents) != 1:
            return False
        input_from = agents[0].get("input_from")
        # input_from 이 None / [] / 빈 리스트 면 의존성 없음
        if input_from is None:
            return True
        if isinstance(input_from, list) and len(input_from) == 0:
            return True
        return False

    out: List[Dict[str, Any]] = []
    i = 0
    while i < len(stages):
        cur = stages[i]
        if _is_independent_singleton(cur):
            # 인접한 independent singletons 수집
            group_agents = list(cur.get("agents", []))
            j = i + 1
            while j < len(stages) and _is_independent_singleton(stages[j]):
                group_agents.extend(stages[j].get("agents", []))
                j += 1
            if len(group_agents) > 1:
                # 병합
                out.append({
                    "stage_id": len(out) + 1,
                    "execution_type": "parallel",
                    "agents": group_agents,
                })
                i = j
                continue
        # 그대로 추가 + stage_id 재번호
        new_stage = dict(cur)
        new_stage["stage_id"] = len(out) + 1
        out.append(new_stage)
        i += 1

    # 후속 stages 의 input_from 참조도 새 stage_id 로 매핑해야 하지만,
    # 현재 input_from 형식이 "stage_N.agent_id" 인데 stage 번호 변경이 일어남.
    # 안전성: ExecutionEngine 이 stage 번호 의존성보다는 stage 순서로 처리한다고 가정 (검증 필요).
    # 단, 1-agent → parallel 병합은 stage 1 에서 일어나므로 stage 1 이름은 유지됨.
    return out



def report_planner_usage(model: str, prompt: str, duration_ms: float, response: Any = None,
                          error: Optional[BaseException] = None, provider: str = "google") -> None:
    """플래너의 모델 호출 한 번을 비용 콜백에 보고한다 (2026-11-18).

    제공사 클라이언트를 직접 부르는 플래너(예: Logos 의 Gemini 플래너)는 `LLMClient` 가 하는
    보고를 스스로 해야 한다 — 빠져 있던 동안 요청마다 가장 큰 호출이 비용 집계에 없었다.
    모양은 `LLMClient` 가 내는 것과 같다: 운영은 logos_api 가 건 콜백으로 Pulse 에, 회귀
    하네스는 자기 계수기로 받는다. 토큰 수를 못 읽으면 0 — 추정해 넣지 않는다.
    보고가 실패해도 계획은 계속된다.
    """
    try:
        from logosai.utils.llm_client import LLMClient
        callback = LLMClient._metrics_callback
        if not callback:
            return
        usage = getattr(response, "usage_metadata", None)

        def count(name: str) -> int:
            try:
                return int(getattr(usage, name, 0) or 0)
            except (TypeError, ValueError):
                return 0
        data = {
            "model": model, "provider": provider,
            "input_tokens": count("prompt_token_count"),
            # 생각 토큰은 출력 단가로 청구된다 — 빼면 gemini-2.5 의 비용이 낮게 잡힌다
            "output_tokens": count("candidates_token_count") + count("thoughts_token_count"),
            "duration_ms": duration_ms, "success": error is None,
            "prompt_preview": str(prompt or "")[:200],
        }
        if error is not None:
            data["error"] = str(error)[:300]
        callback(data)
    except Exception:
        pass


_STAGE_REF = re.compile(r"^stage_(\d+)(?:\.(.+))?$")


def repair_stage_dependencies(stages: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """뜻은 맞고 배치만 틀린 계획을 검증 전에 바로잡는다. 바꿀 것이 없으면 받은 것을 그대로 돌려준다.

    작은 모델이 "A 를 한 뒤 그 결과로 B" 를 한 단계에 A·B 를 나란히 두고 B 의 input_from 에
    A 를 적는 식으로 쓴다 (2026-11-18 실측: 18회 중 8회). 검증기는 거절만 하므로 요청이 통째로
    실패했다. 고치는 것은 둘뿐이다:

      · 같은 단계의 형제를 참조하는 에이전트 → 바로 다음 단계로 내린다 (뒤 단계 번호·참조도 따라간다)
      · 계획에 없는 출력을 가리키는 참조 → 다른 참조가 남을 때만 지운다

    서로를 참조하는 단계, 하나뿐인 입력이 없는 출력인 경우는 뜻을 알 수 없어 건드리지 않는다.
    """
    if not isinstance(stages, list) or not stages:
        return stages
    try:
        return _repair_stage_dependencies(stages)
    except Exception as e:                       # 보정은 덤이다 — 실패하면 원래 계획을 검증기에 맡긴다
        logger.warning(f"[QueryPlanner] stage dependency repair skipped: {e}")
        return stages


def _repair_stage_dependencies(stages: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    if not all(isinstance(s, dict) and isinstance(s.get("stage_id"), int)
               and all(isinstance(a, dict) for a in s.get("agents") or []) for s in stages):
        return stages

    def refs(agent: Dict[str, Any]) -> List[Tuple[int, Optional[str]]]:
        raw = agent.get("input_from")
        found = []
        for r in raw if isinstance(raw, list) else []:
            m = _STAGE_REF.match(r) if isinstance(r, str) else None
            if m:
                found.append((int(m.group(1)), m.group(2)))
        return found

    # 1) 형제를 참조하는 에이전트를 다음 단계로 내린다. pieces: (원래 단계 번호, 단계)
    pieces: List[Tuple[int, Dict[str, Any]]] = []
    for stage in stages:
        sid, current = stage["stage_id"], dict(stage, agents=[dict(a) for a in stage.get("agents") or []])
        first = True                                    # 단계 전체 참조("stage_N")는 원래 단계에서만 형제 참조다
        while True:
            ids = {a.get("agent_id") for a in current["agents"]}
            late = [a for a in current["agents"]
                    if any(n == sid and ((name is None and first) or (name in ids and name != a.get("agent_id")))
                           for n, name in refs(a))]
            if not late or len(late) == len(current["agents"]):
                break
            current["agents"] = [a for a in current["agents"] if a not in late]
            if len(current["agents"]) == 1:
                current["execution_type"] = "sequential"
            pieces.append((sid, current))
            first = False
            current = {"stage_id": sid, "agents": late,
                       "execution_type": "parallel" if len(late) > 1 else "sequential"}
        pieces.append((sid, current))

    changed = len(pieces) != len(stages)
    if changed:
        where: Dict[Tuple[int, Any], int] = {}          # (원래 단계, 에이전트) → 새 단계 번호
        last_piece: Dict[int, int] = {}
        for new_id, (sid, piece) in enumerate(pieces, 1):
            for a in piece["agents"]:
                where[(sid, a.get("agent_id"))] = new_id
            last_piece[sid] = new_id
        for new_id, (sid, piece) in enumerate(pieces, 1):
            for a in piece["agents"]:
                if not isinstance(a.get("input_from"), list):
                    continue
                rewritten = []
                for r in a["input_from"]:
                    m = _STAGE_REF.match(r) if isinstance(r, str) else None
                    if m and m.group(2) is not None and (int(m.group(1)), m.group(2)) in where:
                        r = f"stage_{where[(int(m.group(1)), m.group(2))]}.{m.group(2)}"
                    elif m and m.group(2) is None and int(m.group(1)) in last_piece:
                        n = int(m.group(1))             # 단계 전체 참조: 같은 단계에서 왔으면 바로 앞 조각
                        r = f"stage_{new_id - 1 if n == sid and new_id > 1 else last_piece[n]}"
                    rewritten.append(r)
                a["input_from"] = rewritten
            piece["stage_id"] = new_id

    out = [piece for _, piece in pieces]

    # 2) 계획에 없는 출력을 가리키는 참조 — 다른 참조가 남을 때만 지운다
    available = {(s["stage_id"], a.get("agent_id")) for s in out for a in s["agents"]}
    for s in out:
        for a in s["agents"]:
            raw = a.get("input_from")
            if not isinstance(raw, list):
                continue

            def dangling(r: Any) -> bool:
                m = _STAGE_REF.match(r) if isinstance(r, str) else None
                return bool(m and m.group(2) is not None and (int(m.group(1)), m.group(2)) not in available)
            kept = [r for r in raw if not dangling(r)]
            if kept and len(kept) != len(raw):
                logger.info(f"  Dependency repair: {a.get('agent_id')} — 계획에 없는 참조 제거 "
                            f"{[r for r in raw if dangling(r)]}")
                a["input_from"] = kept
                changed = True

    if not changed:
        return stages
    if len(out) != len(stages):
        logger.info(f"  Dependency repair: {len(stages)} → {len(out)} stages (같은 단계 형제 의존을 다음 단계로)")
    return out


_DEFAULT_PROMPT = """# 역할
당신은 사용자 요청을 처리할 실행 계획을 세우는 플래너입니다. 아래에 등록된 에이전트만
사용해 단계(stage) 계획을 JSON 으로 작성하세요.

# 사용 가능한 에이전트
{agents}
{hint}{history}
# 계획 원칙
1. 에이전트 하나로 충분하면 그 하나만 쓴다.
2. 서로 의존하지 않는 작업은 한 stage 안에 넣고 execution_type 을 "parallel" 로 한다.
3. 앞 단계 결과가 필요한 작업은 다음 stage 로 두고 input_from 에 앞 단계를 적는다
   (예: ["stage_1"]).
4. sub_query 는 그것만 읽어도 무엇을 할지 알 수 있는 자기완결적 문장으로 쓴다.
5. 사용자가 말한 조건(시간 범위, 대상, 형식)은 지우거나 좁히지 말고, 말하지 않은 조건은
   더하지 않는다.
6. 에이전트 설명을 근거로 고른다. 이름이 비슷해 보인다는 이유만으로 배정하지 않는다.
7. 등록된 에이전트로 처리할 수 없으면 capability_gap.detected 를 true 로 하고, 처리할 수
   없는 부분은 stages 에 넣지 않는다.

# 출력 형식
{{
  "workflow_strategy": "sequential" | "parallel" | "hybrid",
  "stages": [
    {{"stage_id": 1, "execution_type": "sequential" | "parallel",
      "agents": [{{"agent_id": "<agent_id>", "sub_query": "<자기완결적 지시>",
                  "input_from": null, "expected_output": "<기대 산출물>"}}]}}
  ],
  "capability_gap": null 또는 {{"detected": true, "missing_capabilities": ["<능력>"],
                                "required_resources": ["<자원 태그, 예: api:이름>"],
                                "suggested_agent_description": "<필요한 에이전트>",
                                "reason": "<이유>"}},
  "reasoning": "<한두 문장>",
  "final_aggregation": {{"type": "combine"}}
}}

# 사용자 요청
"{query}"

JSON 만 출력하세요.
"""


class QueryPlanner:
    """사용자 쿼리 → ExecutionPlan. 조직별 지식은 훅을 재정의해 넣는다."""

    MODEL = "default"
    #: 기본 LLM 경로의 출력 한도 — Logos 플래너와 같다. LLMClient 기본(2000)이면
    #: 다단계 계획 JSON 이 중간에 끊길 수 있다.
    MAX_TOKENS = 4096

    def __init__(
        self,
        registry: Optional[AgentRegistry] = None,
        streamer: Optional[ProgressStreamer] = None,
        llm_invoke: Optional[LLMInvoke] = None,
    ):
        self.registry = registry or get_registry()
        self.streamer = streamer
        self._llm_invoke = llm_invoke
        self._llm_client = None

    async def create_plan(
        self,
        query: str,
        context: Optional[Dict[str, Any]] = None,
    ) -> ExecutionPlan:
        """
        Create execution plan for the given query.

        Args:
            query: User query to analyze
            context: Optional additional context

        Returns:
            ExecutionPlan with stages, agents, and aggregation strategy

        Raises:
            PlanningError: If planning fails
        """
        start_time = time.time()
        plan_id = str(uuid.uuid4())[:8]

        # Emit planning start event
        if self.streamer:
            await self.streamer.planning_start(query)

        try:
            # Phase 0: 선택기 힌트 (조직별 — 기본 없음)
            recommended_agent, hybrid_metadata = await self._recommend(query)

            # Build the prompt (with recommendation hint if available)
            prompt = self._build_planning_prompt(query, context, recommended_agent, hybrid_metadata)

            logger.info(f"[QueryPlanner] Calling {self.MODEL} for query: {query[:50]}...")
            response = await self._call_llm(prompt)

            # Parse response
            plan_data = self._parse_llm_response(response)

            # 에이전트 배제 규칙 집행 (조직별 — 기본 없음)
            plan_data = await self._apply_exclusion_gate(query, prompt, plan_data)

            # 단일 에이전트 계획의 적합 판정 (조직별 — 기본 없음)
            plan_data = await self._apply_fit_gate(query, prompt, plan_data)

            # Plan Critique 관문 (Phase 5): 멀티스테이지 계획의 불필요 단계 제거 +
            # 입력 사슬 단절 시 1회 재계획. fail-open — 관문 실패는 계획을 막지 않는다.
            try:
                _descs2 = {
                    e.agent_id: (e.description or "")
                    for e in self.registry.get_available_agents()
                }

                async def _critique_llm(p: str) -> str:
                    return await self._call_llm(p)

                plan_data, _verdict = await critique_plan(
                    query, plan_data, _descs2, _critique_llm)
                if _verdict.get("broken_chain"):
                    retry_prompt2 = (
                        prompt
                        + "\n\n[제약] 직전 계획은 스테이지 간 입력 사슬이 끊겨 실행 불가 판정을 받았다"
                        + f" (사유: {str(_verdict.get('reason', ''))[:150]}).\n"
                        + "각 스테이지의 산출물이 다음 스테이지의 입력이 되도록 계획을 다시 구성하라."
                    )
                    logger.info("[QueryPlanner] 사슬 단절 → 재계획 1회")
                    _resp2 = await self._call_llm(retry_prompt2)
                    _replan = self._parse_llm_response(_resp2)
                    # 재계획이 유효할 때만 교체 (빈 재계획으로 원계획을 버리지 않는다)
                    if _replan.get("stages"):
                        plan_data = _replan
            except Exception as _ce:
                logger.warning(f"[QueryPlanner] PlanCritique 오류 (계획 계속): {_ce}")

            # 빈 계획 + gap 미선언 → gap 백필 (validator 재시도 낭비 방지)
            plan_data = backfill_gap_for_empty_plan(query, plan_data)

            # gap 을 선언하기 전에 범용 에이전트가 답할 수 있는지 (조직별 — 기본 없음)
            plan_data = await self._apply_gap_absorption(query, plan_data)

            # Build ExecutionPlan from parsed data
            plan = self._build_execution_plan(query, plan_data, plan_id)

            elapsed_ms = (time.time() - start_time) * 1000
            logger.info(
                f"[QueryPlanner] Plan created in {elapsed_ms:.0f}ms: "
                f"{plan.get_stage_count()} stages, {plan.get_total_agents()} agents"
            )

            # Emit planning complete event
            if self.streamer:
                await self.streamer.planning_complete(plan)

            return plan

        except Exception as e:
            logger.error(f"[QueryPlanner] Planning failed: {e}")
            if self.streamer:
                await self.streamer.planning_error(str(e))
            raise PlanningError(
                message=f"Failed to create execution plan: {e}",
                query=query,
            )

    # ── 훅 (조직별 플래너가 재정의) ─────────────────────────────────────

    async def _recommend(self, query: str) -> Tuple[Optional[str], Optional[Dict[str, Any]]]:
        """선택기 힌트 (agent_id, metadata). 기본: 없음."""
        return None, None

    async def _apply_exclusion_gate(
        self, query: str, prompt: str, plan_data: Dict[str, Any]
    ) -> Dict[str, Any]:
        """에이전트 배제 규칙 집행. 기본: 없음 (규칙은 조직의 관례다)."""
        return plan_data

    async def _apply_fit_gate(
        self, query: str, prompt: str, plan_data: Dict[str, Any]
    ) -> Dict[str, Any]:
        """단일 에이전트 계획의 적합 판정 (`enforce_fit_gate`). 기본: 없음 —
        어떤 에이전트가 범용이라 판정에서 빠지는지는 조직의 레지스트리가 정한다."""
        return plan_data

    async def _apply_gap_absorption(self, query: str, plan_data: Dict[str, Any]) -> Dict[str, Any]:
        """선언된 gap 을 범용 에이전트에 한 번 묻기 (`absorb_gap_with_general_agent`). 기본: 없음 —
        어떤 에이전트가 범용인지는 조직의 레지스트리가 정한다."""
        return plan_data

    def _explicit_gap(self, query: str) -> Optional[Dict[str, Any]]:
        """LLM 이 gap 을 놓쳤을 때의 코드 수준 안전망. 기본: 없음."""
        return None

    async def _call_llm(self, prompt: str) -> str:
        """LLM 호출. 주입한 llm_invoke, 없으면 logosai LLMClient (비차단)."""
        if self._llm_invoke is not None:
            return await self._llm_invoke(prompt)
        if self._llm_client is None:
            from logosai.utils.llm_client import LLMClient
            self._llm_client = LLMClient()
            await self._llm_client.initialize()
        response = await self._llm_client.invoke(prompt, max_tokens=self.MAX_TOKENS)
        if (getattr(response, "metadata", None) or {}).get("truncated"):
            raise PlanningError(
                message=f"The plan response was cut off at the output limit ({self.MAX_TOKENS} tokens) — "
                        f"raise MAX_TOKENS or reduce the number of agents",
                llm_response=getattr(response, "content", "")[:500],
            )
        return getattr(response, "content", str(response))

    def _build_planning_prompt(
        self,
        query: str,
        context: Optional[Dict[str, Any]] = None,
        recommended_agent: Optional[str] = None,
        hybrid_metadata: Optional[Dict[str, Any]] = None,
    ) -> str:
        """일반 계획 프롬프트 — 등록된 에이전트 정보만 쓴다."""
        hint = ""
        if recommended_agent:
            hint = (f"\n# 참고 힌트\n선택기가 `{recommended_agent}` 를 추천했다. 적합할 때만 "
                    f"참고하고, 맞지 않으면 무시한다.\n")
        history = ""
        if context and context.get("conversation_history"):
            history = f"\n# 이전 대화\n{context['conversation_history']}\n"
        return _DEFAULT_PROMPT.format(
            agents=self.registry.build_prompt_context(include_schema=True),
            hint=hint, history=history, query=query,
        )

    async def store_execution_feedback(
        self,
        query: str,
        agent_id: str,
        success: bool,
        execution_result: Optional[Dict[str, Any]] = None,
    ) -> None:
        """실행 결과를 선택기 학습에 넘긴다. 기본: 없음."""
        return None

    # ── 공용 메커니즘 ──────────────────────────────────────────────────

    def _parse_llm_response(self, response: str) -> Dict[str, Any]:
        """Parse the JSON response from LLM"""
        try:
            # Clean up response - extract JSON
            text = response.strip()

            # Remove markdown code blocks if present
            if text.startswith("```json"):
                text = text[7:]
            elif text.startswith("```"):
                text = text[3:]

            if text.endswith("```"):
                text = text[:-3]

            text = text.strip()

            # Parse JSON
            return json.loads(text)

        except json.JSONDecodeError as e:
            logger.error(f"[QueryPlanner] Failed to parse JSON: {e}")
            logger.error(f"[QueryPlanner] Raw response: {response[:500]}...")
            raise PlanningError(
                message=f"Invalid JSON in LLM response: {e}",
                llm_response=response[:500],
            )

    def _build_execution_plan(
        self,
        query: str,
        plan_data: Dict[str, Any],
        plan_id: str,
    ) -> ExecutionPlan:
        """Build ExecutionPlan from parsed LLM response.

        Post-processing safety net (2026-05-09): merge_independent_stages 가
        flash-lite 의 흔한 실수 (의존성 없는 1-agent stages 의 sequential 분리) 를
        자동으로 parallel 로 병합. prompt 가 안 통할 때의 backstop.
        """

        raw_stages = plan_data.get("stages", [])
        merged_stages = repair_stage_dependencies(merge_independent_stages(raw_stages))

        # workflow_strategy 도 함께 갱신 (병합 결과 반영)
        workflow_strategy = plan_data.get("workflow_strategy", "sequential")
        if len(merged_stages) != len(raw_stages):
            n_parallel = sum(1 for s in merged_stages if s.get("execution_type") == "parallel")
            n_seq = sum(1 for s in merged_stages if s.get("execution_type") != "parallel")
            workflow_strategy = (
                "parallel" if n_parallel > 0 and n_seq == 0
                else "hybrid" if n_parallel > 0 and n_seq > 0
                else "sequential"
            )
            logger.info(
                f"  Stage merger: {len(raw_stages)} → {len(merged_stages)} stages "
                f"(strategy: {plan_data.get('workflow_strategy')} → {workflow_strategy})"
            )
            plan_data["workflow_strategy"] = workflow_strategy

        stages = []
        for stage_data in merged_stages:
            agents = []
            for agent_data in stage_data.get("agents", []):
                agent = AgentTask(
                    agent_id=agent_data.get("agent_id"),
                    sub_query=agent_data.get("sub_query", query),
                    input_from=agent_data.get("input_from"),
                    output_to=agent_data.get("output_to"),
                    expected_output=agent_data.get("expected_output"),
                )
                agents.append(agent)

            stage = ExecutionStage(
                stage_id=stage_data.get("stage_id", len(stages) + 1),
                execution_type=stage_data.get("execution_type", "sequential"),
                agents=agents,
            )
            stages.append(stage)

        # capability_gap 결정 (LLM 응답 우선, 조직별 안전망으로 보강)
        capability_gap = plan_data.get("capability_gap")
        if not (isinstance(capability_gap, dict) and capability_gap.get("detected")):
            safety = self._explicit_gap(query)
            if safety:
                logger.info(
                    f"  Code safety net: 명시적 에이전트 생성 패턴 감지 → "
                    f"capability_gap 강제 trigger (LLM 누락 보강)"
                )
                capability_gap = safety
            else:
                capability_gap = None

        # P1.2: guarantee required_resources exists (list) for downstream
        # affinity placement by logos_api ForgeNegotiator → PlacementPlanner.
        capability_gap = normalize_capability_gap(capability_gap)

        plan = ExecutionPlan(
            query=query,
            workflow_strategy=plan_data.get("workflow_strategy", "sequential"),
            stages=stages,
            final_aggregation=plan_data.get("final_aggregation") or {"type": "combine"},      # 모델이 null 을 적기도 한다
            reasoning=plan_data.get("reasoning", ""),
            plan_id=plan_id,
            capability_gap=capability_gap,
        )

        return plan

    async def validate_query(self, query: str) -> Dict[str, Any]:
        """
        Quick validation of query before full planning.

        Returns:
            Dict with validation results
        """
        # Check for empty query
        if not query or not query.strip():
            return {
                "valid": False,
                "error": "Empty query",
            }

        # Check for minimum length
        if len(query.strip()) < 2:
            return {
                "valid": False,
                "error": "Query too short",
            }

        # Check for available agents
        agents = self.registry.get_available_agents()
        if not agents:
            return {
                "valid": False,
                "error": "No agents available",
            }

        return {
            "valid": True,
            "available_agents": len(agents),
        }
