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
import logging
from typing import Dict, Any, Optional, List, TYPE_CHECKING


def llm_call_timeout(llm):
    # 지연 import — 모듈 최상단에서 llm_client 를 부르면 utils/__init__ → agent 순환에 걸린다.
    from ..utils.llm_client import llm_call_timeout as _t
    return _t(llm)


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

    def register_tool(self, name: str, description: str, executor, parameters: Dict = None):
        """Register a tool that this agent can use autonomously.

        Args:
            name: Tool name (unique)
            description: What the tool does (LLM reads this)
            executor: Async or sync callable
            parameters: {param_name: {"type": "string", "description": "..."}}
        """
        self._tools = [t for t in self._tools if t["name"] != name]
        self._tools.append({
            "name": name,
            "description": description,
            "parameters": parameters or {},
        })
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
    ) -> 'AgentResponse':
        """Run agent with tool use loop.

        LLM decides which tools to use, executes them, observes results,
        and repeats until it has enough information to answer.
        """
        from ..agent_types import AgentResponse, AgentResponseType
        # 지연 import: 모듈 최상단에서 하면 utils/__init__ → agent 순환에 걸린다.
        from ..utils.guardrails import HarnessBudgetExceeded

        if not self.initialized:
            await self.initialize()

        # Ensure LLM
        llm = getattr(self, '_llm', None)
        if not llm:
            try:
                from ..utils.llm_client import LLMClient
                from ..config.llm_defaults import get_default_provider, get_default_model
                llm = LLMClient(provider=get_default_provider(), model=get_default_model())
                await llm.initialize()
                self._llm = llm
            except Exception as e:
                return AgentResponse(
                    type=AgentResponseType.ERROR,
                    content={"answer": f"LLM 초기화 실패: {e}"},
                    message=str(e),
                )

        # Auto-inject relevant memories
        memory_context = await self.recall_as_context(query, top_k=3)

        # Build messages
        messages = []
        sys_content = system_prompt or ""
        if memory_context:
            sys_content += f"\n\n{memory_context}"
        # Approved playbooks. Empty unless LOGOSAI_PLAYBOOKS is on and a person approved something for
        # this agent. Default: ask one narrow question, put the body of the playbook that fits into the
        # prompt (a small model rarely opens a listed playbook by itself — 2 of 12 against 11 of 12).
        # LOGOSAI_PLAYBOOK_MODE=index keeps the older form: one line each, body through a view tool.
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
        if sys_content:
            messages.append({"role": "system", "content": sys_content})
        messages.append({"role": "user", "content": query})

        # Context window management
        from ..utils.context_manager import ContextManager
        budget = input_budget(llm)
        ctx_mgr = ContextManager(max_tokens=budget or 0)

        # Tool use loop
        import time as _clock
        _loop_t0 = _clock.time()
        response = None
        llm_error = None          # 모델 호출이 실패한 사유 — 실패를 성공으로 돌려주지 않는다
        tool_called = False
        first_answer = ""
        # 도구를 줬는데 첫 답에 도구 호출이 없으면 한 번 되묻는다. 실모델이 "조회하겠습니다" 라고만
        # 쓰고 끝낸 것이 4회 중 3회였다(2026-11-17). 말의 내용으로는 판정하지 않는다 — 구조(도구가 있고,
        # 아직 하나도 안 불렀다)만 본다. 도구가 필요 없던 답은 호출이 한 번 더 든다. 끄려면
        # LOGOSAI_TOOL_LOOP_CONFIRM=false.
        confirm_pending = bool(tools) and str(os.environ.get("LOGOSAI_TOOL_LOOP_CONFIRM", "true")).strip().lower() \
            not in ("0", "false", "no", "off")
        for iteration in range(max_iterations):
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
                return AgentResponse(
                    type=AgentResponseType.SUCCESS,
                    content={"answer": answer, "iterations": iteration + 1},
                    message="Tool use completed",
                )
            tool_called = True

            turn = tool_turn(response)
            messages.append(turn)
            for tc, call in zip(response.tool_calls, turn["tool_calls"]):
                executor = tool_executors.get(tc.name)
                if not executor:
                    messages.append(tool_answer(call, f"[Tool error: '{tc.name}' is not available]"))
                    self.logger.warning(f"Tool '{tc.name}' not found in executors")
                    continue

                if tc.name not in self._tool_metrics:
                    self._tool_metrics[tc.name] = {"calls": 0, "successes": 0, "failures": 0}
                self._tool_metrics[tc.name]["calls"] += 1

                import time as _time_mod
                _tool_t0 = _time_mod.time()
                try:
                    tool_result = await asyncio.wait_for(
                        executor(**tc.args) if asyncio.iscoroutinefunction(executor) else asyncio.to_thread(executor, **tc.args),
                        timeout=10,
                    )
                    tool_result_str = str(tool_result)

                    is_valid = bool(tool_result_str) and len(tool_result_str) > 1 and "Error:" not in tool_result_str
                    if is_valid:
                        self._tool_metrics[tc.name]["successes"] += 1
                        self.logger.info(f"  Tool [{tc.name}]: {tool_result_str[:80]}")
                    else:
                        self._tool_metrics[tc.name]["failures"] += 1
                        self.logger.warning(f"  Tool [{tc.name}] invalid result: {tool_result_str[:80]}")
                        tool_result_str = f"[Tool returned invalid result: {tool_result_str[:100]}. Try a different approach.]"

                except Exception as e:
                    self._tool_metrics[tc.name]["failures"] += 1
                    tool_result_str = f"[Tool error: {e}. Try a different approach or answer without this tool.]"
                    self.logger.warning(f"  Tool [{tc.name}] failed: {e}")

                try:  # 여정: 도구 호출 span (하네스 동작 가시화)
                    from ..utils.trace_span import TraceSpan
                    TraceSpan.record(
                        name=f"tool({tc.name})",
                        started_at=_tool_t0,
                        agent_id=getattr(self, 'id', self.__class__.__name__),
                        input_text=str(tc.args)[:200],
                        output=tool_result_str[:200],
                        success="error" not in tool_result_str.lower()[:30],
                        stage="harness_tool",
                        metadata={"tool": tc.name, "iteration": iteration + 1},
                    )
                except Exception:
                    pass

                messages.append(tool_answer(call, tool_result_str))

        # 여기까지 왔으면 최종 답이 없다 — 모델 호출이 실패했거나 반복 한도 안에 끝내지 못했다.
        # 예전엔 둘 다 SUCCESS 로 돌려줘서 호출자와 관측이 실패를 볼 수 없었다.
        reason = (f"model call failed: {llm_error}" if llm_error
                  else f"no final answer within {max_iterations} iterations")
        loop_span(self, "tool_loop.no_answer", _loop_t0, "harness_tool", False, reason,
                  cause="model_call_failed" if llm_error else "iteration_limit", tool_called=tool_called)
        return AgentResponse(
            type=AgentResponseType.ERROR,
            content={"answer": "", "error": reason, "iterations": max_iterations,
                     "partial": (response.content if response else "") or ""},
            message=reason,
        )
