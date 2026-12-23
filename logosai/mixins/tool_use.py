"""ToolUseMixin — 도구 등록 + Tool Use Loop.

agent.py에서 분리. 사용하는 인스턴스 변수:
  self._tools: List[Dict]
  self._tool_executors: Dict[str, Any]
  self._tool_metrics: Dict[str, Dict]
  self._llm: LLMClient (lazy)
  self.initialized: bool
  self.logger: Logger
"""

from __future__ import annotations

import asyncio
import os
import time
import logging
from typing import Dict, Any, Optional, List, TYPE_CHECKING

if TYPE_CHECKING:   # 반환 표기용 — 실행 때 가져오면 utils/__init__ → agent 순환에 걸린다
    from ..agent_types import AgentResponse


def llm_call_timeout(llm):
    # 지연 import — 모듈 최상단에서 llm_client 를 부르면 utils/__init__ → agent 순환에 걸린다.
    from ..utils.llm_client import llm_call_timeout as _t
    return _t(llm)


TOOL_TIMEOUT_DEFAULT = 10.0


def tool_timeout() -> float:
    """도구 한 번의 제한 시간(초) — LOGOSAI_TOOL_TIMEOUT. 기본 10.0.

    비었거나 숫자가 아니거나 0 이하이면 기본값 — 잘못 쓴 설정이 도구를 즉시
    끊거나(0) 무한정 기다리게 하지 않는다."""
    try:
        v = float(str(os.environ.get("LOGOSAI_TOOL_TIMEOUT", "")).strip())
    except ValueError:
        return TOOL_TIMEOUT_DEFAULT
    return v if 0 < v < float("inf") else TOOL_TIMEOUT_DEFAULT


