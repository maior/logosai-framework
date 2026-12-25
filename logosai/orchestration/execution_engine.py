"""
Execution Engine

Executes the validated plan with support for sequential, parallel,
and hybrid execution strategies.

Features:
- Stage-based execution (sequential within stage, parallel across agents)
- Automatic retry with exponential backoff
- Data transformation between agents
- Real-time progress streaming
- Graceful error handling: the next agent is told which earlier agents failed
- Waiting for a person: a pending approval stops the workflow, ``resume`` finishes it
- Saved to disk (``store=WorkflowStore()``): ``resume`` works from another process, by workflow id
- ``resume(..., retry_failed=True)`` calls only the agents that failed and the ones after them
- A stage with ``when`` runs only if the earlier results call for it
"""

import asyncio
import html as _html_mod
import json
import logging
import re
import time
import uuid
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional, Tuple, Union

from .models import (
    AgentTask,
    AgentResult,
    AgentStatus,
    ExecutionPlan,
    ExecutionStage,
    StageResult,
    WorkflowResult,
)
from .agent_registry import AgentRegistry, get_registry
from .data_transformer import DataTransformer
from .progress_streamer import ProgressStreamer
from .conditions import matches
from .workflow_store import WorkflowStore
from .exceptions import (
    ExecutionError,
    AgentExecutionError,
    AgentTimeoutError,
)

logger = logging.getLogger(__name__)


# Type for agent executor function
AgentExecutor = Callable[[str, str, Optional[Dict[str, Any]]], Any]


