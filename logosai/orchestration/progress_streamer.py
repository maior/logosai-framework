"""
Progress Streamer for Real-time Frontend Updates

Provides comprehensive streaming of workflow execution progress
via WebSocket, SSE, or callback mechanisms.

Key Features:
- Multiple streaming modes (WebSocket, SSE, Callback)
- Buffered events for reliability
- Automatic reconnection support
- Localized messages (Korean/English)
- Detailed timing information
"""

import asyncio
import json
import logging
import time
import uuid
from datetime import datetime
from typing import Any, AsyncGenerator, Callable, Dict, List, Optional, Union
from collections import deque

from .models import (
    ProgressEvent,
    ProgressEventType,
    AgentStatus,
    ExecutionPlan,
    AgentTask,
    ExecutionStage,
)
from .exceptions import StreamingError

logger = logging.getLogger(__name__)

# ── 구간 판정 계약 (2026-08-07) ────────────────────────────────────
# 각 구간이 "옳게 처리됐는가"를 3-state 로 보고한다.
#   pass    — 검증/변환이 실제로 수행되고 통과
#   fail    — 수행됐고 실패
#   skipped — 수행되지 않았거나 판정을 못 받음 (모름)
# skipped 를 pass 로 합치면 "변환기가 없어 원본을 그대로 흘린 것"과
# "정상 변환"이 관측상 같아진다 — 실제로 그랬다 (라이브 실측).
VERDICT_PASS = "pass"
VERDICT_FAIL = "fail"
VERDICT_SKIPPED = "skipped"

# transform 전략 라벨 — 어느 분기를 탔는지가 곧 판정 근거다.
TRANSFORM_PASSTHROUGH = "passthrough"


def _verdict_fields(verdict: str, reason: str, **extra) -> Dict[str, Any]:
    payload = {"verdict": verdict, "reason": reason[:300]}
    payload.update(extra)
    return payload


