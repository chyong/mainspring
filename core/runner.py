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
    Hook 管道(T2-1,§2.2):每条调用先过 pre_tool_use 三态裁决(deny 短路、异常按 deny、
      require_approval 挂起),执行后交 post_tool_use 观察;新增 Hook 只改 Agent.hooks,
      循环体不动(M1 红线);裁决审计落 hook 事件
    provider 能力降级(§2.8)经 providers.base.apply_profile 在本层接线:硬需求缺 → 报错,
      软需求(并行 / reasoning)→ 降级,不撞 provider 500
    挂起 = 最后一步快照 + pending 集合(§2.6):审批通过 / 崩溃恢复复用同一条快照路径
    事件定序:消费方以 (step_id, seq) 排序;seq 在事件构造的同步段分配,无重复无空洞
    失败脱敏:run_failed 的异常消息经 _redact 抹掉 sk- / Bearer 形态的密钥片段

默认内存三件套(MemoryCheckpoint / ConsoleSink / MemoryStore)构造体内实例化,
避免类定义期默认实例被所有 Runner 共享(§2.11 六轮终审注)。
公开面收敛在 __all__(Runner / RunConfig / RunResult);其余符号是内部装配件,
名字与形状都可能随循环调整,外部不要 import。
"""

from __future__ import annotations

import asyncio
import logging
import re
import threading
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine
from dataclasses import dataclass, field
from functools import partial
from typing import Any, NoReturn, cast

from .agent import Agent
from .context import ContextManager
from .errors import AgentRunError
from .guardrails import GuardrailOutcome, GuardrailPipeline, GuardrailViolation
from .hooks import HookDecision, HookPipeline, build_pipeline
from .logconf import log_event, run_prefix
from .model import (
    ChatModel,
    ModelSettings,
    StreamAggregator,
    drain_fallbacks,
)
from .output import StructuredOutputModel, drain_output_retries, parse_output
from .providers.base import apply_profile, check_message_capabilities
from .session import MemoryCheckpoint, MemoryStore, RunCheckpoint, Session, SessionStore
from .tool import TOOL_RESULT_CLOSE, TOOL_RESULT_OPEN, ToolRegistry
from .tracing import ConsoleSink, TracingSink
from .types import (
    Message,
    ModelFinishReason,
    ModelResponse,
    PendingCall,
    RunConfig,
    RunContext,
    RunEvent,
    RunEventType,
    RunFinishReason,
    RunResult,
    RunSnapshot,
    ToolCall,
    ToolResult,
    ToolSpec,
    Usage,
    model_to_run_finish_reason,
)

__all__ = ["RunConfig", "RunResult", "Runner"]

_logger = logging.getLogger("mainspring.runner")

# 失败事件里的密钥脱敏(模型 API 错误 / 工具异常消息可能携带 key 片段)
# 只认 sk- 前缀与 Bearer 头两种形态;边界与定位见 _redact
_SECRET_PATTERN = re.compile(r"sk-[A-Za-z0-9_.-]+|Bearer\s+[A-Za-z0-9_.-]+")


@dataclass
class _EventEmitter:
    """单次 run 的事件发射器:消费方以 (step_id, seq) 定序。

    并发语义:seq 的分配(RunEvent 构造与自增)位于 emit 首个 await 之前的同步段,
    即使出现并发 emit 也不会重复或跳号;循环内各发射点都是顺序 await,seq 序即
    实际发生序。start_step 归零 seq:跨步排序必须带 step_id,单独 seq 不保证唯一。
    """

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
        # T21 运维日志单点桥接:在 sink 之前,且不做 await——sink 挂了也要留痕。
        # log_event 内部先判级别再格式化,llm_delta 这类高频事件是零开销短路。
        log_event(event)
        await self.sink.emit(event)
        if self.collector is not None:
            await self.collector(event)
        return event


@dataclass
class _RunState:
    """循环执行态:run 与 approve/deny/resume 恢复路径共用,循环体只此一份。

    由 _prepare_state 统一装配;快照、优雅停机、取消收口都从同一份 state 取数。
    M1 红线的落点:新能力要么进 _prepare_state 注册(Hook / 护栏 / 模型包装),
    要么作为事件流出,不许在 _loop 里加分支。
    """

    run_id: str
    emitter: _EventEmitter
    agent: Agent
    deps: Any
    session: Session | None
    conversation: list[Message]
    usage: Usage
    step_count: int
    last_assistant: Message | None
    registry: ToolRegistry
    specs: list[ToolSpec]
    settings: ModelSettings
    # 实际调用的模型:声明 output_type 时是 StructuredOutputModel(包装 agent.model),
    # 否则就是 agent.model —— 循环只认这一个字段,不关心外面套了几层
    model: ChatModel
    system: str
    max_turns: int
    cfg: RunConfig
    hooks: HookPipeline = field(default_factory=HookPipeline)
    guardrails: GuardrailPipeline = field(default_factory=GuardrailPipeline)
    input_check: asyncio.Task[GuardrailOutcome] | None = None  # 输入护栏在途任务(T2-3)
    deadline: float | None = None  # 墙钟截止(monotonic;resume 时刻重起,§2.6)
    no_progress: list[str] = field(default_factory=list)  # 步级指纹历史(T2-4)
    stop_reason: RunFinishReason | None = None  # 步内触发的预算终态(如工具执行中途超墙钟)
    suspended: bool = False  # 挂起后 Session 保持 active(§2.9),终态才 end_run
    context: ContextManager | None = None  # 上下文压缩(T3-7);None = Agent 未声明策略


class _SuspendRun(BaseException):
    """挂起控制流(不是错误):继承 BaseException,绕过 run_failed 分支。

    挂起点在工具执行前(§2.2 / §2.6):保存最后一步快照后抛出,由 _run / resume 收口为
    status="pending" 的 RunResult;与 asyncio.CancelledError 同理——控制流不占异常词表。
    """

    def __init__(self, result: RunResult) -> None:
        super().__init__("run 已挂起,等待审批")
        self.result = result


@dataclass
class _ModelStep:
    """一步模型调用的二选一结果:模型响应 或 护栏拦截(T2-3)。

    usage 单独携带:拦截时模型可能已经跑完(用量已产生),预算必须照实计入——
    否则护栏一拦就把成本吞掉,步级 / run 级归集全失真。
    """

    response: ModelResponse | None = None
    violations: tuple[GuardrailViolation, ...] = ()
    usage: Usage = field(default_factory=Usage)


def _run_in_new_loop(coro: Coroutine[Any, Any, RunResult]) -> RunResult:
    """在独立线程的独立事件循环里跑协程(run_sync 检测到已有运行中循环时的路径)。

    为什么不直接 asyncio.run:当前线程的循环正在跑(Jupyter / 上层 async 框架),
    再起循环会撞 RuntimeError,也无法阻塞等待结果。线程用 daemon:主线程退出时
    不必等 run 收尾。结果与异常经 box 原样带回主线程重抛(含 CancelledError),
    调用方拿到的语义与 run() 一致。
    """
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
    """agent 运行循环:无状态调度器,run 状态全部在 RunEvent / RunSnapshot 中。

    Runner 实例可复用、可并发跑多个 run;构造时注入三个可替换件,缺省用进程内实现
    (见模块尾注):checkpoint 决定挂起 / 恢复能力,sink 决定事件去向,store 决定
    会话历史存放。同 run_id 的 approve / deny / resume 以 asyncio.Lock 互斥;
    多进程部署不在 v1 保证范围(§2.11)。
    """

    def __init__(
        self,
        *,
        checkpoint: RunCheckpoint | None = None,
        sink: TracingSink | None = None,
        store: SessionStore | None = None,
    ) -> None:
        """注入 checkpoint / sink / store;缺省进程内实现,构造体内实例化(见模块尾注)。"""
        self.checkpoint: RunCheckpoint = (
            checkpoint if checkpoint is not None else MemoryCheckpoint()
        )
        self.sink: TracingSink = sink if sink is not None else ConsoleSink()
        self.store: SessionStore = store if store is not None else MemoryStore()
        # 同 run_id 的 approve / deny / resume 互斥(v1 单进程 Runner 内)
        self._locks: dict[str, asyncio.Lock] = {}
        # in-flight run 执行态:优雅停机(§2.6 SIGTERM)时逐 run 落最后一次快照
        self._active: dict[str, _RunState] = {}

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
        """非流式执行一次 run,返回终态 RunResult。

        参数:session 传入则先载入历史、终态统一回写(幂等去重靠 Message.id);deps
        透传给工具 / Hook / 护栏;cfg 覆盖 Agent 级 max_turns 等运行配置。

        返回与异常:正常终态(含 max_turns / 预算 / no_progress)返回 RunResult 不抛;
        审批挂起返回 status="pending" + pending 列表;工具异常收口为 is_error 回填,
        不炸 run;其余异常发 run_failed 事件后原样抛出。
        """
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
        全部 llm_delta 消费完后结果与 run() 一致(T1-6 验收)。消费方提前 break 或
        抛错时,finally 会取消后台 run 任务——流断了 run 不再空转;正常消费完则由
        await task 透传循环内异常。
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

    # ------------------------------------------------------------------ 审批

    async def approve(
        self,
        run_id: str,
        call_id: str,
        agent: Agent,
        *,
        deps: Any | None = None,
        reason: str | None = None,
        streaming: bool = False,
    ) -> RunResult | None:
        """批准单个待审批调用;pending 全部 resolved 后从快照恢复执行。

        返回 None 表示仍有待审批调用,run 保持挂起;返回 RunResult 即恢复后的终态。
        出错面:call_id 不在 pending、无快照、agent 不一致、TTL 过期均抛 AgentRunError。
        与 deny / resume 串行执行(_run_lock),不会与恢复路径交错写快照。
        streaming 透传恢复路径:恢复后的模型轮发 llm_delta(流式前端逐帧可见)。
        """
        async with self._run_lock(run_id):
            snapshot = await self._decision_snapshot(run_id, agent)
            call = _pop_pending(snapshot, call_id, run_id)
            emitter = _decision_emitter(self.sink, run_id, snapshot)
            await emitter.emit(
                "approval_resolved",
                {"call_id": call.id, "decision": "approve", "reason": reason},
            )
            # 批准即执行并回填:快照成为唯一权威,恢复时该调用已有 tool 结果、不再重新裁决
            # (§2.2「verdict 是时点决策,挂起/恢复不重跑 Hook」)
            result = await _build_registry(agent).execute(call)
            await emitter.emit(
                "tool_call",
                {"call_id": call.id, "name": call.name, "result": result.model_dump()},
            )
            snapshot.messages.append(_tool_message(result, call, run_id, len(snapshot.messages)))
            await build_pipeline(agent.hooks, allowed_tools=agent.allowed_tools).post(
                call, result, _snapshot_context(run_id, snapshot, deps)
            )
            snapshot.saved_at = time.time()
            if snapshot.pending:
                await self.checkpoint.save_step(run_id, snapshot)
                return None
            return await self._resume_snapshot(run_id, snapshot, agent, deps, streaming=streaming)

    async def deny(
        self,
        run_id: str,
        call_id: str,
        agent: Agent,
        *,
        deps: Any | None = None,
        reason: str | None = None,
        streaming: bool = False,
    ) -> RunResult | None:
        """拒绝单个待审批调用:按 Hook deny 同一语义转 is_error 回填,再继续循环。

        返回 None / RunResult 的语义同 approve;被拒的 reason 进 tool 消息,模型可见
        (教模型改走别的路径而不是卡死)。call_id 非法 / 状态不对 / TTL 过期抛
        AgentRunError(见 _decision_snapshot)。streaming 语义同 approve。
        """
        async with self._run_lock(run_id):
            snapshot = await self._decision_snapshot(run_id, agent)
            call = _pop_pending(snapshot, call_id, run_id)
            emitter = _decision_emitter(self.sink, run_id, snapshot)
            await emitter.emit(
                "approval_resolved",
                {"call_id": call.id, "decision": "deny", "reason": reason},
            )
            result = _denied_result(call, reason)
            # 审批 deny 与 Hook deny 同貌:is_error 回填 + tool_call 审计事件(§2.4)
            await emitter.emit(
                "tool_call",
                {"call_id": call.id, "name": call.name, "result": result.model_dump()},
            )
            snapshot.messages.append(_tool_message(result, call, run_id, len(snapshot.messages)))
            snapshot.saved_at = time.time()
            if snapshot.pending:
                await self.checkpoint.save_step(run_id, snapshot)
                return None
            return await self._resume_snapshot(run_id, snapshot, agent, deps, streaming=streaming)

    async def resume(
        self,
        run_id: str,
        agent: Agent,
        *,
        deps: Any | None = None,
        streaming: bool = False,
    ) -> RunResult:
        """从最后快照重建循环继续执行(崩溃恢复);运行配置以快照内 config 为准。

        可恢复状态:running(步末快照)/ cancelled(优雅停机落库,重启后续跑正是其
        用途);状态为 pending 说明人还没裁定,直接恢复会绕过审批,故抛错——先
        approve / deny 再 resume。传入的 agent 只用于校验与装配,历史与配置全取自快照。
        streaming 透传恢复路径(语义同 approve / deny)。
        """
        async with self._run_lock(run_id):
            # cancelled 也要能恢复:优雅停机(§2.6)落的就是 cancelled 快照,重启后续跑正是
            # 它的用途;只有 pending 例外——待审批未裁定,续跑会绕过人的决定
            snapshot = await self._decision_snapshot(
                run_id, agent, statuses=("running", "pending", "cancelled")
            )
            if snapshot.pending:
                raise AgentRunError(
                    f"run {run_id} 仍有 {len(snapshot.pending)} 个待审批调用,"
                    f"请先 approve / deny 后再 resume"
                )
            return await self._resume_snapshot(run_id, snapshot, agent, deps, streaming=streaming)

    def _run_lock(self, run_id: str) -> asyncio.Lock:
        """同 run_id 的 approve / deny / resume 互斥(v1 单进程,§2.11)。

        锁按 run_id 惰性创建、不主动回收:终态 run 的锁留在表里,量级随 run 数增长,
        单进程内可接受;跨进程不互斥,外层需自行加锁。
        """
        lock = self._locks.get(run_id)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[run_id] = lock
        return lock

    async def _decision_snapshot(
        self,
        run_id: str,
        agent: Agent,
        *,
        statuses: tuple[str, ...] = ("pending",),
    ) -> RunSnapshot:
        """审批 / 恢复的前置校验:快照存在、agent 一致、状态合法、pending 的 TTL 未过期。

        statuses 默认只收 pending(审批动作);崩溃恢复(resume)额外接受 running(进程被 kill
        时快照停在 running)与 cancelled(优雅停机 / 取消收口后的快照,重启后续跑正为它准备)。
        """
        snapshot = await self.checkpoint.load_run(run_id)
        if snapshot is None:
            raise AgentRunError(f"run {run_id} 无快照:请先执行 run 或确认挂起已落库")
        if snapshot.agent_name != agent.name:
            raise AgentRunError(
                f"run {run_id} 属于 agent {snapshot.agent_name},与传入 agent {agent.name} 不一致"
            )
        if snapshot.status not in statuses:
            expected = " / ".join(statuses)
            raise AgentRunError(f"run {run_id} 状态为 {snapshot.status},不在可处理态({expected})")
        if snapshot.status == "pending":
            await self._expire_pending(run_id, snapshot)
        return snapshot

    async def _expire_pending(self, run_id: str, snapshot: RunSnapshot) -> None:
        """惰性 TTL 判定:命中即全部 pending 按 deny + ttl_expired 收口,再抛迟到错误。"""
        ttl = snapshot.config.approval_ttl
        if ttl is None or snapshot.saved_at <= 0:
            return
        if time.time() - snapshot.saved_at <= ttl.total_seconds():
            return
        emitter = _decision_emitter(self.sink, run_id, snapshot)
        for pending in snapshot.pending:
            await emitter.emit(
                "approval_resolved",
                {"call_id": pending.call.id, "decision": "deny", "reason": "ttl_expired"},
            )
            snapshot.messages.append(
                _tool_message(
                    _denied_result(pending.call, "ttl_expired"),
                    pending.call,
                    run_id,
                    len(snapshot.messages),
                )
            )
        snapshot.pending = []
        snapshot.status = "finished"
        snapshot.saved_at = time.time()
        await self.checkpoint.save_step(run_id, snapshot)
        raise AgentRunError(
            f"run {run_id} 审批窗口已关闭(TTL 过期),待审批调用已按 deny/ttl_expired 收口"
        )

    async def _resume_snapshot(
        self,
        run_id: str,
        snapshot: RunSnapshot,
        agent: Agent,
        deps: Any,
        streaming: bool = False,
    ) -> RunResult:
        """从快照重建执行态:先补齐已批准但仍未回填的调用,再进入同一循环。

        快照消息深拷贝后作为起点,循环对它的修改在 finally 里统一 append 回 Session;
        若本次恢复又挂起(suspended=True),Session 保持 active,等下一次审批动作收口。
        streaming 与冷启动同一口径:True 时恢复后的模型轮发 llm_delta(前端逐帧可见)。
        """
        emitter = _decision_emitter(self.sink, run_id, snapshot)
        session = (
            Session(snapshot.session_id, self.store) if snapshot.session_id is not None else None
        )
        if session is not None and not session.is_active:
            session.begin_run()
        conversation = [message.model_copy(deep=True) for message in snapshot.messages]
        suspended = False
        try:
            # 恢复也是一次 run 的开端:run_id 不变,resumed 标记让消费方区分冷启动与续跑
            await emitter.emit("run_started", {"agent_name": agent.name, "resumed": True})
            state = await self._prepare_state(
                agent,
                run_id=run_id,
                emitter=emitter,
                deps=deps,
                session=session,
                conversation=conversation,
                usage=snapshot.usage,
                step_count=snapshot.step_id,
                last_assistant=_last_assistant(conversation),
                cfg=snapshot.config,
            )
            state.no_progress = list(snapshot.no_progress)  # 无进展计数自快照接续(§2.6)
            if state.last_assistant is not None and state.last_assistant.tool_calls:
                # 已批准的调用已有 tool 结果 → 跳过;未考察的调用在此恢复后继续考察(§2.2)
                await self._execute_calls(
                    state,
                    state.last_assistant,
                    executed=True,
                    finish_reason=None,
                )
            return await self._loop(state, streaming)
        except _SuspendRun as signal:
            suspended = True
            return signal.result
        finally:
            if session is not None:
                await session.append(conversation)
                if not suspended:
                    session.end_run()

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
        """run 主体:run() / stream() 共用的唯一入口,各终态的收口全在此。

        生命周期:begin_run → 载历史 + 归一输入 → 装配执行态 → 输入护栏与首步并行
        → _loop。三条退出分支互斥:_SuspendRun(吞掉转 pending 结果)、CancelledError
        (先 _cancel 落快照 + 发终态,再原样抛)、Exception(发 run_failed 后抛)。
        finally 统一回写 Session;挂起时保持 active(§2.9)。
        """
        resolved_cfg = cfg or RunConfig()
        run_id = f"run_{uuid.uuid4().hex}"
        emitter = _EventEmitter(
            run_id=run_id,
            parent_run_id=resolved_cfg.parent_run_id,
            sink=self.sink,
            collector=collector,
        )
        conversation: list[Message] = []
        suspended = False
        state: _RunState | None = None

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

            state = await self._prepare_state(
                agent,
                run_id=run_id,
                emitter=emitter,
                deps=deps,
                session=session,
                conversation=conversation,
                usage=Usage(),
                step_count=0,
                last_assistant=None,
                cfg=resolved_cfg,
            )
            self._active[run_id] = state  # 优雅停机需要逐 run 落快照
            # 输入护栏与首步模型调用并行(§2.3):此处只启动任务,_invoke 内 gather / fail-fast
            if len(state.guardrails):
                state.input_check = asyncio.create_task(
                    state.guardrails.check_input(_input_text(input), _tool_context(state))
                )
            return await self._loop(state, streaming)
        except _SuspendRun as signal:
            suspended = True
            return signal.result
        except asyncio.CancelledError:
            # 取消收口(T3-5/§2.4):先落最后一次快照 + 发 cancelled 终态,再原样抛回去。
            # 取消不是异常而是正常终态,吞掉它会让调用方以为 run 还在跑
            if state is not None:
                await self._cancel(state)
            raise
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
            self._active.pop(run_id, None)
            if session is not None:
                # 终态统一 append 回 Session(幂等去重靠 Message.id,见 §2.9)
                await session.append(conversation)
                if not suspended:
                    session.end_run()  # 挂起视作活跃:审批 / TTL 收口前不得释放

    async def _prepare_state(
        self,
        agent: Agent,
        *,
        run_id: str,
        emitter: _EventEmitter,
        deps: Any,
        session: Session | None,
        conversation: list[Message],
        usage: Usage,
        step_count: int,
        last_assistant: Message | None,
        cfg: RunConfig,
    ) -> _RunState:
        """构建循环执行态:run / resume / approve / deny 共用同一套装配。"""
        registry = _build_registry(agent)
        settings = agent.model_settings or agent.model.settings
        # 能力降级守卫(§2.8 / T1-3):硬需求(工具)缺 → UnsupportedCapability;
        # 软需求(并行工具 / reasoning)→ 降级,交回本步实际使用的 spec 与 settings
        specs, settings, degradations = apply_profile(
            agent.model.profile, tools=registry.specs, settings=settings
        )
        # 降级必须留痕(T3-11 收口):静默降级是本条红线最坏的形态——功能看着正常、
        # 性能悄悄打了折,事后只能靠猜。发 warning 而不是新增事件类型:事件面在 T1-7 已定稿,
        # 降级属「装配期配置告警」而非「运行期动作」,用日志不为一次告警动 schema。
        for degradation in degradations:
            _logger.warning("能力降级:%s", degradation)
        system = await _build_system(
            agent,
            RunContext(
                run_id=run_id,
                deps=deps,
                usage=usage,
                session_id=session.session_id if session is not None else None,
            ),
        )
        max_turns = cfg.max_turns if cfg.max_turns is not None else agent.max_turns
        deadline = (
            None if cfg.wall_clock is None else time.monotonic() + cfg.wall_clock.total_seconds()
        )
        return _RunState(
            run_id=run_id,
            emitter=emitter,
            agent=agent,
            model=_wrap_output(agent),
            deps=deps,
            session=session,
            conversation=conversation,
            usage=usage,
            step_count=step_count,
            last_assistant=last_assistant,
            registry=registry,
            specs=specs,
            settings=settings,
            system=system,
            max_turns=max_turns,
            cfg=cfg,
            deadline=deadline,
            hooks=build_pipeline(agent.hooks, allowed_tools=agent.allowed_tools),
            guardrails=GuardrailPipeline(agent.guardrails),
            context=_build_context(agent),
        )

    async def _loop(self, state: _RunState, streaming: bool) -> RunResult:
        """核心循环体(M1 红线:冻结——新能力只走注册与事件,不改本方法)。

        每步固定五拍:步首预算检查(_budget_stop)→ 模型调用(_invoke)→ 用量归集 →
        assistant 消息入列 → 有 tool_calls 则回填后续跑,否则走 _finish 终态。
        所有终止口径(max_turns / 墙钟 / token / 无进展 / 步内触发)收敛在
        _budget_stop 一个出口,循环体不做其它策略判断。
        """
        while True:
            stop = _budget_stop(state)
            if stop is not None:
                return await self._finish(
                    state.emitter,
                    state.run_id,
                    state.usage,
                    state.last_assistant,
                    stop,
                    _stop_detail(state, stop),
                    output_type=state.agent.output_type,
                )
            state.step_count += 1
            state.emitter.start_step(state.step_count)

            response = await self._invoke(state, streaming)
            state.usage = state.usage.merge(response.usage)
            assistant = _assign_id(response.message, state.run_id, len(state.conversation))
            state.conversation.append(assistant)
            state.last_assistant = assistant

            if assistant.tool_calls:
                # §2.2 不变量:assistant 消息内每个 tool_call 最终都有对应 tool result 消息。
                # 终态非 tool_calls(截断 / 内容过滤)时工具不执行,但仍回填「未执行」错误结果——
                # 悬空调用若随会话落库,下一轮请求会被严格端点(如 Anthropic)拒绝。
                executed = response.finish_reason == "tool_calls"
                await self._execute_calls(
                    state,
                    assistant,
                    executed=executed,
                    finish_reason=response.finish_reason,
                )
                if executed:
                    continue

            finish_reason = model_to_run_finish_reason(response.finish_reason)
            return await self._finish(
                state.emitter,
                state.run_id,
                state.usage,
                assistant,
                finish_reason,
                output_type=state.agent.output_type,
            )

    async def _execute_calls(
        self,
        state: _RunState,
        assistant: Message,
        *,
        executed: bool,
        finish_reason: ModelFinishReason | None,
    ) -> None:
        """执行尚未回填的 tool_call:pre Hook 裁决 → 执行 → 回填 → post 观察。

        挂起点在此(§2.2 / §2.6):任一调用 require_approval 即保存快照并抛出 _SuspendRun;
        串行模式首个 require_approval 即挂起,其后未考察的调用恢复后继续考察(其 Hook 此时才跑,
        verdict 是时点决策不重跑)。恢复路径跳过已有 tool 结果的调用(已批准 / 已拒绝同此)。

        并行模式(T3-6)只在**工具执行段**内分叉:循环体、事件契约、回填不变量都不变。
        """
        answered = {
            message.tool_call_id
            for message in state.conversation
            if message.role == "tool" and message.tool_call_id is not None
        }
        calls = [call for call in assistant.tool_calls if call.id not in answered]
        if not calls:
            await self._checkpoint_step(state)
            return
        ctx = _tool_context(state)
        if not executed:
            # 截断 / 内容过滤:不执行也不裁决(不变量只要求每个调用有回填)
            for call in calls:
                await self._backfill(state, call, _skipped_result(call, finish_reason or "stop"))
        elif _parallel_enabled(state) and len(calls) > 1:
            await self._run_calls_parallel(state, calls, ctx)
        else:
            for call in calls:
                await self._run_call_serial(state, call, ctx)
        # 步末落快照(§2.6):崩溃后 resume 从最近完成的一步继续,不必重跑已回填的工具
        await self._checkpoint_step(state)

    async def _run_call_serial(
        self, state: _RunState, call: ToolCall, ctx: RunContext[Any]
    ) -> None:
        """串行路径:裁决 → 执行 → 回填 → post,一个调用一条链走到底。"""
        decision = await state.hooks.pre(call, ctx)
        for audit in decision.audits:
            await state.emitter.emit("hook", audit.payload())
        if decision.requires_approval:
            # reason 为空也要给审批人一句可读的理由(跨进程落库后就是唯一线索)
            await self._suspend(
                state,
                [PendingCall(call=call, reason=decision.reason or _default_approval_reason(call))],
            )
        result = (
            _denied_result(call, decision.reason)
            if decision.denied
            else await self._execute_call(state, call)
        )
        await self._backfill(state, call, result)
        if decision.allowed:
            await state.hooks.post(call, result, ctx)

    async def _run_calls_parallel(
        self, state: _RunState, calls: list[ToolCall], ctx: RunContext[Any]
    ) -> None:
        """并行路径(T3-6):整批裁决 → gather 执行 → 按声明序回填。

        三条纪律决定它是这个形状:

        1. **裁决先整批做完,再决定执行**:任一 `require_approval` 就整批挂起、一个都不执行。
           「一半执行了、一半等审批」的中间态没法审计——恢复时也判断不出哪些副作用已经发生
           (串行模式没有这个歧义:挂起时前面几个已落地,快照里看得见);
        2. **回填顺序按声明序,不按完成序**:tool 消息、`tool_call` 事件、post 审计三处顺序
           必须确定,否则同一份 trace 重放 / diff 会得到不同结果;
        3. **单工具失败不拖垮整批**:`ToolRegistry.execute` 已把工具异常收成 is_error 结果,
           这里再兜一层 `return_exceptions=True`,连它自身抛的意外也不许炸掉同批其它调用。
        """
        decisions: dict[str, HookDecision] = {}
        waiting: list[PendingCall] = []
        for call in calls:
            decision = await state.hooks.pre(call, ctx)
            for audit in decision.audits:
                await state.emitter.emit("hook", audit.payload())
            decisions[call.id] = decision
            if decision.requires_approval:
                waiting.append(
                    PendingCall(call=call, reason=decision.reason or _default_approval_reason(call))
                )
        if waiting:
            await self._suspend(state, waiting)

        runnable = [call for call in calls if decisions[call.id].allowed]
        outcomes = await asyncio.gather(
            *(self._execute_call(state, call) for call in runnable), return_exceptions=True
        )
        results: dict[int, ToolResult] = {
            # pydantic 模型默认不可哈希,只能按对象身份 id(call) 建索引
            id(call): (
                outcome if isinstance(outcome, ToolResult) else _failed_result(call, outcome)
            )
            for call, outcome in zip(runnable, outcomes, strict=True)
        }
        for call in calls:
            decision = decisions[call.id]
            result = (
                results[id(call)] if decision.allowed else _denied_result(call, decision.reason)
            )
            await self._backfill(state, call, result)
        for call in runnable:  # post 观察同样按声明序,不随完成顺序抖动
            await state.hooks.post(call, results[id(call)], ctx)

    async def _execute_call(self, state: _RunState, call: ToolCall) -> ToolResult:
        """执行工具,受墙钟预算约束(§2.4 四件套):超时干净取消在途任务并转 is_error 回填。

        取消而非强杀:工具内部的 `asyncio.wait_for` / to_thread 会随 cancel 收尾;已产生的
        副作用由工具自身幂等性承担(v1 边界,见 §2.7)。回填保证 §2.2 不变量不被预算打破。
        """
        remaining = _remaining_seconds(state)
        if remaining is None:
            return await state.registry.execute(call)
        if remaining <= 0:
            state.stop_reason = "wall_clock"
            return _budget_result(call, "墙钟预算已耗尽,本次调用未执行")
        task: asyncio.Task[ToolResult] = asyncio.create_task(state.registry.execute(call))
        try:
            done, _ = await asyncio.wait({task}, timeout=remaining)
        except asyncio.CancelledError:
            # 上层取消(用户中断 / 流被关闭):在途工具任务一并收尾,不留后台孤儿——
            # create_task 建的任务不会随父任务取消而自动取消,不显式 cancel 就是泄漏
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            raise
        if task in done:
            return task.result()
        task.cancel()  # 在途工具任务干净取消
        await asyncio.gather(task, return_exceptions=True)
        state.stop_reason = "wall_clock"
        return _budget_result(call, "墙钟预算耗尽,在途工具调用已取消")

    async def _backfill(self, state: _RunState, call: ToolCall, result: ToolResult) -> None:
        """统一回填:tool_call 事件 + role="tool" 消息(执行 / deny / 未执行三来源同管道)。"""
        await state.emitter.emit(
            "tool_call",
            {"call_id": call.id, "name": call.name, "result": result.model_dump()},
        )
        state.conversation.append(
            _tool_message(result, call, state.run_id, len(state.conversation))
        )

    def _snapshot(
        self, state: _RunState, *, status: str, pending: list[PendingCall] | None = None
    ) -> RunSnapshot:
        """八要素快照(§2.6):messages / session_id / step_id / usage / pending / config /
        no_progress / status + saved_at,另有 schema_version + agent_name 便于落库校验。"""
        return RunSnapshot(
            agent_name=state.agent.name,
            session_id=state.session.session_id if state.session is not None else None,
            messages=[message.model_copy(deep=True) for message in state.conversation],
            step_id=state.step_count,
            usage=state.usage,
            pending=list(pending or []),
            config=state.cfg,
            no_progress=list(state.no_progress),
            status=cast(Any, status),
            saved_at=time.time(),
        )

    async def _checkpoint_step(self, state: _RunState) -> None:
        """步末快照(status=running):崩溃恢复的续跑点,也是 SIGTERM 的最后一次 save_step。"""
        await self.checkpoint.save_step(state.run_id, self._snapshot(state, status="running"))

    async def shutdown(self) -> int:
        """优雅停机(§2.6 SIGTERM):为所有 in-flight run 落最后一次快照并置 cancelled。

        返回处理的 run 数。快照落库后各 run 在步首以 finish_reason="cancelled" 收尾;
        进程随后退出,重启后用 `Runner.resume(run_id, agent)` 从该快照续跑。
        """
        count = 0
        for state in list(self._active.values()):
            state.stop_reason = "cancelled"
            await self._checkpoint_step(state)
            count += 1
        return count

    async def _cancel(self, state: _RunState) -> None:
        """取消收口(T3-5/§2.4):落最后一次快照(status=cancelled)+ 发 cancelled 终态。

        为什么取消也要发 run_finished:取消是正常终态,不是异常。少了这条事件,下游只能
        从「事件流突然中断」去猜发生了什么;流式客户端断线重连后也无从判断该不该重发。

        快照先落再发事件:事件发不出去(客户端已断)时,落库的 cancelled 状态仍是权威。
        """
        state.stop_reason = "cancelled"
        await self.checkpoint.save_step(state.run_id, self._snapshot(state, status="cancelled"))
        await self._finish(
            state.emitter,
            state.run_id,
            state.usage,
            state.last_assistant,
            "cancelled",
            output_type=state.agent.output_type,
        )

    async def _suspend(self, state: _RunState, pending: list[PendingCall]) -> NoReturn:
        """挂起:落最后一步快照 + pending 集合,发 approval_pending,抛 _SuspendRun。

        顺序有意为先落库后发事件:审批人收到 approval_pending 时,快照必须已经可
        load_run,否则并发 approve 会撞「无快照」。抛出后由调用方(_run / _resume_snapshot)
        收口为 status="pending" 的 RunResult,Session 保持 active。
        """
        snapshot = self._snapshot(state, status="pending", pending=pending)
        await self.checkpoint.save_step(state.run_id, snapshot)
        for item in pending:
            await state.emitter.emit(
                "approval_pending", {"call_id": item.call.id, "reason": item.reason}
            )
        state.suspended = True
        raise _SuspendRun(
            RunResult(
                run_id=state.run_id,
                status="pending",
                usage=state.usage,
                pending=list(pending),
            )
        )

    async def _finish(
        self,
        emitter: _EventEmitter,
        run_id: str,
        usage: Usage,
        message: Message | None,
        finish_reason: RunFinishReason,
        detail: dict[str, Any] | None = None,
        *,
        output_type: type[Any] | None = None,
    ) -> RunResult:
        """统一终态出口:发 run_finished(用量 / finish_reason / 结构化 output)并返回。

        预算类终止经 detail 携带具体数字(§2.4 run_finished 扩展键);output 解析失败
        静默为 None(见 _parse_output_quietly),不让收尾路径再抛错。
        """
        payload: dict[str, Any] = {
            "total_usage": usage.model_dump(),
            "finish_reason": finish_reason,
        }
        parsed = _parse_output_quietly(output_type, message)
        if parsed is not None:
            # 流式没有 RunResult 可拿,结构化结果只能随终态事件出去;非流式两边都有一份
            payload["output"] = parsed.model_dump(mode="json")
        if detail:
            payload.update(detail)  # 预算耗尽 / 无进展的具体数字(§2.4 payload 扩展键)
        await emitter.emit("run_finished", payload)
        return RunResult(
            run_id=run_id,
            message=message,
            usage=usage,
            finish_reason=finish_reason,
            output=parsed,
        )

    async def _build_request(self, state: _RunState) -> list[Message]:
        """构造本步请求视图:先按策略压缩(T3-7),再拼 system 常量区。

        压缩结果**只作用于本次请求**:`state.conversation` 与会话存储保持原文(§2.9),
        所以每步都从原文重算 —— 换模型 / 崩溃恢复不会被一份早期摘要锁死。
        """
        if state.context is None:
            return _build_prompt(state.system, state.conversation)
        result = await state.context.fit(state.system, state.conversation)
        if result.compacted:
            await state.emitter.emit(
                "context_compact",
                {
                    "before_tokens": result.before_tokens,
                    "after_tokens": result.after_tokens,
                    "context_window": state.context.context_window,
                    "threshold": state.context.budget,
                    "summarized_messages": result.summarized_messages,
                    "truncated_tool_results": result.truncated_tool_results,
                },
            )
        return _build_prompt(state.system, result.messages)

    async def _invoke(self, state: _RunState, streaming: bool) -> ModelResponse:
        """单步模型调用 + 输入 / 输出护栏(T2-3)。

        输入护栏与首步调用并行:命中即取消在途模型调用(拦截快于生成);模型先完成而护栏后
        命中同样拦住——护栏判定必须早于工具执行。输出护栏在产出后、回填 / 工具前校验。
        """
        messages = await self._build_request(state)
        # 逐消息能力守卫(§2.8 / T3-11):声明了无视觉却带图,在真正发出请求之前就报错——
        # 各家的「不支持图片」报错形状不同,还有悄悄丢图的,那种 run 全程无错却答非所问
        check_message_capabilities(state.agent.model.profile, messages)
        check, state.input_check = state.input_check, None  # 输入护栏只作用于首步
        ctx = _tool_context(state)
        step = await self._call_guarded(state, messages, check, streaming)
        if step.response is None or step.violations:
            return await self._blocked(state, step.violations, step.usage)

        verdict = await state.guardrails.check_output(step.response.message.text_content(), ctx)
        if not verdict.allowed:
            return await self._blocked(state, verdict.violations, step.response.usage)
        _record_progress(state, step.response)
        return step.response

    async def _call_guarded(
        self,
        state: _RunState,
        messages: list[Message],
        check: asyncio.Task[GuardrailOutcome] | None,
        streaming: bool,
    ) -> _ModelStep:
        """把模型调用与输入护栏并发起来;返回「模型响应」或「护栏拦截」二选一。"""
        if check is None:
            return _ModelStep(response=await self._call_model(state, messages, streaming))
        model_task: asyncio.Task[ModelResponse] = asyncio.create_task(
            self._call_model(state, messages, streaming)
        )
        done, _ = await asyncio.wait({check, model_task}, return_when=asyncio.FIRST_COMPLETED)
        if check in done and not check.result().allowed:
            model_task.cancel()  # 拦截可提前中断:不浪费在途生成
            settled = await asyncio.gather(model_task, return_exceptions=True)
            finished = settled[0]
            return _ModelStep(
                violations=check.result().violations,
                usage=finished.usage if isinstance(finished, ModelResponse) else Usage(),
            )
        response = await model_task
        # 护栏晚于模型完成也要等:晚到的 deny 依旧拦截,放行不能早于判定完成
        outcome = check.result() if check.done() else await check
        if not outcome.allowed:
            return _ModelStep(violations=outcome.violations, usage=response.usage)
        return _ModelStep(response=response)

    async def _call_model(
        self, state: _RunState, messages: list[Message], streaming: bool
    ) -> ModelResponse:
        """一次模型调用(流式 / 非流式同出口),完成时发 llm_call 事件。

        T21:事件只记「结果」(用量 / 重试 / finish),不记耗时与请求规模——排查
        「请求到底发出去没有、卡了多久」时这两项才是关键。只打元数据,不打正文。
        """
        started = time.monotonic()
        prefix = run_prefix(state.run_id, state.step_count)
        _logger.info(
            "%s 模型请求开始 model=%s messages=%d tools=%d streaming=%s",
            prefix,
            state.model.profile.model,
            len(messages),
            len(state.specs),
            streaming,
        )
        try:
            if streaming:
                aggregator = StreamAggregator()
                async for event in state.model.stream(messages, state.specs, state.settings):
                    aggregator.feed(event)
                    # usage / finish 帧也下传(T3-5):客户端要能就地显示「这轮花了多少、为什么结束」,
                    # 而不是等到 run_finished 才知道;exclude_none 保证空字段不污染 payload
                    await state.emitter.emit(
                        "llm_delta", {"delta": event.model_dump(exclude_none=True)}
                    )
                response = aggregator.result()
            else:
                response = await state.model.chat(messages, state.specs, state.settings)
        except Exception as exc:
            # 重试用尽也要留痕:否则 trace 只看得到 run_failed,看不出模型被要求改过几次。
            # 其余异常同样打一条失败日志(原样冒泡),run_failed 事件由 _run 收口。
            if isinstance(exc, AgentRunError):
                await self._emit_output_retries(state)
            _logger.warning(
                "%s 模型请求失败 model=%s error=%s elapsed=%.2fs",
                prefix,
                state.model.profile.model,
                type(exc).__name__,
                time.monotonic() - started,
            )
            raise
        # 降级审计(T3-3):降级发生在模型层,事件只能在 Runner 落 —— 先补发 model_fallback,
        # 再发 llm_call,保证 trace 里「为什么换了模型」出现在「实际用时」之前
        fallbacks = drain_fallbacks(state.model)
        # 真正回答的是谁:有降级记录时就是最后一段的名字,否则是 agent 声明的模型。
        # 少了这一行,llm_call 会把备选的用量记在主模型名下(成本归集直接算错账)
        served_model = fallbacks[-1].to_model if fallbacks else state.model.profile.model
        for record in fallbacks:
            await state.emitter.emit(
                "model_fallback",
                {
                    "from_model": record.from_model,
                    "to_model": record.to_model,
                    "error_type": record.error_type,
                    "reason": record.reason,
                },
            )
        await self._emit_output_retries(state)
        # attempts 来自 provider 层的重试审计(T2-9):流式不重试,聚合结果固定 1
        await state.emitter.emit(
            "llm_call",
            {
                "model": served_model,
                "usage": response.usage.model_dump(),
                "attempts": response.attempts,
                "finish_reason": response.finish_reason,
            },
        )
        _logger.info(
            "%s 模型请求完成 model=%s attempts=%d finish=%s elapsed=%.2fs",
            prefix,
            served_model,
            response.attempts,
            response.finish_reason,
            time.monotonic() - started,
        )
        return response

    async def _emit_output_retries(self, state: _RunState) -> None:
        """把结构化校验失败的重试记录落成输出侧 guardrail 事件(T3-4)。

        复用 guardrail 而不是新造事件类型:语义就是「输出被拒 → 重来」,只是拦截者不是
        Guardrail 而是 schema。每次重试一条,reason 带校验明细,排查不用翻模型原始输出。
        """
        for retry in drain_output_retries(state.model):
            await state.emitter.emit(
                "guardrail",
                {
                    "guardrail_name": "output_type",
                    "verdict": "deny",
                    "phase": "output",
                    "reason": "; ".join(retry.errors),
                    "attempt": retry.attempt,
                    "strategy": retry.strategy,
                },
            )

    async def _blocked(
        self,
        state: _RunState,
        violations: tuple[GuardrailViolation, ...],
        usage: Usage,
    ) -> ModelResponse:
        """护栏拦截收口:发 guardrail 事件,返回 content_filter 合成响应。

        §2.4 映射:content_filter → 运行级 guardrail 终态;循环体因此无需新分支。
        """
        for violation in violations:
            await state.emitter.emit(
                "guardrail",
                {
                    "guardrail_name": violation.guardrail_name,
                    "verdict": "deny",
                    "phase": violation.phase,
                    "reason": violation.reason,
                },
            )
        detail = ";".join(violation.describe() for violation in violations)
        return ModelResponse(
            message=Message(role="assistant", content=f"[[护栏拦截]] {detail}"),
            usage=usage,  # 已产生的模型成本照实记账,不因拦截吞掉
            finish_reason="content_filter",
        )


def _build_context(agent: Agent) -> ContextManager | None:
    """声明了 context_policy 就建一个压缩器(T3-7):阈值按 agent 模型的窗口算。

    窗口取 `agent.model.profile.context_window`(声明位,不是包装器的) —— 压缩判据
    跟着「模型实际能吃多少」走,与结构化 / 限流 / 降级这些外层包装无关。
    """
    policy = agent.context_policy
    if policy is None:
        return None
    return ContextManager(policy, context_window=agent.model.profile.context_window)


def _wrap_output(agent: Agent) -> ChatModel:
    """声明了 output_type 就套一层结构化包装器(T3-4):策略由 Profile 决定,调用方不手配。"""
    if agent.output_type is None:
        return agent.model
    return StructuredOutputModel(agent.model, agent.output_type)


def _parse_output_quietly(output_type: type[Any] | None, message: Message | None) -> Any:
    """把终答解析成 output_type 实例;不适用时返回 None(解析失败也返回 None)。

    包装器已经把重试做完了,这里再失败只可能是终态不是结构化答案(预算收尾 / 护栏拦截 /
    截断),那种情况下 RunResult.output 就该是 None —— 不该让收尾路径再抛一次错。
    """
    if output_type is None or message is None or message.tool_calls:
        return None
    try:
        return parse_output(message, output_type)
    except AgentRunError:
        return None


def _build_registry(agent: Agent) -> ToolRegistry:
    """按 agent 当前声明装配 ToolRegistry;approve / resume 路径同样从这里重建。"""
    registry = ToolRegistry()
    for instance in agent.tools:
        registry.register(instance)
    return registry


def _tool_context(state: _RunState) -> RunContext[Any]:
    """Hook / 工具审计上下文:step_id 与 RunEvent 的 (step_id, seq) 同源(§2.11)。"""
    return RunContext(
        run_id=state.run_id,
        deps=state.deps,
        usage=state.usage,
        session_id=state.session.session_id if state.session is not None else None,
        step_id=state.step_count,
    )


def _snapshot_context(run_id: str, snapshot: RunSnapshot, deps: Any) -> RunContext[Any]:
    """审批路径的上下文:执行态来自快照,不重建循环。"""
    return RunContext(
        run_id=run_id,
        deps=deps,
        usage=snapshot.usage,
        session_id=snapshot.session_id,
        step_id=snapshot.step_id,
    )


def _input_text(value: str | list[Message]) -> str:
    """待检输入文本:输入护栏只看本轮新输入,不重扫历史(历史已在上游过审)。"""
    if isinstance(value, str):
        return value
    return "\n".join(message.text_content() for message in value)


def _normalize_input(value: str | list[Message]) -> list[Message]:
    """输入归一:str 包成单条 user 消息;Message 列表浅拷贝接纳(消息对象不复制)。"""
    if isinstance(value, str):
        return [Message(role="user", content=value)]
    return list(value)


def _build_prompt(system: str, conversation: list[Message]) -> list[Message]:
    """拼本步请求视图:system 常量区固定插在最前,会话消息保持原序。"""
    messages = list(conversation)
    if system:
        messages.insert(0, Message(role="system", content=system))
    return messages


async def _build_system(agent: Agent, ctx: RunContext[Any]) -> str:
    """system 常量区 = instructions + 各 source.resolve 片段(按声明序,落尾部)。"""
    base = agent.instructions
    text = base(ctx) if callable(base) else base
    fragments: list[str] = []
    for source in agent.system_sources:
        fragments.extend(await source.resolve(ctx))
    parts = [part for part in [text, *fragments] if part]
    return "\n\n".join(parts)


def _assign_id(message: Message, run_id: str, index: int) -> Message:
    """Runner 落库前赋 id:f"{run_id}-{n}",n = 赋值时消息列表长度(§2.1 五轮定稿)。"""
    if message.id is not None:
        return message
    return message.model_copy(update={"id": f"{run_id}-{index}"})


def _tool_message(result: ToolResult, call: ToolCall, run_id: str, index: int) -> Message:
    """把 ToolResult 落成 role="tool" 消息;id 同 _assign_id 规则(f"{run_id}-{index}")。"""
    return Message(
        id=f"{run_id}-{index}",
        role="tool",
        content=result.content,
        tool_call_id=call.id,
        tool_is_error=result.is_error,
        tool_untrusted=result.untrusted,
        tool_handle=result.handle,
    )


def _remaining_seconds(state: _RunState) -> float | None:
    """墙钟剩余秒数;未设预算返回 None(不限)。"""
    if state.deadline is None:
        return None
    return state.deadline - time.monotonic()


def _parallel_enabled(state: _RunState) -> bool:
    """本步是否并行执行工具(T3-6):Settings 显式值优先,否则随 Profile。

    `apply_profile` 已把「Profile 不支持却要求并行」降级成串行(§2.8 软需求),所以走到这里
    拿到 True 就意味着能力确实在;False 是调用方显式要求串行。
    """
    flag = state.settings.parallel_tool_calls
    if flag is not None:
        return flag
    return state.model.profile.supports_parallel_tool_calls


def _failed_result(call: ToolCall, exc: BaseException) -> ToolResult:
    """并行批次里的意外异常收成 is_error:一个工具炸了,不该拖垮同批其它调用。

    取消除外——CancelledError 是控制流而不是失败,继续向上抛,否则并行批次会吞掉 run 级取消。
    """
    if isinstance(exc, asyncio.CancelledError):
        raise exc
    return ToolResult(
        call_id=call.id,
        content=(
            f"{TOOL_RESULT_OPEN}\n工具执行失败:{type(exc).__name__}: {exc}\n{TOOL_RESULT_CLOSE}"
        ),
        is_error=True,
    )


def _budget_stop(state: _RunState) -> RunFinishReason | None:
    """终止条件四件套(§2.4 / §2.11):步内已触发 > 步数 > 墙钟 > token > 无进展。

    检查点固定在步首:一步之内产生的用量在本步结束后计入,下一步步首生效——与
    max_turns 的语义一致(不会打断进行中的模型调用,token 计数也才有完整一步可算)。
    """
    if state.stop_reason is not None:
        return state.stop_reason
    if state.step_count >= state.max_turns:
        return "max_turns"
    if state.deadline is not None and time.monotonic() >= state.deadline:
        return "wall_clock"
    budget = state.cfg.token_budget
    if budget is not None and state.usage.budget_tokens >= budget:
        return "token_budget"
    window = max(1, state.cfg.no_progress_steps)
    if len(state.no_progress) >= window and len(set(state.no_progress[-window:])) == 1:
        return "no_progress"
    return None


def _stop_detail(state: _RunState, reason: RunFinishReason) -> dict[str, Any] | None:
    """终态说明:预算耗尽写明口径与数字,无进展写明升级人工(§2.4 run_finished 扩展键)。"""
    if reason == "token_budget":
        return {
            "budget": "token_budget",
            "budget_limit": state.cfg.token_budget,
            "budget_used": state.usage.budget_tokens,
            "budget_exhausted": True,
        }
    if reason == "wall_clock":
        return {
            "budget": "wall_clock",
            "budget_limit_seconds": (
                state.cfg.wall_clock.total_seconds() if state.cfg.wall_clock else None
            ),
            "budget_exhausted": True,
        }
    if reason == "no_progress":
        return {
            "escalate_to_human": True,
            "repeated_tool_sequence": state.no_progress[-1] if state.no_progress else None,
            "no_progress_steps": state.cfg.no_progress_steps,
        }
    return None


def _record_progress(state: _RunState, response: ModelResponse) -> None:
    """记录步级指纹 = 本步 tool call 名称序列;仅保留最近 no_progress_steps 条。

    无工具的步不参与判定:那是终态前奏,不是「原地打转」。
    """
    sequence = "|".join(call.name for call in response.message.tool_calls)
    if not sequence:
        return
    state.no_progress.append(sequence)
    window = max(1, state.cfg.no_progress_steps)
    if len(state.no_progress) > window:
        del state.no_progress[:-window]


def _budget_result(call: ToolCall, reason: str) -> ToolResult:
    """预算触发的未执行回填(与 _skipped_result 同貌:is_error + 可读原因)。"""
    return ToolResult(
        call_id=call.id,
        content=f"{TOOL_RESULT_OPEN}\n未执行:{reason};如需该结果请扩大预算或拆小任务。\n{TOOL_RESULT_CLOSE}",
        is_error=True,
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
    """展示层脱敏:抹掉 sk- / Bearer 形态的密钥片段(run_failed 事件用)。

    是兜底不是承诺:其它形态的凭据不在正则覆盖内,密钥本就不该进异常消息
    (源头治理优先);这里的职责是最后一条防线,不是合规保证。
    """
    return _SECRET_PATTERN.sub("***", message)


def _decision_emitter(sink: TracingSink, run_id: str, snapshot: RunSnapshot) -> _EventEmitter:
    """审批 / 恢复事件的发射器:step_id 接续快照,seq 从 0 重排。

    注意边界:挂起前同一步可能已发出若干事件,恢复后 seq 重新从 0 计——同一
    step_id 内 seq 会重复,消费方不要假设 (step_id, seq) 跨挂起全局唯一。
    """
    emitter = _EventEmitter(
        run_id=run_id,
        parent_run_id=snapshot.config.parent_run_id,
        sink=sink,
    )
    emitter.start_step(snapshot.step_id)
    return emitter


def _pop_pending(snapshot: RunSnapshot, call_id: str, run_id: str) -> ToolCall:
    """从 pending 中取出指定调用;不在集合中即调用方 bug(AgentRunError)。"""
    for index, pending in enumerate(snapshot.pending):
        if pending.call.id == call_id:
            return snapshot.pending.pop(index).call
    raise AgentRunError(f"call {call_id} 不在 run {run_id} 的待审批集合中")


def _default_approval_reason(call: ToolCall) -> str:
    """Hook 未给理由时的兜底文案:审批人跨进程读快照,总得知道在批什么。"""
    return f"工具 {call.name} 需人工审批"


def _last_assistant(messages: list[Message]) -> Message | None:
    """取消息列表中最后一条 assistant;恢复路径据此判断哪些 tool_call 尚未回填。"""
    for message in reversed(messages):
        if message.role == "assistant":
            return message
    return None


def _denied_result(call: ToolCall, reason: str | None) -> ToolResult:
    """审批 deny 回填(与 Hook deny 同貌:is_error=True + reason 进模型可见内容)。"""
    detail = f"审批未通过:{reason}" if reason else "审批未通过"
    return ToolResult(
        call_id=call.id,
        content=f"{TOOL_RESULT_OPEN}\n{detail}\n{TOOL_RESULT_CLOSE}",
        is_error=True,
    )
