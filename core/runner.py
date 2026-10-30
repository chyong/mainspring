"""Runner:agent 运行循环 + RunConfig / RunResult 重导出。

T1-6 落地(§2.4 / §2.11;M1 红线:循环体冻结,新能力走注册与事件,不改循环):

    循环:组装(含 session 历史)→ spec → model.chat/stream → finish_reason 分支
          → 工具管道回填 → 下一步 / 终态
    每步发 RunEvent(run_started / llm_call / llm_delta / tool_call / run_finished /
          run_failed);流式与非流式走同一循环,只差模型调用入口
    max_turns 超限优雅终态:finish_reason="max_turns"、RunResult 携带部分产出、不抛异常
    工具异常由 Tool.execute 收口为 is_error ToolResult,循环只负责回填,不炸 run
    工具回填不变量(§2.2):每个 tool_call 必有对应 tool result——执行结果 / Hook deny 回填 /
      终态非 tool_calls 时的「未执行」回填(_skipped_result),防悬空调用落库
    provider 能力降级(§2.8)经 providers.base.apply_profile 在本层接线:硬需求缺 → 报错,
      软需求(并行 / reasoning)→ 降级,不撞 provider 500
    预留工具执行前检查点位置:M1 的 HITL 挂起点(§2.6),M0 不实现

默认内存三件套(MemoryCheckpoint / ConsoleSink / MemoryStore)构造体内实例化,
避免类定义期默认实例被所有 Runner 共享(§2.11 六轮终审注)。
"""

from __future__ import annotations

import asyncio
import re
import threading
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine
from dataclasses import dataclass
from functools import partial
from typing import Any, cast

from .agent import Agent
from .model import ModelSettings, StreamAggregator
from .providers.base import apply_profile
from .session import MemoryCheckpoint, MemoryStore, RunCheckpoint, Session, SessionStore
from .tool import TOOL_RESULT_CLOSE, TOOL_RESULT_OPEN, ToolRegistry
from .tracing import ConsoleSink, TracingSink
from .types import (
    Message,
    ModelFinishReason,
    ModelResponse,
    RunConfig,
    RunContext,
    RunEvent,
    RunEventType,
    RunFinishReason,
    RunResult,
    ToolCall,
    ToolResult,
    ToolSpec,
    Usage,
    model_to_run_finish_reason,
)

__all__ = ["RunConfig", "RunResult", "Runner"]

# 失败事件里的密钥脱敏(模型 API 错误 / 工具异常消息可能携带 key 片段)
_SECRET_PATTERN = re.compile(r"sk-[A-Za-z0-9_.-]+|Bearer\s+[A-Za-z0-9_.-]+")


@dataclass
class _EventEmitter:
    """单次 run 的事件发射器:seq 由构造事件的同步段分配,(step_id, seq) 定序。"""

    run_id: str
    parent_run_id: str | None
    sink: TracingSink
    collector: Callable[[RunEvent], Awaitable[None]] | None = None
    step_id: int = 0
    seq: int = 0

    def start_step(self, step_id: int) -> None:
        self.step_id = step_id
        self.seq = 0

    async def emit(self, event_type: RunEventType, payload: dict[str, Any]) -> RunEvent:
        event = RunEvent(
            run_id=self.run_id,
            parent_run_id=self.parent_run_id,
            step_id=self.step_id,
            seq=self.seq,
            type=event_type,
            payload=payload,
        )
        self.seq += 1
        await self.sink.emit(event)
        if self.collector is not None:
            await self.collector(event)
        return event


def _run_in_new_loop(coro: Coroutine[Any, Any, RunResult]) -> RunResult:
    """在独立线程的独立事件循环里跑协程(已有运行中循环时的 run_sync 路径)。"""
    loop = asyncio.new_event_loop()
    box: dict[str, Any] = {}

    def target() -> None:
        asyncio.set_event_loop(loop)
        try:
            box["result"] = loop.run_until_complete(coro)
        except BaseException as exc:  # 含 CancelledError:结果原样带回主线程
            box["error"] = exc
        finally:
            loop.close()

    thread = threading.Thread(target=target, name="mainspring-run-sync", daemon=True)
    thread.start()

    _wait_thread(thread, partial(loop.call_soon_threadsafe, _cancel_all, loop))
    if "error" in box:
        raise box["error"]
    return cast(RunResult, box["result"])


