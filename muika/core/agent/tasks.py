"""顺序运行可恢复的行动任务，并将结果交回主人格。"""

from __future__ import annotations

import asyncio
import json
import math
import shutil
import time
import warnings
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import replace
from datetime import datetime, timezone
from time import perf_counter
from typing import TYPE_CHECKING

from pydantic import BaseModel, Field, ValidationError

from muika.config import mas_config
from muika.core.code_review import get_code_reviewer
from muika.core.events import AgentTaskEvent, Event
from muika.core.executor import Executor
from muika.core.processes import get_process_manager
from muika.core.state import MuikaState
from muika.database.crud import local_time
from muika.llm import ModelConfig, ModelRequest
from muika.llm._execution import dispatch_call, observation_message, result_message
from muika.llm._schema import ModelMessage, ToolCall, ToolResult
from muika.llm.context import (
    ContextOverflowWarning,
    input_budget,
    over_budget,
    request_tokens,
)
from muika.llm.utils.thought_processor import general_processor
from muika.plugin.func_call import get_function_calls, get_tool_list
from muika.plugin.func_call.context import tool_context
from muika.utils.logger import logger

from .agent import Agent
from .report import AgentReport, parse_report
from .task_store import CallRecord, TaskRecord, TaskStore

if TYPE_CHECKING:
    from muika.llm.context import CompactionModel, ContextCompactor


class RecoveryReport(BaseModel):
    """说明是否通过现场证据确认了中断动作的结果。"""

    resolved: bool
    evidence: str
    evidence_call_ids: list[str] = Field(default_factory=list)


def _call_signature(call: ToolCall) -> str:
    """以工具名和规整后的参数作为重试签名。

    结果文本含 process_id 等每次不同的字段，不能作为"相同错误"的判据；
    重复同一动作才计入熔断。
    """
    try:
        arguments = json.dumps(json.loads(call.arguments), sort_keys=True, ensure_ascii=False)
    except (TypeError, ValueError):
        arguments = call.arguments
    return f"{call.name}:{arguments}"


class TaskContextPreparer:
    """Agent 特调的上下文压缩：压缩后持久化工作视图，任务跨步可继续。

    失败后记录模型与摘要配置，等待明显新增内容或配置变化才重试。
    """

    def __init__(
        self,
        task: TaskRecord,
        store: TaskStore,
        compactor: ContextCompactor,
        failures: dict[str, tuple[ModelConfig, ModelConfig, int]],
        save: Callable[[TaskRecord], Awaitable[None]],
    ) -> None:
        self.task = task
        self._store = store
        self._compactor = compactor
        self._failures = failures
        self._save = save

    async def __call__(
        self,
        model: CompactionModel,
        request: ModelRequest,
        messages: Sequence[ModelMessage],
        *,
        force: bool = False,
    ) -> tuple[ModelRequest, list[ModelMessage]]:
        current = list(messages) if force else self._store.model_messages(self.task)
        summary_config = self._compactor.model.config
        budget = input_budget(model.config)
        tokens = request_tokens(request, current)
        previous = self._failures.get(self.task.id)
        if not force and previous is not None:
            failed_model, failed_summary, retry_tokens = previous
            if (
                model.config.model_dump() == failed_model.model_dump()
                and summary_config.model_dump() == failed_summary.model_dump()
                and tokens < retry_tokens
            ):
                logger.debug(f"[Context] deferred | task={self.task.id[:8]} input={tokens} retry_at={retry_tokens}")
                if tokens > budget:
                    warnings.warn(
                        "The retained action context exceeds context_window", ContextOverflowWarning, stacklevel=2
                    )
                return request, current

        revision = self.task.revision
        compacted, _, _ = await self._compactor.compact_messages(request, current, model.config, force=force)
        if self.task.revision != revision:
            return request, current
        after = request_tokens(request, compacted)
        if compacted != current:
            self.task.context_messages, self.task.context_through = compacted, len(self.task.messages)
            await self._save(self.task)
            self._failures.pop(self.task.id, None)
            logger.info(
                f"[Context] compressed | task={self.task.id[:8]} messages {len(current)}->{len(compacted)} | "
                f"input {tokens} -> {after}/{budget}"
            )
        elif over_budget(tokens, budget):
            self._failures[self.task.id] = (model.config, summary_config, math.ceil(tokens * 1.2))
            logger.debug(f"[Context] unchanged | task={self.task.id[:8]} input={tokens} budget={budget}")
        return request, compacted


