"""T2-4:预算四件套(步数 / token / 墙钟 / 无进展)。

覆盖:token 预算按 Usage.budget_tokens 累计并在步首生效、reasoning_tokens 不另计、
墙钟超时取消在途工具并回填 is_error、墙钟自 resume 时刻重起、无进展指纹触发 + 升级人工、
交替序列不误伤、no_progress_steps=1 边界、预算终态仍是 status=finished 且带部分产出。
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from datetime import timedelta
from typing import Any, ClassVar

from mainspring.agent import Agent
from mainspring.hooks import HookPipeline
from mainspring.model import (
    ChatModel,
    ModelProfile,
    ModelSettings,
    Provider,
    StreamEvent,
    ToolCallDelta,
)
from mainspring.runner import RunConfig, Runner
from mainspring.session import MemoryCheckpoint
from mainspring.tool import Tool, tool
from mainspring.types import (
    HookVerdict,
    Message,
    ModelResponse,
    RunContext,
    RunEvent,
    ToolCall,
    ToolSpec,
    Usage,
)


class ListSink:
    """记录事件的测试 sink。"""

    def __init__(self) -> None:
        self.events: list[RunEvent] = []

    async def emit(self, event: RunEvent) -> None:
        self.events.append(event)

    def of_type(self, event_type: str) -> list[RunEvent]:
        return [event for event in self.events if event.type == event_type]


class ScriptModel(ChatModel):
    """按序回放脚本;脚本耗尽后返回终结文本。每步可强制携带同一 usage。"""

    __test__ = False

    def __init__(
        self,
        scripts: list[ModelResponse],
        *,
        final: str = "完成",
        usage: Usage | None = None,
    ) -> None:
        super().__init__(
            profile=ModelProfile(model="script", context_window=8192, supports_tools=True),
            provider=Provider(name="test"),
        )
        self.scripts = list(scripts)
        self.final = final
        self.usage = usage
        self.calls = 0

    def _charge(self, response: ModelResponse) -> ModelResponse:
        return response if self.usage is None else response.model_copy(update={"usage": self.usage})

    async def chat(
        self, messages: list[Message], tools: list[ToolSpec], settings: ModelSettings
    ) -> ModelResponse:
        self.calls += 1
        if self.scripts:
            return self._charge(self.scripts.pop(0))
        return self._charge(
            ModelResponse(
                message=Message(role="assistant", content=self.final),
                usage=Usage(),
                finish_reason="stop",
            )
        )

    async def stream(
        self, messages: list[Message], tools: list[ToolSpec], settings: ModelSettings
    ) -> AsyncIterator[StreamEvent]:
        response = await self.chat(messages, tools, settings)
        yield StreamEvent(type="text", text=response.message.text_content())
        for index, call in enumerate(response.message.tool_calls):
            yield StreamEvent(
                type="tool_call",
                tool_call=ToolCallDelta(
                    index=index, id=call.id, name=call.name, arguments=call.arguments
                ),
            )
        yield StreamEvent(type="usage", usage=response.usage)
        yield StreamEvent(type="finish", finish_reason=response.finish_reason)


executed: list[str] = []
completed: list[str] = []


@tool
def add(a: int, b: int) -> int:
    """两数相加。"""
    executed.append("add")
    return a + b


@tool
def echo(text: str) -> str:
    """原样返回。"""
    executed.append("echo")
    return text


@tool
async def slow_tool(delay: float) -> str:
    """耗时工具(用于墙钟取消)。"""
    await asyncio.sleep(delay)
    completed.append("slow_tool")
    return "done"


def _call_response(names: list[str], *, usage: Usage | None = None) -> ModelResponse:
    calls = [
        ToolCall(
            id=f"c{index}",
            name=name,
            arguments='{"a":1,"b":1}' if name == "add" else '{"text":"x"}',
        )
        for index, name in enumerate(names)
    ]
    return ModelResponse(
        message=Message(role="assistant", content="", tool_calls=calls),
        usage=usage or Usage(),
        finish_reason="tool_calls",
    )


def _agent(model: ChatModel, tools: list[Tool]) -> Agent:
    return Agent(name="demo", instructions="", model=model, tools=tools)


async def test_token_budget_stops_at_step_boundary_with_exhausted_event() -> None:
    """步首判定:预算在步边界生效,不拦腰打断在途步——已产出的部分结果仍随终态返回。"""
    executed.clear()
    sink = ListSink()
    model = ScriptModel(
        [_call_response(["add"]), _call_response(["add"])],
        usage=Usage(input_tokens=3, output_tokens=3),
    )
    runner = Runner(sink=sink)

    result = await runner.run(
        _agent(model, [add]), "算", cfg=RunConfig(token_budget=12, no_progress_steps=99)
    )

    assert result.finish_reason == "token_budget"
    assert model.calls == 2  # 每步 6 tokens,第三步步首 12 >= 12 触发
    finished = sink.of_type("run_finished")[0].payload
    assert finished["budget"] == "token_budget"
    assert finished["budget_used"] == 12 and finished["budget_limit"] == 12
    assert finished["budget_exhausted"] is True
    assert result.status == "finished"  # 预算耗尽仍是优雅终态
    assert result.message is not None  # 携带部分产出


async def test_reasoning_tokens_do_not_count_toward_budget() -> None:
    executed.clear()
    model = ScriptModel(
        [_call_response(["add"])],
        usage=Usage(input_tokens=1, output_tokens=1, reasoning_tokens=1000),
    )

    result = await Runner(sink=ListSink()).run(
        _agent(model, [add]), "算", cfg=RunConfig(token_budget=10, no_progress_steps=99)
    )

    # budget_tokens = input + output = 2 < 10,reasoning 已含于 output 口径,不另计
    assert result.finish_reason == "stop"


async def test_wall_clock_cancels_inflight_tool_and_backfills_error() -> None:
    completed.clear()
    sink = ListSink()
    model = ScriptModel(
        [
            ModelResponse(
                message=Message(
                    role="assistant",
                    content="",
                    tool_calls=[ToolCall(id="c1", name="slow_tool", arguments='{"delay":0.4}')],
                ),
                usage=Usage(),
                finish_reason="tool_calls",
            )
        ]
    )

    result = await Runner(sink=sink).run(
        _agent(model, [slow_tool]),
        "跑个慢任务",
        cfg=RunConfig(wall_clock=timedelta(seconds=0.05), no_progress_steps=99),
    )

    assert result.finish_reason == "wall_clock"
    assert completed == []  # 在途任务被干净取消,没有跑完
    tool_event = sink.of_type("tool_call")[0]
    assert tool_event.payload["result"]["is_error"] is True
    assert "墙钟" in tool_event.payload["result"]["content"]
    assert sink.of_type("run_finished")[0].payload["budget"] == "wall_clock"


async def test_wall_clock_within_budget_finishes_normally() -> None:
    """墙钟内完成则与无预算无异:计时机制不得给正常路径引入行为差异。"""
    completed.clear()
    model = ScriptModel([_call_response(["add"])])

    result = await Runner(sink=ListSink()).run(
        _agent(model, [add]), "算", cfg=RunConfig(wall_clock=timedelta(seconds=5))
    )

    assert result.finish_reason == "stop"


async def test_wall_clock_restarts_from_resume_moment() -> None:
    """§2.6:停机期不计入墙钟——挂起久了再审批,不能一恢复就判超时。"""
    completed.clear()

    class Gate:
        name = "gate"

        async def pre_tool_use(self, call: ToolCall, ctx: RunContext[Any]) -> HookVerdict:
            return HookVerdict(action="require_approval", reason="需确认")

        async def post_tool_use(self, call: ToolCall, result: Any, ctx: RunContext[Any]) -> None:
            return None

    model = ScriptModel([_call_response(["add"])])
    runner = Runner(sink=ListSink(), checkpoint=MemoryCheckpoint())
    agent = Agent(name="demo", instructions="", model=model, tools=[add], hooks=[Gate()])
    cfg = RunConfig(wall_clock=timedelta(seconds=0.15), no_progress_steps=99)

    pending = await runner.run(agent, "算", cfg=cfg)
    assert pending.status == "pending"
    await asyncio.sleep(0.25)  # 停机期间远超墙钟预算

    result = await runner.approve(pending.run_id, "c0", agent)

    assert result is not None
    assert result.finish_reason == "stop"  # 墙钟自 resume 重起,没有误判超时


async def test_no_progress_triggers_and_escalates_to_human() -> None:
    executed.clear()
    sink = ListSink()
    model = ScriptModel([_call_response(["add"]) for _ in range(5)])

    result = await Runner(sink=sink).run(
        _agent(model, [add]), "算", cfg=RunConfig(no_progress_steps=2)
    )

    assert result.finish_reason == "no_progress"
    assert model.calls == 2  # 连续两步同一序列,第三步步首触发
    finished = sink.of_type("run_finished")[0].payload
    assert finished["escalate_to_human"] is True
    assert finished["repeated_tool_sequence"] == "add"
    assert finished["no_progress_steps"] == 2


async def test_alternating_tool_sequence_is_progress_not_no_progress() -> None:
    """add → echo 交替是指纹变化:检测针对「重复」,不惩罚正常的交替调用。"""
    executed.clear()
    model = ScriptModel([_call_response(["add"]), _call_response(["echo"])])

    result = await Runner(sink=ListSink()).run(
        _agent(model, [add, echo]), "算", cfg=RunConfig(no_progress_steps=2)
    )

    assert result.finish_reason == "stop"


async def test_no_progress_window_of_one() -> None:
    """窗口为 1 的下限边界:一步重复即判,极小配置下检测器仍然成立。"""
    executed.clear()
    model = ScriptModel([_call_response(["add"])])

    result = await Runner(sink=ListSink()).run(
        _agent(model, [add]), "算", cfg=RunConfig(no_progress_steps=1)
    )

    assert result.finish_reason == "no_progress"
    assert model.calls == 1


async def test_no_progress_counter_continues_after_resume() -> None:
    """无进展计数随快照接续:恢复后不会从零重算(否则重启即绕过检测)。"""
    executed.clear()

    class Gate:
        name = "gate"
        seen: ClassVar[list[str]] = []

        async def pre_tool_use(self, call: ToolCall, ctx: RunContext[Any]) -> HookVerdict:
            # 只对第一次调用要审批,之后放行——给「恢复后继续累计」留出空间
            if not self.seen:
                self.seen.append(call.id)
                return HookVerdict(action="require_approval", reason="首次需确认")
            return HookVerdict(action="allow")

        async def post_tool_use(self, call: ToolCall, result: Any, ctx: RunContext[Any]) -> None:
            return None

    model = ScriptModel([_call_response(["add"]) for _ in range(5)])
    runner = Runner(sink=ListSink(), checkpoint=MemoryCheckpoint())
    agent = Agent(name="demo", instructions="", model=model, tools=[add], hooks=[Gate()])
    cfg = RunConfig(no_progress_steps=2)

    pending = await runner.run(agent, "算", cfg=cfg)
    assert pending.status == "pending"

    result = await runner.approve(pending.run_id, "c0", agent)

    assert result is not None
    assert result.finish_reason == "no_progress"  # 第一步的指纹已随快照带入,第二步即触发


async def test_budget_reason_priority_prefers_explicit_step_reason() -> None:
    """步内已触发(如墙钟取消在途工具)优先于步首其他判定。"""
    pipeline = HookPipeline()
    assert len(pipeline) == 0  # 兜底:本用例只验证 RunConfig 组合,不涉及 hook
    executed.clear()
    model = ScriptModel([_call_response(["add"]) for _ in range(5)])

    result = await Runner(sink=ListSink()).run(
        _agent(model, [add]),
        "算",
        cfg=RunConfig(max_turns=1, token_budget=1, no_progress_steps=99),
    )

    assert result.finish_reason == "max_turns"  # 步数上限先于 token / 无进展判定


async def test_wall_clock_expired_before_second_call_in_batch() -> None:
    """同批多个调用:第一个超时后,后续调用不再执行(直接回填预算说明)。"""
    completed.clear()
    model = ScriptModel(
        [
            ModelResponse(
                message=Message(
                    role="assistant",
                    content="",
                    tool_calls=[
                        ToolCall(id="c1", name="slow_tool", arguments='{"delay":0.4}'),
                        ToolCall(id="c2", name="slow_tool", arguments='{"delay":0.4}'),
                    ],
                ),
                usage=Usage(),
                finish_reason="tool_calls",
            )
        ]
    )
    sink = ListSink()

    result = await Runner(sink=sink).run(
        _agent(model, [slow_tool]),
        "跑两个慢任务",
        cfg=RunConfig(wall_clock=timedelta(seconds=0.05), no_progress_steps=99),
    )

    assert result.finish_reason == "wall_clock"
    reasons = [event.payload["result"]["content"] for event in sink.of_type("tool_call")]
    assert len(reasons) == 2  # 两个调用都有回填(§2.2 不变量)
    assert "已取消" in reasons[0]
    assert "未执行" in reasons[1]


async def test_wall_clock_detected_at_step_boundary() -> None:
    """模型调用本身不被打断,但时钟在步首已过期 → 以 wall_clock 收尾。"""

    class SlowChatModel(ScriptModel):
        async def chat(
            self, messages: list[Message], tools: list[ToolSpec], settings: ModelSettings
        ) -> ModelResponse:
            await asyncio.sleep(0.08)
            return await super().chat(messages, tools, settings)

    executed.clear()
    model = SlowChatModel([_call_response(["add"])])

    result = await Runner(sink=ListSink()).run(
        _agent(model, [add]), "算", cfg=RunConfig(wall_clock=timedelta(seconds=0.03))
    )

    assert result.finish_reason == "wall_clock"
    assert model.calls == 1


async def test_no_progress_history_is_trimmed_to_window() -> None:
    """指纹历史只保留最近 no_progress_steps 条:交替序列连跑多步不误判、也不无限增长。"""
    executed.clear()
    model = ScriptModel(
        [
            _call_response(["add"]),
            _call_response(["echo"]),
            _call_response(["add"]),
        ]
    )

    result = await Runner(sink=ListSink()).run(
        _agent(model, [add, echo]), "算", cfg=RunConfig(no_progress_steps=2, max_turns=4)
    )

    assert result.finish_reason == "stop"
    assert model.calls == 4  # 三步工具 + 一步终结,全程未被无进展误伤


async def test_wall_clock_detected_after_denied_call_at_step_boundary() -> None:
    """策略耗时也算墙钟:本步被 deny(无工具执行)但时钟已过 → 步首以 wall_clock 收尾。"""

    class SlowDenyHook:
        name = "slow-deny"

        async def pre_tool_use(self, call: ToolCall, ctx: RunContext[Any]) -> HookVerdict:
            await asyncio.sleep(0.08)
            return HookVerdict(action="deny", reason="策略库判定禁止")

        async def post_tool_use(self, call: ToolCall, result: Any, ctx: RunContext[Any]) -> None:
            return None

    executed.clear()
    model = ScriptModel([_call_response(["add"])])
    agent = Agent(name="demo", instructions="", model=model, tools=[add], hooks=[SlowDenyHook()])

    result = await Runner(sink=ListSink()).run(
        agent, "算", cfg=RunConfig(wall_clock=timedelta(seconds=0.05))
    )

    assert result.finish_reason == "wall_clock"
    assert executed == []  # 被 deny,未执行