class ProgressStreamer:
    """
    Real-time progress streaming for workflow execution.

    Supports multiple streaming modes:
    - Callback: Direct function calls for each event
    - AsyncGenerator: Async iteration over events
    - SSE: Server-Sent Events format
    - WebSocket: For bidirectional communication

    Example usage:
        streamer = ProgressStreamer(workflow_id="abc123")

        # Callback mode
        async def handle_event(event):
            print(f"Event: {event.type} - {event.message}")

        streamer.on_event(handle_event)

        # Generator mode
        async for event in streamer.events():
            process_event(event)
    """

    # Default messages for each event type (English and Korean)
    DEFAULT_MESSAGES = {
        ProgressEventType.WORKFLOW_START: {
            "en": "Starting workflow execution",
            "ko": "Starting workflow execution"
        },
        ProgressEventType.WORKFLOW_COMPLETE: {
            "en": "Workflow completed successfully",
            "ko": "Workflow completed successfully"
        },
        ProgressEventType.WORKFLOW_ERROR: {
            "en": "Workflow execution failed",
            "ko": "Workflow execution failed"
        },
        ProgressEventType.PLANNING_START: {
            "en": "Analyzing query and creating execution plan",
            "ko": "Analyzing query and creating execution plan"
        },
        ProgressEventType.PLANNING_COMPLETE: {
            "en": "Execution plan created",
            "ko": "Execution plan created"
        },
        ProgressEventType.VALIDATION_START: {
            "en": "Validating execution plan",
            "ko": "Validating execution plan"
        },
        ProgressEventType.VALIDATION_COMPLETE: {
            "en": "Execution plan validated",
            "ko": "Execution plan validated"
        },
        ProgressEventType.STAGE_START: {
            "en": "Starting stage {stage_id}",
            "ko": "Starting stage {stage_id}"
        },
        ProgressEventType.STAGE_COMPLETE: {
            "en": "Stage {stage_id} completed",
            "ko": "Stage {stage_id} completed"
        },
        ProgressEventType.AGENT_QUEUED: {
            "en": "Agent '{agent_id}' queued for execution",
            "ko": "Agent '{agent_id}' queued for execution"
        },
        ProgressEventType.AGENT_START: {
            "en": "Agent '{agent_id}' started processing",
            "ko": "Agent '{agent_id}' started processing"
        },
        ProgressEventType.AGENT_PROGRESS: {
            "en": "Agent '{agent_id}' processing... {progress}%",
            "ko": "Agent '{agent_id}' processing... {progress}%"
        },
        ProgressEventType.AGENT_COMPLETE: {
            "en": "Agent '{agent_id}' completed",
            "ko": "Agent '{agent_id}' completed"
        },
        ProgressEventType.AGENT_ERROR: {
            "en": "Agent '{agent_id}' failed: {error}",
            "ko": "Agent '{agent_id}' failed: {error}"
        },
        ProgressEventType.AGENT_RETRY: {
            "en": "Retrying agent '{agent_id}' (attempt {retry})",
            "ko": "Retrying agent '{agent_id}' (attempt {retry})"
        },
        ProgressEventType.TRANSFORM_START: {
            "en": "Transforming data from '{source}' to '{target}'",
            "ko": "Transforming data from '{source}' to '{target}'"
        },
        ProgressEventType.TRANSFORM_COMPLETE: {
            "en": "Data transformation completed",
            "ko": "Data transformation completed"
        },
        ProgressEventType.AGGREGATION_START: {
            "en": "Aggregating results",
            "ko": "Aggregating results"
        },
        ProgressEventType.AGGREGATION_COMPLETE: {
            "en": "Results aggregated",
            "ko": "Results aggregated"
        },
    }

    # Icons for different event types and agents
    ICONS = {
        ProgressEventType.WORKFLOW_START: "🚀",
        ProgressEventType.WORKFLOW_COMPLETE: "✅",
        ProgressEventType.WORKFLOW_ERROR: "❌",
        ProgressEventType.PLANNING_START: "🧠",
        ProgressEventType.PLANNING_COMPLETE: "📋",
        ProgressEventType.VALIDATION_START: "🔍",
        ProgressEventType.VALIDATION_COMPLETE: "✓",
        ProgressEventType.STAGE_START: "▶️",
        ProgressEventType.STAGE_COMPLETE: "✅",
        ProgressEventType.STAGE_ERROR: "❌",
        ProgressEventType.AGENT_QUEUED: "⏳",
        ProgressEventType.AGENT_START: "🔄",
        ProgressEventType.AGENT_PROGRESS: "⚡",
        ProgressEventType.AGENT_COMPLETE: "✅",
        ProgressEventType.AGENT_ERROR: "❌",
        ProgressEventType.AGENT_RETRY: "🔁",
        ProgressEventType.TRANSFORM_START: "🔄",
        ProgressEventType.TRANSFORM_COMPLETE: "✅",
        ProgressEventType.AGGREGATION_START: "📊",
        ProgressEventType.AGGREGATION_COMPLETE: "📈",
        ProgressEventType.INFO: "ℹ️",
        ProgressEventType.WARNING: "⚠️",
        ProgressEventType.DEBUG: "🔧",
    }

    # Agent-specific icons
    AGENT_ICONS = {
        "internet_agent": "🌐",
        "analysis_agent": "📊",
        "data_visualization_agent": "📈",
        "visualization_agent": "📈",
        "samsung_gateway_agent": "📱",
        "llm_search_agent": "🔍",
        "shopping_agent": "🛒",
        "code_generation_agent": "💻",
        "weather_agent": "🌤️",
        "scheduler_agent": "📅",
    }

    def __init__(
        self,
        workflow_id: Optional[str] = None,
        buffer_size: int = 100,
        include_debug: bool = False,
    ):
        """
        Initialize progress streamer.

        Args:
            workflow_id: Unique identifier for the workflow
            buffer_size: Maximum number of events to buffer
            include_debug: Whether to emit debug-level events
        """
        self.workflow_id = workflow_id or str(uuid.uuid4())
        self.buffer_size = buffer_size
        self.include_debug = include_debug

        # Event storage
        self._event_buffer: deque = deque(maxlen=buffer_size)
        self._event_queue: asyncio.Queue = asyncio.Queue()
        self._listeners: List[Callable[[ProgressEvent], Any]] = []
        self._async_listeners: List[Callable[[ProgressEvent], Any]] = []

        # Timing
        self._start_time: Optional[float] = None
        self._stage_start_times: Dict[int, float] = {}
        self._agent_start_times: Dict[str, float] = {}

        # State tracking
        self._current_stage: Optional[int] = None
        self._active_agents: Dict[str, AgentStatus] = {}
        self._completed_stages: List[int] = []

        # Plan reference for progress calculation
        self._plan: Optional[ExecutionPlan] = None
        self._total_agents: int = 0
        self._completed_agents: int = 0

        # Streaming control
        self._is_streaming: bool = False
        self._is_closed: bool = False

    def set_plan(self, plan: ExecutionPlan) -> None:
        """Set the execution plan for progress calculation"""
        self._plan = plan
        self._total_agents = plan.get_total_agents()

    def on_event(self, callback: Callable[[ProgressEvent], Any]) -> None:
        """Register a synchronous event callback"""
        self._listeners.append(callback)

    def on_event_async(self, callback: Callable[[ProgressEvent], Any]) -> None:
        """Register an asynchronous event callback"""
        self._async_listeners.append(callback)

    def remove_listener(self, callback: Callable) -> None:
        """Remove an event callback"""
        if callback in self._listeners:
            self._listeners.remove(callback)
        if callback in self._async_listeners:
            self._async_listeners.remove(callback)

    async def emit(self, event: ProgressEvent) -> None:
        """
        Emit a progress event to all listeners and buffers.

        Args:
            event: The progress event to emit
        """
        if self._is_closed:
            return

        # Skip debug events if not enabled
        if event.type == ProgressEventType.DEBUG and not self.include_debug:
            return

        # Ensure workflow_id is set
        event.workflow_id = self.workflow_id

        # Add icon if not set
        if not event.icon:
            if event.agent_id and event.agent_id in self.AGENT_ICONS:
                event.icon = self.AGENT_ICONS[event.agent_id]
            else:
                event.icon = self.ICONS.get(event.type, "📌")

        # Add to buffer
        self._event_buffer.append(event)

        # Add to async queue for generators
        await self._event_queue.put(event)

        # Call synchronous listeners
        for listener in self._listeners:
            try:
                listener(event)
            except Exception as e:
                logger.warning(f"Error in sync listener: {e}")

        # Call asynchronous listeners
        for listener in self._async_listeners:
            try:
                await listener(event)
            except Exception as e:
                logger.warning(f"Error in async listener: {e}")

        # Log the event
        self._log_event(event)

    def _log_event(self, event: ProgressEvent) -> None:
        """Log the event for debugging"""
        log_msg = f"[{event.type.value}] {event.icon} {event.message}"
        if event.stage_id is not None:
            log_msg = f"Stage {event.stage_id}: {log_msg}"
        if event.agent_id:
            log_msg = f"[{event.agent_id}] {log_msg}"

        if event.type in [ProgressEventType.WORKFLOW_ERROR, ProgressEventType.AGENT_ERROR]:
            logger.error(log_msg)
        elif event.type == ProgressEventType.WARNING:
            logger.warning(log_msg)
        elif event.type == ProgressEventType.DEBUG:
            logger.debug(log_msg)
        else:
            logger.info(log_msg)

    def _format_message(
        self,
        event_type: ProgressEventType,
        **kwargs
    ) -> tuple[str, str]:
        """Format message with placeholders replaced"""
        messages = self.DEFAULT_MESSAGES.get(event_type, {"en": "", "ko": ""})
        en_msg = messages.get("en", "").format(**kwargs)
        ko_msg = messages.get("ko", "").format(**kwargs)
        return en_msg, ko_msg

    def _calculate_elapsed_time(self) -> float:
        """Calculate elapsed time from workflow start in milliseconds"""
        if self._start_time is None:
            return 0.0
        return (time.time() - self._start_time) * 1000

    def _calculate_overall_progress(self) -> float:
        """Calculate overall workflow progress percentage"""
        if self._total_agents == 0:
            return 0.0
        return (self._completed_agents / self._total_agents) * 100

    # ========== High-level event emission methods ==========

    async def workflow_start(self, query: str) -> None:
        """Emit workflow start event"""
        self._start_time = time.time()
        self._is_streaming = True

        event = ProgressEvent(
            type=ProgressEventType.WORKFLOW_START,
            status=AgentStatus.RUNNING,
            message="Starting workflow execution",
            message_ko="Starting workflow execution",
            data={"query": query},
            progress_percent=0.0,
        )
        await self.emit(event)

    async def workflow_complete(
        self,
        success: bool = True,
        final_output: Any = None,
        error: Optional[str] = None,
        waiting: Optional[Dict[str, str]] = None,
    ) -> None:
        """Emit workflow completion event

        waiting: {run id: agent id} — the run stopped for a person's decision. The stream ends with a
        WORKFLOW_COMPLETE event whose status is ``pending``; it is not an error.
        """
        elapsed = self._calculate_elapsed_time()
        if waiting:
            message = f"Waiting for approval: {', '.join(waiting.values())}"
            await self.emit(ProgressEvent(
                type=ProgressEventType.WORKFLOW_COMPLETE, status=AgentStatus.PENDING, message=message,
                message_ko=message, data={"final_output": final_output, "waiting": waiting},
                progress_percent=self._calculate_overall_progress(), elapsed_time_ms=elapsed))
            self._is_streaming = False
            return

        event = ProgressEvent(
            type=ProgressEventType.WORKFLOW_COMPLETE if success else ProgressEventType.WORKFLOW_ERROR,
            status=AgentStatus.COMPLETED if success else AgentStatus.FAILED,
            message="Workflow completed successfully" if success else f"Workflow failed: {error}",
            message_ko="Workflow completed successfully" if success else f"Workflow failed: {error}",
            data={"final_output": final_output} if final_output else None,
            progress_percent=100.0 if success else self._calculate_overall_progress(),
            elapsed_time_ms=elapsed,
            error=error,
        )
        await self.emit(event)
        self._is_streaming = False

    async def planning_start(self, query: str) -> None:
        """Emit planning phase start"""
        event = ProgressEvent(
            type=ProgressEventType.PLANNING_START,
            status=AgentStatus.RUNNING,
            message="Analyzing query and creating execution plan",
            message_ko="Analyzing query and creating execution plan",
            data={"query": query[:200]},  # Truncate long queries
            progress_percent=5.0,
            elapsed_time_ms=self._calculate_elapsed_time(),
        )
        await self.emit(event)

    async def planning_complete(self, plan: ExecutionPlan) -> None:
        """Emit planning phase completion"""
        self.set_plan(plan)

        # Build stage summary for display
        stage_summary = []
        for stage in plan.stages:
            agent_names = [a.agent_id for a in stage.agents]
            stage_summary.append({
                "stage_id": stage.stage_id,
                "execution_type": stage.execution_type,
                "agents": agent_names,
            })

        event = ProgressEvent(
            type=ProgressEventType.PLANNING_COMPLETE,
            status=AgentStatus.COMPLETED,
            message=f"Execution plan created: {plan.get_stage_count()} stages, {plan.get_total_agents()} agents",
            message_ko=f"Execution plan created: {plan.get_stage_count()} stages, {plan.get_total_agents()} agents",
            data={
                "workflow_strategy": plan.workflow_strategy,
                "stage_count": plan.get_stage_count(),
                "total_agents": plan.get_total_agents(),
                "stages": stage_summary,
                "reasoning": plan.reasoning,
                # logos_api 의 gap fallback 분기(2026-05-09)가 이 필드를 읽는다 —
                # 누락 시 플래너가 gap 을 선언해도 FORGE 경로가 영구 미발화 (2026-07-11 실측)
                "capability_gap": getattr(plan, "capability_gap", None),
            },
            progress_percent=10.0,
            elapsed_time_ms=self._calculate_elapsed_time(),
        )
        await self.emit(event)

    async def planning_error(self, error: str) -> None:
        """Emit planning error"""
        event = ProgressEvent(
            type=ProgressEventType.PLANNING_ERROR,
            status=AgentStatus.FAILED,
            message=f"Failed to create execution plan: {error}",
            message_ko=f"Failed to create execution plan: {error}",
            error=error,
            elapsed_time_ms=self._calculate_elapsed_time(),
        )
        await self.emit(event)

    async def validation_start(self) -> None:
        """Emit validation phase start"""
        event = ProgressEvent(
            type=ProgressEventType.VALIDATION_START,
            status=AgentStatus.RUNNING,
            message="Validating execution plan",
            message_ko="Validating execution plan",
            progress_percent=12.0,
            elapsed_time_ms=self._calculate_elapsed_time(),
        )
        await self.emit(event)

    async def validation_complete(self, result: Any = None) -> None:
        """Emit validation phase completion (판정 동봉).

        result 는 ValidationResult. 없으면 verdict=skipped —
        판정을 못 받은 것을 '통과'로 지어내지 않는다.
        경고는 통과해도 실린다 (종전엔 성공 시 통째로 유실됐다).
        """
        errors = [str(e)[:200] for e in (getattr(result, "errors", None) or [])]
        warnings = [str(w)[:200] for w in (getattr(result, "warnings", None) or [])]
        if result is None:
            verdict, reason = VERDICT_SKIPPED, "판정 미수신 (검증 결과 없음)"
        elif getattr(result, "is_valid", True):
            verdict = VERDICT_PASS
            reason = f"계획 검증 통과 (경고 {len(warnings)})" if warnings else "계획 검증 통과"
        else:
            verdict = VERDICT_FAIL
            reason = errors[0] if errors else "계획 검증 실패"

        event = ProgressEvent(
            type=ProgressEventType.VALIDATION_COMPLETE,
            status=AgentStatus.COMPLETED,
            message="Execution plan validated",
            message_ko="Execution plan validated",
            data=_verdict_fields(
                verdict, reason,
                error_count=len(errors), warning_count=len(warnings),
                errors=errors[:5], warnings=warnings[:5],
            ),
            progress_percent=15.0,
            elapsed_time_ms=self._calculate_elapsed_time(),
        )
        await self.emit(event)

    async def validation_error(self, errors: List[str]) -> None:
        """Emit validation error"""
        _errs = [str(e)[:200] for e in (errors or [])]
        event = ProgressEvent(
            type=ProgressEventType.VALIDATION_ERROR,
            status=AgentStatus.FAILED,
            message=f"Plan validation failed: {len(errors)} errors",
            message_ko=f"Plan validation failed: {len(errors)} errors",
            data=_verdict_fields(
                VERDICT_FAIL, _errs[0] if _errs else "계획 검증 실패",
                error_count=len(_errs), warning_count=0,
                errors=_errs[:5], warnings=[],
                validation_errors=errors,  # 기존 소비자 호환 (제거하지 않는다)
            ),
            error="; ".join(errors),
            elapsed_time_ms=self._calculate_elapsed_time(),
        )
        await self.emit(event)

    async def stage_start(
        self,
        stage_id: int,
        execution_type: str,
        agent_ids: List[str]
    ) -> None:
        """Emit stage start event"""
        self._current_stage = stage_id
        self._stage_start_times[stage_id] = time.time()

        # Calculate progress based on completed stages
        base_progress = 15.0  # Planning + validation
        stage_progress = (len(self._completed_stages) / max(self._plan.get_stage_count(), 1)) * 80 if self._plan else 0
        current_progress = base_progress + stage_progress

        event = ProgressEvent(
            type=ProgressEventType.STAGE_START,
            stage_id=stage_id,
            status=AgentStatus.RUNNING,
            message=f"Starting stage {stage_id} ({execution_type}): {len(agent_ids)} agent(s)",
            message_ko=f"Starting stage {stage_id} ({execution_type}): {len(agent_ids)} agent(s)",
            data={
                "execution_type": execution_type,
                "agents": agent_ids,
            },
            progress_percent=current_progress,
            elapsed_time_ms=self._calculate_elapsed_time(),
        )
        await self.emit(event)

    async def stage_complete(
        self,
        stage_id: int,
        success: bool = True,
        results_count: int = 0
    ) -> None:
        """Emit stage completion event"""
        self._completed_stages.append(stage_id)

        stage_elapsed = 0.0
        if stage_id in self._stage_start_times:
            stage_elapsed = (time.time() - self._stage_start_times[stage_id]) * 1000

        # Calculate updated progress
        base_progress = 15.0
        stage_progress = (len(self._completed_stages) / max(self._plan.get_stage_count(), 1)) * 80 if self._plan else 0
        current_progress = min(base_progress + stage_progress, 95.0)

        event = ProgressEvent(
            type=ProgressEventType.STAGE_COMPLETE if success else ProgressEventType.STAGE_ERROR,
            stage_id=stage_id,
            status=AgentStatus.COMPLETED if success else AgentStatus.FAILED,
            message=f"Stage {stage_id} completed ({results_count} results)",
            message_ko=f"Stage {stage_id} completed ({results_count} results)",
            data={"results_count": results_count},
            progress_percent=current_progress,
            elapsed_time_ms=self._calculate_elapsed_time(),
        )
        await self.emit(event)

    async def agent_queued(
        self,
        agent_id: str,
        stage_id: int,
        sub_query: str,
        display_name: Optional[str] = None
    ) -> None:
        """Emit agent queued event"""
        self._active_agents[agent_id] = AgentStatus.QUEUED

        event = ProgressEvent(
            type=ProgressEventType.AGENT_QUEUED,
            stage_id=stage_id,
            agent_id=agent_id,
            status=AgentStatus.QUEUED,
            message=f"Agent '{agent_id}' queued",
            message_ko=f"Agent '{agent_id}' queued",
            data={"sub_query": sub_query[:100]},
            display_name=display_name or agent_id,
            elapsed_time_ms=self._calculate_elapsed_time(),
        )
        await self.emit(event)

    async def agent_start(
        self,
        agent_id: str,
        stage_id: int,
        sub_query: str,
        display_name: Optional[str] = None
    ) -> None:
        """Emit agent start event"""
        self._active_agents[agent_id] = AgentStatus.RUNNING
        self._agent_start_times[agent_id] = time.time()

        event = ProgressEvent(
            type=ProgressEventType.AGENT_START,
            stage_id=stage_id,
            agent_id=agent_id,
            status=AgentStatus.RUNNING,
            message=f"Agent '{agent_id}' started",
            message_ko=f"Agent '{agent_id}' started",
            data={"sub_query": sub_query[:100]},
            display_name=display_name or agent_id,
            elapsed_time_ms=self._calculate_elapsed_time(),
        )
        await self.emit(event)

    async def agent_progress(
        self,
        agent_id: str,
        stage_id: int,
        progress_percent: float,
        message: Optional[str] = None
    ) -> None:
        """Emit agent progress update (for long-running agents)"""
        event = ProgressEvent(
            type=ProgressEventType.AGENT_PROGRESS,
            stage_id=stage_id,
            agent_id=agent_id,
            status=AgentStatus.RUNNING,
            message=message or f"Agent '{agent_id}' processing... {progress_percent:.0f}%",
            message_ko=message or f"Agent '{agent_id}' processing... {progress_percent:.0f}%",
            progress_percent=progress_percent,
            elapsed_time_ms=self._calculate_elapsed_time(),
        )
        await self.emit(event)

    async def agent_complete(
        self,
        agent_id: str,
        stage_id: int,
        success: bool = True,
        result_preview: Optional[str] = None,
        full_result: Optional[Any] = None,
        error: Optional[str] = None,
        error_event: Optional[bool] = None,
        waiting: bool = False,
    ) -> None:
        """Emit agent completion event

        error_event: 이벤트 '종류'를 AGENT_ERROR 로 낼지. 기본은 실패면 그렇다(예외 경로).
        실행기가 실패를 '돌려준' 경우엔 엔진이 False 로 넘긴다 — logos_web 과 logos_api 는
        agent_complete 만 처리하므로 종류를 바꾸면 카드가 멈추고 출력이 결과에서 빠진다.
        그 경우 종류는 유지하고 status/error 로 실패를 알린다.
        """
        if error_event is None:
            error_event = not success
        status = AgentStatus.PENDING if waiting else AgentStatus.COMPLETED if success else AgentStatus.FAILED
        self._active_agents[agent_id] = status
        self._completed_agents += 1

        agent_elapsed = 0.0
        if agent_id in self._agent_start_times:
            agent_elapsed = (time.time() - self._agent_start_times[agent_id]) * 1000

        message = (f"Agent '{agent_id}' is waiting for approval" if waiting
                   else f"Agent '{agent_id}' completed in {agent_elapsed:.0f}ms" if success
                   else f"Agent '{agent_id}' failed: {error}")

        # Include both preview and full_result in data
        event_data = {
            "result_preview": result_preview[:200] if result_preview else None,
        }
        # Include full_result if available (allows frontend to access complete result)
        if full_result is not None:
            event_data["full_result"] = full_result

        event = ProgressEvent(
            type=ProgressEventType.AGENT_ERROR if error_event else ProgressEventType.AGENT_COMPLETE,
            stage_id=stage_id,
            agent_id=agent_id,
            status=status,
            message=message,
            message_ko=message,
            data=event_data,
            progress_percent=self._calculate_overall_progress(),
            elapsed_time_ms=self._calculate_elapsed_time(),
            error=error,
        )
        await self.emit(event)

    async def agent_retry(
        self,
        agent_id: str,
        stage_id: int,
        retry_count: int,
        reason: str
    ) -> None:
        """Emit agent retry event"""
        self._active_agents[agent_id] = AgentStatus.RETRYING

        event = ProgressEvent(
            type=ProgressEventType.AGENT_RETRY,
            stage_id=stage_id,
            agent_id=agent_id,
            status=AgentStatus.RETRYING,
            message=f"Retrying agent '{agent_id}' (attempt {retry_count}): {reason}",
            message_ko=f"Retrying agent '{agent_id}' (attempt {retry_count}): {reason}",
            data={"retry_count": retry_count, "reason": reason},
            elapsed_time_ms=self._calculate_elapsed_time(),
        )
        await self.emit(event)

    async def transform_start(
        self,
        source_agent: str,
        target_agent: str
    ) -> None:
        """Emit data transformation start"""
        event = ProgressEvent(
            type=ProgressEventType.TRANSFORM_START,
            status=AgentStatus.RUNNING,
            message=f"Transforming data from '{source_agent}' to '{target_agent}'",
            message_ko=f"Transforming data from '{source_agent}' to '{target_agent}'",
            data={"source": source_agent, "target": target_agent},
            elapsed_time_ms=self._calculate_elapsed_time(),
        )
        await self.emit(event)

    async def transform_complete(
        self,
        source_agent: str,
        target_agent: str,
        success: bool = True,
        strategy: str = "",
        reason: str = "",
    ) -> None:
        """Emit data transformation completion (전략·판정 동봉).

        종전엔 5개 전략이 전부 인자 없이 호출해, **정상 변환과
        passthrough(변환기 없음 → 원본 그대로 전달)가 관측상 구분 불가**였다.
        source/target 도 start 에만 있고 complete 에서 사라졌다.
        """
        if not success:
            verdict = VERDICT_FAIL
            reason = reason or "변환 실패"
        elif strategy == TRANSFORM_PASSTHROUGH:
            verdict = VERDICT_SKIPPED
            reason = reason or "변환기 없음 — 원본 그대로 전달"
        elif not strategy:
            verdict = VERDICT_SKIPPED
            reason = reason or "전략 미보고 (계측 공백)"
        else:
            verdict = VERDICT_PASS
            reason = reason or f"{strategy} 변환 적용"

        event = ProgressEvent(
            type=ProgressEventType.TRANSFORM_COMPLETE if success else ProgressEventType.TRANSFORM_ERROR,
            status=AgentStatus.COMPLETED if success else AgentStatus.FAILED,
            message="Data transformation completed" if success else "Data transformation failed",
            message_ko="Data transformation completed" if success else "Data transformation failed",
            data=_verdict_fields(
                verdict, reason,
                source=source_agent, target=target_agent, strategy=strategy,
            ),
            elapsed_time_ms=self._calculate_elapsed_time(),
        )
        await self.emit(event)

    async def aggregation_start(self, aggregation_type: str) -> None:
        """Emit result aggregation start"""
        event = ProgressEvent(
            type=ProgressEventType.AGGREGATION_START,
            status=AgentStatus.RUNNING,
            message=f"Aggregating results ({aggregation_type})",
            message_ko=f"Aggregating results ({aggregation_type})",
            data={"aggregation_type": aggregation_type},
            progress_percent=95.0,
            elapsed_time_ms=self._calculate_elapsed_time(),
        )
        await self.emit(event)

    async def aggregation_complete(self, result_type: str) -> None:
        """Emit result aggregation completion"""
        event = ProgressEvent(
            type=ProgressEventType.AGGREGATION_COMPLETE,
            status=AgentStatus.COMPLETED,
            message=f"Results aggregated ({result_type})",
            message_ko=f"Results aggregated ({result_type})",
            progress_percent=98.0,
            elapsed_time_ms=self._calculate_elapsed_time(),
        )
        await self.emit(event)

    async def info(self, message: str, message_ko: Optional[str] = None, data: Optional[Dict] = None) -> None:
        """Emit informational event"""
        event = ProgressEvent(
            type=ProgressEventType.INFO,
            message=message,
            message_ko=message_ko or message,
            data=data,
            elapsed_time_ms=self._calculate_elapsed_time(),
        )
        await self.emit(event)

    async def warning(self, message: str, message_ko: Optional[str] = None, data: Optional[Dict] = None) -> None:
        """Emit warning event"""
        event = ProgressEvent(
            type=ProgressEventType.WARNING,
            message=message,
            message_ko=message_ko or message,
            data=data,
            elapsed_time_ms=self._calculate_elapsed_time(),
        )
        await self.emit(event)

    async def debug(self, message: str, data: Optional[Dict] = None) -> None:
        """Emit debug event (only if include_debug is True)"""
        event = ProgressEvent(
            type=ProgressEventType.DEBUG,
            message=message,
            message_ko=message,
            data=data,
            elapsed_time_ms=self._calculate_elapsed_time(),
        )
        await self.emit(event)

    # ========== Streaming generators ==========

    async def events(
        self, keep_alive: Optional[Callable[[], bool]] = None
    ) -> AsyncGenerator[ProgressEvent, None]:
        """
        Async generator for streaming events.

        Usage:
            async for event in streamer.events():
                process_event(event)

        keep_alive: 0.5s 동안 이벤트가 없을 때 계속 기다릴지 묻는다. 주면 플래그 대신
            이것으로 판단한다 — 참이면 기다리고, 거짓이면(생산자가 끝났으면) 끝낸다.
            주지 않으면 기존 규칙(workflow_start 전이면 끝냄)이다. 그 규칙은 계획
            수립이 0.5s 를 넘기면 스트림을 끊는다 — 계획 LLM 호출이 이벤트 루프를
            막는 동안엔 시간 제한이 발동하지 못해 가려져 있었다 (2026-10-04).
        """
        while not self._is_closed:
            try:
                event = await asyncio.wait_for(
                    self._event_queue.get(),
                    timeout=0.5
                )
                yield event
            except asyncio.TimeoutError:
                if keep_alive is not None:
                    if keep_alive():
                        continue
                    break
                # Check if we should stop
                if not self._is_streaming:
                    break
                continue

    async def sse_stream(self) -> AsyncGenerator[str, None]:
        """
        Generator for Server-Sent Events format.

        Usage with FastAPI:
            @app.get("/stream")
            async def stream():
                return StreamingResponse(
                    streamer.sse_stream(),
                    media_type="text/event-stream"
                )
        """
        async for event in self.events():
            yield event.to_sse()

    async def json_stream(self) -> AsyncGenerator[str, None]:
        """
        Generator for newline-delimited JSON format.
        """
        async for event in self.events():
            yield event.to_json() + "\n"

    # ========== Utility methods ==========

    def get_buffered_events(self) -> List[ProgressEvent]:
        """Get all buffered events (for replay)"""
        return list(self._event_buffer)

    def get_status_summary(self) -> Dict[str, Any]:
        """Get current status summary"""
        return {
            "workflow_id": self.workflow_id,
            "is_streaming": self._is_streaming,
            "current_stage": self._current_stage,
            "completed_stages": self._completed_stages,
            "active_agents": {k: v.value for k, v in self._active_agents.items()},
            "progress_percent": self._calculate_overall_progress(),
            "elapsed_time_ms": self._calculate_elapsed_time(),
            "events_count": len(self._event_buffer),
        }

    async def close(self) -> None:
        """Close the streamer and cleanup"""
        self._is_closed = True
        self._is_streaming = False
        self._listeners.clear()
        self._async_listeners.clear()

    def __aiter__(self):
        return self.events()
