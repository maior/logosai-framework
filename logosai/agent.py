"""
LogosAI Agent Implementation

This module provides the base classes and utility functions for LogosAI agents.
Agentic 기능은 mixins/ 디렉토리에 역할별로 분리:
  - ToolUseMixin: 도구 등록 + Tool Use Loop
  - MemoryMixin: 영속 메모리 (PostgreSQL)
  - ReActMixin: ReAct 패턴 (Think→Act→Observe)
  - PlanningMixin: Goal 분해 + 실행
  - MultiAgentMixin: 에이전트 간 통신/위임/생성
"""

from __future__ import annotations

import asyncio
import logging
import os
from typing import Dict, Any, Optional, Union, List, Tuple, TYPE_CHECKING
from .agent_types import AgentType, AgentResponse, AgentResponseType
from .config import AgentConfig
from loguru import logger
from .mixins import ToolUseMixin, MemoryMixin, ReActMixin, PlanningMixin, MultiAgentMixin, HttpToolMixin, StandardExportMixin, PlaybookMixin

if TYPE_CHECKING:
    from .collaboration import CollaborationService, CollaborationResult, AgentCapability

# LLM 클라이언트는 함수 내부에서 지연 import (utils/__init__ 순환 방지)
# — 구 langchain 챗 래퍼 의존은 제거됨 (2026-07-08 L4 스윕)

from .agent_self_assessment import AgentSelfAssessment, SelfAssessmentResult
from .dialogue_protocol import SimpleDialogueProtocol, DialogueCapability, DialogueMessage, DialogueTurn

# Query optimization system is imported later (to avoid circular references)
optimize_query_for_agent = None
check_agent_suitability = None
OptimizerAgentType = None

def _lazy_import_query_optimizer():
    """Import query optimization module when needed"""
    global optimize_query_for_agent, check_agent_suitability, OptimizerAgentType
    if optimize_query_for_agent is None:
        try:
            from .query_optimizer import optimize_query_for_agent as _optimize, check_agent_suitability as _check, AgentType as _AgentType
            optimize_query_for_agent = _optimize
            check_agent_suitability = _check
            OptimizerAgentType = _AgentType
        except ImportError:
            logger.warning("Failed to load query optimization system")

# Logging setup
logger = logging.getLogger(__name__)

