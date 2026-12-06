"""T2-6:崩溃恢复与优雅停机(SQLite 快照作跨进程权威)。

覆盖:运行中被打断 → 快照停在 running、重启后 resume 从最近完成的一步继续、会话历史不留
空洞(靠 Message.id 幂等 + 全量 append);SIGTERM 语义由 Runner.shutdown() 兑现(in-flight
run 落最后一次快照并在步首以 cancelled 收尾);resume 拒绝已终态快照;预算用量自快照接续。

另有一条真实发生过的写入乱序回归:取消落库与在途快照落库竞争同一条 SQLite 写队列,
锁释放早于工作线程提交时,后到的 cancelled 会被先前的 running 覆盖——
test_cancelled_save_never_lands_before_inflight_write 把这个竞态窗口钉成可复现用例。
"""

from __future__ import annotations

import asyncio
import sqlite3
import threading
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

import pytest
from mainspring.agent import Agent
from mainspring.errors import AgentRunError
from mainspring.model import ChatModel, ModelProfile, ModelSettings, Provider, StreamEvent
from mainspring.runner import RunConfig, Runner
from mainspring.tool import Tool, tool
from mainspring.types import (
    Message,
    ModelResponse,
    RunEvent,
    RunSnapshot,
    ToolCall,
    ToolSpec,
    Usage,
)

# 可选外挂缺失即整文件跳过。这里刻意不用 pytest.importorskip:test_coding_cli 会
# import 本模块的 ScriptModel,importorskip 抛出的 Skipped 会顺着那条 import 泄给
# 别人;改成「守卫导入 + 模块级 skipif」,本文件照旧整文件跳过,导入方不受牵连。
try:
    from mainspring_session_sqlite import open_sqlite
except ModuleNotFoundError:  # pragma: no cover - 仅 extras-isolation 矩阵触发
    open_sqlite = None  # type: ignore[assignment]

pytestmark = pytest.mark.skipif(open_sqlite is None, reason="缺 mainspring-session-sqlite 外挂")


class ListSink:
    def __init__(self) -> None:
        self.events: list[RunEvent] = []

    async def emit(self, event: RunEvent) -> None:
        self.events.append(event)

    def of_type(self, event_type: str) -> list[RunEvent]:
        return [event for event in self.events if event.type == event_type]

    @property
    def run_id(self) -> str:
        return self.events[0].run_id


class ScriptModel(ChatModel):
    """脚本模型:第 N 次调用按脚本回放,脚本耗尽后返回终结文本;可选阻塞。"""

    __test__ = False

    def __init__(
        self,
        scripts: list[ModelResponse] | None = None,
        *,
        final: str = "完成",
        block_until: asyncio.Event | None = None,
        block_from: int = 1,
        started: asyncio.Event | None = None,
    ) -> None:
        super().__init__(
            profile=ModelProfile(model="script", context_window=8192, supports_tools=True),
            provider=Provider(name="test"),
        )
        self.scripts = list(scripts or [])
        self.final = final
        self.block_until = block_until
        self.block_from = block_from
        self.started = started
        self.calls = 0

    async def chat(
        self, messages: list[Message], tools: list[ToolSpec], settings: ModelSettings
    ) -> ModelResponse:
        self.calls += 1
        if self.started is not None:
            self.started.set()
        if self.block_until is not None and self.calls >= self.block_from:
            await self.block_until.wait()  # 卡在模型调用里,模拟进程被 kill 的时刻
        if self.scripts:
            return self.scripts.pop(0)
        return ModelResponse(
            message=Message(role="assistant", content=self.final),
            usage=Usage(),
            finish_reason="stop",
        )

    async def stream(
        self, messages: list[Message], tools: list[ToolSpec], settings: ModelSettings
    ) -> AsyncIterator[StreamEvent]:
        response = await self.chat(messages, tools, settings)
        yield StreamEvent(type="text", text=response.message.text_content())
        yield StreamEvent(type="finish", finish_reason=response.finish_reason)


@tool
def add(a: int, b: int) -> int:
    """两数相加。"""
    return a + b