def _wait_thread(thread: threading.Thread, cancel: Callable[[], object]) -> None:
    """等待工作线程;主线程收到 Ctrl+C 时先取消循环内任务再退出,不留悬挂 run。"""
    try:
        thread.join()
    except BaseException:  # KeyboardInterrupt(Windows 下含 CTRL_C_EVENT)
        cancel()
        thread.join(timeout=1.0)
        raise


def _cancel_all(loop: asyncio.AbstractEventLoop) -> None:
    """在循环线程内取消全部任务(call_soon_threadsafe 调度,保证线程安全)。"""
    for task in asyncio.all_tasks(loop):
        task.cancel()


class Runner:
    """运行循环(无状态调度器,run 状态全部在 RunEvent / RunSnapshot 中)。"""

    def __init__(
        self,
        *,
        checkpoint: RunCheckpoint | None = None,
        sink: TracingSink | None = None,
        store: SessionStore | None = None,
    ) -> None:
        self.checkpoint: RunCheckpoint = (
            checkpoint if checkpoint is not None else MemoryCheckpoint()
        )
        self.sink: TracingSink = sink if sink is not None else ConsoleSink()
        self.store: SessionStore = store if store is not None else MemoryStore()

    def session(self, session_id: str) -> Session:
        """用 Runner.store 创建 Session(yaml 装配标准入口,同源规则见 §2.9)。"""
        return Session(session_id, self.store)

    async def run(
        self,
        agent: Agent,
        input: str | list[Message],
        *,
        session: Session | None = None,
        deps: Any = None,
        cfg: RunConfig | None = None,
    ) -> RunResult:
        """非流式执行一次 run;工具异常回填、max_turns 优雅终态。"""
        return await self._run(
            agent,
            input,
            session=session,
            deps=deps,
            cfg=cfg,
            streaming=False,
            collector=None,
        )

    def run_sync(
        self,
        agent: Agent,
        input: str | list[Message],
        *,
        session: Session | None = None,
        deps: Any = None,
        cfg: RunConfig | None = None,
    ) -> RunResult:
        """同步入口(ADR-010):脚本与 Notebook 友好。

        当前线程无运行中的事件循环 → `asyncio.run`(自带 SIGINT 处理,首按 Ctrl+C
        取消主任务后抛 KeyboardInterrupt);已有循环(Jupyter 单元格 / async 环境)→
        独立线程 + 独立事件循环执行,主线程 Ctrl+C 时请求取消循环内全部任务。
        """
        coro = self.run(agent, input, session=session, deps=deps, cfg=cfg)
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return asyncio.run(coro)
        return _run_in_new_loop(coro)

    async def stream(
        self,
        agent: Agent,
        input: str | list[Message],
        *,
        session: Session | None = None,
        deps: Any = None,
        cfg: RunConfig | None = None,
    ) -> AsyncIterator[RunEvent]:
        """流式执行并逐个产出 RunEvent(最终态看 run_finished 事件)。

        与非流式走同一循环;模型调用入口换成 ChatModel.stream + StreamAggregator,
        全部 llm_delta 消费完后结果与 run() 一致(T1-6 验收)。
        """
        queue: asyncio.Queue[RunEvent | None] = asyncio.Queue()

        async def collect(event: RunEvent) -> None:
            queue.put_nowait(event)

        task = asyncio.create_task(
            self._run(
                agent,
                input,
                session=session,
                deps=deps,
                cfg=cfg,
                streaming=True,
                collector=collect,
            )
        )
        task.add_done_callback(lambda _task: queue.put_nowait(None))
        try:
            while True:
                event = await queue.get()
                if event is None:
                    break
                yield event
            await task  # 任务异常在此重新抛出(run_failed 已先行发出)
        finally:
            if not task.done():
                task.cancel()

    # ------------------------------------------------------------------ 循环

    async def _run(
        self,
        agent: Agent,
        input: str | list[Message],
        *,
        session: Session | None,
        deps: Any,
        cfg: RunConfig | None,
        streaming: bool,
        collector: Callable[[RunEvent], Awaitable[None]] | None,
    ) -> RunResult:
        resolved_cfg = cfg or RunConfig()
        run_id = f"run_{uuid.uuid4().hex}"
        emitter = _EventEmitter(
            run_id=run_id,
            parent_run_id=resolved_cfg.parent_run_id,
            sink=self.sink,
            collector=collector,
        )
        session_id = session.session_id if session is not None else None
        usage = Usage()
        conversation: list[Message] = []
        step_count = 0
        last_assistant: Message | None = None

        if session is not None:
            session.begin_run()  # 并发互斥:挂起视作活跃由调用方保持,见 §2.9
        try:
            emitter.start_step(0)
            await emitter.emit("run_started", {"agent_name": agent.name})

            if session is not None:
                conversation.extend(await session.load())
            conversation.extend(_normalize_input(input))
            for index, message in enumerate(conversation):
                conversation[index] = _assign_id(message, run_id, index)

            registry = _build_registry(agent)
            settings = agent.model_settings or agent.model.settings
            # 能力降级守卫(§2.8 / T1-3):硬需求(工具)缺 → UnsupportedCapability;
            # 软需求(并行工具 / reasoning)→ 降级,交回本步实际使用的 spec 与 settings
            specs, settings, _degradations = apply_profile(
                agent.model.profile, tools=registry.specs, settings=settings
            )
            system = await _build_system(
                agent,
                RunContext(
                    run_id=run_id,
                    deps=deps,
                    usage=usage,
                    session_id=session_id,
                ),
            )
            max_turns = (
                resolved_cfg.max_turns if resolved_cfg.max_turns is not None else agent.max_turns
            )

            while True:
                if step_count >= max_turns:
                    return await self._finish(emitter, run_id, usage, last_assistant, "max_turns")
                step_count += 1
                emitter.start_step(step_count)

                response = await self._invoke(
                    agent,
                    _build_prompt(system, conversation),
                    specs,
                    settings,
                    emitter,
                    streaming,
                )
                usage = usage.merge(response.usage)
                assistant = _assign_id(response.message, run_id, len(conversation))
                conversation.append(assistant)
                last_assistant = assistant

                if assistant.tool_calls:
                    # §2.2 不变量:assistant 消息内每个 tool_call 最终都有对应 tool result 消息。
                    # 终态非 tool_calls(截断 / 内容过滤)时工具不执行,但仍回填「未执行」错误结果——
                    # 悬空调用若随会话落库,下一轮请求会被严格端点(如 Anthropic)拒绝。
                    executed = response.finish_reason == "tool_calls"
                    for call in assistant.tool_calls:
                        # M1 HITL 挂起点:此处将按 HookVerdict.require_approval 检查快照 /
                        # 挂起等待审批(T2-7);M0 直接执行,循环结构不变。
                        result = (
                            await registry.execute(call)
                            if executed
                            else _skipped_result(call, response.finish_reason)
                        )
                        await emitter.emit(
                            "tool_call",
                            {
                                "call_id": call.id,
                                "name": call.name,
                                "result": result.model_dump(),
                            },
                        )
                        conversation.append(_tool_message(result, call, run_id, len(conversation)))
                    if executed:
                        continue

                finish_reason = model_to_run_finish_reason(response.finish_reason)
                return await self._finish(emitter, run_id, usage, assistant, finish_reason)
        except Exception as exc:  # run_failed 只面向真异常(AgentRunError / ModelAPIError 等)
            await emitter.emit(
                "run_failed",
                {
                    "exception_type": type(exc).__name__,
                    "message_redacted": _redact(str(exc)),
                },
            )
            raise
        finally:
            if session is not None:
                # 终态统一 append 回 Session(幂等去重靠 Message.id,见 §2.9)
                await session.append(conversation)
                session.end_run()

    async def _finish(
        self,
        emitter: _EventEmitter,
        run_id: str,
        usage: Usage,
        message: Message | None,
        finish_reason: RunFinishReason,
    ) -> RunResult:
        await emitter.emit(
            "run_finished",
            {"total_usage": usage.model_dump(), "finish_reason": finish_reason},
        )
        return RunResult(
            run_id=run_id,
            message=message,
            usage=usage,
            finish_reason=finish_reason,
        )

    async def _invoke(
        self,
        agent: Agent,
        messages: list[Message],
        specs: list[ToolSpec],
        settings: ModelSettings,
        emitter: _EventEmitter,
        streaming: bool,
    ) -> ModelResponse:
        if streaming:
            aggregator = StreamAggregator()
            async for event in agent.model.stream(messages, specs, settings):
                aggregator.feed(event)
                if event.type in ("text", "thinking", "tool_call"):
                    await emitter.emit("llm_delta", {"delta": event.model_dump(exclude_none=True)})
            response = aggregator.result()
        else:
            response = await agent.model.chat(messages, specs, settings)
        # attempts 由 T2-9 重试审计细化;M0 固定 1(T1-4 内部重试不对外暴露次数)
        await emitter.emit(
            "llm_call",
            {
                "model": agent.model.profile.model,
                "usage": response.usage.model_dump(),
                "attempts": 1,
                "finish_reason": response.finish_reason,
            },
        )
        return response