class LogosAIAgent(ToolUseMixin, MemoryMixin, ReActMixin, PlanningMixin, MultiAgentMixin, HttpToolMixin, StandardExportMixin, PlaybookMixin):
    """LogosAI Agent Base Class - Conditional Agentic AI Support

    Agentic 기능은 Mixin으로 분리되어 있음:
      ToolUseMixin  — register_tool, run_with_tools, has_tools
      MemoryMixin   — memorize, recall, recall_as_context, forget
      ReActMixin    — react()
      PlanningMixin — plan(), plan_stream()
      MultiAgentMixin — call_agent, delegate, spawn_agent
      PlaybookMixin — propose_playbook, playbook_context, playbook_view (approval is a person's, via the CLI)
    """

    def __init_subclass__(cls, **kwargs):
        """P0-1 (2026-07-06): 서브클래스가 정의한 process() 를 관측 래퍼로 자동
        감싼다 → 평범한 에이전트도 그냥 만들면 LogosPulse 에 뜬다(표준 default).
        opt-out: env LOGOSAI_AUTO_OBSERVE=false 또는 agent._auto_observe=False.
        직접 정의한 process 만 1회 래핑(상속분은 이미 래핑됨 — 이중 방지)."""
        super().__init_subclass__(**kwargs)
        try:
            proc = cls.__dict__.get("process")
            if proc is not None:
                from logosai.observability import observe_process
                cls.process = observe_process(proc)
        except Exception:  # noqa: BLE001 — 관측 배선 실패가 클래스 정의를 막지 않음
            pass
        # 2026-11-10: process_stream 도 하네스로 감싼다. process 만 감싸던 동안
        # 스트림은 타임아웃·예산 밖이었다(실측: 2초 한도에 4초 스트림 완주).
        # 신규 경로라 기본은 observe — LOGOSAI_HARNESS_NEW_PATHS 참고.
        try:
            stream = cls.__dict__.get("process_stream")
            if stream is not None:
                from logosai.observability import observe_stream
                cls.process_stream = observe_stream(stream)
        except Exception:  # noqa: BLE001
            pass

    def get_handoff(self, query=None, context=None):
        """멀티스테이지 핸드오프 표준 수신 — HandoffEnvelope 반환.

        dict context(previous_results)·직렬화 문자열("[이전 단계 결과]…")·
        data_points 를 한 계약으로 흡수한다. FORGE 생성물 포함 모든 에이전트의
        스테이지 수신 지점 (Agentic Upgrade Phase 1, 2026-07-15)."""
        from logosai.handoff import HandoffEnvelope
        return HandoffEnvelope.from_context(query, context)

    def __init__(self, config: AgentConfig):
        """Initialize agent

        Args:
            config: Agent configuration
        """
        self.config = config
        self.logger = logging.getLogger(__name__)
        self.initialized = False

        # Set agent ID and name
        self.id = getattr(config, 'agent_id', self.__class__.__name__)
        self.name = getattr(config, 'name', self.__class__.__name__)

        # Check if Agentic AI features should be enabled
        self._agentic_enabled = self._should_enable_agentic()

        # Initialize Agentic AI modules (conditional)
        self._agentic_core = None
        self._agentic_reasoning = None
        self._agentic_memory = None
        self._agentic_learning = None
        self._agentic_tools = None

        if self._agentic_enabled:
            self._init_agentic_features()

        # Initialize self-assessment system
        self._self_assessment = None
        self._init_self_assessment()

        # Initialize dialogue protocol
        self._dialogue_protocol = None
        self._init_dialogue_protocol()

        # Inter-agent collaboration service (injected by ACP server at runtime)
        self._collaboration_service: Optional[CollaborationService] = None

        # Mixin 초기화
        self._init_tool_use()       # ToolUseMixin: _tools, _tool_executors, _tool_metrics
        self._init_memory()         # MemoryMixin: _memory_store
        self._init_multi_agent()    # MultiAgentMixin: _agent_registry

        # Inter-agent collaboration service (injected by ACP server at runtime)
        self._collaboration_service: Optional[CollaborationService] = None

        # Stream callback for Human-in-the-Loop (SSE approval events)
        # Injected by ACP server's sse_handlers at runtime
        self._stream_callback = None
    
    def _should_enable_agentic(self) -> bool:
        """Determine whether to enable Agentic AI features"""
        if not hasattr(self.config, 'config') or not isinstance(self.config.config, dict):
            return False

        # Check explicit enable flag
        if self.config.config.get('enable_agentic'):
            return True

        # Check if agentic_config exists
        if 'agentic_config' in self.config.config:
            return True

        return False

    async def _execute_tool_for_core(self, tool_name: str, parameters: Dict) -> Any:
        """AgenticCore → agent 도구 실행 브릿지.

        AgenticCore.act()에서 requires_tool=True인 Action을 실행할 때 호출됨.
        agent의 _tool_executors에 등록된 실제 도구를 실행합니다.
        """
        executor = self._tool_executors.get(tool_name)
        if not executor:
            return f"Tool '{tool_name}' not registered"

        import asyncio
        if asyncio.iscoroutinefunction(executor):
            return await executor(**parameters)
        else:
            return await asyncio.to_thread(executor, **parameters)

    def _init_agentic_features(self):
        """Initialize Agentic AI features"""
        try:
            # Dynamically import Agentic modules
            from .agentic import (
                AgenticCore,
                AgenticReasoning,
                AgenticTools,
                AgenticMemory,
                AgenticLearning
            )

            agentic_config = self.config.config.get('agentic_config', {})

            # Initialize Core module — tool_executor로 실제 도구 실행 연결
            self._agentic_core = AgenticCore(
                agent_name=self.name,
                config=agentic_config,
                tool_executor=self._execute_tool_for_core,
            )

            # Initialize Reasoning module (only if reasoning_type exists)
            if agentic_config.get('reasoning_type'):
                self._agentic_reasoning = AgenticReasoning()

            # Initialize Memory module (only if memory_capacity > 0)
            memory_capacity = agentic_config.get('memory_capacity', 0)
            if memory_capacity > 0:
                self._agentic_memory = AgenticMemory(capacity=memory_capacity)

            # Initialize Learning module (only if learning_rate > 0)
            learning_rate = agentic_config.get('learning_rate', 0)
            if learning_rate > 0:
                self._agentic_learning = AgenticLearning(learning_rate=learning_rate)

            # Initialize Tools module (only if tools_enabled)
            if agentic_config.get('tools_enabled'):
                self._agentic_tools = AgenticTools()

            logger.info(f"✅ Agentic AI features enabled for {self.name}")

        except ImportError as e:
            logger.warning(f"Agentic AI modules not available: {e}")
            self._agentic_enabled = False
        except Exception as e:
            logger.error(f"Failed to initialize agentic features: {e}")
            self._agentic_enabled = False
    
    async def initialize(self) -> bool:
        """Initialize agent

        Returns:
            bool: Whether initialization was successful
        """
        self.initialized = True
        return True

    # ═══════════════════════════════════════════
    # Tool Registration
    # ═══════════════════════════════════════════

    # ToolUseMixin: register_tool, register_builtin_tools, has_tools, tool_metrics, run_with_tools → mixins/tool_use.py
    # MemoryMixin: memorize, recall, recall_as_context, forget, _ensure_memory → mixins/memory.py

    # ToolUseMixin: run_with_tools → mixins/tool_use.py

    # PlanningMixin: plan, plan_stream → mixins/planning.py
    # ReActMixin: react → mixins/react.py



    async def process(self, query: str, context: Optional[Dict[str, Any]] = None) -> AgentResponse:
        """Process query

        Args:
            query: Query to process
            context: Processing context

        Returns:
            AgentResponse: Processing result
        """
        if not self.initialized:
            await self.initialize()

        raise NotImplementedError("process method must be implemented.")

    async def process_stream(self, query: str, context: Optional[Dict[str, Any]] = None):
        """Streaming query processing - Returns intermediate results via AsyncGenerator

        Args:
            query: Query to process
            context: Processing context

        Yields:
            Dict[str, Any]: Streaming event
                - type: Event type (start, progress, chunk, complete, error)
                - data: Event data
                - timestamp: Event timestamp

        Example:
            async for event in agent.process_stream("query"):
                if event["type"] == "chunk":
                    logger.info(event["data"]["content"])
                elif event["type"] == "complete":
                    logger.info("Done:", event["data"]["result"])
        """
        import time

        if not self.initialized:
            await self.initialize()

        # Streaming start event
        yield {
            "type": "start",
            "data": {
                "agent_id": self.id,
                "agent_name": self.name,
                "query": query
            },
            "timestamp": time.time()
        }

        try:
            # Progress event
            yield {
                "type": "progress",
                "data": {
                    "stage": "processing",
                    "message": f"{self.name} is processing the query..."
                },
                "timestamp": time.time()
            }

            # Execute actual processing (can be overridden in subclasses)
            result = await self.process(query, context)

            # Split result into chunks for transmission (for long responses)
            if result.type == AgentResponseType.SUCCESS:
                content = result.content
                if isinstance(content, dict):
                    answer = content.get("answer", str(content))
                else:
                    answer = str(content)

                # Split long responses into chunks
                chunk_size = 500  # Split into 500 character chunks
                if len(answer) > chunk_size:
                    for i in range(0, len(answer), chunk_size):
                        chunk = answer[i:i + chunk_size]
                        yield {
                            "type": "chunk",
                            "data": {
                                "content": chunk,
                                "index": i // chunk_size,
                                "is_last": i + chunk_size >= len(answer)
                            },
                            "timestamp": time.time()
                        }
                        await asyncio.sleep(0.01)  # Slight delay for streaming effect
                else:
                    yield {
                        "type": "chunk",
                        "data": {
                            "content": answer,
                            "index": 0,
                            "is_last": True
                        },
                        "timestamp": time.time()
                    }

            # Complete event
            yield {
                "type": "complete",
                "data": {
                    "result": result.content,
                    "response_type": result.type.value if hasattr(result.type, 'value') else str(result.type),
                    "message": result.message,
                    "metadata": result.metadata
                },
                "timestamp": time.time()
            }

        except NotImplementedError:
            # If process() is not implemented
            yield {
                "type": "error",
                "data": {
                    "error": "process method is not implemented",
                    "error_type": "NotImplementedError"
                },
                "timestamp": time.time()
            }
        except Exception as e:
            # Error event
            yield {
                "type": "error",
                "data": {
                    "error": str(e),
                    "error_type": type(e).__name__
                },
                "timestamp": time.time()
            }

    def _init_self_assessment(self):
        """Initialize self-assessment system"""
        try:
            # Get LLM client
            llm_client = getattr(self, 'llm_client', None)

            # Create AgentSelfAssessment instance
            self._self_assessment = AgentSelfAssessment(
                agent_id=getattr(self.config, 'agent_id', self.__class__.__name__),
                agent_name=getattr(self.config, 'name', self.__class__.__name__),
                llm_client=llm_client
            )

            # Set agent capabilities (can be overridden in subclasses)
            capabilities = self.get_capabilities()
            if capabilities:
                self._self_assessment.set_capabilities(capabilities)

            # Set domain keywords (can be overridden in subclasses)
            domain_keywords = self.get_domain_keywords()
            if domain_keywords:
                self._self_assessment.set_domain_keywords(domain_keywords)

        except Exception as e:
            logger.warning(f"Failed to initialize self-assessment system: {e}")
            self._self_assessment = None

    def get_capabilities(self) -> List[str]:
        """
        Return list of agent capabilities
        Override in subclasses to define specific capabilities
        """
        return []

    def get_domain_keywords(self) -> Dict[str, List[str]]:
        """
        Return domain-specific keywords
        Override in subclasses to define specific domain keywords
        """
        return {}
    
    def _init_dialogue_protocol(self):
        """Initialize dialogue protocol"""
        try:
            # Create dialogue protocol instance
            self._dialogue_protocol = SimpleDialogueProtocol(
                agent_id=self.id,
                agent_name=self.name,
                auto_participate=True  # Participate in all dialogues by default
            )

            # Connect actual processing methods to dialogue protocol
            self._dialogue_protocol.on_dialogue_invite = self._on_dialogue_invite
            self._dialogue_protocol.on_dialogue_message = self._on_dialogue_message
            self._dialogue_protocol.generate_dialogue_response = self._generate_dialogue_response

            # Set dialogue capabilities
            self._dialogue_protocol.dialogue_capability = self.get_dialogue_capability()

            logger.info(f"Dialogue protocol initialized: {self.name}")

        except Exception as e:
            logger.warning(f"Failed to initialize dialogue protocol: {e}")
            self._dialogue_protocol = None

    # ─── Agent Collaboration ────────────────────────

    def set_collaboration_service(self, service: CollaborationService) -> None:
        """
        Inject collaboration service — called by ACP server when loading agent.

        Args:
            service: CollaborationService implementation
        """
        self._collaboration_service = service

    @property
    def can_collaborate(self) -> bool:
        """Whether collaboration is possible"""
        return self._collaboration_service is not None
    # Agent-to-Agent Communication (ACP built-in)
    # ═══════════════════════════════════════════




    # ═══════════════════════════════════════════
    # Human-in-the-Loop (SSE Bidirectional)
    # ═══════════════════════════════════════════

    async def request_approval(
        self,
        action: str,
        description: str,
        details: Optional[Dict[str, Any]] = None,
        timeout: int = 30,
    ) -> bool:
        """Request user approval before performing a risky action.

        Sends an approval_required SSE event to the frontend and waits
        for the user's response (approve/reject) via REST callback.

        Args:
            action: Action identifier (e.g., "send_email", "delete_file")
            description: Human-readable description of what will happen
            details: Preview data (e.g., email recipient, file path)
            timeout: Seconds to wait for response (default 30)

        Returns:
            True if approved, False if rejected/timeout/cancelled.

        Usage:
            approved = await self.request_approval(
                action="send_email",
                description="Send report to user@example.com",
                details={"to": "user@example.com", "subject": "Report"},
            )
            if approved:
                await self._send_email(...)
            else:
                return "사용자가 취소했습니다"
        """
        from .agentic.approval import ApprovalManager, InteractionRequest, InteractionType, ApprovalStatus

        interaction = InteractionRequest(
            type=InteractionType.APPROVAL,
            action=action,
            description=description,
            details=details or {},
            timeout_seconds=timeout,
            agent_id=self.id,
        )

        # If there's a streaming callback, emit the SSE event
        if hasattr(self, '_stream_callback') and self._stream_callback:
            try:
                await self._stream_callback(interaction.to_sse_event())
            except Exception as e:
                self.logger.warning(f"Failed to send approval SSE event: {e}")

        manager = ApprovalManager.get()
        result = await manager.request(interaction)
        return result.status == ApprovalStatus.APPROVED

    async def ask_user(
        self,
        question: str,
        options: Optional[List[str]] = None,
        timeout: int = 60,
    ) -> Optional[str]:
        """Ask the user a question and wait for their response.

        For CHOICE type (options provided): user selects from list.
        For INPUT type (no options): user types free text.

        Args:
            question: The question to ask
            options: List of choices (None = free text input)
            timeout: Seconds to wait (default 60)

        Returns:
            User's response string, or None if timeout/cancelled.

        Usage:
            # Choice
            lang = await self.ask_user(
                "어떤 언어로 번역할까요?",
                options=["영어", "일본어", "중국어"]
            )

            # Free text
            details = await self.ask_user("추가 정보를 입력해주세요")
        """
        from .agentic.approval import ApprovalManager, InteractionRequest, InteractionType, ApprovalStatus

        interaction = InteractionRequest(
            type=InteractionType.CHOICE if options else InteractionType.INPUT,
            action="ask_user",
            description=question,
            options=options or [],
            timeout_seconds=timeout,
            agent_id=self.id,
        )

        if hasattr(self, '_stream_callback') and self._stream_callback:
            try:
                await self._stream_callback(interaction.to_sse_event())
            except Exception as e:
                self.logger.warning(f"Failed to send ask_user SSE event: {e}")

        manager = ApprovalManager.get()
        result = await manager.request(interaction)

        if result.status == ApprovalStatus.APPROVED:
            return result.response
        return None

    # ═══════════════════════════════════════════
    # L3: Real-time Collaboration
    # ═══════════════════════════════════════════

    async def ask_opinion(
        self,
        agent_id: str,
        question: str,
        my_analysis: Optional[Dict[str, Any]] = None,
    ):
        """Ask another agent for their opinion on your analysis.

        Unlike call_agent() which just sends data and gets results,
        ask_opinion() shares your reasoning and asks for judgment.

        Usage:
            opinion = await self.ask_opinion(
                "analysis_agent",
                "이 데이터에서 3월 급등 패턴이 보이는데 계절적 요인일까?",
                my_analysis={"pattern": "3월마다 급등", "confidence": 0.6}
            )
            if opinion.agrees:
                proceed_with_analysis()
            else:
                reconsider(opinion.reasoning, opinion.suggestion)

        Returns:
            Opinion(agrees, confidence, reasoning, suggestion)
        """
        from .agent_types import Opinion

        if self._agent_registry is None:
            return Opinion(agent_id=agent_id, agrees=True, confidence=0.0,
                           reasoning="ACP 미연결 — 의견 교환 불가")

        target = self._agent_registry.get(agent_id)
        if not target:
            return Opinion(agent_id=agent_id, agrees=True, confidence=0.0,
                           reasoning=f"에이전트 '{agent_id}' 없음")

        caller_id = getattr(self, 'id', self.__class__.__name__)
        self.logger.info(f"ask_opinion: {caller_id} → {agent_id}: {question[:50]}")

        try:
            # L3 context: opinion request with caller's analysis
            context = {
                "_l3_type": "ask_opinion",
                "_caller_id": caller_id,
                "_caller_analysis": my_analysis or {},
                "_question": question,
            }
            result = await target.process(question, context)

            # Parse opinion from result
            if hasattr(result, 'content') and isinstance(result.content, dict):
                content = result.content
            elif isinstance(result, dict):
                content = result
            else:
                content = {"answer": str(result)}

            return Opinion(
                agent_id=agent_id,
                agrees=content.get("agrees", True),
                confidence=content.get("confidence", 0.5),
                reasoning=content.get("reasoning", content.get("answer", "")),
                suggestion=content.get("suggestion", ""),
            )
        except Exception as e:
            self.logger.warning(f"ask_opinion failed: {e}")
            return Opinion(agent_id=agent_id, agrees=True, confidence=0.0,
                           reasoning=f"의견 교환 실패: {e}")

    async def share_finding(
        self,
        finding: Dict[str, Any],
        relevant_agents: Optional[List[str]] = None,
    ):
        """Broadcast a finding to relevant agents during work.

        Unlike call_agent(), this is informational — you're not asking for
        a result, you're sharing something you discovered.

        Usage:
            await self.share_finding(
                {"type": "data_anomaly", "detail": "2026-03 매출 데이터 누락"},
                relevant_agents=["analysis_agent", "report_agent"]
            )

        Returns:
            List[Acknowledgment]
        """
        from .agent_types import Acknowledgment

        if self._agent_registry is None:
            return []

        caller_id = getattr(self, 'id', self.__class__.__name__)
        targets = relevant_agents or list(self._agent_registry.keys())
        results = []

        for aid in targets:
            if aid == caller_id:
                continue
            target = self._agent_registry.get(aid)
            if not target:
                continue

            try:
                context = {
                    "_l3_type": "share_finding",
                    "_caller_id": caller_id,
                    "_finding": finding,
                }
                # Non-blocking: don't wait for full processing
                if hasattr(target, '_on_finding'):
                    will_act = await target._on_finding(finding, caller_id)
                    results.append(Acknowledgment(agent_id=aid, received=True, will_act=will_act))
                else:
                    results.append(Acknowledgment(agent_id=aid, received=True, will_act=False))
            except Exception:
                results.append(Acknowledgment(agent_id=aid, received=False, will_act=False))

        self.logger.info(f"share_finding: {caller_id} → {len(results)} agents, "
                         f"will_act: {sum(1 for r in results if r.will_act)}")
        return results

    async def request_help(
        self,
        agent_id: str,
        task: str,
        reason: str,
    ):
        """Request help from another agent, explaining why you need it.

        Unlike call_agent() which is a command, request_help() is a
        request — the other agent can decline if it can't help.

        Usage:
            help = await self.request_help(
                "internet_agent",
                task="작년 3월 서울 날씨 데이터",
                reason="분석 중 계절 패턴 비교 필요, 내가 접근 못하는 데이터"
            )
            if help.available:
                use_data(help.result)
            else:
                find_alternative(help.reason)

        Returns:
            HelpResult(available, result, reason)
        """
        from .agent_types import HelpResult

        if self._agent_registry is None:
            return HelpResult(agent_id=agent_id, available=False,
                              reason="ACP 미연결")

        target = self._agent_registry.get(agent_id)
        if not target:
            return HelpResult(agent_id=agent_id, available=False,
                              reason=f"에이전트 '{agent_id}' 없음")

        caller_id = getattr(self, 'id', self.__class__.__name__)
        self.logger.info(f"request_help: {caller_id} → {agent_id}: {task[:50]} (reason: {reason[:50]})")

        try:
            context = {
                "_l3_type": "request_help",
                "_caller_id": caller_id,
                "_task": task,
                "_reason": reason,
            }
            result = await target.process(task, context)

            if hasattr(result, 'content') and isinstance(result.content, dict):
                answer = result.content.get("answer", "")
            elif isinstance(result, dict):
                answer = result.get("answer", str(result))
            else:
                answer = str(result)

            return HelpResult(
                agent_id=agent_id,
                available=True,
                result=answer,
            )
        except Exception as e:
            return HelpResult(agent_id=agent_id, available=False,
                              reason=f"도움 요청 실패: {e}")

    # ═══════════════════════════════════════════
    # L4: Learning Sharing
    # ═══════════════════════════════════════════
    # L5: Self-Evaluation (opt-in)
    # ═══════════════════════════════════════════

    async def self_evaluate(self, query: str, response: 'AgentResponse',
                            context: Optional[Dict[str, Any]] = None) -> float:
        """Evaluate the quality of own response before returning to user.

        Returns quality score (0.0 - 1.0). Higher = better.
        -1.0 = evaluation not available or disabled.

        **Opt-in**: Only runs when LOGOSAI_SELF_EVAL=true env is set.
        **Non-blocking fallback**: Returns -1.0 on any error (never blocks response).

        Usage by subclasses:
            result = await self.process(query, context)
            score = await self.self_evaluate(query, result, context)
            if score >= 0 and score < 0.3:
                result = await self.process(query, context)  # retry
        """
        # 값을 본다 (2026-08-22). 존재만 보면 `=false` 도 켜진다 —
        # opt-in 플래그를 끌 방법이 "변수를 지우는 것"뿐이면 그건 플래그가 아니다.
        # (같은 형태를 LOGOSAI_CONTINUOUS_IMPROVE 에서 먼저 발견했다.)
        if str(os.environ.get("LOGOSAI_SELF_EVAL", "")).strip().lower() \
                not in ("1", "true", "yes", "on"):
            return -1.0

        try:
            # Get answer text from response
            answer = ""
            if hasattr(response, 'content') and isinstance(response.content, dict):
                answer = str(response.content.get("answer", "")).strip()
            if not answer and hasattr(response, 'content') and not isinstance(response.content, dict):
                answer = str(response.content)[:500].strip()

            if not answer or len(answer) < 10:
                return -1.0  # Too short to evaluate

            # Use LLM for quality assessment
            llm = None
            if hasattr(self, '_llm') and self._llm:
                llm = self._llm
            else:
                try:
                    from logosai.utils.llm_client import LLMClient
                    from .config.llm_defaults import get_default_provider, get_default_model
                    llm = LLMClient(provider=get_default_provider(), model=get_default_model())
                    await llm.initialize()
                except Exception:
                    return -1.0

            import asyncio as _aio
            eval_prompt = (
                f"Rate the quality of this AI agent response on a scale of 0.0 to 1.0.\n\n"
                f"User query: {query[:200]}\n"
                f"Agent response: {answer[:500]}\n\n"
                f"Criteria:\n"
                f"- Relevance: Does it answer the question? (0.3 weight)\n"
                f"- Completeness: Is the answer thorough? (0.3 weight)\n"
                f"- Accuracy: Does it seem factually correct? (0.2 weight)\n"
                f"- Clarity: Is it easy to understand? (0.2 weight)\n\n"
                f"Return ONLY a number between 0.0 and 1.0, nothing else."
            )

            resp = await _aio.wait_for(llm.invoke(eval_prompt), timeout=5)
            score_text = resp.content if hasattr(resp, 'content') else str(resp)

            # Extract float from response
            import re
            match = re.search(r'(\d+\.?\d*)', score_text.strip())
            if match:
                score = float(match.group(1))
                score = max(0.0, min(1.0, score))
                self.logger.info(f"Self-eval [{self.id}]: {score:.2f} for '{query[:40]}...'")
                return score

        except Exception as e:
            self.logger.debug(f"Self-eval failed (non-fatal): {e}")

        return -1.0

    # ═══════════════════════════════════════════

    async def share_learning(self, pattern: str, solution: str,
                             confidence: float = 0.8, tags: List[str] = None):
        """Share something you learned so other agents can benefit.

        Usage:
            await self.share_learning(
                pattern="Gmail compose overlay 모드에서 JS selector 실패",
                solution="compose URL에 &fs=1 추가하면 전체 화면으로 열림",
                confidence=0.9,
                tags=["gmail", "chrome"],
            )
        """
        from .agent_types import Learning

        caller_id = getattr(self, 'id', self.__class__.__name__)
        learning = Learning(
            source_agent=caller_id,
            pattern=pattern,
            solution=solution,
            confidence=confidence,
            tags=tags or [],
        )

        # Store via ACP's LearningStore if available
        if hasattr(self, '_acp_server') and self._acp_server:
            store = getattr(self._acp_server, 'learning_store', None)
            if store:
                store.add(learning)
                self.logger.info(f"share_learning: {caller_id} → {pattern[:50]}")
                return

        # Fallback: store in instance (not shared, but at least not lost)
        if not hasattr(self, '_local_learnings'):
            self._local_learnings = []
        self._local_learnings.append(learning)
        self.logger.info(f"share_learning (local): {caller_id} → {pattern[:50]}")

    async def get_learnings(self, tags: List[str] = None,
                            source_agent: str = None):
        """Get learnings shared by other agents.

        Usage:
            learnings = await self.get_learnings(tags=["gmail"])
            for l in learnings:
                print(f"{l.source_agent}: {l.pattern} → {l.solution}")
        """
        # Try ACP's LearningStore first
        if hasattr(self, '_acp_server') and self._acp_server:
            store = getattr(self._acp_server, 'learning_store', None)
            if store:
                return store.query(tags=tags, source_agent=source_agent)

        # Fallback: local learnings
        learnings = getattr(self, '_local_learnings', [])
        if tags:
            learnings = [l for l in learnings if any(t in l.tags for t in tags)]
        if source_agent:
            learnings = [l for l in learnings if l.source_agent == source_agent]
        return learnings

    # Optional hook for receiving findings from other agents
    async def _on_finding(self, finding: Dict[str, Any], from_agent: str) -> bool:
        """Override to react to findings shared by other agents.

        Returns True if this agent will act on the finding.
        """
        return False

    async def invoke_agent(
        self,
        capability: str,
        query: str,
        context: Optional[Dict[str, Any]] = None,
        timeout: Optional[float] = None,
    ) -> CollaborationResult:
        """
        Call another agent to perform collaboration.

        Usage example:
            result = await self.invoke_agent(
                capability="document_processing",
                query="Analyze this PDF: https://example.com/doc.pdf"
            )
            if result.status == CollaborationStatus.COMPLETED:
                pdf_content = result.data

        Args:
            capability: Required capability (e.g., "translation", "document_processing")
            query: Query to process
            context: Additional context
            timeout: Timeout (seconds). Auto-decremented timeout if None

        Returns:
            CollaborationResult
        """
        if self._collaboration_service is None:
            from .collaboration import CollaborationResult, CollaborationStatus
            return CollaborationResult(
                request_id="no-service",
                status=CollaborationStatus.FAILED,
                error="No collaboration service available. Agent not running in ACP context.",
            )

        # Extract parent request info from context (for chain calls)
        parent_request = None
        if context and "_collaboration" in context:
            from .collaboration import CollaborationRequest
            collab_info = context["_collaboration"]
            parent_request = CollaborationRequest(
                request_id=collab_info.get("request_id", ""),
                caller_id=collab_info.get("caller_id", ""),
                depth=collab_info.get("depth", 0),
                call_chain=collab_info.get("call_chain", []),
                timeout=collab_info.get("timeout", 30.0),
            )

        return await self._collaboration_service.invoke(
            caller=self,
            capability=capability,
            query=query,
            context=context,
            timeout=timeout,
            parent_request=parent_request,
        )

    async def discover_agents(
        self, capability: str
    ) -> List[AgentCapability]:
        """
        Query list of agents with specific capability.

        Args:
            capability: Required capability

        Returns:
            List of matched agents. Empty list if service not connected.
        """
        if self._collaboration_service is None:
            return []
        return await self._collaboration_service.discover_agents(
            capability=capability, exclude_ids=[self.id]
        )

    def get_dialogue_capability(self) -> DialogueCapability:
        """
        Define agent's dialogue capabilities
        Override in subclasses to define specific capabilities
        """
        return DialogueCapability(
            can_ask_questions=True,
            can_make_proposals=True,
            can_negotiate=True,
            can_brainstorm=True,
            can_clarify=True,
            dialogue_style="collaborative"
        )

    async def _on_dialogue_invite(self, session_id: str, topic: str,
                                 participants: List[str], context: Dict[str, Any]) -> bool:
        """
        Handle dialogue invitation
        Can be overridden in subclasses to implement selective participation logic
        """
        # By default, participate if related to area of expertise
        can_handle, confidence, _ = await self.can_handle(topic, context)

        if confidence > 0.5:
            logger.info(f"✅ {self.name} decided to participate in dialogue: {topic} (confidence: {confidence:.2f})")
            return True
        else:
            logger.info(f"❌ {self.name} declined dialogue participation: {topic} (confidence: {confidence:.2f})")
            return False

    async def _on_dialogue_message(self, session_id: str, message: DialogueMessage):
        """
        Handle received dialogue message
        Override in subclasses to implement specific reactions
        """
        logger.debug(f"💬 [{self.name}] Message received: [{message.speaker}] {message.content[:50]}...")

    async def _generate_dialogue_response(self, session_id: str,
                                        context: List[DialogueMessage]) -> Optional[DialogueMessage]:
        """
        Generate dialogue response
        Override in subclasses to generate intelligent responses
        """
        if not context:
            return None

        last_message = context[-1]

        # Respond to questions directed at this agent
        if last_message.turn_type == DialogueTurn.QUESTION:
            if f"@{self.id}" in last_message.content or last_message.metadata.get("target_agent") == self.id:
                # Extract question content
                question = last_message.content.replace(f"@{self.id}", "").strip()

                try:
                    # Generate answer using agent's process method
                    response = await self.process(question, {"dialogue_context": context})

                    if response.type == AgentResponseType.SUCCESS:
                        answer_content = response.content
                        if isinstance(answer_content, dict):
                            answer_content = answer_content.get("message", str(answer_content))

                        return DialogueMessage(
                            speaker=self.id,
                            turn_type=DialogueTurn.ANSWER,
                            content=str(answer_content),
                            in_reply_to=last_message.message_id
                        )
                except Exception as e:
                    logger.error(f"Error generating dialogue response: {e}")
                    return DialogueMessage(
                        speaker=self.id,
                        turn_type=DialogueTurn.ANSWER,
                        content=f"Sorry, an error occurred while generating the response: {str(e)}",
                        in_reply_to=last_message.message_id
                    )

        return None
    
    async def can_handle(self, query: str, context: Optional[Dict[str, Any]] = None) -> Tuple[bool, float, str]:
        """
        Evaluate whether query can be handled

        Args:
            query: User query
            context: Additional context

        Returns:
            (can_handle, confidence 0-1, reason)
        """
        if self._self_assessment is None:
            # Return default values if self-assessment system is not available
            return True, 0.5, "Self-assessment system disabled"

        try:
            # Perform self-assessment
            assessment_result = await self._self_assessment.assess_request_compatibility(query, context)

            # Convert results
            can_handle = assessment_result.can_handle
            confidence = assessment_result.confidence_score

            # Construct reason
            reasons = assessment_result.reasoning
            if assessment_result.capability_level.value:
                reasons.insert(0, f"Capability level: {assessment_result.capability_level.value}")
            reason = " | ".join(reasons[:3])  # Top 3 reasons only

            return can_handle, confidence, reason

        except Exception as e:
            logger.error(f"Error during self-assessment: {e}")
            return True, 0.5, f"Assessment error: {str(e)}"
    
    async def process_with_optimization(
        self,
        query: str,
        context: Optional[Dict[str, Any]] = None,
        agent_type_override: Optional[str] = None
    ) -> AgentResponse:
        """
        Processing with query optimization

        This method performs the following steps:
        1. Determine agent suitability
        2. Query optimization (by agent type)
        3. Execute processing with optimized query

        Args:
            query: Original query
            context: Processing context
            agent_type_override: Agent type override (optional)

        Returns:
            AgentResponse: Processing result (includes optimization info)
        """
        if not self.initialized:
            await self.initialize()

        # 1. Check if query optimization system is available
        _lazy_import_query_optimizer()
        if optimize_query_for_agent is None:
            logger.warning("Query optimization system unavailable, processing with original query")
            return await self.process(query, context)

        try:
            # 2. Determine agent type
            agent_type = agent_type_override or self._get_agent_type_for_optimization()

            # 3. Execute query optimization
            optimization_result = await optimize_query_for_agent(
                query=query,
                agent_type=agent_type,
                agent_id=getattr(self.config, 'agent_id', None),
                context=context
            )

            # 4. Check suitability
            if not optimization_result.is_suitable:
                logger.warning(
                    f"Query not suitable for agent type '{agent_type}'. "
                    f"Suitability score: {optimization_result.suitability_score:.2f}"
                )
                # Continue processing even if not suitable
            else:
                logger.info(
                    f"Query optimization complete - suitability: {optimization_result.suitability_score:.2f}, "
                    f"optimization: {optimization_result.optimization_reason}"
                )

            # 5. Process with optimized query
            optimized_query = optimization_result.optimized_query

            # Add optimization info to context
            enhanced_context = context.copy() if context else {}
            enhanced_context.update({
                'query_optimization': {
                    'original_query': query,
                    'optimized_query': optimized_query,
                    'optimized_query_en': optimization_result.optimized_query_en,
                    'suitability_score': optimization_result.suitability_score,
                    'is_suitable': optimization_result.is_suitable,
                    'optimization_reason': optimization_result.optimization_reason,
                    'agent_type': agent_type
                }
            })

            # 6. Execute actual processing
            response = await self.process(optimized_query, enhanced_context)

            # 7. Add optimization info to response
            if response.metadata is None:
                response.metadata = {}
            response.metadata['query_optimization'] = enhanced_context['query_optimization']

            return response

        except Exception as e:
            logger.error(f"Error during query optimization processing: {e}")
            # Fallback to original query on error
            return await self.process(query, context)
    
    def _get_agent_type_for_optimization(self) -> str:
        """Return agent type for optimization"""
        # Get agent_type from config and map to optimization system type
        if hasattr(self.config, 'agent_type'):
            agent_type_str = str(self.config.agent_type.value).lower()

            # Type mapping
            type_mapping = {
                'document_processing': 'rag',
                'text_search': 'search',
                'data_analysis': 'analysis',
                'code_generation': 'coding',
                'math_calculation': 'math',
                'weather_info': 'weather',
                'calculation': 'calculator',
                'web_search': 'internet',
                'rag': 'rag',
                'search': 'search',
                'analysis': 'analysis',
                'coding': 'coding',
                'math': 'math',
                'document': 'document',
                'weather': 'weather',
                'calculator': 'calculator',
                'internet': 'internet'
            }
            
            return type_mapping.get(agent_type_str, 'general')

        # Infer from class name
        class_name = self.__class__.__name__.lower()
        if 'rag' in class_name or 'document' in class_name:
            return 'rag'
        elif 'search' in class_name:
            return 'search'
        elif 'analysis' in class_name or 'analyze' in class_name:
            return 'analysis'
        elif 'code' in class_name or 'coding' in class_name:
            return 'coding'
        elif 'math' in class_name or 'calc' in class_name:
            return 'math'
        elif 'weather' in class_name:
            return 'weather'
        elif 'internet' in class_name or 'web' in class_name:
            return 'internet'
        else:
            return 'general'

    async def check_query_suitability(self, query: str) -> Dict[str, Any]:
        """
        Check if query is suitable for this agent

        Args:
            query: Query to check

        Returns:
            Dict[str, Any]: Suitability information
        """
        _lazy_import_query_optimizer()
        if check_agent_suitability is None:
            return {
                'is_suitable': True,
                'suitability_score': 0.5,
                'reason': 'Query optimization system unavailable'
            }

        try:
            agent_type = self._get_agent_type_for_optimization()
            is_suitable, score = await check_agent_suitability(query, agent_type)

            return {
                'is_suitable': is_suitable,
                'suitability_score': score,
                'agent_type': agent_type,
                'reason': f'Suitability score-based decision: {score:.2f}'
            }
        except Exception as e:
            logger.error(f"Error during suitability check: {e}")
            return {
                'is_suitable': True,
                'suitability_score': 0.5,
                'reason': f'Suitability check failed: {str(e)}'
            }
    
    async def process_with_fallback(self, request: Any) -> AgentResponse:
        """
        Agent processing method (with routing support on error)

        This method calls the process method, and on error
        attempts to route to another appropriate agent using AgentRouter.

        Args:
            request: Request to process (string or dictionary)

        Returns:
            Processing result
        """
        try:
            # Attempt to import agent_router module
            try:
                from .agent_router import process_with_fallback
                # Process using AgentRouter
                return await process_with_fallback(self, request)
            except ImportError:
                # Process directly if AgentRouter is unavailable
                return await self.process(request)
        except Exception as e:
            # Final error handling
            return AgentResponse(
                type=AgentResponseType.ERROR,
                content={
                    "answer": f"Processing error: {str(e)}",
                    "error": str(e)
                },
                message=f"An error occurred during processing: {str(e)}",
                metadata={"error_type": type(e).__name__}
            )

    def get_info(self) -> Dict[str, Any]:
        """Return agent information

        Returns:
            Dict[str, Any]: Agent information
        """
        return {
            "name": self.config.name,
            "type": self.config.agent_type.value,
            "description": self.config.description,
            "capabilities": self.get_capabilities(),
            "initialized": self.initialized
        }

    def get_capabilities(self) -> Dict[str, Any]:
        """Return agent capabilities

        Returns:
            Dict[str, Any]: List of agent capabilities
        """
        return {}

