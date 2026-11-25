"""server 侧流式枢纽(T11-3):FanoutSink + RunRegistry + RunChannel。

数据流:Runner 内联 ``await sink.emit(RunEvent)`` → FanoutSink 按 run_id 路由 →
RunChannel.publish:脱敏后的 RunEvent 记档 + AG-UI 编码进缓冲 + 推给全部订阅队列。

两条内核约定决定这里的形状(core/tracing.py):
1. **慢 sink 拖慢运行**——publish 的 append / put 无 await,同步段原子;订阅队列
   put_nowait,慢消费者只堆积自己的队列,不反压运行;
2. **脱敏先于任何外发**——FanoutSink.emit 先 ``redact_event`` 再入通道,缓冲与
   实时推送看到的是同一份掩码事件。

游标语义:AG-UI 缓冲索引(全局单调,SSE ``id:`` 行下发,重连 ``?cursor=N`` 从 N
之后重放)。卡片写的「游标 = (step_id, seq)」落地为缓冲索引:挂起恢复路径 seq 会
重排(core 注明不可假设全局唯一),缓冲索引才是无重复无空洞的游标。

断开即停推不杀运行:运行在独立 task 里跑完,连接只是缓冲的读者——恢复页可
重连续读。thread_id 本卡缺省 = run_id(单轮无会话);T11-4 引入会话后绑定
session_id。
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from mainspring.agent import Agent
from mainspring.logconf import run_prefix
from mainspring.runner import Runner
from mainspring.tracing import redact_event
from mainspring.types import RunEvent

from .agui import AguiEncoder
from .approvals import ApprovalLog
from .sessions import SessionIndex

__all__ = ["AppState", "FanoutSink", "RunChannel", "RunRegistry"]

_logger = logging.getLogger("mainspring.server.streaming")

_FINISHED = frozenset({"RUN_FINISHED", "RUN_ERROR"})


class AppState:
    """装配层注入面:runner=None 即骨架期,对应路由显式 501(T11-1 口径)。"""

    def __init__(
        self,
        *,
        runner: Any | None = None,
        agent: Any | None = None,
        no_web_agent: Any | None = None,
        web_hard_disabled: bool = False,
        deps_factory: Callable[[], Any] | None = None,
        session_index_path: Path | None = None,
        session_index_dsn: str | None = None,
        previewer: Callable[[Any], dict[str, Any]] | None = None,
        run_config: Any | None = None,
        uploads_dir: Path | None = None,
        event_downstream: Sequence[Any] | None = None,
    ) -> None:
        self.runner = runner
        self.agent = agent
        # 联网开关(T15-⑬):POST /runs 按请求级 web 字段选装 agent——
        # no_web_agent = 不带 web_search / web_fetch 的装配变体(None = 未注入,
        # 请求 web:false 显式 422);web_hard_disabled = --no-web 硬关,
        # 请求 web:true 显式 422(不静默忽略)
        self.no_web_agent = no_web_agent
        self.web_hard_disabled = web_hard_disabled
        self.deps_factory = deps_factory
        # 审批预览(T10-3 结构化 diff)由装配层注入:server 不感知任何工具语义,
        # 只把 PendingCall.call 交给 previewer 渲染,None 即不带 preview 字段
        self.previewer = previewer
        # 每次 run 的 RunConfig(如 approval_ttl):装配层定,spawn 透传 runner.run
        self.run_config = run_config
        # 上传落盘目录(T15-⑤):None = /uploads 端点 501 占位(骨架纪律);
        # 装配层传 policy.root 的直接子目录,响应里的相对路径模型 read_file 才可用
        self.uploads_dir = uploads_dir
        self.registry = RunRegistry()
        # 会话索引持久档(T15-⑭b):dsn 给定 = ms_sessions 表(session backend=
        # postgres,零文件);否则 JSON 文件(None = 纯内存,测试档)
        self.session_index = SessionIndex(session_index_path, dsn=session_index_dsn)
        # 会话审批记录(T19):与会话索引同目录 / 同库,独立文件与表,不污染索引 dict
        self.approval_log = ApprovalLog(
            path=(
                None
                if session_index_path is None
                else session_index_path.with_name("approvals.json")
            ),
            dsn=session_index_dsn,
        )
        if runner is not None:
            # 事件面接管:Runner 的 sink 换成 fan-out,终端原有消费方由装配层
            # 自行决定是否经 FanoutSink 转发(本卡直接替换,core 不动)。
            # downstream = 可选导出层(Langfuse 面板等),发的是同一份脱敏事件
            event_downstream = event_downstream or ()
            runner.sink = FanoutSink(
                self.registry,
                approvals=self.approval_log,
                sessions=self.session_index,
                downstream=event_downstream,
            )


class RunChannel:
    """单 run 的事件通道:RunEvent 记档 + AG-UI 缓冲 + 订阅队列广播。"""

    def __init__(self, run_id: str, thread_id: str | None = None) -> None:
        self.run_id = run_id
        # AG-UI threadId = 会话语义:有会话的 run 绑 session_id,单轮绑 run_id
        self.thread_id = thread_id or run_id
        self.raw_events: list[RunEvent] = []
        self.buffer: list[dict[str, Any]] = []
        self.subscribers: set[asyncio.Queue[tuple[int, dict[str, Any]]]] = set()
        self.task: asyncio.Task[Any] | None = None  # spawn 认领时回填
        self.task_exception: BaseException | None = None
        self._encoder = AguiEncoder(thread_id=self.thread_id, run_id=self.run_id)
        self._appeared = asyncio.Event()
        # 回收起算点(⑩):首次观察到 run 收口的单调时钟戳;None = 尚未收口
        self._ended_since: float | None = None

    @property
    def finished(self) -> bool:
        """缓冲里已见终态事件(RUN_FINISHED / RUN_ERROR)。"""
        return any(item["type"] in _FINISHED for item in self.buffer)

    @property
    def ended(self) -> bool:
        """run 已收口:缓冲见终态,或驱动 task 已结束。

        task 结束但无终态事件(取消 / 异常先于事件)也是死通道,同样纳入回收;
        挂起 run 的 task 活着等审批,永不满足本条件。
        """
        return self.finished or (self.task is not None and self.task.done())

    def _mark_ended(self) -> None:
        """收口起算:首次收口时刻起算 TTL;重复调用幂等。"""
        if self._ended_since is None:
            self._ended_since = time.monotonic()

    @property
    def failed(self) -> bool:
        return any(item["type"] == "RUN_ERROR" for item in self.buffer)

    async def wait_first_event(self, timeout_s: float) -> None:
        """spawn 认领等待:run_started 落缓冲即返回。"""
        await asyncio.wait_for(self._appeared.wait(), timeout=timeout_s)

    def publish(self, event: RunEvent) -> None:
        """事件入通道:记档 → 编码 → 广播。append 与 put 之间无 await,原子。"""
        self.raw_events.append(event)
        encoded = self._encoder.encode(event)
        if not self._appeared.is_set():
            self._appeared.set()
        for item in encoded:
            index = len(self.buffer)
            self.buffer.append(item)
            if item["type"] in _FINISHED:
                self._mark_ended()  # 终态事件落缓冲即起算回收 TTL(⑩)
            for queue in self.subscribers:
                queue.put_nowait((index, item))

    def subscribe(self) -> tuple[int, asyncio.Queue[tuple[int, dict[str, Any]]]]:
        """注册订阅队列,返回重放起点与队列。

        重放 ``buffer[cursor:start]`` + 依次消费队列 = 全量无重无丢:publish 的
        append 先于 put 且同步段原子,两侧顺序一致。
        """
        queue: asyncio.Queue[tuple[int, dict[str, Any]]] = asyncio.Queue()
        start = len(self.buffer)
        self.subscribers.add(queue)
        return start, queue

    def unsubscribe(self, queue: asyncio.Queue[tuple[int, dict[str, Any]]]) -> None:
        """断开即停推:只摘队列,不影响运行 task 与缓冲。"""
        self.subscribers.discard(queue)

    def replay(self, cursor: int, start: int) -> list[dict[str, Any]]:
        """重放 [cursor, start) 区间的缓冲事件(断线重连的补发段)。"""
        return self.buffer[cursor:start]

    def record_exception(self, exc: BaseException | None) -> None:
        self.task_exception = exc


class FanoutSink:
    """TracingSink 实现(结构化子类型):按 run_id 路由到注册表通道。

    emit 全程非阻塞(队列 put_nowait),遵守「慢 sink 拖慢运行」的内核约定;
    脱敏在本层完成,通道内不重复。

    **可选下游导出(``downstream``)**:装配层注入的外发 sink(Langfuse 面板等),
    收到的是与通道同一份脱敏事件(不二次脱敏,导出层自己再滤一遍也无害)。
    下游失败只 warning 不上抛——面板是锦上添花,不能拖垮运行;这与「慢 sink
    不反压」同纪律:导出层挂了,前端流和运行照常。

    **唯一例外是审批事件(T19)**:approval_pending / approval_resolved 是挂起边界,
    一次 run 最多几条,且随后就要等人介入。这里先 ``await`` 把展示记录落盘再
    publish,保证「前端看到卡片时记录已可查」与内核「先落库后发事件」同纪律。
    普通 token / tool 事件仍走零 await 快路径。落盘失败即向上抛:审批是安全边界,
    宁可中断 run 也不能出现「记录没落盘但工具照样待裁决」。
    """

    def __init__(
        self,
        registry: RunRegistry,
        approvals: ApprovalLog | None = None,
        sessions: SessionIndex | None = None,
        downstream: Sequence[Any] | None = None,
    ) -> None:
        self._registry = registry
        self._approvals = approvals
        self._sessions = sessions
        self._downstream: list[Any] = list(downstream or [])

    async def _record_approval(self, channel: RunChannel, event: RunEvent) -> None:
        """审批事件 → 会话展示记录;单轮无会话 run 不登记(索引里查不到 thread_id)。"""
        if self._approvals is None or self._sessions is None:
            _logger.debug("%s 审批展示记录未装配,跳过登记", run_prefix(event.run_id))
            return
        session_id = channel.thread_id
        if self._sessions.get(session_id) is None:
            _logger.debug(
                "%s 单轮 / 未登记会话,跳过审批展示登记 session=%s",
                run_prefix(event.run_id),
                session_id,
            )
            return
        call_id = str(event.payload.get("call_id") or "")
        if not call_id:
            # 事件形状异常:审批卡不会出现,但工具照样待裁决——必须留痕。
            _logger.warning(
                "%s 审批事件缺 call_id,展示记录未落盘 type=%s",
                run_prefix(event.run_id, event.step_id),
                event.type,
            )
            return
        reason = str(event.payload.get("reason") or "")
        if event.type == "approval_pending":
            await self._approvals.record_pending(session_id, event.run_id, call_id, reason)
        else:
            await self._approvals.record_resolved(
                event.run_id,
                call_id,
                str(event.payload.get("decision") or "deny"),
                reason,
            )

    async def emit(self, event: RunEvent) -> None:
        channel = self._registry.get_or_create(event.run_id)
        if event.type in {"approval_pending", "approval_resolved"}:
            await self._record_approval(channel, event)
        redacted = redact_event(event)
        channel.publish(redacted)
        for sink in self._downstream:
            try:
                await sink.emit(redacted)
            except Exception:
                _logger.warning(
                    "%s 下游导出 sink 失败(忽略,不拖垮运行) sink=%s",
                    run_prefix(event.run_id),
                    type(sink).__name__,
                )


class RunRegistry:
    """run_id → RunChannel 注册表 + spawn 认领。

    run_id 由 core 在 ``runner.run`` 内部生成,POST /runs 拿到它靠「首事件认领」:
    spawn 在锁内发起 task 并等待新 channel 出现(run_started 必是首个事件)。
    锁把「快照 before → 认领」的临界区串行化,并发 POST 各认各的。

    回收(⑩):``_channels`` 此前只增不减,每个通道永久持有 raw_events 与 AG-UI
    缓冲,长驻进程下无界增长。sweep 双闸回收**已收口**的通道——TTL 到期
    (默认 1 小时,重连 cursor 补发的窗口)与数量上限(默认保留最近 100 条,
    最老先走);挂起 run(等审批)与活跃 run 永不回收。触发点在 ``spawn`` 与
    ``get``:spawn 保证增长有界,get 保证查询路径也清陈旧。
    """

    def __init__(self, *, max_finished: int = 100, finished_ttl_s: float = 3600.0) -> None:
        self._channels: dict[str, RunChannel] = {}
        self._spawn_lock = asyncio.Lock()
        self._new_channel = asyncio.Event()
        # spawn 锁内的 thread 提示:创建 channel(RUN_STARTED 编码)前已知 session_id
        self._thread_hint: str | None = None
        # 回收双闸:已收口 run 的保留时长与最大保留条数
        self.max_finished = max_finished
        self.finished_ttl_s = finished_ttl_s

    def _sweep(self) -> None:
        """回收已收口通道:挂起 / 活跃 run 永不回收;双闸 = TTL + 数量上限。"""
        if not self._channels:
            return
        now = time.monotonic()
        ended: list[tuple[float, str]] = []
        for run_id, channel in self._channels.items():
            if not channel.ended:
                continue
            if channel._ended_since is None:
                channel._ended_since = now  # 首见兜底:task 结束无终态事件也有起算点
            ended.append((channel._ended_since, run_id))
        if not ended:
            return
        dead: set[str] = set()
        survivors: list[tuple[float, str]] = []
        for stamp, run_id in ended:
            if now - stamp >= self.finished_ttl_s:  # >=:TTL 即最小保留窗,同 tick 也算到期
                dead.add(run_id)
            else:
                survivors.append((stamp, run_id))
        overflow = len(survivors) - self.max_finished
        if overflow > 0:
            survivors.sort()  # 上限超编:最老的先走
            dead.update(run_id for _, run_id in survivors[:overflow])
        for run_id in dead:
            del self._channels[run_id]

    def get(self, run_id: str) -> RunChannel | None:
        self._sweep()
        return self._channels.get(run_id)

    def get_or_create(self, run_id: str) -> RunChannel:
        channel = self._channels.get(run_id)
        if channel is not None:
            return channel
        channel = RunChannel(run_id, thread_id=self._thread_hint)
        self._thread_hint = None  # 用后即清:hint 只服务下一个新 channel
        self._channels[run_id] = channel
        self._new_channel.set()
        return channel

    async def spawn(
        self,
        runner: Runner,
        agent: Agent,
        message: str,
        *,
        deps: Any = None,
        session: Any | None = None,
        timeout_s: float = 10.0,
        cfg: Any | None = None,
    ) -> RunChannel:
        """发起运行并认领 channel:返回时 run_started 已落缓冲,前端可立即订阅。

        session 传入则 thread_id 绑定其 session_id(RUN_STARTED 编码前生效——
        channel 在首事件 publish 时才创建,hint 由 spawn 锁内预设)。
        """
        async with self._spawn_lock:
            self._sweep()  # 新 run 进场前先清陈旧:增长有界的第一道闸
            before = frozenset(self._channels)
            self._thread_hint = session.session_id if session is not None else None
            self._new_channel.clear()

            async def _drive() -> None:
                # 消费 runner.stream:事件经 emitter 同时进 sink(FanoutSink)与 collector,
                # 这里丢弃产出只负责驱动到终态——流式入口才有 llm_delta,AG-UI 文本
                # 才能逐帧下发(T11-3 曾用 runner.run,文本只整段出现,M11 联调修正)。
                async for _event in runner.stream(
                    agent, message, session=session, deps=deps, cfg=cfg
                ):
                    pass

            task = asyncio.create_task(_drive())
            try:
                # Event 唤醒(无轮询延迟):get_or_create 只在建新 channel 时 set,
                # 状态保持到下次 clear——await 前后的 set 不会丢窗口。锁内串行保证
                # 醒来后首个「不在 before 快照里且已有事件」的 channel 就是本 spawn 的。
                await asyncio.wait_for(self._new_channel.wait(), timeout=timeout_s)
                channel = next(
                    item
                    for run_id, item in self._channels.items()
                    if run_id not in before and item.raw_events
                )
            except TimeoutError:
                task.cancel()
                with contextlib.suppress(BaseException):
                    await task
                raise
            channel.task = task

            def _on_done(done: asyncio.Task[Any]) -> None:
                if not done.cancelled():
                    exc = done.exception()
                    channel.record_exception(exc)
                    if exc is not None:
                        # 无终态事件的任务异常此前只记在 channel 里,SSE 侧未必看得到
                        _logger.warning(
                            "%s 运行任务异常结束(可能无终态事件) error=%s",
                            run_prefix(channel.run_id),
                            type(exc).__name__,
                        )
                channel._mark_ended()  # 取消 / 异常无终态事件也要有回收起算点(⑩)

            task.add_done_callback(_on_done)
            return channel
