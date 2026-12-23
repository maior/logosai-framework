"""ReActMixin — ReAct Loop (Think → Act → Observe).

agent.py에서 분리. 사용하는 인스턴스 변수:
  self._llm: LLMClient (lazy)
  self.initialized: bool
  self.logger: Logger
의존: MemoryMixin.recall_as_context()
"""

from __future__ import annotations

import asyncio
from typing import Dict, Any, Optional, List


def llm_call_timeout(llm):
    # 지연 import — 모듈 최상단에서 llm_client 를 부르면 utils/__init__ → agent 순환에 걸린다.
    from ..utils.llm_client import llm_call_timeout as _t
    return _t(llm)


class ReActMixin:
    """ReAct 패턴 — Thought/Action/Observation 루프."""

    async def react(
        self,
        query: str,
        tools: List[Dict] = None,
        tool_executors: Dict[str, Any] = None,
        system_prompt: str = "",
        max_steps: int = 5,
        context: Optional[Dict[str, Any]] = None,
    ) -> 'AgentResponse':
        """ReAct loop: Reasoning + Acting with explicit thought/observation steps.

        Each step:
          1. THINK: LLM reasons about what to do next
          2. ACT: Execute a tool or generate final answer
          3. OBSERVE: Evaluate tool result, decide if more steps needed
        """
        from ..agent_types import AgentResponse, AgentResponseType
        # 지연 import: 모듈 최상단에서 하면 utils/__init__ → agent 순환에 걸린다.
        from ..utils.guardrails import HarnessBudgetExceeded

        if not self.initialized:
            await self.initialize()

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

        memory_context = await self.recall_as_context(query, top_k=3)

        react_system = system_prompt or "당신은 문제를 단계적으로 해결하는 AI 에이전트입니다."
        if memory_context:
            react_system += f"\n\n{memory_context}\n"
        if tools and tool_executors:
            # 도구가 함수 호출로 주어질 때는 "Action:" 줄을 요구하지 않는다. 요구하면 모델이 그 줄에 호출을
            # 글로 쓴다 — 실모델이 4회 중 4회 `Action: print(default_api.lookup_order(...))` 라고 쓰고
            # 함수는 부르지 않았다(2026-11-17). 행동은 함수 호출 그 자체다.
            react_system += """

Work step by step.

- To find something out, call one of the provided functions. A function call is the action:
  do not write the call as text, and do not write an "Action:" line.
- You may write one short line starting with "Thought:" before a function call.
- When you have what you need, reply in exactly this form:

Thought: [summary of reasoning]
Final Answer: [your complete answer to the user]

If no function is needed, give the Final Answer directly."""
        else:
            react_system += """

You must follow the ReAct pattern strictly:

1. **Thought**: Analyze what you know and what you need to find out. Write your reasoning.
2. **Action**: If you have enough info, provide the final answer.

When you have the final answer, respond with:
Thought: [summary of reasoning]
Final Answer: [your complete answer to the user]

Always think step by step. Never skip the Thought step."""

        messages = [{"role": "system", "content": react_system}]
        messages.append({"role": "user", "content": query})

        from .tool_use import tool_turn, tool_answer, loop_span, tool_timeout
        import time as _clock
        _loop_t0 = _clock.time()
        trace = []
        tools = tools or []
        tool_executors = tool_executors or {}
        content = ""
        llm_error = None          # 모델 호출이 실패한 사유 — 실패를 성공으로 돌려주지 않는다

        for step in range(max_steps):
            import time as _time_mod
            _step_t0 = _time_mod.time()
            try:
                if tools and tool_executors:
                    response = await asyncio.wait_for(
                        llm.invoke_with_tools(messages, tools=tools), timeout=llm_call_timeout(llm)
                    )
                else:
                    response = await asyncio.wait_for(
                        llm.invoke_messages(messages), timeout=llm_call_timeout(llm)
                    )
            except HarnessBudgetExceeded:
                raise  # 예산 초과는 '실패한 LLM 호출'이 아니다 — 삼키면 하네스 차단이 정상 답으로 둔갑한다
            except (asyncio.TimeoutError, Exception) as e:
                self.logger.warning(f"ReAct step {step} failed: {e}")
                llm_error = f"{type(e).__name__}: {e}" if str(e) else type(e).__name__
                break

            content = response.content or ""

            thought = ""
            if "Thought:" in content:
                thought = content.split("Thought:")[-1].split("Action:")[0].split("Final Answer:")[0].strip()

            # 함수 호출이 있으면 그 턴은 행동이다 — 같이 온 글에 "Final Answer:" 가 있어도(실모델은 빈 채로
            # 붙여 보냈다) 끝난 것이 아니다. 그리고 내용 없는 Final Answer 는 답이 아니다(아래 되묻기로 간다).
            _final_text = content.split("Final Answer:")[-1].strip() if "Final Answer:" in content else ""
            if _final_text and not response.has_tool_calls:
                final = _final_text
                trace.append({"step": step + 1, "type": "final", "thought": thought, "answer": final})
                try:
                    from ..utils.trace_span import TraceSpan
                    TraceSpan.record(
                        name=f"react.final(step{step+1})",
                        started_at=_step_t0,
                        agent_id=getattr(self, 'id', self.__class__.__name__),
                        input_text=f"Thought: {thought}",
                        output=final[:200],
                        stage="harness_react",
                        metadata={"step": step + 1, "type": "final"},
                    )
                except Exception:
                    pass
                return AgentResponse(
                    type=AgentResponseType.SUCCESS,
                    content={"answer": final, "steps": len(trace), "trace": trace},
                    message="ReAct completed",
                )

            if response.has_tool_calls:
                # 호출은 구조로 남긴다 — "Action: f({...})" 라는 글로 되먹이면 모델이 다음 호출을 글로 쓴다
                turn = tool_turn(response, content=f"Thought: {thought}" if thought else content)
                messages.append(turn)
                for tc, call in zip(response.tool_calls, turn["tool_calls"]):
                    trace.append({"step": step + 1, "type": "tool_call", "thought": thought, "tool": tc.name, "args": tc.args})

                    executor = tool_executors.get(tc.name)
                    if executor:
                        try:
                            result = await asyncio.wait_for(
                                executor(**tc.args) if asyncio.iscoroutinefunction(executor)
                                else asyncio.to_thread(executor, **tc.args),
                                timeout=tool_timeout(),
                            )
                            result_str = str(result)
                        except asyncio.TimeoutError:  # str(e) 가 빈 문자열이다
                            result_str = f"Error: '{tc.name}' timed out after {tool_timeout():g} seconds"
                        except Exception as e:
                            result_str = f"Error: {e}"
                    else:
                        result_str = f"Tool '{tc.name}' not available"

                    trace.append({"step": step + 1, "type": "observation", "tool": tc.name, "result": result_str[:300]})
                    self.logger.info(f"  ReAct [{step+1}] {tc.name} → {result_str[:60]}")
                    try:  # 여정: Think→Act→Observe 한 사이클을 span으로 기록
                        from ..utils.trace_span import TraceSpan
                        TraceSpan.record(
                            name=f"react.step{step+1}({tc.name})",
                            started_at=_step_t0,
                            agent_id=getattr(self, 'id', self.__class__.__name__),
                            input_text=f"Thought: {thought}",
                            output=result_str[:200],
                            stage="harness_react",
                            metadata={"tool": tc.name, "step": step + 1},
                        )
                    except Exception:
                        pass

                    messages.append(tool_answer(call, result_str))
                continue

            if content.strip() and ("Thought:" in content or "Action:" in content):
                # 이 형식의 표지(Thought/Action)만 있고 도구 호출도 "Final Answer:" 도 없다 — 아직 답이 아니다.
                # 예전엔 이것을 최종 답으로 돌려줬다(실모델: "Thought: … lookup_order 를 써야 한다" 가 SUCCESS).
                # 말의 내용은 보지 않는다. 한 단계를 쓰고 되묻는다; 끝내 안 끝내면 단계 한도에서 ERROR 가 된다.
                trace.append({"step": step + 1, "type": "incomplete", "thought": thought})
                loop_span(self, "react.incomplete", _step_t0, "harness_react", True, content, step=step + 1)
                messages.append({"role": "assistant", "content": content})
                names = ", ".join(t["name"] for t in tools)
                messages.append({"role": "user", "content": (
                    "[Check] That reply called no tool and has no 'Final Answer:'. "
                    + (f"Tools available: {names}. Call one now, or reply " if names else "Reply ")
                    + "with 'Final Answer: <your answer>'.")})
                content = ""
                continue

            if content.strip():
                trace.append({"step": step + 1, "type": "final", "thought": thought, "answer": content})
                try:
                    from ..utils.trace_span import TraceSpan
                    TraceSpan.record(
                        name=f"react.final(step{step+1})",
                        started_at=_step_t0,
                        agent_id=getattr(self, 'id', self.__class__.__name__),
                        input_text=f"Thought: {thought}",
                        output=content[:200],
                        stage="harness_react",
                        metadata={"step": step + 1, "type": "final"},
                    )
                except Exception:
                    pass
                clean = content
                for marker in ["Thought:", "Action:", "Observation:"]:
                    if marker in clean:
                        clean = clean.split("Final Answer:")[-1] if "Final Answer:" in clean else clean
                return AgentResponse(
                    type=AgentResponseType.SUCCESS,
                    content={"answer": clean.strip(), "steps": len(trace), "trace": trace},
                    message="ReAct completed",
                )

        # 여기까지 왔으면 최종 답이 없다 — 모델 호출이 실패했거나 단계 한도 안에 끝내지 못했다.
        # 예전엔 둘 다 SUCCESS("추론 단계를 초과했습니다.")로 돌려줬다.
        reason = (f"model call failed: {llm_error}" if llm_error
                  else f"no final answer within {max_steps} steps")
        loop_span(self, "react.no_answer", _loop_t0, "harness_react", False, reason,
                  cause="model_call_failed" if llm_error else "step_limit", steps=len(trace))
        return AgentResponse(
            type=AgentResponseType.ERROR,
            content={"answer": "", "error": reason, "steps": len(trace), "trace": trace, "partial": content},
            message=reason,
        )