# 기본 process_stream 도 감싼다 — __init_subclass__ 는 서브클래스가 **직접 정의한**
# 것만 보므로, 스트림을 정의하지 않은 에이전트(대다수)는 이 기본 구현을 그대로
# 물려받는다. 여기서 안 감싸면 그 전부가 하네스 밖에 남는다.
try:
    from logosai.observability import observe_stream as _observe_stream
    LogosAIAgent.process_stream = _observe_stream(LogosAIAgent.process_stream)
except Exception:  # noqa: BLE001 — 배선 실패가 import 를 막지 않음
    pass

class AgentTemplate:
    """Agent Template"""
    def __init__(self, config: AgentConfig):
        self.config = config
        self.session = None
        self.llm = None
        self.chain = None

    @classmethod
    def create_default(cls) -> 'AgentTemplate':
        """Create agent with default configuration"""
        config = AgentConfig(
            name="Default Agent",
            agent_type=AgentType.UNKNOWN,
            description="Default agent"
        )
        return cls(config)

    async def initialize(self) -> None:
        """Initialize agent"""
        # Set session to None so that _process_logic is called
        self.session = None

        # LLMClient 기반 ainvoke 호환 객체 — 모델은 config 기본
        # (구: "gpt-4" 하드코딩 + langchain. 템플릿 상속자들이 이 패턴을
        #  복제하던 재생산 벡터였음)
        from .utils.llm_client import GoogleLangChainWrapper, LLMClient
        self.llm = GoogleLangChainWrapper(LLMClient(temperature=0.3))
        # Create chain
        self.chain = self._create_classification_chain()

        logger.info("Agent has been successfully initialized.")

    async def process(self, input_data: Any) -> AgentResponse:
        """Process input data"""
        raise NotImplementedError("This method must be implemented in subclasses.")

def create_agent(agent_type: Union[AgentType, str], config: Optional[AgentConfig] = None) -> LogosAIAgent:
    """Create agent

    Args:
        agent_type: Type of agent to create
        config: Agent configuration

    Returns:
        LogosAIAgent: Created agent

    Raises:
        ValueError: Unsupported agent type
    """
    if isinstance(agent_type, str):
        agent_type = AgentType.from_string(agent_type)

    if config is None:
        config = AgentConfig(
            name=f"{agent_type.value}_agent",
            agent_type=agent_type,
            description=f"{agent_type.value} agent"
        )

    # Return appropriate class based on agent type
    if agent_type == AgentType.LLM:
        from .agents.llm import LLMAgent
        return LLMAgent(config)
    elif agent_type == AgentType.SEARCH:
        from .agents.search import SearchAgent
        return SearchAgent(config)
    else:
        raise ValueError(f"Unsupported agent type: {agent_type}") 