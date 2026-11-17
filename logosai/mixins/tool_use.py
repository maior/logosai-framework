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
        # Approved playbooks: one line each in the prompt, the body only when the model asks.
        # Empty unless LOGOSAI_PLAYBOOKS is on and a person approved something for this agent.
        playbook_context = self.playbook_context() if hasattr(self, "playbook_context") else ""
        if playbook_context:
            from .playbook import PLAYBOOK_TOOL
            sys_content += f"\n\n{playbook_context}"
            tools = list(tools) + [{
                "name": PLAYBOOK_TOOL,
                "description": "Read the full text of an approved playbook by name.",
                "parameters": {"name": {"type": "string", "description": "playbook name from the list"}},
            }]
            tool_executors = {**tool_executors, PLAYBOOK_TOOL: self.playbook_view}
        if sys_content:
            messages.append({"role": "system", "content": sys_content})
        messages.append({"role": "user", "content": query})

        # Context window management
        from ..utils.context_manager import ContextManager
        ctx_mgr = ContextManager(max_tokens=getattr(llm, 'max_tokens', 4000) or 4000)

        # Tool use loop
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
            messages = ctx_mgr.fit_messages(messages)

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

            for tc in response.tool_calls:
                executor = tool_executors.get(tc.name)
                if not executor:
                    messages.append({"role": "assistant", "content": f"[Tool call: {tc.name}({tc.args})]"})
                    messages.append({"role": "user", "content": f"[Tool error: '{tc.name}' is not available]"})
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

                messages.append({"role": "assistant", "content": f"[Tool call: {tc.name}({tc.args})]"})
                messages.append({"role": "user", "content": f"[Tool result: {tc.name}] {tool_result_str}"})

        # 여기까지 왔으면 최종 답이 없다 — 모델 호출이 실패했거나 반복 한도 안에 끝내지 못했다.
        # 예전엔 둘 다 SUCCESS 로 돌려줘서 호출자와 관측이 실패를 볼 수 없었다.
        reason = (f"model call failed: {llm_error}" if llm_error
                  else f"no final answer within {max_iterations} iterations")
        return AgentResponse(
            type=AgentResponseType.ERROR,
            content={"answer": "", "error": reason, "iterations": max_iterations,
                     "partial": (response.content if response else "") or ""},
            message=reason,
        )