class ExecutionEngine:
    """
    Executes validated execution plans with parallel/sequential support.

    Handles:
    - Sequential stage execution (stages run one after another)
    - Parallel/sequential agent execution within stages
    - Data transformation between agents
    - Retry logic for failed agents
    - Progress streaming for frontend visualization

    An executor with ``wants_handoff = True`` (see ``logosai.connect.Connections``) gets the task as it was
    written plus ``context["handoff"]`` — every earlier result in full, by agent name, with the failures —
    instead of a query with the previous stage's text (cut at 2,000 characters) in front of it.

    Example:
        engine = ExecutionEngine(agent_executor=my_executor)
        result = await engine.execute(plan)
        if result.waiting:                     # {run_id: agent_id} — a person has to approve first
            result = await engine.resume(result, {run_id: await agent.resume(run_id)})

    With ``store=WorkflowStore()`` every result is on disk as soon as it is there, and
    ``engine.resume(workflow_id, ...)`` works in a later process.
    """

    DEFAULT_TIMEOUT_MS = 120000  # 120 seconds (2 minutes) for LLM-heavy agents
    MAX_RETRIES = 2
    RETRY_BASE_DELAY = 1.0  # seconds

    def __init__(
        self,
        agent_executor: Optional[AgentExecutor] = None,
        registry: Optional[AgentRegistry] = None,
        transformer: Optional[DataTransformer] = None,
        streamer: Optional[ProgressStreamer] = None,
        store: Optional[WorkflowStore] = None,
    ):
        """
        Initialize Execution Engine.

        Args:
            agent_executor: Function to execute agents (agent_id, sub_query, context) -> result
            registry: Agent registry
            transformer: Data transformer for agent I/O
            streamer: Progress streamer for real-time updates
            store: Where to save the workflow while it runs. Without it a workflow lives in memory only
        """
        self.store = store
        self.agent_executor = agent_executor or self._default_executor
        self.registry = registry or get_registry()
        self.transformer = transformer or DataTransformer(registry=self.registry)
        self.streamer = streamer

        # Execution state
        self._stage_results: Dict[int, StageResult] = {}
        self._agent_results: Dict[str, AgentResult] = {}
        self._visible: Optional[Dict[str, AgentResult]] = None   # 병렬 단계가 보는 결과 (시작 시점에 고정)
        self._replay: Dict[str, Tuple[bool, Any]] = {}           # resume: 키 → (끝난 결과인가, 결과 또는 답)
        self._saving = ""                                          # 저장 중인 워크플로 번호 (저장하지 않으면 빈 값)

    async def resume(
        self,
        result: Union[WorkflowResult, str],
        answers: Optional[Dict[str, Any]] = None,
        context: Optional[Dict[str, Any]] = None,
        *,
        retry_failed: bool = False,
        rerun_interrupted: bool = False,
    ) -> WorkflowResult:
        """Carry on with a workflow that stopped. Agents that already finished are not called again.

        Args:
            result: what ``execute`` returned, or its ``workflow_id`` if the workflow was saved (``store``).
                What is on disk wins over an older result object.
            answers: run id (a key of ``result.waiting``) -> what that agent returned once decided,
                e.g. ``await agent.resume(run_id)``. A run left out keeps waiting.
            context: the context given to ``execute``, if the remaining agents need it. It is not saved.
            retry_failed: call the failed agents again, and every agent that ran after them — those
                worked without the missing result. An agent among them that changes something changes it
                again, unless it asks for approval.
            rerun_interrupted: call the agents again that were running when the process died. Whether they
                took effect is unknown, so without this a workflow with such agents is refused.
        """
        workflow_id = result if isinstance(result, str) else result.workflow_id
        saved = self.store.load(workflow_id) if self.store else None
        if saved:
            if saved.interrupted and not rerun_interrupted and not saved.alive:
                raise ValueError(f"{saved.interrupted} were running when the process stopped, and may have taken "
                                 f"effect. Check, then resume with rerun_interrupted=True to call them again")
            plan, prior = saved.plan, saved.results
        elif isinstance(result, str):
            raise ValueError(f"no saved workflow {workflow_id!r}" if self.store else
                             "resuming by id needs ExecutionEngine(store=WorkflowStore())")
        else:
            plan = result.plan
            prior = {self._result_key(stage.stage_id, r.agent_id, n): r for stage in result.stages
                     for r, n in zip(stage.results, self._occurrences(stage.results))}
        waiting = {self._waiting_id(r) for r in prior.values()} - {""}
        unknown = set(answers or {}) - waiting
        if unknown:
            raise ValueError(f"not waiting on {sorted(unknown)}; waiting on {sorted(waiting)}")
        return await self.execute(plan, context, workflow_id=workflow_id,
                                  _replay=self._what_stands(plan, prior, answers or {}, retry_failed))

    def _what_stands(self, plan: ExecutionPlan, prior: Dict[str, AgentResult], answers: Dict[str, Any],
                     retry_failed: bool) -> Dict[str, Tuple[bool, Any]]:
        """이전 결과 중 그대로 쓸 것. 다시 돌 에이전트가 생기면 그 뒤에 돈 것은 옛 결과를 보고 한 일이라 버린다."""
        replay: Dict[str, Tuple[bool, Any]] = {}
        stale = False
        for stage in plan.stages:
            stage_stale = stale
            for task, n in zip(stage.agents, self._occurrences(stage.agents)):
                key = self._result_key(stage.stage_id, task.agent_id, n)
                got = prior.get(key)
                again = got is None if stage.when is None else False          # 조건이 있는 단계는 안 돈 것일 수 있다
                if got is not None and retry_failed and not got.success and not self._waiting_id(got):
                    again = True
                if again:
                    stale = True
                    stage_stale = stage_stale or stage.execution_type != "parallel"
                elif got is not None and not stage_stale:
                    run_id = self._waiting_id(got)
                    replay[key] = (False, answers[run_id]) if run_id in answers else (True, got)
        return replay

    async def execute(
        self,
        plan: ExecutionPlan,
        context: Optional[Dict[str, Any]] = None,
        workflow_id: Optional[str] = None,
        _replay: Optional[Dict[str, Tuple[bool, Any]]] = None,
    ) -> WorkflowResult:
        """
        Execute the given plan.

        Args:
            plan: Validated execution plan
            context: Optional execution context
            workflow_id: Name for this run. Default: the plan's id, or a new one when it is saved

        Returns:
            WorkflowResult with all stage and agent results
        """
        if not self.store:
            self._saving = ""
            return await self._execute(plan, context, workflow_id or plan.plan_id or str(uuid.uuid4())[:8], _replay)

        workflow_id = workflow_id or uuid.uuid4().hex          # 같은 계획을 여러 번 돌릴 수 있다
        self.store.begin(workflow_id, plan, keep=None if _replay is None else set(_replay))
        self._saving, status = workflow_id, "stopped"
        try:
            result = await self._execute(plan, context, workflow_id, _replay)
            status = "waiting" if result.waiting else "failed" if result.failed_agents else "done"
            return result
        finally:
            self._save("end", status)

    def _save(self, what: str, *args: Any) -> None:
        """저장 실패가 이미 돈 에이전트를 다시 부르게 하면 안 된다. 못 남긴 것은 resume 이 '중단됨'으로 본다."""
        if self._saving:
            try:
                getattr(self.store, what)(self._saving, *args)
            except Exception as e:
                logger.error(f"[ExecutionEngine] Workflow {self._saving} could not be saved ({what}): {e}")

    async def _execute(
        self,
        plan: ExecutionPlan,
        context: Optional[Dict[str, Any]],
        workflow_id: str,
        _replay: Optional[Dict[str, Tuple[bool, Any]]],
    ) -> WorkflowResult:
        start_time = time.time()
        # 원 사용자 쿼리 보존 — stage sub_query 재작성으로 소실되는 수치/조건을
        # 에이전트가 context.original_query 로 복원할 수 있게 전달
        self._current_user_query = plan.query or ""

        logger.info(
            f"[ExecutionEngine] Starting workflow {workflow_id}: "
            f"{plan.get_stage_count()} stages, {plan.get_total_agents()} agents"
        )

        # Initialize result tracking
        self._stage_results = {}
        self._agent_results = {}
        self._visible = None
        self._replay = _replay or {}

        # Emit workflow start
        if self.streamer:
            await self.streamer.workflow_start(plan.query)

        try:
            # Execute stages sequentially
            all_stage_results: List[StageResult] = []
            current_output: Any = None

            for stage in plan.stages:
                turned = self._check_when(stage)
                if turned is not None:                           # 돌지 않았다: 앞 단계의 결과가 그대로 이어진다
                    all_stage_results.append(turned)
                    continue
                stage_result = await self._execute_stage(
                    stage=stage,
                    previous_output=current_output,
                    context=context,
                )

                all_stage_results.append(stage_result)
                self._stage_results[stage.stage_id] = stage_result

                # 사람의 승인을 기다린다 — 뒤 단계는 아직 없는 결정 위에서 돌 수 없다
                if any(self._waiting_id(r) for r in stage_result.results):
                    break

                # Update current output for next stage
                current_output = stage_result.aggregated_output

                # Stop on stage failure if critical
                if not stage_result.success:
                    logger.warning(
                        f"[ExecutionEngine] Stage {stage.stage_id} failed, "
                        f"continuing with partial results"
                    )

            # Calculate statistics
            total_time_ms = (time.time() - start_time) * 1000
            total_agents = sum(len(sr.results) for sr in all_stage_results)
            successful_agents = sum(
                len(sr.get_successful_results()) for sr in all_stage_results
            )
            # 실행되기 전에 무너진 단계는 결과가 비어 있다 — 그 에이전트들을 실패로 센다
            never_ran = sum(len(stage.agents) for stage, sr in zip(plan.stages, all_stage_results)
                            if not sr.success and not sr.results)
            waiting = {self._waiting_id(r): r.agent_id for sr in all_stage_results for r in sr.results
                       if self._waiting_id(r)}
            failed_agents = total_agents - successful_agents - len(waiting) + never_ran

            # Build final output
            final_output = self._build_final_output(
                all_stage_results, plan.final_aggregation
            )

            # Determine overall success — 돌려준 실패는 결말을 바꾸지 않는다.
            # 바꾸면 logos_api 재시도 루프가 같은 에이전트를 다시 부른다 (실측 1→3회).
            outcome_ok = sum(
                1 for sr in all_stage_results for r in sr.results
                if self._counts_for_outcome(r)
            )
            success = not waiting and not never_ran and ((total_agents - outcome_ok) == 0 or (
                outcome_ok > 0 and final_output is not None
            ))

            result = WorkflowResult(
                success=success,
                workflow_id=workflow_id,
                query=plan.query,
                stages=all_stage_results,
                final_output=final_output,
                start_time=datetime.now(),
                total_time_ms=total_time_ms,
                plan=plan,
                total_agents_executed=total_agents,
                successful_agents=successful_agents,
                failed_agents=failed_agents,
                waiting=waiting,
            )

            # Emit workflow complete
            if self.streamer:
                await self.streamer.workflow_complete(
                    success=success,
                    final_output=final_output,
                    **({"waiting": waiting} if waiting else {}),
                )

            logger.info(
                f"[ExecutionEngine] Workflow {workflow_id} completed in "
                f"{total_time_ms:.0f}ms: {successful_agents}/{total_agents} agents succeeded"
            )

            return result

        except Exception as e:
            logger.error(f"[ExecutionEngine] Workflow failed: {e}")

            # Emit workflow error
            if self.streamer:
                await self.streamer.workflow_complete(
                    success=False,
                    error=str(e),
                )

            raise ExecutionError(
                message=f"Workflow execution failed: {e}",
            )

    def _check_when(self, stage: ExecutionStage) -> Optional[StageResult]:
        """조건이 있는 단계를 돌리지 않을 때의 결과. 돌려야 하면 None."""
        if stage.when is None:
            return None
        try:
            if matches(stage.when, self._handoff(self._done())):
                return None
            logger.info(f"[ExecutionEngine] Stage {stage.stage_id} skipped: {stage.when}")
            return StageResult(stage.stage_id, stage.execution_type, success=True, skipped=True)
        except Exception as e:                                   # 판단할 수 없음 ≠ 아니오
            logger.error(f"[ExecutionEngine] Stage {stage.stage_id} `when` cannot be judged: {e}")
            for task, n in zip(stage.agents, self._occurrences(stage.agents)):
                self._agent_results[self._result_key(stage.stage_id, task.agent_id, n)] = AgentResult(
                    agent_id=task.agent_id, stage_id=stage.stage_id, success=False,
                    error=f"not called: its `when` could not be judged — {e}")
            return StageResult(stage.stage_id, stage.execution_type, success=False)

    def _done(self) -> Dict[str, AgentResult]:
        """지금까지의 결과를 에이전트 이름으로 (같은 이름이 두 번이면 #2). 병렬 형제는 빼고."""
        return {key.split(".", 1)[1]: ar for key, ar in (
            self._agent_results if self._visible is None else self._visible).items()}

    async def _execute_stage(
        self,
        stage: ExecutionStage,
        previous_output: Any,
        context: Optional[Dict[str, Any]],
    ) -> StageResult:
        """Execute a single stage"""
        stage_start = time.time()

        # Emit stage start
        agent_ids = [a.agent_id for a in stage.agents]
        if self.streamer:
            await self.streamer.stage_start(
                stage_id=stage.stage_id,
                execution_type=stage.execution_type,
                agent_ids=agent_ids,
            )

        logger.info(
            f"[ExecutionEngine] Stage {stage.stage_id} ({stage.execution_type}): "
            f"{len(stage.agents)} agents"
        )

        try:
            if stage.execution_type == "parallel":
                results = await self._execute_parallel(
                    stage=stage,
                    previous_output=previous_output,
                    context=context,
                )
            else:
                results = await self._execute_sequential(
                    stage=stage,
                    previous_output=previous_output,
                    context=context,
                )

            # Aggregate stage results
            stage_time = (time.time() - stage_start) * 1000
            # 결말과 핸드오프는 이전과 같다 — 돌려준 실패도 결과로 친다. 하류는 실패
            # 사실을 알아야 지어내지 않는다 (실측: 빼면 요약 에이전트가 무관한 요약을 지어냈다).
            success = all(self._counts_for_outcome(r) for r in results)

            # Create aggregated output for next stage
            if success:
                if len(results) == 1:
                    aggregated = results[0].data
                else:
                    aggregated = [r.data for r in results]
            else:
                # Include successful results even if some failed
                aggregated = [r.data for r in results if self._counts_for_outcome(r)]

            stage_result = StageResult(
                stage_id=stage.stage_id,
                execution_type=stage.execution_type,
                success=success,
                results=results,
                total_time_ms=stage_time,
                aggregated_output=aggregated,
            )

            # Emit stage complete
            if self.streamer:
                await self.streamer.stage_complete(
                    stage_id=stage.stage_id,
                    success=success,
                    results_count=len(results),
                )

            return stage_result

        except Exception as e:
            logger.error(f"[ExecutionEngine] Stage {stage.stage_id} failed: {e}")

            for task, n in zip(stage.agents, self._occurrences(stage.agents)):   # 돌지 못한 것도 뒤 단계가 안다
                self._agent_results.setdefault(
                    self._result_key(stage.stage_id, task.agent_id, n),
                    AgentResult(agent_id=task.agent_id, stage_id=stage.stage_id, success=False, error=str(e)))

            stage_time = (time.time() - stage_start) * 1000
            return StageResult(
                stage_id=stage.stage_id,
                execution_type=stage.execution_type,
                success=False,
                results=[],
                total_time_ms=stage_time,
            )

    async def _execute_parallel(
        self,
        stage: ExecutionStage,
        previous_output: Any,
        context: Optional[Dict[str, Any]],
    ) -> List[AgentResult]:
        """Execute agents in parallel"""
        tasks = []
        # 형제의 결과는 넣지 않는다 — 넣으면 누가 먼저 끝났는지에 따라 받는 것이 달라진다
        self._visible = dict(self._agent_results)

        occurrences = self._occurrences(stage.agents)
        for agent_task, occurrence in zip(stage.agents, occurrences):
            task = asyncio.create_task(
                self._execute_agent(
                    agent_task=agent_task,
                    stage_id=stage.stage_id,
                    previous_output=previous_output,
                    context=context,
                    occurrence=occurrence,
                )
            )
            tasks.append(task)

        # Wait for all tasks
        results = await asyncio.gather(*tasks, return_exceptions=True)
        self._visible = None

        # Process results
        agent_results = []
        for i, result in enumerate(results):
            if isinstance(result, Exception):
                # Task raised exception
                agent_task = stage.agents[i]
                agent_results.append(
                    AgentResult(
                        agent_id=agent_task.agent_id,
                        stage_id=stage.stage_id,
                        success=False,
                        error=str(result),
                    )
                )
            else:
                agent_results.append(result)

        return agent_results

    async def _execute_sequential(
        self,
        stage: ExecutionStage,
        previous_output: Any,
        context: Optional[Dict[str, Any]],
    ) -> List[AgentResult]:
        """Execute agents sequentially, passing output to next"""
        results = []
        current_input = previous_output

        occurrences = self._occurrences(stage.agents)
        for agent_task, occurrence in zip(stage.agents, occurrences):
            result = await self._execute_agent(
                agent_task=agent_task,
                stage_id=stage.stage_id,
                previous_output=current_input,
                context=context,
                occurrence=occurrence,
            )
            results.append(result)
            if self._waiting_id(result):
                break

            # Pass output to next agent (for sequential chains) — 돌려준 실패도 넘긴다
            if self._counts_for_outcome(result):
                current_input = result.data
            else:
                # Continue with None if agent failed
                current_input = None

        return results

    @staticmethod
    def _occurrences(agents: List[AgentTask]) -> List[int]:
        """stage 안에서 같은 agent_id 가 몇 번째 등장인지 (정의 순서, 0부터)."""
        seen: Dict[str, int] = {}
        out: List[int] = []
        for task in agents:
            n = seen.get(task.agent_id, 0)
            out.append(n)
            seen[task.agent_id] = n + 1
        return out

    @staticmethod
    def _result_key(stage_id: int, agent_id: str, occurrence: int = 0) -> str:
        """결과 저장 키 — 같은 stage 의 동일 agent_id 중복을 구분한다.

        2026-08-10 C1 실측: stage1 이 `weather_agent×3 + currency` 병렬이었는데
        키가 `stage_1.weather_agent` 하나뿐이라 **서울·부산이 제주에 덮여** 사라졌다.
        `_call_agent` 가 이 dict 로 `previous_results`(구조화 채널)를 만들므로
        하류 에이전트는 3개 도시 중 1개만 구조화로 보고, 나머지는 2000자 절단
        산문에서 재파싱해야 했다.

        첫 등장은 접미사 없음 — 기존 키(`stage_{id}.{agent_id}`)와 `get_agent_result`
        조회가 그대로 유효하다.
        """
        base = f"stage_{stage_id}.{agent_id}"
        return base if occurrence <= 0 else f"{base}#{occurrence + 1}"

    async def _execute_agent(
        self,
        agent_task: AgentTask,
        stage_id: int,
        previous_output: Any,
        context: Optional[Dict[str, Any]],
        occurrence: int = 0,
    ) -> AgentResult:
        """Execute a single agent, on disk before and after if the workflow is saved"""
        result_key = self._result_key(stage_id, agent_task.agent_id, occurrence)
        if result_key not in self._replay:
            self._save("started", result_key, agent_task.agent_id)
        result = await self._run_agent(agent_task, stage_id, previous_output, context, result_key)
        self._save("finished", result_key, result)
        return result

    async def _run_agent(
        self,
        agent_task: AgentTask,
        stage_id: int,
        previous_output: Any,
        context: Optional[Dict[str, Any]],
        result_key: str,
    ) -> AgentResult:
        """Execute a single agent with retry logic"""
        agent_id = agent_task.agent_id
        sub_query = agent_task.sub_query
        timeout_ms = agent_task.timeout_ms or self.DEFAULT_TIMEOUT_MS
        max_retries = agent_task.max_retries

        if result_key in self._replay:                          # resume — 이미 돈 에이전트는 다시 부르지 않는다
            finished, given = self._replay[result_key]
            if finished:
                self._agent_results[result_key] = given
                return given
            return await self._record(agent_id, stage_id, result_key, given)

        # Emit agent start
        agent_entry = self.registry.get_agent_safe(agent_id)
        display_name = agent_entry.display_name if agent_entry else agent_id

        if self.streamer:
            await self.streamer.agent_queued(
                agent_id=agent_id,
                stage_id=stage_id,
                sub_query=sub_query,
                display_name=display_name,
            )

        # Prepare input data
        input_data = previous_output
        if agent_task.input_from and previous_output is not None:
            # Transform data if needed
            for input_ref in agent_task.input_from:
                if "." in input_ref:
                    source_agent = input_ref.split(".")[-1]
                    input_data = await self.transformer.transform(
                        source_agent=source_agent,
                        target_agent=agent_id,
                        data=self._as_plain(previous_output),
                    )
                    break

        # Execute with retry
        last_error = None
        for attempt in range(max_retries + 1):
            try:
                if self.streamer:
                    await self.streamer.agent_start(
                        agent_id=agent_id,
                        stage_id=stage_id,
                        sub_query=sub_query,
                        display_name=display_name,
                    )

                start_time = time.time()

                # Execute with timeout
                result = await asyncio.wait_for(
                    self._call_agent(agent_id, sub_query, input_data,
                                     self._context_for_task(agent_task, context)),
                    timeout=timeout_ms / 1000,
                )

                execution_time = (time.time() - start_time) * 1000

                return await self._record(agent_id, stage_id, result_key, result, execution_time, attempt)

            except asyncio.TimeoutError:
                last_error = f"Timeout after {timeout_ms}ms"
                logger.warning(
                    f"[ExecutionEngine] Agent {agent_id} timeout (attempt {attempt + 1})"
                )

            except Exception as e:
                last_error = str(e)
                logger.warning(
                    f"[ExecutionEngine] Agent {agent_id} failed (attempt {attempt + 1}): {e}"
                )

            # Retry with delay
            if attempt < max_retries:
                delay = self.RETRY_BASE_DELAY * (2 ** attempt)

                if self.streamer:
                    await self.streamer.agent_retry(
                        agent_id=agent_id,
                        stage_id=stage_id,
                        retry_count=attempt + 1,
                        reason=last_error,
                    )

                await asyncio.sleep(delay)

        # All retries failed
        agent_result = AgentResult(
            agent_id=agent_id,
            stage_id=stage_id,
            success=False,
            error=last_error,
            retry_count=max_retries,
        )

        self._agent_results[result_key] = agent_result

        # Emit agent error
        if self.streamer:
            await self.streamer.agent_complete(
                agent_id=agent_id,
                stage_id=stage_id,
                success=False,
                error=last_error,
            )

        return agent_result

    async def _record(self, agent_id: str, stage_id: int, result_key: str, result: Any,
                      execution_time_ms: float = 0.0, attempt: int = 0) -> AgentResult:
        """에이전트가 돌려준 것을 기록하고 알린다."""
        # 예외가 안 났다 ≠ 성공. 실행기가 돌려준 실패를 실패로 기록한다.
        # 고치는 것은 기록이지 행동이 아니다 — 재시도하지 않는다.
        failure = self._failure_of(result)
        waiting = "" if failure else self._pending_id(result, result_key)
        agent_result = AgentResult(
            agent_id=agent_id,
            stage_id=stage_id,
            success=not failure and not waiting,
            data=result,
            error=failure or None,
            execution_time_ms=execution_time_ms,
            retry_count=attempt,
            metadata={"failure": "returned"} if failure else {"waiting": waiting} if waiting else {},
        )
        self._agent_results[result_key] = agent_result

        if self.streamer:
            await self.streamer.agent_complete(
                agent_id=agent_id,
                stage_id=stage_id,
                success=not failure,
                result_preview=str(result)[:100] if result else None,
                full_result=result,  # Pass full result as well
                error=failure or None,
                error_event=False,  # 돌려준 실패 — 이벤트 종류는 유지
                **({"waiting": True} if waiting else {}),
            )
        return agent_result

    @staticmethod
    def _pending_id(result: Any, result_key: str) -> str:
        """사람의 승인을 기다리는 결과면 그 실행 번호(없으면 결과 키), 아니면 ""."""
        from logosai.agent_outcome import is_pending

        if not is_pending(result):
            result = result.get("data") if isinstance(result, dict) else None   # logos_api 봉투
            if not is_pending(result):
                return ""
        body = result.get("result") if isinstance(result, dict) else getattr(result, "content", None)
        return str((body.get("run_id") if isinstance(body, dict) else "") or result_key)

    @staticmethod
    def _waiting_id(result: AgentResult) -> str:
        return (result.metadata or {}).get("waiting", "")

    @staticmethod
    def _counts_for_outcome(result: AgentResult) -> bool:
        """워크플로우 결말을 정할 때 결과로 치는가.

        돌려준 실패(실행기가 실패 내용을 반환)는 기록상 실패지만 결말에서는 이전처럼
        결과로 친다 — 이 엔진은 그동안 그것을 성공으로 기록해 왔고 logos_api 의 재시도·
        표시가 그 결말에 맞춰져 있다. 예외로 난 실패는 원래대로 결과가 아니다.
        """
        return result.success or (result.metadata or {}).get("failure") == "returned"

    @staticmethod
    def _failure_of(result: Any) -> str:
        """실행기 결과의 실패 사유. 성공이면 "".

        판정은 정본(logosai.agent_outcome.failure_reason) 하나에 맡기고, 여기서는
        무엇을 판정할지만 고른다. logos_api 실행기는 ACP 안의 실패(response_type
        ERROR — 실측 file_agent "Access denied")를 `{"success": True, "data": {...}}`
        로 감싸므로 바깥 봉투만 보면 못 잡는다 — data 도 본다.
        """
        from logosai.agent_outcome import failure_reason

        reason = failure_reason(result)
        if not reason and isinstance(result, dict) and isinstance(result.get("data"), dict):
            reason = failure_reason(result["data"])
        return reason

    @staticmethod
    def _context_for_task(agent_task: AgentTask, context: Optional[Dict[str, Any]]):
        """계획이 태스크 ID 를 정했을 때만 실행기 문맥에 싣는다.

        실행기는 어느 태스크를 돌리는지 알아야 할 때가 있다 — 같은 에이전트가 한
        stage 에 두 번 나오면 agent_id 로는 구별되지 않는다 (logosai.workflow 래퍼).
        운영 플래너는 task_id 를 정하지 않으므로 그 경로의 문맥은 그대로다.
        """
        if not agent_task.task_id:
            return context
        return {**(context or {}), "task_id": agent_task.task_id}

    async def _call_agent(
        self,
        agent_id: str,
        sub_query: str,
        input_data: Any,
        context: Optional[Dict[str, Any]],
    ) -> Any:
        """Call the actual agent executor"""
        # Build execution context
        exec_context = context.copy() if context else {}
        done = self._done()
        if getattr(self.agent_executor, "wants_handoff", False):
            exec_context["handoff"] = self._handoff(done)
        exec_context["input_data"] = input_data
        exec_context.setdefault("original_query", getattr(self, "_current_user_query", ""))

        # 전 스테이지 구조화 핸드오프 (Agentic Upgrade Phase 2) — 직전 스테이지의
        # 2000자 절단 문자열만으로는 하류 에이전트가 상류 원문을 못 본다 (실측:
        # viz 가 internet 결과 접근 불가). 성공한 모든 이전 결과를 무절단으로 탑재
        # — 에이전트는 logosai HandoffEnvelope(get_handoff)로 표준 소비한다.
        prior = {
            name: ar.data
            for name, ar in done.items()
            if self._counts_for_outcome(ar) and ar.data is not None
        }
        if prior:
            try:
                from logosai.utils.safe_json import json_safe
                prior = json_safe(prior)  # NaN/Inf → null (HTTP JSON 직렬화 안전)
            except ImportError:
                pass
            exec_context.setdefault("previous_results", prior)

        # 예외로 죽은 에이전트는 data 가 없어 위 어디에도 안 남는다. 빠지면 다음 에이전트는
        # '문제 없음'으로 읽는다 (2026-12-24 실측: 죽은 업종 검토가 대출 심사에서 사라졌다).
        failures = {name: ar.error or "failed" for name, ar in done.items()
                    if not self._counts_for_outcome(ar)}
        if failures:
            exec_context.setdefault("previous_failures", failures)

        # 🔥 Include the previous stage result in sub_query so the agent can utilize it
        if getattr(self.agent_executor, "wants_handoff", False):
            enriched_query = sub_query
        else:
            enriched_query = self._enrich_query_with_input(sub_query, input_data, agent_id)
            if failures:
                listed = "\n".join(f"- {name}: {why[:300]}" for name, why in failures.items())
                enriched_query += f"\n\n[실패한 에이전트 — 결과 없음]\n{listed}"

        # Call executor
        result = await self.agent_executor(agent_id, enriched_query, exec_context)

        return result

    def _handoff(self, done: Dict[str, AgentResult]) -> Dict[str, Any]:
        """Everything the earlier agents produced: who, in full, structured values, and who failed."""
        from logosai.handoff import build_handoff

        entries = []
        for name, ar in done.items():
            plain = self._as_plain(ar.data)
            entries.append({"agent": name, "stage": ar.stage_id, "ok": ar.success, "error": ar.error or "",
                            "answer": self._extract_core_result(plain) if ar.success else "",
                            "result": plain if ar.success else None})
        return build_handoff(entries)

    @staticmethod
    def _looks_like_html_page(text: str) -> bool:
        """표시용 full-HTML(문서/스타일 블록 시작)인지 보수적으로 감지.

        인라인 태그가 섞인 markdown 을 오탐하지 않도록 문서 시작 마커만 본다.
        """
        lowered = text.lstrip()[:100].lower()
        return lowered.startswith(("<!doctype", "<html", "<style"))

    @staticmethod
    def _html_to_text(text: str) -> str:
        """full-HTML answer 를 핸드오프용 순수 텍스트로 변환.

        script/style 본문 제거 → 블록 태그를 개행으로 → 나머지 태그 제거 →
        엔티티 복원 → 공백 정리. (표시 경로는 건드리지 않음 — 핸드오프 전용)
        """
        cleaned = re.sub(r"<(script|style)\b[\s\S]*?</\1\s*>", " ", text, flags=re.IGNORECASE)
        cleaned = re.sub(r"</(div|p|li|tr|h[1-6])\s*>|<br\s*/?>", "\n", cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r"<[^>]+>", " ", cleaned)
        cleaned = _html_mod.unescape(cleaned)
        lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in cleaned.splitlines()]
        return "\n".join(ln for ln in lines if ln)

    @classmethod
    def _as_plain(cls, data: Any) -> Any:
        """AgentResponse 등 객체를 실행기가 dict 로 돌려준 모양으로 바꾼다 (목록은 항목마다).

        변환기는 dict·list·str 만 안다. 병렬 단계의 결과 목록에 객체가 섞이면 JSON 으로
        쓰다가 예외가 나 다음 단계가 통째로 사라졌다. dict·str 은 그대로 둔다.
        """
        if isinstance(data, list):
            return [cls._as_plain(item) for item in data]
        if isinstance(data, dict) or not callable(getattr(data, "to_dict", None)):
            return data
        failure = cls._failure_of(data)
        if failure:
            return {"success": False, "error": failure}
        plain = data.to_dict()
        return {"success": True, "result": plain.get("content", plain)
                if isinstance(plain, dict) else plain}

    def _extract_core_result(self, data: Any, depth: int = 0) -> str:
        """
        Recursively extract core result (answer, result, content) from nested data.

        Args:
            data: Data to extract from
            depth: Recursion depth (to prevent infinite recursion)

        Returns:
            Core result string or empty string
        """
        if depth > 5:  # Prevent infinite recursion
            return ""

        if data is None:
            return ""

        if isinstance(data, str):
            # 상류(DataTransformer 등)가 stage 결과를 JSON '문자열'로 직렬화해
            # 전달하는 실경로(2026-07-07 프로브 실측) — JSON 이면 파싱해 핵심만
            # 압축 추출. 비JSON 텍스트는 기존대로 그대로 반환.
            stripped = data.strip()
            if stripped[:1] in ("[", "{"):
                try:
                    parsed = json.loads(stripped)
                    extracted = self._extract_core_result(parsed, depth + 1)
                    if extracted:
                        return extracted
                except (ValueError, TypeError):
                    pass
            # full-HTML answer(예: scheduler 프리미엄 뷰)는 표시용 — 핸드오프
            # 데이터로는 태그를 걷어낸 텍스트가 맞다 (D3 실측: HTML 이 다음
            # stage 입력과 최종 join 을 오염). 인라인 태그 섞인 markdown 은
            # 건드리지 않도록 문서 시작 마커로만 보수적으로 감지.
            if self._looks_like_html_page(stripped):
                return self._html_to_text(stripped)
            return data

        if isinstance(data, (int, float, bool)):
            return str(data)

        if not isinstance(data, (dict, list)) and callable(getattr(data, "to_dict", None)):
            # AgentResponse 등 객체 — dict 를 돌려준 것과 똑같이 다룬다. 전엔 맨 끝의
            # str(data) 로 떨어져 "<AgentResponse object at 0x...>" 가 다음 단계에 실렸다 —
            # SDK 실행기(`return await agent.process(...)`)의 단계 간 데이터가 끊겼다.
            try:
                plain = data.to_dict()
            except Exception:
                return ""
            if isinstance(plain, dict) and not plain.get("content") and plain.get("message"):
                # 내용 없는 응답(AgentResponse.error 등) — 하류가 실패를 알아야 지어내지 않는다
                return str(plain["message"])
            if isinstance(plain, dict) and "content" in plain:
                return self._extract_core_result(plain["content"] or None, depth + 1)
            return self._extract_core_result(plain, depth + 1)

        if isinstance(data, dict):
            # 1. Check for direct answer field
            # (str 이어도 재귀 — str 분기의 HTML→텍스트 등 정규화를 통과시킴)
            if "answer" in data:
                return self._extract_core_result(data["answer"], depth + 1)

            # 2. Check for result field (may be nested)
            if "result" in data:
                result = data["result"]
                if isinstance(result, str):
                    return result
                extracted = self._extract_core_result(result, depth + 1)
                if extracted:
                    return extracted

            # 3. Check for content field
            if "content" in data:
                content = data["content"]
                if isinstance(content, str):
                    return content
                return self._extract_core_result(content, depth + 1)

            # 4. Check for data field (may be nested)
            if "data" in data:
                inner_data = data["data"]
                extracted = self._extract_core_result(inner_data, depth + 1)
                if extracted:
                    return extracted

            # 5. Check for text field
            if "text" in data:
                text = data["text"]
                if isinstance(text, str):
                    return text

            # 6. Fall back to full JSON conversion
            try:
                return json.dumps(data, ensure_ascii=False, indent=2)
            except:
                return str(data)

        if isinstance(data, list):
            if len(data) == 1:
                return self._extract_core_result(data[0], depth + 1)
            # 병렬 stage 결과 리스트 (2026-07-07): 각 항목의 핵심(answer/result/
            # content)만 추출해 [결과 N] 라벨로 압축. 통 JSON 직렬화는 metadata·
            # source_info 가 _enrich_query_with_input 의 2000자 예산을 잠식해
            # 뒷 병렬 결과가 잘리는 문제가 있었다(하이브리드 실측).
            parts = []
            for i, item in enumerate(data):
                core = self._extract_core_result(item, depth + 1)
                if core and core.strip():
                    parts.append(f"[결과 {i + 1}]\n{core.strip()}")
            if parts:
                return "\n\n".join(parts)
            # 아무 항목도 핵심 추출 실패 → 기존 JSON fallback 유지
            try:
                return json.dumps(data, ensure_ascii=False, indent=2)
            except:
                return str(data)

        return str(data)

    def _enrich_query_with_input(
        self,
        sub_query: str,
        input_data: Any,
        agent_id: str,
    ) -> str:
        """
        Integrate the previous stage result into sub_query.

        Converts an abstract sub_query (e.g. "deliver the calculation result")
        into a concrete query containing the actual data.
        """
        if input_data is None:
            return sub_query

        # Extract core result from input_data
        input_str = self._extract_core_result(input_data)

        if not input_str:
            return sub_query

        # Truncate if too long
        max_input_len = 2000
        if len(input_str) > max_input_len:
            input_str = input_str[:max_input_len] + "... (truncated)"

        # Build enriched query
        enriched_query = f"""[이전 단계 결과]
{input_str}

[요청]
{sub_query}

위의 이전 단계 결과를 활용하여 요청에 응답해주세요."""

        logger.info(
            f"[ExecutionEngine] Enriched query (v2-compact) for {agent_id}: "
            f"input_data length={len(input_str)}, original query='{sub_query[:50]}...'"
        )

        return enriched_query

    def _build_final_output(
        self,
        stage_results: List[StageResult],
        aggregation: Dict[str, Any],
    ) -> Any:
        """Build final output from all stage results"""
        stage_results = [s for s in stage_results if not s.skipped]
        if not stage_results:
            return None

        # Get last stage's output
        last_stage = stage_results[-1]

        if not last_stage.results:
            return None

        aggregation_type = aggregation.get("type", "combine")

        if aggregation_type == "single":
            # Return single result (usually visualization)
            if last_stage.results:
                return last_stage.results[-1].data
            return None

        elif aggregation_type == "combine":
            # Combine all results
            all_data = []
            for stage in stage_results:
                for result in stage.results:
                    if self._counts_for_outcome(result) and result.data:
                        all_data.append({
                            "agent_id": result.agent_id,
                            "stage_id": result.stage_id,
                            "data": result.data,
                        })
            return all_data

        elif aggregation_type == "last":
            # Return only last result
            return last_stage.aggregated_output

        else:
            # Default: return aggregated from last stage
            return last_stage.aggregated_output

    async def _default_executor(
        self,
        agent_id: str,
        sub_query: str,
        context: Optional[Dict[str, Any]],
    ) -> Any:
        """Default agent executor (for testing)"""
        logger.warning(
            f"[ExecutionEngine] Using default executor for {agent_id}. "
            f"Provide a real executor for production use."
        )

        # Simulate execution
        await asyncio.sleep(0.5)

        return {
            "agent_id": agent_id,
            "query": sub_query,
            "result": f"Mock result from {agent_id}",
            "timestamp": datetime.now().isoformat(),
        }

    def get_agent_result(self, stage_id: int, agent_id: str) -> Optional[AgentResult]:
        """Get result for specific agent"""
        key = f"stage_{stage_id}.{agent_id}"
        return self._agent_results.get(key)

    def get_stage_result(self, stage_id: int) -> Optional[StageResult]:
        """Get result for specific stage"""
        return self._stage_results.get(stage_id)


# Factory function
def create_execution_engine(
    agent_executor: Optional[AgentExecutor] = None,
    registry: Optional[AgentRegistry] = None,
    streamer: Optional[ProgressStreamer] = None,
) -> ExecutionEngine:
    """Create an ExecutionEngine instance with default configuration"""
    return ExecutionEngine(
        agent_executor=agent_executor,
        registry=registry,
        streamer=streamer,
    )