def _tool_call_response(call_id: str = "c1") -> ModelResponse:
    return ModelResponse(
        message=Message(
            role="assistant",
            content="",
            tool_calls=[ToolCall(id=call_id, name="add", arguments='{"a":1,"b":2}')],
        ),
        usage=Usage(input_tokens=6, output_tokens=2),
        finish_reason="tool_calls",
    )


def _agent(model: ChatModel, tools: list[Tool] | None = None) -> Agent:
    return Agent(name="demo", instructions="", model=model, tools=tools or [add])


def _assert_no_history_holes(history: list[Message]) -> None:
    """每个 assistant tool_call 都必须在历史里有对应 tool 结果,且不重复(§2.2 / §2.9)。"""
    answered: list[str] = [
        message.tool_call_id
        for message in history
        if message.role == "tool" and message.tool_call_id is not None
    ]
    for message in history:
        for call in message.tool_calls:
            assert call.id in answered, f"调用 {call.id} 没有 tool 结果(历史空洞)"
    assert len(answered) == len(set(answered)), "同一调用出现多条 tool 结果(重复 append)"


async def test_crash_mid_run_then_resume_from_last_snapshot(tmp_path: Path) -> None:
    path = tmp_path / "session.db"
    store, checkpoint = open_sqlite(path)
    sink = ListSink()
    runner = Runner(store=store, checkpoint=checkpoint, sink=sink)
    session = runner.session("s1")
    # 第 1 步正常完成工具;第 2 步卡住(此处「进程被 kill」)
    model = ScriptModel(
        [_tool_call_response()],
        block_until=asyncio.Event(),
        block_from=2,
        started=asyncio.Event(),
    )
    agent = _agent(model)

    with pytest.raises(asyncio.TimeoutError):
        # 超时须盖过第 1 步全部落库开销(高负载下 0.15s 会打在步末落库途中,
        # 虽已由 _Database.run 的取消收口保序,过小的窗口仍可能让取消落在
        # 第 1 步模型调用上,后续 step_id / tool 断言即失真)
        await asyncio.wait_for(runner.run(agent, "算 1+2", session=session), timeout=1.0)

    run_id = sink.run_id
    snapshot = await checkpoint.load_run(run_id)
    assert snapshot is not None
    # 取消收口(T3-5):Runner 无从区分「进程被杀」与「任务被取消」,两者都以最后一次
    # 落库的快照为准;wait_for 超时走的是取消路径,故状态为 cancelled(进程级崩溃无法
    # 在单测内模拟,但续跑所需的 step_id / 消息序列与崩溃现场一致)
    assert snapshot.status == "cancelled"
    assert snapshot.step_id == 2  # 取消发生在第 2 步中途(第 1 步的工具已回填)
    assert snapshot.session_id == "s1"
    assert any(message.role == "tool" for message in snapshot.messages)

    # 「重启」:全新 Runner / store / checkpoint 实例指向同一文件
    store2, checkpoint2 = open_sqlite(path)
    sink2 = ListSink()
    runner2 = Runner(store=store2, checkpoint=checkpoint2, sink=sink2)
    agent2 = _agent(ScriptModel(final="恢复了,1+2=3"))

    result = await runner2.resume(run_id, agent2)

    assert result.finish_reason == "stop"
    assert result.message is not None and "恢复" in result.message.text_content()
    assert sink2.of_type("run_started")  # 恢复路径同样发事件(run_id 不变)
    history = await store2.load("s1")
    _assert_no_history_holes(history)
    assert any(message.role == "tool" for message in history)