def _notification_body(task: TaskRecord) -> str:
    """把任务终态转成给她看的一句事实；技术错误保留在 task.error 供排查。"""
    if task.report:
        return task.report.summary
    if task.status == "cancelled":
        return "You stopped this action."
    if task.status in {"blocked", "failed"}:
        reason = (task.error or task.report_error or "").lower()
        if task.pending_review_id:
            try:
                review = get_code_reviewer().load(task.pending_review_id)
            except (OSError, ValueError):
                review = None
            if review is not None and review.status in {"pending", "ask_user"}:
                return "The action did not go through; it is waiting for the player's confirmation."
            if review is not None and review.status == "denied":
                return "The player declined this action; it did not go through."
        if "permission" in reason or "not allowed" in reason or "denied" in reason:
            return "The action did not go through; the player has not given the needed permission."
        return "The action did not go through; it can be tried again with a different approach."
    return task.error or task.report_error or "Task cancelled."


class AgentTasks:
    """拥有单一执行任务、等待队列和恢复检查点。"""

    def __init__(self, agent: Agent, state: MuikaState, executor: Executor, events: asyncio.Queue[Event]) -> None:
        self.agent = agent
        self.state = state
        self.executor = executor
        self.events = events
        self.store = TaskStore()
        self.tasks: dict[str, TaskRecord] = {}
        self.active_id: str | None = None
        self._lock = asyncio.Lock()
        self._wake = asyncio.Event()
        self._boundary = asyncio.Event()
        self._boundary.set()
        self._initialized = False
        self._closing = False
        self._persona_owner = False
        self._storage_error: str | None = None
        self._notifications: set[tuple[str, int, str]] = set()
        self._compaction_failures: dict[str, tuple[ModelConfig, ModelConfig, int]] = {}

    async def _save(self, task: TaskRecord, call: CallRecord | None = None) -> None:
        try:
            await self.store.save(task, call)
        except Exception as exc:
            self._storage_error = f"Task checkpoint failed: {exc}"
            raise

    async def initialize(self) -> None:
        """恢复记录并补发尚未交付的结果事件。"""
        async with self._lock:
            if self._initialized:
                return
            records = await self.store.load()
            for task in records:
                self.tasks[task.id] = task
                if (
                    task.intention_id
                    and self.state.memory is not None
                    and task.status in {"queued", "running", "recovering", "blocked"}
                ):
                    await self.state.memory.link_intention(task.intention_id, task.id)
                calls = await self.store.calls(task.id)
                pending = any(call.status == "pending" for call in calls)
                if task.status in {"running", "recovering"} or task.handoff or pending and task.status != "cancelled":
                    task.status = "recovering"
                    task.handoff = False
                    await self._save(task)
                await self._notify(task)
            self._cleanup_expired_scratch()
            self._initialized = True
            self._wake.set()

    def _cleanup_expired_scratch(self) -> None:
        """删除超过保留期的任务临时工作区，防止 scratch 目录无限累积。

        保留可恢复任务；已完成或取消的任务从最后检查点与目录更新时间中较晚者起计时。
        """
        root = mas_config.scratch_dir / "tasks"
        if mas_config.scratch_retention_days <= 0 or not root.is_dir():
            return
        deadline = time.time() - mas_config.scratch_retention_days * 86400
        removed = 0
        for entry in root.iterdir():
            record = self.tasks.get(entry.name)
            if record is not None and record.status not in {"completed", "cancelled"}:
                continue
            try:
                last_active = entry.stat().st_mtime
                if record is not None:
                    last_active = max(last_active, datetime.fromisoformat(record.updated_at).timestamp())
                if last_active >= deadline:
                    continue
                if entry.is_dir():
                    shutil.rmtree(entry)
                else:
                    entry.unlink(missing_ok=True)
                removed += 1
            except (OSError, ValueError) as exc:
                logger.debug(f"[AgentTask] Scratch cleanup skipped {entry.name}: {exc}")
        if removed:
            logger.info(f"[AgentTask] Cleaned {removed} expired scratch dir(s).")

    async def submit(
        self, instruction: str, original_request: str, *, intention_id: str | None = None, read_only: bool = False
    ) -> TaskRecord:
        """保存新任务，执行工作由后台循环负责。"""
        await self.initialize()
        async with self._lock:
            if self._storage_error:
                raise RuntimeError(self._storage_error)
            if intention_id:
                existing = next(
                    (
                        task
                        for task in self.tasks.values()
                        if task.intention_id == intention_id and task.status not in {"cancelled", "failed"}
                    ),
                    None,
                )
                if existing is not None:
                    return existing
                if self.state.memory is not None:
                    intention = next((i for i in self.state.memory.persistent.intentions if i.id == intention_id), None)
                    if intention is None or intention.task_id is not None or intention.status != "open":
                        raise ValueError("The intention is missing, resolved or already linked to a task")
            task = TaskRecord(
                instruction=instruction,
                original_request=original_request,
                intention_id=intention_id,
                read_only=read_only,
            )
            await self._save(task)
            self.tasks[task.id] = task
            if intention_id and self.state.memory is not None:
                await self.state.memory.link_intention(intention_id, task.id)
            self._wake.set()
            return task

    async def update(self, task_id: str, instruction: str, *, cancel: bool = False) -> TaskRecord:
        """把纠正加入原任务，并在动作边界生效。"""
        await self.initialize()
        async with self._lock:
            task = self.tasks[task_id]
            self._compaction_failures.pop(task_id, None)
            task.revision += 1
            task.pending_review_id = None
            task.report = None
            task.report_error = None
            task.error = None
            task.format_retry = False
            task.acknowledgement_retry = False
            task.cancel_requested = cancel
            if instruction:
                task.corrections.append(instruction)
                # 工具批次可能尚未结束，下一次模型请求前再插入纠正消息。
            if self.active_id != task_id:
                task.status = "cancelled" if cancel else "queued"
            await self._save(task)
            await self._notify(task)
            self._wake.set()
            return task

    def describe(self) -> str:
        """提供当前与本次会话内结束任务的对话目标及私有控制引用。"""
        active = [t for t in self.tasks.values() if t.status in {"queued", "running", "recovering", "blocked"}]
        lines = []
        for task in active + self._recent_finished():
            lines.append(
                f"Private control reference: {task.id}; status={task.status}; "
                f"conversation goal: {task.original_request[:500]}"
            )
        return "\n".join(lines)

    def _recent_finished(self) -> list[TaskRecord]:
        """只保留本次会话内结束的任务，避免旧目标长期留在主人格上下文里。"""
        memory = self.state.memory
        started = memory.snapshot.session.started_at if memory is not None else None
        finished = [t for t in self.tasks.values() if t.status in {"completed", "cancelled", "failed"}]
        if started is not None:
            finished = [t for t in finished if local_time(t.updated_at) >= started]
        return finished[-3:]

    async def run(self) -> None:
        """运行一个任务直到完成、受阻或交回执行权。"""
        await self.initialize()
        while not self._closing:
            await self._wake.wait()
            self._wake.clear()
            if self._persona_owner or self._storage_error:
                continue
            for task in list(self.tasks.values()):
                if self._closing or self._persona_owner or self._storage_error:
                    break
                if task.status not in {"queued", "recovering"} or task.handoff:
                    continue
                self.active_id = task.id
                self._boundary.clear()
                try:
                    async with self.agent.action_lock:
                        await self._run_task(task)
                except asyncio.CancelledError:
                    task.status = "recovering" if not task.cancel_requested else "cancelled"
                    try:
                        await self._save(task)
                    except Exception as exc:
                        logger.error(f"[AgentTask] Could not checkpoint shutdown: {exc}")
                    raise
                except Exception as exc:
                    task.status = "failed"
                    task.error = f"Task execution failed: {type(exc).__name__}: {exc}"
                    logger.exception(f"[AgentTask] {task.id}: {task.error}")
                    try:
                        await self._save(task)
                        await self._notify(task)
                    except Exception as storage_exc:
                        self._storage_error = f"Task storage is unavailable: {storage_exc}"
                        logger.error(f"[AgentTask] {self._storage_error}")
                finally:
                    self._compaction_failures.pop(task.id, None)
                    self.active_id = None
                    self._boundary.set()

    async def _run_task(self, task: TaskRecord) -> None:
        calls = await self.store.calls(task.id)
        for record in calls:
            if (
                record.status != "completed"
                or record.result is None
                or record.result.is_error
                or record.call.name not in {"execute_python", "execute_shell", "wait_process"}
            ):
                continue
            try:
                execution = json.loads(record.result.text)
            except ValueError:
                continue
            if not isinstance(execution, dict) or execution.get("status") != "running":
                continue
            try:
                evidence = get_process_manager().read_record(execution["process_id"], owner=task.id)
                if evidence["status"] == "completed" or evidence["controllable"]:
                    continue
            except (ValueError, KeyError, OSError):
                pass
            record.status = "pending"
            await self._save(task, record)
        uncertain = [call for call in calls if call.status == "pending"]
        resumed = task.status == "recovering"
        self._complete_interrupted_batch(task, calls)
        task.status = "recovering" if uncertain else "running"
        if resumed:
            task.messages.append(
                ModelMessage(
                    role="user",
                    content="Runtime restarted. Re-read affected files and current tool availability. "
                    "Old process IDs and unconfirmed previews are no longer valid. Never replay completed actions.",
                )
            )
        await self._save(task)
        applied_revision = 0
        logger.info(f"[AgentTask] Task {task.id[:8]}: {task.status}")
        recovery_reads: set[str] = set()
        consecutive_errors: dict[str, int] = {}
        guidances: list[str] = []
        while not self._closing:
            if await self._stop_at_boundary(task):
                return
            if applied_revision != task.revision:
                if task.corrections:
                    task.messages.append(
                        ModelMessage(
                            role="user",
                            content="Current corrections, in order:\n" + "\n".join(task.corrections),
                        )
                    )
                applied_revision = task.revision
                await self._save(task)
            request = self.agent.build_request(
                f"{task.instruction}\n\nOriginal request:\n{task.original_request}\n\nAcceptance:\n{task.acceptance}",
                self.state,
                read_only=task.read_only,
            )
            if uncertain:
                safe = {name for name, caller in get_function_calls().items() if caller.read_only}
                request.tools = [tool for tool in request.tools or [] if tool.name in safe]
                request.prompt += (
                    "\n\nRecovery only: these actions have unknown outcomes. Inspect the actual state with read-only "
                    "tools. Do not execute or replay actions. Return JSON with resolved, evidence, evidence_call_ids. "
                    "Set resolved=false when the result cannot be established. Unknown calls:\n"
                    + "\n".join(call.model_dump_json() for call in uncertain)
                )
                request.system = (request.system or "") + (
                    "\nThis step is recovery inspection. "
                    "Return RecoveryReport JSON instead of the normal result wrapper."
                )
                request.format = "json"
                request.json_schema = RecoveryReport
            if task.format_retry:
                request = replace(request, tools=[])
            revision = task.revision
            model = self.agent.model
            preparer = TaskContextPreparer(
                task, self.store, self.agent.compactor, self._compaction_failures, self._save
            )

            started = perf_counter()
            logger.debug(f"[AgentTask] step_start | task={task.id} revision={revision} messages={len(task.messages)}")
            with tool_context(self.state, self.executor, task_id=task.id):
                completion = await model.step(request, self.store.model_messages(task), prepare_context=preparer)
            logger.debug(
                f"[AgentTask] step_end | task={task.id} seconds={perf_counter() - started:.3f} "
                f"status={completion.stop_reason}"
            )
            if task.revision != revision or task.cancel_requested or self._persona_owner:
                self.store.save_output(task.id, f"superseded-{len(task.messages)}.txt", completion.text)
                continue
            if not completion.succeed or completion.stop_reason in {"length", "filtered", "error"}:
                task.status = "failed"
                task.error = f"Model step stopped ({completion.stop_reason}): {completion.text}"
                await self._save(task)
                await self._notify(task)
                return
            message = completion.message or ModelMessage(role="assistant", content=completion.text)
            if task.format_retry and message.tool_calls:
                task.report_error = (
                    "The report repair returned tool calls while tools were disabled. Work is preserved."
                )
                task.status = "blocked"
                await self._save(task)
                await self._notify(task)
                return
            message_index = len(task.messages)
            task.messages.append(message)
            for resource in completion.resources:
                task.resources.append(self.store.archive_resource(task.id, resource))
            await self._save(task)
            if message.tool_calls:
                observations = []
                for call_index, call in enumerate(message.tool_calls):
                    if task.revision != revision or task.cancel_requested or self._persona_owner:
                        result = ToolResult(
                            text="Not executed: task instructions or execution ownership changed.", is_error=True
                        )
                        task.messages.append(result_message(call, result))
                        await self._save(task)
                        continue
                    allowed = {tool.name for tool in request.tools or []}
                    current_tool = get_function_calls().get(call.name)
                    if call.name not in allowed or uncertain and (current_tool is None or not current_tool.read_only):
                        result = ToolResult(
                            text="Tool is unavailable for this step. Re-plan with the current tools.", is_error=True
                        )
                        task.messages.append(result_message(call, result))
                        await self._save(task)
                        continue
                    result = await self._record_call(task, call, message_index)
                    if result.review_id and result.is_error:
                        for skipped in message.tool_calls[call_index + 1 :]:
                            skipped_result = ToolResult(
                                text=f"Not executed: preceding action was blocked by approval {result.review_id}.",
                                is_error=True,
                            )
                            skipped_record = CallRecord(
                                task_id=task.id,
                                call=skipped,
                                message_index=message_index,
                                status="completed",
                                result=skipped_result,
                                completed_at=datetime.now(timezone.utc),
                            )
                            self.store.archive_result(skipped_record, skipped_result)
                            task.messages.append(result_message(skipped, skipped_result))
                            await self._save(task, skipped_record)
                        if task.revision != revision:
                            break
                        await self._notify(task)
                        return
                    if result.is_error:
                        err_key = _call_signature(call)
                        consecutive_errors[err_key] = consecutive_errors.get(err_key, 0) + 1
                        if consecutive_errors[err_key] >= 2:
                            guidances.append(
                                "[System Guidance] This exact tool call has failed twice in a row. "
                                "Stop repeating it. Analyze the root cause, change the approach or parameters, "
                                "or report status='blocked' if the goal cannot be achieved with available tools."
                            )
                    else:
                        consecutive_errors.clear()
                    if uncertain and not result.is_error:
                        recovery_reads.add(call.id)
                    observations.extend(result.resources)
                if observations:
                    task.messages.append(
                        observation_message(observations, multimodal=self.agent.model.config.multimodal)
                    )
                    await self._save(task)
                if guidances:
                    # 引导必须以独立消息进入对话历史；工具消息已在 _record_call 中落盘，
                    # 事后改写 ToolResult 无法触及模型。
                    task.messages.append(ModelMessage(role="user", content="\n\n".join(dict.fromkeys(guidances))))
                    guidances.clear()
                    await self._save(task)
                continue
            if uncertain:
                _, visible = general_processor(completion.text)
                try:
                    recovery = RecoveryReport.model_validate_json(visible)
                except ValidationError:
                    recovery = RecoveryReport(
                        resolved=False, evidence="Recovery did not return a valid evidence report."
                    )
                if (
                    not recovery.resolved
                    or not recovery.evidence_call_ids
                    or not set(recovery.evidence_call_ids) <= recovery_reads
                ):
                    task.status = "blocked"
                    task.error = f"Interrupted action outcome is still uncertain: {recovery.evidence}"
                    await self._save(task)
                    await self._notify(task)
                    return
                for record in uncertain:
                    record.status = "reconciled"
                    record.recovery_evidence = recovery.evidence
                    await self._save(task, record)
                uncertain = []
                task.status = "running"
                task.messages.append(
                    ModelMessage(role="user", content="Recovery checked. Continue remaining work using these facts.")
                )
                await self._save(task)
                continue
            if await self._finish_report(task, completion.text):
                return

    @staticmethod
    def _complete_interrupted_batch(task: TaskRecord, calls: list[CallRecord]) -> None:
        """为中断批次补齐协议结果，不重新执行工具。"""
        completed = {(record.message_index, record.call.id): record for record in calls}
        rebuilt = []
        for index, message in enumerate(task.messages):
            if message.role == "tool":
                continue
            rebuilt.append(message)
            if not message.tool_calls:
                continue
            following = task.messages[index + 1 : index + 1 + len(message.tool_calls)]
            saved = {m.tool_call_id: m for m in following if m.role == "tool"}
            for call in message.tool_calls:
                record = completed.get((index, call.id))
                if call.id in saved:
                    rebuilt.append(saved[call.id])
                elif record and record.result:
                    rebuilt.append(result_message(call, record.result))
                else:
                    result = ToolResult(
                        text=(
                            "Outcome unknown after interruption. Inspect state before any further action."
                            if record
                            else "Not executed before interruption. Re-read state and re-plan."
                        ),
                        is_error=True,
                    )
                    rebuilt.append(result_message(call, result))
        if task.messages != rebuilt:
            task.context_messages, task.context_through = [], 0
        task.messages = rebuilt

    async def _record_call(self, task: TaskRecord, call: ToolCall, message_index: int) -> ToolResult:
        revision = task.revision
        record = CallRecord(task_id=task.id, call=call, message_index=message_index)
        async with self._lock:
            await self._save(task, record)

        async def action() -> ToolResult:
            if task.pending_review_id:
                return ToolResult(
                    text=f"Not executed: task is waiting for action approval {task.pending_review_id}.",
                    is_error=True,
                    review_id=task.pending_review_id,
                )
            if (
                task.revision != revision
                or task.cancel_requested
                or self._closing
                or self._persona_owner
                and not task.handoff
            ):
                return ToolResult(text="Not executed: task instructions or execution ownership changed.", is_error=True)
            with tool_context(
                self.state,
                self.executor,
                task_id=task.id,
                file_versions=task.file_versions,
                review_context=json.dumps(
                    {
                        "goal": task.instruction,
                        "original_request": task.original_request,
                        "corrections": task.corrections,
                        "revision": task.revision,
                    },
                    ensure_ascii=False,
                ),
                is_current=lambda: task.revision == revision and not task.cancel_requested and not self._closing,
            ):
                return await dispatch_call(call, {tool.name: tool for tool in get_tool_list()})

        action_task = asyncio.create_task(action())
        try:
            result = await asyncio.shield(action_task)
        except asyncio.CancelledError:
            action_task.cancel()
            await asyncio.gather(action_task, return_exceptions=True)
            raise
        result.resources = [self.store.archive_resource(task.id, ref.to_resource()) for ref in result.resources]
        result = self.store.archive_result(record, result)
        async with self._lock:
            task.messages.append(result_message(call, result))
            task.resources.extend(ref for ref in result.resources if ref not in task.resources)
            if result.review_id and task.revision == revision:
                review = get_code_reviewer().load(result.review_id)
                if result.is_error:
                    task.pending_review_id = review.id
                    task.status = "blocked"
                    task.report = None
                    task.error = (
                        f"Action approval {review.id}: {review.status}. {review.error} "
                        f"Work remains: {task.instruction}"
                    )
            record.status = "completed"
            record.completed_at = datetime.now(timezone.utc)
            await self._save(task, record)
        if result.review_id and task.pending_review_id == result.review_id:
            review = get_code_reviewer().load(result.review_id)
            if review.human and review.status in {"approved", "denied"}:
                await self.record_review_decision(task.id, review.id)
        return result

    async def _finish_report(self, task: TaskRecord, text: str) -> bool:
        report = parse_report(text)
        processes = get_process_manager()
        active_processes = processes.active_for(task.id)
        if active_processes:
            revision = task.revision
            while active_processes == processes.active_for(task.id):
                if task.revision != revision or task.cancel_requested or self._persona_owner or self._closing:
                    return False
                await processes.wait(active_processes[0], owner=task.id, seconds=1)
            evidence = [
                (await processes.wait(process_id, owner=task.id, seconds=0)).model_dump_json()
                for process_id in active_processes
            ]
            task.messages.append(
                ModelMessage(
                    role="user",
                    content="A running process was not completion. Execution status changed; inspect these results "
                    "before reporting completion:\n" + "\n".join(evidence),
                )
            )
            await self._save(task)
            return False
        if report:
            task.report = report
            task.status = report.status
            if task.intention_id and self.state.memory is not None:
                # 直调保证心愿状态即时联动：maintenance 模式会延迟 AgentTaskEvent 的投递，
                # loop.py 的事件路径要等事件真正被处理时才补记。重复记录是幂等的。
                await self.state.memory.record_task_result(task.id, report.status)
            await self._save(task)
            await self._notify(task)
            return True
        has_actions = any(message.role == "tool" for message in task.messages)
        if not has_actions and not task.acknowledgement_retry:
            task.acknowledgement_retry = True
            task.messages.append(
                ModelMessage(
                    role="user",
                    content="Start the requested work now using tools. An acknowledgement is not completion. "
                    "If no action is needed, return the factual result; if blocked, report the exact cause.",
                )
            )
        elif not has_actions and not task.format_retry:
            task.status = "blocked"
            task.error = "The model stopped twice without executing the task or returning a valid result."
            await self._save(task)
            await self._notify(task)
            return True
        elif not task.format_retry:
            task.format_retry = True
            task.messages.append(
                ModelMessage(
                    role="user",
                    content="Repair only your final report. Tools are disabled. Do not repeat any action. "
                    'Return <agent_result status="completed"> or status="blocked" with JSON containing '
                    "summary, completed, verification, remaining. Describe only facts supported by the tool results. "
                    "If work remains, report blocked and list it.",
                )
            )
        else:
            task.status = "blocked"
            task.report_error = "The final report is invalid after one formatting repair. Existing work is preserved."
            await self._save(task)
            await self._notify(task)
            return True
        await self._save(task)
        return False

    async def _stop_at_boundary(self, task: TaskRecord) -> bool:
        if self._storage_error:
            raise RuntimeError(self._storage_error)
        if task.cancel_requested:
            await get_process_manager().stop_owner(task.id)
            task.status = "cancelled"
        elif self._persona_owner:
            task.handoff = True
            task.status = "blocked"
            task.error = "Execution handed to the main personality at a tool boundary."
        else:
            return False
        await self._save(task)
        await self._notify(task)
        return True

    async def _notify(self, task: TaskRecord) -> None:
        if task.handoff:
            return
        if task.status not in {"completed", "blocked", "failed", "cancelled"}:
            return
        if task.notified_revision == task.revision and task.notified_status == task.status:
            return
        key = (task.id, task.revision, task.status)
        if key in self._notifications:
            return
        self._notifications.add(key)
        body = _notification_body(task)
        completed_at = datetime.fromisoformat(task.updated_at).astimezone().replace(tzinfo=None)
        await self.events.put(AgentTaskEvent(task.id, task.revision, task.status, body, timestamp=completed_at))

    def is_current_event(self, event: AgentTaskEvent) -> bool:
        task = self.tasks.get(event.task_id)
        return bool(
            task
            and task.revision == event.revision
            and task.status == event.status
            and event.report == _notification_body(task)
            and not (task.notified_revision == event.revision and task.notified_status == event.status)
        )

    async def delivered(self, event: AgentTaskEvent) -> None:
        async with self._lock:
            if self.is_current_event(event):
                task = self.tasks[event.task_id]
                task.notified_revision = event.revision
                task.notified_status = event.status
                await self._save(task)

    def defer_event(self, event: AgentTaskEvent) -> None:
        """保留未送达的通知，等待下一次用户活动再尝试。"""
        self._notifications.discard((event.task_id, event.revision, event.status))

    async def notify_pending(self) -> None:
        for task in self.tasks.values():
            await self._notify(task)

    async def handoff(self) -> str:
        """等到工具边界后把全局执行权交给主人格。"""
        candidate = self.tasks.get(self.active_id or "") or next(
            (task for task in reversed(list(self.tasks.values())) if task.status in {"blocked", "failed", "queued"}),
            None,
        )
        self._persona_owner = True
        self._wake.set()
        await self._boundary.wait()
        if candidate and not candidate.handoff:
            candidate.handoff = True
            candidate.status = "blocked"
            candidate.error = "Execution handed to the main personality."
            await self._save(candidate)
        for task in self.tasks.values():
            if task.handoff:
                for process_id in get_process_manager().active_for(task.id):
                    while process_id in get_process_manager().active_for(task.id):
                        await get_process_manager().wait(process_id, owner=task.id, seconds=1)
        handed_task = self.persona_task()
        if handed_task is None:
            return self.describe()
        observations = "\n".join(
            f"{message.name or message.role}: {message.content[-4000:]}"
            for message in handed_task.messages[-12:]
            if message.role == "tool"
        )
        return (
            f"{self.describe()}\nOriginal request: {handed_task.original_request}\n"
            f"Instruction: {handed_task.instruction}\n"
            f"Acceptance: {handed_task.acceptance}\nCorrections: {handed_task.corrections}\n"
            f"Recent execution evidence:\n{observations}\n"
            f"Full outputs: {self.store.directory / handed_task.id}\n"
            "Use read_task_output to inspect saved evidence. Re-read files before making further changes."
        )

    def persona_task(self) -> TaskRecord | None:
        return next((task for task in self.tasks.values() if task.handoff), None)

    async def execute_persona_call(self, call: ToolCall) -> ToolResult:
        """把主人格接手后的动作写入同一个任务记录。"""
        task = self.persona_task()
        if not self._persona_owner or task is None:
            raise ValueError("No task has been handed to the main personality")
        if task.cancel_requested:
            return ToolResult(text="The task was cancelled. Do not start more actions.", is_error=True)
        message_index = len(task.messages)
        task.messages.append(ModelMessage(role="assistant", content="Main personality action.", tool_calls=[call]))
        async with self.agent.action_lock:
            result = await self._record_call(task, call, message_index)
        await self._notify(task)
        return result

    async def release_persona(self) -> None:
        for task in self.tasks.values():
            if task.handoff:
                task.handoff = False
                if (
                    task.status == "blocked"
                    and not task.cancel_requested
                    and task.pending_review_id is None
                    and task.report is None
                ):
                    task.status = "recovering"
                await self._save(task)
                await self._notify(task)
        self._persona_owner = False
        self._wake.set()

    async def complete_handoff(self, task_id: str, text: str) -> None:
        task = self.tasks[task_id]
        if not self._persona_owner or not task.handoff:
            raise ValueError("Only the main personality holding this task may complete the handoff")
        report = parse_report(text)
        if report is None:
            raise ValueError("The handoff needs a valid agent_result report with verification evidence")
        if get_process_manager().active_for(task_id):
            raise ValueError("Wait for the task's running processes before completing it")
        task.report = report
        task.status = report.status
        task.handoff = False
        await self._save(task)
        await self._notify(task)
        self._persona_owner = False
        self._wake.set()

    async def close(self) -> None:
        """停止排队派发，并清理本次进程拥有的执行工作。"""
        self._closing = True
        self._wake.set()
        for task in self.tasks.values():
            await get_process_manager().stop_owner(task.id)

    async def record_review_decision(self, task_id: str, review_id: str) -> bool:
        """返回此次决定是否已记入任务检查点。"""
        await self.initialize()
        async with self._lock:
            task = self.tasks.get(task_id)
            record = get_code_reviewer().load(review_id)
            if task is None or record.owner != task_id or not record.human:
                return False
            if review_id in task.applied_review_ids:
                return True
            if (
                task.cancel_requested
                or task.status != "blocked"
                or task.pending_review_id != review_id
                or record.status not in {"approved", "denied"}
            ):
                return False
            report = None
            if record.status == "approved":
                instruction = (
                    f"Continue self_workspace_submit; the workspace review {record.id} is approved."
                    if record.kind == "workspace"
                    else ""
                )
                feedback = (
                    f"Review {review_id} was approved by the player. Retry that exact pending operation; "
                    "changed inputs require a new review. Do not repeat completed operations. " + instruction
                )
                status = "blocked" if task.handoff else "queued"
                error = (
                    "Player approved the pending action; main personality retains execution ownership."
                    if task.handoff
                    else None
                )
            else:
                feedback = (
                    f"The player denied action approval {review_id}. Do not execute this action. "
                    f"Work remains: {task.instruction}"
                )
                status = "blocked"
                error = feedback
                report = AgentReport(
                    status="blocked",
                    summary=feedback,
                    verification=[f"Player denied action approval {review_id}; the action was not started."],
                    remaining=[task.instruction],
                )
            changes = {
                "pending_review_id": None,
                "applied_review_ids": [*task.applied_review_ids, review_id],
                "messages": [*task.messages, ModelMessage(role="user", content=feedback)],
                "status": status,
                "error": error,
                "report": report,
                "notified_revision": 0,
                "notified_status": "",
            }
            candidate = task.model_copy(update=changes)
            # 保存失败时保留原对象的待审查状态，让同一决定可以重试。
            await self.store.save(candidate)
            for field, value in {**changes, "updated_at": candidate.updated_at}.items():
                setattr(task, field, value)
            self._notifications = {key for key in self._notifications if key[0] != task.id}
            if record.status == "approved" and not task.handoff:
                self._wake.set()
        if record.status == "denied":
            await self._notify(task)
        return True