def _build_registry(agent: Agent) -> ToolRegistry:
    registry = ToolRegistry()
    for instance in agent.tools:
        registry.register(instance)
    return registry


def _normalize_input(value: str | list[Message]) -> list[Message]:
    if isinstance(value, str):
        return [Message(role="user", content=value)]
    return list(value)


def _build_prompt(system: str, conversation: list[Message]) -> list[Message]:
    messages = list(conversation)
    if system:
        messages.insert(0, Message(role="system", content=system))
    return messages


async def _build_system(agent: Agent, ctx: RunContext[Any]) -> str:
    """system 常量区 = instructions + 各 skill.resolve 片段(按声明序,落尾部)。"""
    base = agent.instructions
    text = base(ctx) if callable(base) else base
    fragments: list[str] = []
    for skill in agent.skills:
        fragments.extend(await skill.resolve(ctx))
    parts = [part for part in [text, *fragments] if part]
    return "\n\n".join(parts)


def _assign_id(message: Message, run_id: str, index: int) -> Message:
    """Runner 落库前赋 id:f"{run_id}-{n}",n = 赋值时消息列表长度(§2.1 五轮定稿)。"""
    if message.id is not None:
        return message
    return message.model_copy(update={"id": f"{run_id}-{index}"})


def _tool_message(result: ToolResult, call: ToolCall, run_id: str, index: int) -> Message:
    return Message(
        id=f"{run_id}-{index}",
        role="tool",
        content=result.content,
        tool_call_id=call.id,
        tool_is_error=result.is_error,
        tool_untrusted=result.untrusted,
        tool_handle=result.handle,
    )


def _skipped_result(call: ToolCall, finish_reason: ModelFinishReason) -> ToolResult:
    """模型终态非 tool_calls 时,给未执行的调用补一条 is_error 回填(§2.2 不变量)。"""
    reason = (
        "输出被 max_tokens 截断,参数可能不完整"
        if finish_reason == "length"
        else f"模型终态为 {finish_reason},本次调用未进入执行"
    )
    return ToolResult(
        call_id=call.id,
        content=(
            f"{TOOL_RESULT_OPEN}\n未执行:{reason};如需该结果请重新发起调用。\n{TOOL_RESULT_CLOSE}"
        ),
        is_error=True,
    )


def _redact(message: str) -> str:
    return _SECRET_PATTERN.sub("***", message)