async def test_cancelled_save_never_lands_before_inflight_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """取消打在落库途中不乱序:cancelled 快照不能被先前 in-flight 的 running 快照覆盖。

    竞态形态(修复前):取消命中 _Database.run 的在途 to_thread 写时,async with 锁先
    释放而工作线程仍在提交——紧随其后的 _cancel 落库先完成,先前 in-flight 的快照后
    提交,最终状态被回滚。与高负载下 test_crash_mid_run 的偶发失败同根因。
    修复后的保证:锁持有至工作线程提交完成;取消路径的写必须排队,不能插队。
    本用例用 gated_execute 挡住首个写,把窗口从「高负载偶发」变成确定性构造。
    """
    _, checkpoint = open_sqlite(tmp_path / "session.db")
    db = checkpoint._db
    real_execute = db._execute
    first_seen = threading.Event()
    first_started = threading.Event()
    gate = threading.Event()

    def gated_execute(operation: Callable[[sqlite3.Connection], Any]) -> Any:
        if not first_seen.is_set():
            first_seen.set()
            first_started.set()
            gate.wait(timeout=5)  # 挡住首个写:制造「取消打在落库途中」的窗口
        return real_execute(operation)

    monkeypatch.setattr(db, "_execute", gated_execute)

    def _snap(status: str) -> RunSnapshot:
        return RunSnapshot(
            agent_name="demo",
            messages=[Message(id="m1", role="user", content="算")],
            step_id=1,
            config=RunConfig(),
            status=status,
        )

    # 写 1(running)在途中被取消;写 2(cancelled)紧随其后
    task1 = asyncio.create_task(checkpoint.save_step("run_race", _snap("running")))
    while not first_started.is_set():
        await asyncio.sleep(0)
    task1.cancel()  # 取消打在落库途中:锁必须仍被在途写持有
    task2 = asyncio.create_task(checkpoint.save_step("run_race", _snap("cancelled")))
    # 窗口暴露:错误实现提前放锁,task2 会抢先进线程先提交
    await asyncio.sleep(0.05)
    gate.set()  # 放行线程 1:错误实现下 running 后提交、覆盖 cancelled
    with pytest.raises(asyncio.CancelledError):
        await task1
    await task2

    snapshot = await checkpoint.load_run("run_race")
    assert snapshot is not None
    assert snapshot.status == "cancelled"


async def test_resume_fills_session_lag_without_holes(tmp_path: Path) -> None:
    """Session 落后于快照(崩溃时序):恢复后全量 append + id 去重自然补齐,不留空洞。"""
    path = tmp_path / "session.db"
    store, checkpoint = open_sqlite(path)
    runner = Runner(store=store, checkpoint=checkpoint, sink=ListSink())
    snapshot = RunSnapshot(
        agent_name="demo",
        session_id="s1",
        messages=[
            Message(id="run_x-0", role="user", content="算 1+2"),
            Message(
                id="run_x-1",
                role="assistant",
                content="",
                tool_calls=[ToolCall(id="c1", name="add", arguments='{"a":1,"b":2}')],
            ),
            Message(
                id="run_x-2",
                role="tool",
                content="3",
                tool_call_id="c1",
            ),
        ],
        step_id=1,
        usage=Usage(input_tokens=6, output_tokens=2),
        config=RunConfig(),
        status="running",
        saved_at=1.0,
    )
    await checkpoint.save_step("run_x", snapshot)
    # Session 只写进了第一条(模拟 append 未跟上快照)
    await store.append("s1", [snapshot.messages[0]])

    result = await Runner(store=store, checkpoint=checkpoint, sink=ListSink()).resume(
        "run_x", _agent(ScriptModel(final="补完"))
    )

    assert result.finish_reason == "stop"
    history = await store.load("s1")
    assert [message.id for message in history][:3] == ["run_x-0", "run_x-1", "run_x-2"]
    _assert_no_history_holes(history)
    assert runner.session("s1").session_id == "s1"


async def test_shutdown_saves_snapshot_and_run_ends_cancelled(tmp_path: Path) -> None:
    """SIGTERM 语义的完整兑现:in-flight run 落最后一次快照、在步首以 cancelled 收尾。

    两个状态刻意的「不一致」是契约:终态 finish_reason=cancelled,而快照仍存 running
    ——停机不是失败,快照必须保持可 resume 的形态。
    """
    path = tmp_path / "session.db"
    store, checkpoint = open_sqlite(path)
    sink = ListSink()
    runner = Runner(store=store, checkpoint=checkpoint, sink=sink)
    started = asyncio.Event()
    release = asyncio.Event()
    model = ScriptModel(
        [_tool_call_response(), _tool_call_response("c2")], started=started, block_until=release
    )

    task = asyncio.create_task(runner.run(_agent(model), "算"))
    await started.wait()  # run 已在途(卡在模型调用里)

    handled = await runner.shutdown()  # 等价于收到 SIGTERM 后的停机动作
    assert handled == 1
    release.set()  # 放行在途调用,让 run 走到步首
    result = await task

    assert result.finish_reason == "cancelled"  # 步首以 cancelled 收尾
    snapshot = await checkpoint.load_run(sink.run_id)
    assert snapshot is not None
    assert snapshot.status == "running"  # 停机快照可被 resume 接续

    # 重启后从该快照续跑
    store2, checkpoint2 = open_sqlite(path)
    resumed = await Runner(store=store2, checkpoint=checkpoint2, sink=ListSink()).resume(
        sink.run_id, _agent(ScriptModel(final="续跑完成"))
    )
    assert resumed.finish_reason == "stop"


