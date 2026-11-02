"""T3-6:并行工具执行——真并发 / 声明序回填 / 单点失败隔离 / 裁决与审计顺序。

设计上只动「工具执行段」:循环体、事件契约、§2.2 回填不变量都不变,并行与否由
`ModelSettings.parallel_tool_calls`(显式值优先)与 `Profile.supports_parallel_tool_calls`
共同决定,默认跟随 Profile。

两条验收线各一组用例:

① 并行结果回填顺序稳定(按声明序,不按完成序);单工具失败不影响同批其它项;
② Hook 对并行调用逐一裁决,step 内的审计事件按 call_id 确定排序。

「真并发」不靠计时断言(CI 机器抖动会假红):两个工具互相等待对方到齐才返回,串行实现
必然超时,并行实现必然通过——判定与机器速度无关。
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest
from mainspring.agent import Agent
from mainspring.model import ModelProfile, ModelSettings, TestModel
from mainspring.runner import Runner, _failed_result
from mainspring.session import MemoryCheckpoint
from mainspring.tool import tool
from mainspring.types import (
    HookVerdict,
    Message,
    ModelResponse,
    RunContext,
    RunEvent,
    ToolCall,
    ToolResult,
    Usage,
)

GATE_TIMEOUT = 0.3


class ListSink:
    def __init__(self) -> None:
        self.events: list[RunEvent] = []

    async def emit(self, event: RunEvent) -> None:
        self.events.append(event)

    def of_type(self, event_type: str) -> list[RunEvent]:
        return [event for event in self.events if event.type == event_type]

    def results(self) -> list[dict[str, Any]]:
        return [event.payload["result"] for event in self.of_type("tool_call")]


class VerdictHook:
    """按 call_id 给出裁决,并记录考察顺序(审计顺序由 Runner 定)。"""

    def __init__(self, verdicts: dict[str, HookVerdict] | None = None) -> None:
        self.name = "verdict"
        self.verdicts = verdicts or {}
        self.pre_order: list[str] = []
        self.post_order: list[str] = []

    async def pre_tool_use(self, call: ToolCall, ctx: RunContext[Any]) -> HookVerdict:
        self.pre_order.append(call.id)
        return self.verdicts.get(call.id, HookVerdict(action="allow"))

    async def post_tool_use(self, call: ToolCall, result: ToolResult, ctx: RunContext[Any]) -> None:
        self.post_order.append(call.id)


def _reply(text: str) -> ModelResponse:
    return ModelResponse(
        message=Message(role="assistant", content=text), usage=Usage(), finish_reason="stop"
    )


def _calls_reply(*calls: ToolCall) -> ModelResponse:
    return ModelResponse(
        message=Message(role="assistant", content="", tool_calls=list(calls)),
        usage=Usage(),
        finish_reason="tool_calls",
    )


def _call(call_id: str, name: str, **args: Any) -> ToolCall:
    return ToolCall(id=call_id, name=name, arguments=json.dumps(args))


def _agent(model: TestModel, tools: list[Any], **kwargs: Any) -> Agent:
    return Agent(name="parallel", instructions="", model=model, tools=tools, **kwargs)


def _serial_profile() -> ModelProfile:
    return ModelProfile(
        model="serial-model",
        context_window=8192,
        supports_tools=True,
        supports_parallel_tool_calls=False,
    )


def _gate_tools() -> tuple[Any, dict[str, int], asyncio.Event]:
    """两个调用互相等待:m 必须同时在场才能返回,串行实现必然超时。"""
    arrived = {"n": 0}
    gate = asyncio.Event()

    @tool
    async def meet(tag: str) -> str:
        """两边都到齐才放行。"""
        arrived["n"] += 1
        if arrived["n"] >= 2:
            gate.set()
        await asyncio.wait_for(gate.wait(), timeout=GATE_TIMEOUT)
        return tag

    return meet, arrived, gate


# ---------------------------------------------------------------- 真并发


async def test_tools_run_concurrently_when_profile_supports_it() -> None:
    """Profile 支持并行时无须显式开:默认即并发——门闩等齐、零超时即为实证。"""
    meet, arrived, _gate = _gate_tools()
    model = TestModel(
        [
            _calls_reply(_call("c1", "meet", tag="a"), _call("c2", "meet", tag="b")),
            _reply("done"),
        ]
    )
    sink = ListSink()

    result = await Runner(sink=sink).run(_agent(model, [meet]), "go")

    assert arrived["n"] == 2  # 两个工具真的同时在跑(串行时第一个就超时了)
    assert [item["is_error"] for item in sink.results()] == [False, False]
    assert result.finish_reason == "stop"


async def test_parallel_can_be_forced_off_by_settings() -> None:
    """显式 False 就是串行:第一个调用等不到第二个,超时收成 is_error。"""
    meet, _arrived, _gate = _gate_tools()
    model = TestModel(
        [
            _calls_reply(_call("c1", "meet", tag="a"), _call("c2", "meet", tag="b")),
            _reply("done"),
        ]
    )
    sink = ListSink()

    await Runner(sink=sink).run(
        _agent(model, [meet], model_settings=ModelSettings(parallel_tool_calls=False)), "go"
    )

    errors = [item["is_error"] for item in sink.results()]
    assert errors[0] is True  # 串行:第一个等不到同伴,超时失败
    assert any("超时" in item["content"] for item in sink.results()[:1])


async def test_profile_without_parallel_support_stays_serial() -> None:
    """能力标志说了算:Profile 不支持并行时,即使用户不表态也走串行。"""
    meet, _arrived, _gate = _gate_tools()
    model = TestModel(
        [
            _calls_reply(_call("c1", "meet", tag="a"), _call("c2", "meet", tag="b")),
            _reply("done"),
        ],
        profile=_serial_profile(),
    )
    sink = ListSink()

    await Runner(sink=sink).run(_agent(model, [meet]), "go")

    assert sink.results()[0]["is_error"] is True


# ---------------------------------------------------------------- 顺序与隔离


async def test_results_follow_declaration_order_not_completion_order() -> None:
    """c2 先跑完也要排在 c1 后面:回填顺序进 trace / 进历史,抖动会让重放结果不可比。"""
    finished: list[str] = []

    @tool
    async def work(tag: str, delay: float) -> str:
        """按指定延迟返回。"""
        await asyncio.sleep(delay)
        finished.append(tag)
        return tag

    model = TestModel(
        [
            _calls_reply(
                _call("c1", "work", tag="慢", delay=0.05),
                _call("c2", "work", tag="快", delay=0.0),
            ),
            _reply("done"),
        ]
    )
    sink = ListSink()

    await Runner(sink=sink).run(_agent(model, [work]), "go")

    assert finished == ["快", "慢"]  # 完成序确实是反的
    assert [event.payload["call_id"] for event in sink.of_type("tool_call")] == ["c1", "c2"]


def test_failed_result_turns_unexpected_exception_into_is_error() -> None:
    """registry 自身抛的意外也不许炸掉整批:收成 is_error,但取消要原样上抛。"""
    call = ToolCall(id="c1", name="x", arguments="{}")

    wrapped = _failed_result(call, RuntimeError("炸了"))
    assert wrapped.is_error is True and "炸了" in wrapped.content
    assert wrapped.call_id == "c1"

    with pytest.raises(asyncio.CancelledError):
        _failed_result(call, asyncio.CancelledError())


async def test_single_tool_failure_does_not_affect_siblings() -> None:
    """批内失败隔离:一个炸了收 is_error,同批其余照常成功——一损俱损的批量没人敢用。"""

    @tool
    async def boom() -> str:
        """必定失败。"""
        raise RuntimeError("炸了")

    @tool
    async def fine() -> str:
        """正常返回。"""
        return "ok"

    model = TestModel([_calls_reply(_call("c1", "boom"), _call("c2", "fine")), _reply("done")])
    sink = ListSink()

    await Runner(sink=sink).run(_agent(model, [boom, fine]), "go")

    first, second = sink.results()
    assert first["is_error"] is True and "炸了" in first["content"]
    assert second["is_error"] is False and "ok" in second["content"]


# ---------------------------------------------------------------- Hook 与审计


async def test_hooks_decide_each_call_and_audit_in_declaration_order() -> None:
    @tool
    async def echo(tag: str) -> str:
        """回显。"""
        return tag

    hook = VerdictHook()
    model = TestModel(
        [_calls_reply(_call("c1", "echo", tag="a"), _call("c2", "echo", tag="b")), _reply("done")]
    )
    sink = ListSink()

    await Runner(sink=sink).run(_agent(model, [echo], hooks=[hook]), "go")

    assert hook.pre_order == ["c1", "c2"]  # 逐一裁决,按声明序
    assert hook.post_order == ["c1", "c2"]  # post 观察同样按声明序,不随完成序
    # 审计事件只来自 pre(post 是观察者,没有裁决可记),顺序与裁决顺序一致
    assert [event.payload["call_id"] for event in sink.of_type("hook")] == ["c1", "c2"]


async def test_denied_call_in_parallel_batch_is_not_executed() -> None:
    """deny 逐调用裁决不连坐:被拒的收 is_error 并带原因,同批其余照常执行。"""
    executed: list[str] = []

    @tool
    async def echo(tag: str) -> str:
        """回显。"""
        executed.append(tag)
        return tag

    hook = VerdictHook({"c1": HookVerdict(action="deny", reason="只允许 b")})
    model = TestModel(
        [_calls_reply(_call("c1", "echo", tag="a"), _call("c2", "echo", tag="b")), _reply("done")]
    )
    sink = ListSink()

    await Runner(sink=sink).run(_agent(model, [echo], hooks=[hook]), "go")

    assert executed == ["b"]  # deny 的调用不进执行段
    first, second = sink.results()
    assert first["is_error"] is True and "只允许 b" in first["content"]
    assert second["is_error"] is False


async def test_parallel_batch_suspends_whole_batch_before_any_side_effect() -> None:
    """有调用待审批时整批挂起、一个都不执行:半执行半审批的中间态没法审计。"""
    executed: list[str] = []

    @tool
    async def echo(tag: str) -> str:
        """回显。"""
        executed.append(tag)
        return tag

    hook = VerdictHook({"c2": HookVerdict(action="require_approval", reason="需要人工确认")})
    model = TestModel([_calls_reply(_call("c1", "echo", tag="a"), _call("c2", "echo", tag="b"))])
    checkpoint = MemoryCheckpoint()
    sink = ListSink()

    result = await Runner(checkpoint=checkpoint, sink=sink).run(
        _agent(model, [echo], hooks=[hook]), "go"
    )

    assert result.status == "pending"
    assert [item.call.id for item in result.pending] == ["c2"]
    assert executed == []  # c1 虽然被放行,但整批挂起前不执行
    snapshot = await checkpoint.load_run(result.run_id)
    assert snapshot is not None and snapshot.status == "pending"


async def test_suspended_batch_does_not_raise_for_single_call_batch() -> None:
    """单调用批次照旧走串行路径:并行只解决「多个」的场景,不该改动单调用的既有语义。"""
    hook = VerdictHook()

    @tool
    async def echo(tag: str) -> str:
        """回显。"""
        return tag

    model = TestModel([_calls_reply(_call("c1", "echo", tag="a")), _reply("done")])

    await Runner(sink=ListSink()).run(_agent(model, [echo], hooks=[hook]), "go")

    assert hook.pre_order == ["c1"]


@pytest.mark.parametrize("parallel", [True, False])
async def test_backfill_keeps_every_call_answered(parallel: bool) -> None:
    """§2.2 不变量:无论并行还是串行,历史里每个 tool_call 都有对应 tool 结果。"""

    @tool
    async def echo(tag: str) -> str:
        """回显。"""
        return tag

    model = TestModel(
        [
            _calls_reply(
                _call("c1", "echo", tag="a"),
                _call("c2", "missing", tag="b"),  # 未注册的工具也是 is_error 回填
            ),
            _reply("done"),
        ]
    )
    session = Runner(sink=ListSink()).session(f"p{parallel}")

    await Runner(sink=ListSink()).run(
        _agent(model, [echo], model_settings=ModelSettings(parallel_tool_calls=parallel)),
        "go",
        session=session,
    )

    history = await session.load()
    answered = {
        message.tool_call_id
        for message in history
        if message.role == "tool" and message.tool_call_id is not None
    }
    for message in history:
        for call in message.tool_calls:
            assert call.id in answered, f"调用 {call.id} 没有回填结果"