def input_budget(llm) -> Optional[int]:
    """도구 루프가 모델에 보낼 수 있는 입력 토큰. 모르면 None — 자르지 않는다.

    예전엔 `llm.max_tokens`(출력 한도, 보통 4000)를 창 크기로 써서 입력을 3000 토큰에서 잘랐다. 창을 아는
    것은 온-프렘의 num_ctx 뿐이다(Ollama 는 넘치면 앞을 말없이 자른다 — 그 전에 우리가 고른다).
    클라우드 모델의 창은 알 수 없고 수십만 토큰이라, 모르는 채로 자르지 않는다.
    손으로 정하려면 LOGOSAI_TOOL_LOOP_INPUT_TOKENS."""
    forced = str(os.environ.get("LOGOSAI_TOOL_LOOP_INPUT_TOKENS", "")).strip()
    if forced.isdigit() and int(forced) > 0:
        return int(forced)
    num_ctx = getattr(llm, "num_ctx", None)
    if not isinstance(num_ctx, int) or num_ctx <= 0:
        return None
    reserve = getattr(llm, "max_tokens", None)
    reserve = reserve if isinstance(reserve, int) and reserve > 0 else 1000
    return max(num_ctx - reserve, num_ctx // 2)


def tool_turn(response, content: str = None) -> Dict[str, Any]:
    """모델이 도구를 부른 턴을 이력에 넣을 메시지로. 호출은 구조(tool_calls)로 남긴다 — 글로 되먹이면
    모델이 다음 호출을 글로 흉내 낸다. 같은 도구를 한 턴에 두 번 부르면 id 가 겹치므로 여기서 가른다."""
    calls, seen = [], set()
    for n, tc in enumerate(response.tool_calls):
        cid = getattr(tc, "id", "") or tc.name
        if cid in seen:
            cid = f"{cid}#{n}"
        seen.add(cid)
        calls.append({"name": tc.name, "args": tc.args, "id": cid})
    return {"role": "assistant", "content": (response.content or "") if content is None else content,
            "tool_calls": calls, "raw": getattr(response, "assistant_turn", None)}


def tool_answer(call: Dict[str, Any], content: str) -> Dict[str, Any]:
    return {"role": "tool", "name": call["name"], "tool_call_id": call["id"], "content": content}


def unanswered_calls(messages: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """마지막 도구 턴의 호출 가운데 답(tool 메시지)이 아직 없는 것. 재개가 여기서부터 이어 간다."""
    for i in range(len(messages) - 1, -1, -1):
        calls = messages[i].get("tool_calls")
        if calls:
            answered = {m.get("tool_call_id") for m in messages[i + 1:] if m.get("role") == "tool"}
            return [c for c in calls if c["id"] not in answered]
    return []


def loop_span(agent, name: str, started_at: float, stage: str, success: bool, output: str, **meta) -> None:
    """루프의 판정 지점을 span 으로 남긴다 — 되물음이 몇 번 일어났고 답 없이 끝난 것이 몇 번인지는
    로그가 아니라 관측에서 세어야 한다. 기록 실패가 루프를 건드리지 않는다."""
    try:
        from ..utils.trace_span import TraceSpan
        TraceSpan.record(name=name, started_at=started_at, agent_id=getattr(agent, "id", agent.__class__.__name__),
                         output=(output or "")[:200], success=success, stage=stage, metadata=meta)
    except Exception:
        pass


class ToolUseMixin:
    """도구 등록 및 Tool Use Loop 기능."""

    def _init_tool_use(self):
        """__init__에서 호출. 도구 관련 인스턴스 변수 초기화."""
        self._tools: List[Dict] = []
        self._tool_executors: Dict[str, Any] = {}
        self._tool_metrics: Dict[str, Dict] = {}

    def register_tool(self, name: str, description: str, executor, parameters: Dict = None,
                      requires_approval: bool = False):
        """Register a tool that this agent can use autonomously.

        Args:
            name: Tool name (unique)
            description: What the tool does (LLM reads this)
            executor: Async or sync callable
            parameters: {param_name: {"type": "string", "description": "..."}}
            requires_approval: the loop stops before this tool and waits for a person
                (``logosai runs approve``). Use it for tools that cannot be undone.
        """
        self._tools = [t for t in self._tools if t["name"] != name]
        spec = {
            "name": name,
            "description": description,
            "parameters": parameters or {},
        }
        if requires_approval:
            spec["requires_approval"] = True
        self._tools.append(spec)
        self._tool_executors[name] = executor
        self.logger.debug(f"Tool registered: {name} ({len(self._tools)} total)")

    def register_tool_object(self, tool) -> None:
        """Register a Tool dataclass or @tool_decorator result.

        agentic/tools.py의 Tool 객체를 직접 등록. Tool의 category, ToolParameter
        정보가 보존되어 LLM에게 더 정확한 도구 정보를 제공합니다.

        Args:
            tool: Tool dataclass instance (from agentic/tools.py or @tool_decorator)

        Example:
            from logosai.agentic.tools import Tool, ToolParameter, ToolCategory, tool_decorator

            # 방법 1: Tool 직접 생성
            tool = Tool(name="search", description="웹 검색",
                        category=ToolCategory.WEB_ACCESS, function=search_func,
                        parameters=[ToolParameter("query", "str", "검색어")])
            agent.register_tool_object(tool)

            # 방법 2: @tool_decorator
            @tool_decorator("calc", "계산기", ToolCategory.CALCULATION)
            async def calculator(expression: str) -> str: ...
            agent.register_tool_object(calculator)
        """
        # Tool의 parameters를 run_with_tools가 사용하는 dict 형식으로 변환
        params_dict = {}
        if hasattr(tool, 'parameters') and tool.parameters:
            for p in tool.parameters:
                params_dict[p.name] = {
                    "type": p.type,
                    "description": p.description,
                    "required": p.required,
                }

        # 카테고리 정보 보존
        category = ""
        if hasattr(tool, 'category'):
            category = tool.category.value if hasattr(tool.category, 'value') else str(tool.category)

        self._tools = [t for t in self._tools if t["name"] != tool.name]
        self._tools.append({
            "name": tool.name,
            "description": tool.description,
            "parameters": params_dict,
            "category": category,
        })
        self._tool_executors[tool.name] = tool.function
        self.logger.debug(f"Tool object registered: {tool.name} (category={category}, {len(self._tools)} total)")

    def register_builtin_tools(self):
        """Register all built-in tools (calculator, datetime, text)."""
        try:
            from ..tools import BUILTIN_TOOLS, BUILTIN_EXECUTORS
            for tool in BUILTIN_TOOLS:
                self._tools = [t for t in self._tools if t["name"] != tool["name"]]
                self._tools.append(tool)
            self._tool_executors.update(BUILTIN_EXECUTORS)
            self.logger.debug(f"Built-in tools registered: {[t['name'] for t in BUILTIN_TOOLS]}")
        except ImportError:
            self.logger.debug("Built-in tools not available")

    @property
    def has_tools(self) -> bool:
        return bool(self._tools)

    @property
    def tool_metrics(self) -> Dict[str, Dict]:
        """Get tool usage metrics: {tool_name: {calls, successes, failures}}."""
        return self._tool_metrics

    async def run_with_tools(
        self,
        query: str,
        tools: List[Dict],
        tool_executors: Dict[str, Any],
        system_prompt: str = "",
        max_iterations: int = 5,
        context: Optional[Dict[str, Any]] = None,
        run_id: Optional[str] = None,
    ) -> 'AgentResponse':
        """Run agent with tool use loop.

        LLM decides which tools to use, executes them, observes results,
        and repeats until it has enough information to answer.

        run_id: give one and the run is checkpointed after every tool, so ``resume(run_id)`` can
            carry on after the process died. Without it nothing is written. A tool marked
            ``requires_approval`` stops the run with a PENDING response until a person approves it;
            such a run gets an id by itself, because a stopped run has to be found again.
        """
        if not self.initialized:
            await self.initialize()

        llm, llm_failure = await self._tool_loop_llm()
        if llm_failure is not None:
            return llm_failure

        # Auto-inject relevant memories
        memory_context = await self.recall_as_context(query, top_k=3)

        # Build messages
        messages = []
        sys_content = system_prompt or ""
        # use_knowledge() 를 부른 에이전트만 갖는다: 찾은 문단에서만 답하고 문단 id 를 대라는 지시
        knowledge_rule = getattr(self, "knowledge_instruction", None)
        if isinstance(knowledge_rule, str) and knowledge_rule and knowledge_rule not in sys_content:
            sys_content += ("\n\n" if sys_content else "") + knowledge_rule
        if memory_context:
            sys_content += f"\n\n{memory_context}"
        # Approved playbooks. Empty unless LOGOSAI_PLAYBOOKS is on and a person approved something for
        # this agent. Default: ask one narrow question, put the body of the playbook that fits into the
        # prompt (a small model rarely opens a listed playbook by itself — 2 of 12 against 11 of 12).
        # LOGOSAI_PLAYBOOK_MODE=index keeps the older form: one line each, body through a view tool.
        followed = ""                # the playbook this loop put in the prompt, if any
        if hasattr(self, "select_playbook"):
            from .playbook import PLAYBOOK_TOOL, playbook_instructions, playbook_mode
            if playbook_mode() == "index":
                playbook_context = self.playbook_context()
                if playbook_context:
                    sys_content += f"\n\n{playbook_context}"
                    tools = list(tools) + [{
                        "name": PLAYBOOK_TOOL,
                        "description": "Read the full text of an approved playbook by name.",
                        "parameters": {"name": {"type": "string", "description": "playbook name from the list"}},
                    }]
                    tool_executors = {**tool_executors, PLAYBOOK_TOOL: self.playbook_view}
            else:
                chosen = await self.select_playbook(query, llm)
                if chosen is not None:
                    sys_content += ("\n\n" if sys_content else "") + playbook_instructions(chosen)
                    self._playbook_store().record_use(self.id, chosen.name)
                    followed = chosen.name
        if sys_content:
            messages.append({"role": "system", "content": sys_content})
        messages.append({"role": "user", "content": query})

        run = None
        from .. import experience
        if run_id is None and (any(t.get("requires_approval") for t in tools) or experience.enabled()):
            import uuid
            # 멈춘 실행은 다시 찾을 수 있어야 하고, 온톨로지에 남길 실행은 로컬 원본이 있어야 한다
            run_id = uuid.uuid4().hex[:12]
        if run_id:
            from ..agent_types import AgentResponse, AgentResponseType
            from ..checkpoints import CheckpointRejected, CheckpointStore, Run
            try:
                run = CheckpointStore().create(Run(
                    run_id=run_id, agent_id=str(getattr(self, "id", self.__class__.__name__)), query=query,
                    messages=messages, max_iterations=max_iterations, playbook=followed))
            except CheckpointRejected as e:
                return AgentResponse(type=AgentResponseType.ERROR,
                                     content={"answer": "", "error": str(e), "run_id": run_id}, message=str(e))
        response = await self._tool_loop(llm, messages, tools, tool_executors, max_iterations, run)
        if run is not None:
            await experience.export_runs()     # 온톨로지 주소가 있을 때만 보낸다; 실패해도 실행은 그대로다
        return response

    async def resume(self, run_id: str, tools: Optional[List[Dict]] = None,
                     tool_executors: Optional[Dict[str, Any]] = None) -> 'AgentResponse':
        """Carry on a checkpointed run: after a crash, or after a person decided on a waiting tool.

        Tools that already answered are not called again. A tool that was running when the process
        died is not called again by itself either: whether it took effect is unknown, so the run
        waits (PENDING, ``interrupted``) until a person approves running it again or rejects it.
        ``tools`` / ``tool_executors`` default to the ones registered on this agent.
        """
        from .. import experience
        from ..agent_types import AgentResponse, AgentResponseType
        from ..checkpoints import CheckpointStore

        await experience.export_runs()         # 명령줄에서 내린 승인·거절이 여기서 온톨로지로 간다

        def error(reason: str) -> 'AgentResponse':
            return AgentResponse(type=AgentResponseType.ERROR,
                                 content={"answer": "", "error": reason, "run_id": run_id}, message=reason)

        store = CheckpointStore()
        run = store.load(run_id)
        if run is None:
            return error(f"no run {run_id!r} to resume")
        if run.status == "done":
            return AgentResponse(type=AgentResponseType.SUCCESS,
                                 content={"answer": run.answer, "iterations": run.iteration, "run_id": run_id},
                                 message="Tool use completed")
        if run.status == "rejected":
            tool = (run.pending or {}).get("tool", "tool")
            why = f": {run.decision_reason}" if run.decision_reason else ""
            return error(f"'{tool}' was rejected by {run.decided_by}{why}")
        if run.status in ("failed", "expired"):
            return error(run.error or f"run {run_id!r} {run.status}")
        if run.status == "pending":
            return self._pending_response(run)

        if not self.initialized:
            await self.initialize()
        llm, llm_failure = await self._tool_loop_llm()
        if llm_failure is not None:
            return llm_failure
        tools = list(self._tools) if tools is None else tools
        tool_executors = dict(self._tool_executors) if tool_executors is None else tool_executors

        messages = run.messages
        if run.in_flight:
            # 이 도구를 부르던 중에 프로세스가 죽었다. 실제로 실행됐는지 알 수 없다 — 다시 부르면
            # 메일이 두 번 나갈 수 있고, 안 부르면 빠질 수 있다. 모델에 "결과 미확인"이라고 알려 봤더니
            # 실모델이 "환불 접수되었습니다, 접수번호는 [Tool result unknown…]" 이라고 답했다(2026-12-13).
            # 그래서 사람이 정한다: 승인하면 다시 부르고, 거절하면 실행이 실패로 끝난다.
            from ..checkpoints import approval_ttl
            call = next((c for m in messages for c in (m.get("tool_calls") or []) if c["id"] == run.in_flight),
                        None)
            run.in_flight = ""
            if call is not None:
                now = time.time()
                run.status, run.decided_by, run.decision_reason = "pending", "", ""
                run.pending = {"tool": call["name"], "args": call["args"] or {}, "call_id": call["id"],
                               "requested_at": now, "expires_at": now + approval_ttl(), "interrupted": True}
                store.save(run)
                loop_span(self, "tool_loop.pending", now, "harness_tool", True, call["name"],
                          run_id=run_id, tool=call["name"], interrupted=True)
                return self._pending_response(run)
            store.save(run)
        loop_span(self, "tool_loop.resumed", time.time(), "harness_tool", True, run.status,
                  run_id=run_id, iteration=run.iteration)
        response = await self._tool_loop(llm, messages, tools, tool_executors, run.max_iterations, run,
                                         start=run.iteration)
        await experience.export_runs()
        return response

    async def _tool_loop_llm(self):
        """(llm, None), or (None, an ERROR response) when no model can be set up."""
        llm = getattr(self, '_llm', None)
        if llm:
            return llm, None
        try:
            from ..utils.llm_client import LLMClient
            from ..config.llm_defaults import get_default_provider, get_default_model
            llm = LLMClient(provider=get_default_provider(), model=get_default_model())
            await llm.initialize()
            self._llm = llm
            return llm, None
        except Exception as e:
            from ..agent_types import AgentResponse, AgentResponseType
            return None, AgentResponse(
                type=AgentResponseType.ERROR,
                content={"answer": f"LLM 초기화 실패: {e}"},
                message=str(e),
            )

    @staticmethod
    def _pending_response(run) -> 'AgentResponse':
        from ..agent_types import AgentResponse, AgentResponseType
        waiting = run.pending or {}
        return AgentResponse(
            type=AgentResponseType.PENDING,
            content={"answer": "", "run_id": run.run_id,
                     "pending": {"tool": waiting.get("tool"), "args": waiting.get("args"),
                                 "expires_at": waiting.get("expires_at"),
                                 "interrupted": bool(waiting.get("interrupted"))}},
            message=(f"'{waiting.get('tool')}' was running when the run stopped; a person decides whether "
                     f"to run it again (run {run.run_id})" if waiting.get("interrupted")
                     else f"waiting for approval of '{waiting.get('tool')}' (run {run.run_id})"),
        )

    async def _tool_loop(self, llm, messages, tools, tool_executors, max_iterations, run=None, start: int = 0):
        """The loop itself. ``run`` is the checkpoint row, or None when the caller gave no run id."""
        from ..agent_types import AgentResponse, AgentResponseType
        # 지연 import: 모듈 최상단에서 하면 utils/__init__ → agent 순환에 걸린다.
        from ..utils.guardrails import HarnessBudgetExceeded

        store = None
        if run is not None:
            from ..checkpoints import CheckpointStore, approval_ttl
            store = CheckpointStore()

        def checkpoint(**changes) -> None:
            if run is None:
                return
            for key, value in changes.items():
                setattr(run, key, value)
            run.messages = messages
            store.save(run)

        # Context window management
        from ..utils.context_manager import ContextManager
        budget = input_budget(llm)
        ctx_mgr = ContextManager(max_tokens=budget or 0)

        # Tool use loop
        _loop_t0 = time.time()
        response = None
        llm_error = None          # 모델 호출이 실패한 사유 — 실패를 성공으로 돌려주지 않는다
        tool_called = any(m.get("tool_calls") for m in messages)   # 재개한 실행은 이미 불렀을 수 있다
        first_answer = ""
        # 도구를 줬는데 첫 답에 도구 호출이 없으면 한 번 되묻는다. 실모델이 "조회하겠습니다" 라고만
        # 쓰고 끝낸 것이 4회 중 3회였다(2026-11-17). 말의 내용으로는 판정하지 않는다 — 구조(도구가 있고,
        # 아직 하나도 안 불렀다)만 본다. 도구가 필요 없던 답은 호출이 한 번 더 든다. 끄려면
        # LOGOSAI_TOOL_LOOP_CONFIRM=false.
        confirm_pending = bool(tools) and str(os.environ.get("LOGOSAI_TOOL_LOOP_CONFIRM", "true")).strip().lower() \
            not in ("0", "false", "no", "off")
        for iteration in range(start, max_iterations):
            # 재개: 마지막 도구 턴에서 답이 아직 없는 호출부터 끝낸다. 답이 있는 호출은 여기 없으므로
            # 다시 불릴 수 없다.
            open_calls = unanswered_calls(messages) if run is not None else []
            if not open_calls:
                if budget:
                    messages = ctx_mgr.fit_messages(messages, max_tokens=budget, reserve_for_response=0,
                                                    keep_first_user=True)

                try:
                    response = await asyncio.wait_for(
                        llm.invoke_with_tools(messages, tools=tools),
                        timeout=llm_call_timeout(llm),
                    )
                except HarnessBudgetExceeded:
                    raise  # 예산 초과는 '실패한 LLM 호출'이 아니다 — 삼키면 하네스 차단이 정상 답으로 둔갑한다
                except (asyncio.TimeoutError, Exception) as e:
                    self.logger.warning(f"Tool loop LLM call failed (iter {iteration}): {e}")
                    llm_error = f"{type(e).__name__}: {e}" if str(e) else type(e).__name__
                    break

                if not response.has_tool_calls:
                    if confirm_pending and not tool_called:
                        confirm_pending = False
                        names = ", ".join(t["name"] for t in tools)
                        first_answer = response.content or ""
                        loop_span(self, "tool_loop.check", _loop_t0, "harness_tool", True, first_answer,
                                  tools_offered=len(tools), iteration=iteration + 1)
                        messages.append({"role": "assistant", "content": first_answer})
                        messages.append({"role": "user", "content": (
                            f"[Check] Tools available: {names}. If answering needs one of them, call it now. "
                            "If not, reply with your final answer.")})
                        continue
                    # 되물은 뒤에도 도구를 안 불렀으면 처음 답이 답이다. 되물음은 도구를 부를 기회일 뿐이고,
                    # 두 번째 문장을 쓰면 멀쩡한 직접 답이 나빠졌다(실모델 3/3: "모릅니다" → "무엇을 도와드릴까요?").
                    answer = first_answer if (first_answer.strip() and not tool_called) else response.content
                    checkpoint(status="done", answer=answer or "", iteration=iteration + 1)
                    content = {"answer": answer, "iterations": iteration + 1}
                    if run is not None:
                        content["run_id"] = run.run_id
                    return AgentResponse(
                        type=AgentResponseType.SUCCESS,
                        content=content,
                        message="Tool use completed",
                    )
                tool_called = True

                turn = tool_turn(response)
                messages.append(turn)
                open_calls = turn["tool_calls"]
                checkpoint(iteration=iteration)

            for call in open_calls:
                name, args = call["name"], call["args"] or {}
                executor = tool_executors.get(name)
                if not executor:
                    messages.append(tool_answer(call, f"[Tool error: '{name}' is not available]"))
                    self.logger.warning(f"Tool '{name}' not found in executors")
                    checkpoint()
                    continue

                # 승인은 그 호출 하나에 대한 것이다 — 같은 도구의 다음 호출은 다시 묻는다.
                approved = (run is not None and run.status == "approved"
                            and (run.pending or {}).get("call_id") == call["id"])
                if any(t["name"] == name and t.get("requires_approval") for t in tools):
                    if not approved:
                        if run is None:   # run_with_tools 는 이런 도구가 있으면 id 를 만든다 — 방어선
                            messages.append(tool_answer(call, f"[Tool error: '{name}' needs approval]"))
                            continue
                        now = time.time()
                        checkpoint(status="pending", decided_by="", decision_reason="", pending={
                            "tool": name, "args": args, "call_id": call["id"],
                            "requested_at": now, "expires_at": now + approval_ttl()})
                        loop_span(self, "tool_loop.pending", _loop_t0, "harness_tool", True, name,
                                  run_id=run.run_id, tool=name, iteration=iteration + 1)
                        return self._pending_response(run)

                if name not in self._tool_metrics:
                    self._tool_metrics[name] = {"calls": 0, "successes": 0, "failures": 0}
                self._tool_metrics[name]["calls"] += 1

                # 부르기 전에 먼저 적는다: 이 표시가 남은 채 재개되면 '실행 중에 죽었다'는 뜻이다.
                checkpoint(status="running", pending=None, in_flight=call["id"])
                _tool_t0 = time.time()
                try:
                    tool_result = await asyncio.wait_for(
                        executor(**args) if asyncio.iscoroutinefunction(executor) else asyncio.to_thread(executor, **args),
                        timeout=tool_timeout(),
                    )
                    tool_result_str = str(tool_result)

                    is_valid = bool(tool_result_str) and len(tool_result_str) > 1 and "Error:" not in tool_result_str
                    if is_valid:
                        self._tool_metrics[name]["successes"] += 1
                        self.logger.info(f"  Tool [{name}]: {tool_result_str[:80]}")
                    else:
                        self._tool_metrics[name]["failures"] += 1
                        self.logger.warning(f"  Tool [{name}] invalid result: {tool_result_str[:80]}")
                        tool_result_str = f"[Tool returned invalid result: {tool_result_str[:100]}. Try a different approach.]"

                except Exception as e:
                    self._tool_metrics[name]["failures"] += 1
                    if isinstance(e, asyncio.TimeoutError):  # str(e) 가 빈 문자열이다
                        e = f"'{name}' timed out after {tool_timeout():g} seconds"
                    tool_result_str = f"[Tool error: {e}. Try a different approach or answer without this tool.]"
                    self.logger.warning(f"  Tool [{name}] failed: {e}")

                try:  # 여정: 도구 호출 span (하네스 동작 가시화)
                    from ..utils.trace_span import TraceSpan
                    TraceSpan.record(
                        name=f"tool({name})",
                        started_at=_tool_t0,
                        agent_id=getattr(self, 'id', self.__class__.__name__),
                        input_text=str(args)[:200],
                        output=tool_result_str[:200],
                        success="error" not in tool_result_str.lower()[:30],
                        stage="harness_tool",
                        metadata={"tool": name, "iteration": iteration + 1},
                    )
                except Exception:
                    pass

                messages.append(tool_answer(call, tool_result_str))
                checkpoint(in_flight="")

            checkpoint(iteration=iteration + 1)   # 이 턴의 호출이 다 끝났다 — 재개하면 다음 모델 호출부터

        # 여기까지 왔으면 최종 답이 없다 — 모델 호출이 실패했거나 반복 한도 안에 끝내지 못했다.
        # 예전엔 둘 다 SUCCESS 로 돌려줘서 호출자와 관측이 실패를 볼 수 없었다.
        reason = (f"model call failed: {llm_error}" if llm_error
                  else f"no final answer within {max_iterations} iterations")
        loop_span(self, "tool_loop.no_answer", _loop_t0, "harness_tool", False, reason,
                  cause="model_call_failed" if llm_error else "iteration_limit", tool_called=tool_called)
        content = {"answer": "", "error": reason, "iterations": max_iterations,
                   "partial": (response.content if response else "") or ""}
        if run is not None:
            content["run_id"] = run.run_id
            if llm_error:
                checkpoint()                               # 모델 호출 실패는 다시 이어 갈 수 있다
                content["resumable"] = True
            else:
                checkpoint(status="failed", error=reason)
        return AgentResponse(
            type=AgentResponseType.ERROR,
            content=content,
            message=reason,
        )