async def test_shutdown_with_no_active_runs_is_noop(tmp_path: Path) -> None:
    store, checkpoint = open_sqlite(tmp_path / "session.db")
    assert await Runner(store=store, checkpoint=checkpoint, sink=ListSink()).shutdown() == 0


async def test_resume_rejects_terminal_snapshot(tmp_path: Path) -> None:
    """终态快照没有可续的执行点:resume 必须显式拒绝,而不是空跑一轮假装恢复。"""
    _, checkpoint = open_sqlite(tmp_path / "session.db")
    await checkpoint.save_step(
        "run_done",
        RunSnapshot(
            agent_name="demo",
            messages=[],
            step_id=2,
            config=RunConfig(),
            status="finished",
        ),
    )
    runner = Runner(checkpoint=checkpoint, sink=ListSink())

    with pytest.raises(AgentRunError, match="不在可处理态"):
        await runner.resume("run_done", _agent(ScriptModel()))


async def test_resume_rejects_agent_name_mismatch(tmp_path: Path) -> None:
    """agent_name 校验挡住「把别的 agent 的半截对话喂错大脑」:快照与代码漂移时显式失败。"""
    _, checkpoint = open_sqlite(tmp_path / "session.db")
    await checkpoint.save_step(
        "run_x",
        RunSnapshot(agent_name="other", messages=[], step_id=1, config=RunConfig()),
    )
    runner = Runner(checkpoint=checkpoint, sink=ListSink())

    with pytest.raises(AgentRunError, match="不一致"):
        await runner.resume("run_x", _agent(ScriptModel()))


async def test_resume_continues_usage_from_snapshot(tmp_path: Path) -> None:
    """预算用量自快照接续:恢复后的 total_usage 累加原 run 已花的部分(§2.6)。"""
    _, checkpoint = open_sqlite(tmp_path / "session.db")
    await checkpoint.save_step(
        "run_x",
        RunSnapshot(
            agent_name="demo",
            messages=[Message(id="m1", role="user", content="历史")],
            step_id=1,
            usage=Usage(input_tokens=100, output_tokens=50),
            config=RunConfig(),
            status="running",
        ),
    )
    runner = Runner(checkpoint=checkpoint, sink=ListSink())

    result = await runner.resume("run_x", _agent(ScriptModel(final="ok")))

    assert result.usage.input_tokens == 100 and result.usage.output_tokens == 50


async def test_resume_restarts_wall_clock_and_keeps_no_progress(
    tmp_path: Path,
) -> None:
    """恢复后墙钟重起、无进展计数接续(两者口径不同,不能都清零或都保留)。"""
    _, checkpoint = open_sqlite(tmp_path / "session.db")
    await checkpoint.save_step(
        "run_x",
        RunSnapshot(
            agent_name="demo",
            messages=[Message(id="m1", role="user", content="历史")],
            step_id=1,
            config=RunConfig(no_progress_steps=2),
            no_progress=["add"],
            status="running",
        ),
    )
    runner = Runner(checkpoint=checkpoint, sink=ListSink())
    model = ScriptModel([_tool_call_response("c1")])

    result = await runner.resume("run_x", _agent(model))

    assert result.finish_reason == "no_progress"  # 第一步指纹已带出,第二步即触发
    assert model.calls == 1


def _snapshot_roundtrip_guard(snapshot: RunSnapshot) -> dict[str, Any]:
    """辅助:确保快照字段可完整序列化(八要素 + 版本 + agent_name)。"""
    return snapshot.model_dump()
