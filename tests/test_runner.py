"""T1-6:Agent 声明 + Runner 循环 v1。

守护的架构面:运行循环是把「模型输出」翻译成「带副作用的步进」的唯一场所,
本文件钉住它的四条不变量——
① 工具回填不变量(§2.4):每个 tool_call 都必须有对应 tool 消息,成功、抛错、
   未注册、截断四种路径都不得留悬空调用,且单条失败不炸 run;
② 终态语义:max_turns / 截断都是优雅终态(finished),错误只来自真正的失败,
   finish_reason 映射单点在 types.RUN_FINISH_REASON_BY_MODEL;
③ 事件定序:RunEvent 按 (step_id, seq) 单调,流式与非流式是同一条循环的两个投影,
   文本 / 思考 / usage / finish_reason 两者必须一致;
④ 会话契约:历史 append-only 累积、session 内 run 互斥(SessionBusy)、
   run 失败后释放 session 并保留失败前的消息。

覆盖:循环组装(instructions / system_sources / session 历史 / 工具 spec)、RunEvent 全链、
工具回填不炸 run、max_turns 优雅终态、流式与非流式结果一致、SessionBusy、
run_failed 与 Session 释放、MemoryCheckpoint 默认装配。
"""

import asyncio
import json
from collections.abc import AsyncIterator

import pytest
from mainspring.agent import Agent, StaticSkill, SystemFragmentSource
from mainspring.errors import ModelAPIError, SessionBusy, UnsupportedCapability
from mainspring.model import (
    ChatModel,
    ModelProfile,
    ModelSettings,
    Provider,
    StreamEvent,
    TestModel,
    ToolCallDelta,
)
from mainspring.runner import RunConfig, Runner, RunResult
from mainspring.session import MemoryCheckpoint, MemoryStore, Session
from mainspring.tool import Tool, tool
from mainspring.tracing import ConsoleSink
from mainspring.types import (
    Message,
    ModelResponse,
    PendingCall,
    RunContext,
    RunEvent,
    ToolCall,
    ToolSpec,
    Usage,
)


class ListSink:
    """测试用 TracingSink:记录全部事件,零控制台输出。"""

    def __init__(self) -> None:
        self.events: list[RunEvent] = []

    async def emit(self, event: RunEvent) -> None:
        self.events.append(event)

    def of_type(self, event_type: str) -> list[RunEvent]:
        return [event for event in self.events if event.type == event_type]


def _response(
    text: str = "",
    *,
    tool_calls: list[ToolCall] | None = None,
    finish: str = "stop",
    input_tokens: int = 0,
    output_tokens: int = 0,
    thinking: str | None = None,
) -> ModelResponse:
    return ModelResponse(
        message=Message(
            role="assistant",
            content=text,
            thinking=thinking,
            tool_calls=tool_calls or [],
        ),
        usage=Usage(input_tokens=input_tokens, output_tokens=output_tokens),
        finish_reason=finish,  # type: ignore[arg-type]
    )


def _agent(
    model: ChatModel,
    *,
    instructions: str = "你是一个助手",
    tools: list[Tool] | None = None,
    sources: list[SystemFragmentSource] | None = None,
    max_turns: int = 20,
) -> Agent:
    return Agent(
        name="demo",
        instructions=instructions,
        model=model,
        model_settings=ModelSettings(temperature=0.2),
        tools=tools or [],
        system_sources=sources or [],
        max_turns=max_turns,
    )


def _tool_call(name: str, arguments: dict[str, object], call_id: str = "c1") -> ToolCall:
    return ToolCall(id=call_id, name=name, arguments=json.dumps(arguments))


async def test_run_simple_emits_events_and_returns_result() -> None:
    """冒烟基线:一次最小 run 的事件链、payload、(step_id, seq) 定序与结果字段全貌。

    后续所有复杂行为(工具循环 / 流式 / 失败)都建立在这条骨架上;这里红,
    先修骨架再看别的。
    """
    sink = ListSink()
    runner = Runner(sink=sink)
    model = TestModel([_response("hello", input_tokens=3, output_tokens=2)])
    agent = _agent(model)

    result = await runner.run(agent, "hi")

    assert result.status == "finished"
    assert result.finish_reason == "stop"
    assert result.message is not None
    assert result.message.text_content() == "hello"
    assert result.message.id == f"{result.run_id}-1"
    assert result.usage.input_tokens == 3
    assert result.usage.output_tokens == 2
    assert [event.type for event in sink.events] == ["run_started", "llm_call", "run_finished"]

    started = sink.events[0]
    assert started.step_id == 0
    assert started.payload == {"agent_name": "demo"}
    llm_call = sink.events[1]
    assert llm_call.step_id == 1
    assert llm_call.payload["model"] == "test-model"
    assert llm_call.payload["finish_reason"] == "stop"
    assert llm_call.payload["attempts"] == 1
    finished = sink.events[-1]
    assert finished.payload["finish_reason"] == "stop"
    assert finished.payload["total_usage"]["input_tokens"] == 3
    # (step_id, seq) 定序:step 内 seq 单调
    assert [(event.step_id, event.seq) for event in sink.events] == [(0, 0), (1, 0), (1, 1)]


async def test_run_assembles_system_history_and_tools() -> None:
    """循环的输入组装:动态 instructions + skill 片段 + session 历史 + 新输入 + 工具 spec。

    动态指令经 RunContext 拿到 session_id 与 deps(多租户场景的注入点);
    system 消息必须每轮重组,历史顺序不得重排。
    """

    def echo(text: str) -> str:
        return text

    seen: list[RunContext[object]] = []

    def instructions(ctx: RunContext[object]) -> str:
        seen.append(ctx)
        return "动态指令"

    sink = ListSink()
    runner = Runner(sink=sink)
    model = TestModel([_response("hello", input_tokens=5)])
    agent = Agent(
        name="demo",
        instructions=instructions,
        model=model,
        tools=[tool(echo)],
        system_sources=[StaticSkill(name="skill-1", text="技能片段")],
    )
    session = runner.session("s1")
    await session.append([Message(id="old-1", role="user", content="旧消息")])

    result = await runner.run(agent, "新消息", session=session, deps={"tenant": "t1"})

    assert result.message is not None
    prompt = model.calls[0].messages
    assert prompt[0].role == "system"
    assert prompt[0].text_content() == "动态指令\n\n技能片段"
    assert [message.text_content() for message in prompt[1:]] == ["旧消息", "新消息"]
    assert [spec.name for spec in model.calls[0].tools] == ["echo"]
    assert seen[0].session_id == "s1"
    assert seen[0].deps == {"tenant": "t1"}

    history = await session.load()
    assert [message.text_content() for message in history] == ["旧消息", "新消息", "hello"]


async def test_second_run_reuses_session_history() -> None:
    """同一 session 跨 run:历史 append-only 累积,第二轮 prompt 必须含第一轮全部产出。"""
    runner = Runner(sink=ListSink())
    model = TestModel([_response("first"), _response("second")])
    agent = _agent(model)
    session = runner.session("s1")

    await runner.run(agent, "one", session=session)
    await runner.run(agent, "two", session=session)

    second_prompt = [message.text_content() for message in model.calls[1].messages[1:]]
    assert second_prompt == ["one", "first", "two"]
    assert [message.text_content() for message in await session.load()] == [
        "one",
        "first",
        "two",
        "second",
    ]


async def test_tool_loop_backfills_results() -> None:
    """工具回填不变量的正向路径:tool_calls 之后必须紧跟 (assistant, tool) 消息对。

    tool 结果包上 <tool_result> 标签回传;tool_call 事件要带 call_id / name / result,
    让追踪侧不读会话也能复盘这一步。
    """

    def add(a: int, b: int) -> int:
        return a + b

    sink = ListSink()
    runner = Runner(sink=sink)
    model = TestModel(
        [
            _response(tool_calls=[_tool_call("add", {"a": 1, "b": 2})], finish="tool_calls"),
            _response("done", output_tokens=4),
        ]
    )
    agent = _agent(model, tools=[tool(add)])

    result = await runner.run(agent, "calculate")

    assert result.finish_reason == "stop"
    assert result.message is not None
    assert result.message.text_content() == "done"
    assert result.usage.output_tokens == 4

    second_prompt = model.calls[1].messages[1:]
    assert second_prompt[-2].role == "assistant"
    assert second_prompt[-2].tool_calls[0].id == "c1"
    tool_message = second_prompt[-1]
    assert tool_message.role == "tool"
    assert tool_message.tool_call_id == "c1"
    assert tool_message.text_content() == "<tool_result>\n3\n</tool_result>"

    tool_events = sink.of_type("tool_call")
    assert len(tool_events) == 1
    assert tool_events[0].payload["call_id"] == "c1"
    assert tool_events[0].payload["name"] == "add"
    assert tool_events[0].payload["result"]["content"] == "<tool_result>\n3\n</tool_result>"


async def test_tool_failure_and_unknown_tool_do_not_break_run() -> None:
    """回填不变量的异常分支:工具抛错、未注册工具都以 is_error=True 回填,run 照常走完。

    错误交还给模型自愈而不是上抛——工具失败是模型可恢复的环境噪声,
    与模型调用失败(见 run_failed 用例)的处置层级不同。
    """

    def boom() -> str:
        raise ValueError("bad tool")

    runner = Runner(sink=ListSink())
    model = TestModel(
        [
            _response(
                tool_calls=[
                    _tool_call("boom", {}, call_id="c1"),
                    _tool_call("missing", {}, call_id="c2"),
                ],
                finish="tool_calls",
            ),
            _response("recovered"),
        ]
    )
    agent = _agent(model, tools=[tool(boom)])

    result = await runner.run(agent, "go")

    assert result.finish_reason == "stop"
    assert result.message is not None
    assert result.message.text_content() == "recovered"
    tool_messages = [message for message in model.calls[1].messages if message.role == "tool"]
    assert [message.tool_is_error for message in tool_messages] == [True, True]
    assert "ValueError" in tool_messages[0].text_content()
    assert "未注册" in tool_messages[1].text_content()


async def test_max_turns_is_graceful_with_partial_output() -> None:
    """max_turns 触发是优雅终态(finished + finish_reason=max_turns),不是失败。

    边界:预算恰好在「工具已回填、文本未产出」时耗尽——部分产出(带 tool_calls
    的消息)必须照常可见,不允许整轮作废。
    """

    def add(a: int, b: int) -> int:
        return a + b

    sink = ListSink()
    runner = Runner(sink=sink)
    model = TestModel(
        [
            _response(tool_calls=[_tool_call("add", {"a": 1, "b": 2})], finish="tool_calls"),
            _response("never reached"),
        ]
    )
    agent = _agent(model, tools=[tool(add)], max_turns=5)

    result = await runner.run(agent, "go", cfg=RunConfig(max_turns=1))

    assert result.status == "finished"
    assert result.finish_reason == "max_turns"
    assert result.message is not None
    assert result.message.tool_calls[0].id == "c1"  # 部分产出
    assert sink.events[-1].payload["finish_reason"] == "max_turns"
    assert sink.of_type("tool_call")[0].payload["call_id"] == "c1"


async def test_zero_max_turns_returns_empty_result() -> None:
    """预算下限:max_turns=0 时一次调用都不发起,返回空结果而非报错。"""
    runner = Runner(sink=ListSink())
    model = TestModel([_response("unused")])
    agent = _agent(model, max_turns=0)

    result = await runner.run(agent, "go")

    assert result.finish_reason == "max_turns"
    assert result.message is None
    assert model.calls == []


@pytest.mark.parametrize(
    ("model_finish", "run_finish"),
    [("length", "stop"), ("content_filter", "guardrail")],
)
async def test_finish_reason_mapping(model_finish: str, run_finish: str) -> None:
    """参数化两个分支的语义差异:length→stop(截断视作正常收尾,留 §2.4 的回填口径),
    content_filter→guardrail(护栏接管而非透传厂商字面值);映射表单点收口在
    types.RUN_FINISH_REASON_BY_MODEL,runner 内不得出现第二个映射点。
    """
    runner = Runner(sink=ListSink())
    model = TestModel([_response("partial", finish=model_finish)])
    result = await runner.run(_agent(model), "go")
    assert result.finish_reason == run_finish


async def test_stream_matches_non_stream_result() -> None:
    """流式与非流式是同一条循环的两个投影:文本、思考、finish_reason、usage、
    事件覆盖面(run_started/llm_delta/llm_call/tool_call/run_finished)全一致。

    这是「流式只是展示形态」的契约——若两者语义漂移,消费方就得为两种入口
    各写一套下游逻辑。
    """

    def echo(text: str) -> str:
        return text

    script = [
        _response(
            tool_calls=[_tool_call("echo", {"text": "hi"})],
            finish="tool_calls",
            input_tokens=2,
        ),
        _response("done", output_tokens=3, thinking="想了一下"),
    ]
    run_model = TestModel(list(script))
    stream_model = TestModel(list(script))
    runner = Runner(sink=ListSink())

    run_result = await runner.run(_agent(run_model, tools=[tool(echo)]), "go")
    stream_agent = _agent(stream_model, tools=[tool(echo)])
    events = [event async for event in runner.stream(stream_agent, "go")]

    text = ""
    thinking = ""
    for event in events:
        if event.type != "llm_delta":
            continue
        delta = event.payload["delta"]
        if delta["type"] == "text":
            text += delta.get("text", "")
        elif delta["type"] == "thinking":
            thinking += delta.get("thinking", "")

    finished = [event for event in events if event.type == "run_finished"][-1]
    assert run_result.message is not None
    assert text == run_result.message.text_content() == "done"
    assert thinking == run_result.message.thinking == "想了一下"
    assert finished.payload["finish_reason"] == run_result.finish_reason
    assert finished.payload["total_usage"] == run_result.usage.model_dump()
    assert next(event.type for event in events) == "run_started"
    assert {event.type for event in events} >= {
        "llm_delta",
        "llm_call",
        "tool_call",
        "run_finished",
    }


async def test_run_failed_emits_event_and_releases_session() -> None:
    """run 失败的三件事:发 run_failed 事件(脱敏后的消息)、释放 session 活跃标记、
    失败前已产生的消息照常落库(source of truth:终态统一回写)。

    脱敏是硬要求:异常文本里夹带的 key 必须在事件里变成 ***,否则追踪日志泄密。
    """
    sink = ListSink()
    runner = Runner(sink=sink)
    model = TestModel([ModelAPIError("bad sk-test-123", error_type="invalid_request")])
    agent = _agent(model)
    session = runner.session("s1")

    with pytest.raises(ModelAPIError):
        await runner.run(agent, "go", session=session)

    failed = sink.of_type("run_failed")[-1]
    assert failed.payload["exception_type"] == "ModelAPIError"
    assert "sk-test-123" not in failed.payload["message_redacted"]
    assert "***" in failed.payload["message_redacted"]
    assert session.is_active is False
    # 失败前已产生的消息照常 append(source of truth:终态统一回写)
    assert [message.text_content() for message in await session.load()] == ["go"]


async def test_session_busy_when_run_already_active() -> None:
    """session 内 run 互斥:并发请求在入口即被 SessionBusy 拒绝,模型零调用
    ——错误必须发生在任何副作用(消息落库、预算扣减)之前。
    """
    runner = Runner(sink=ListSink())
    model = TestModel([_response("unused")])
    session = runner.session("s1")
    session.begin_run()
    try:
        with pytest.raises(SessionBusy):
            await runner.run(_agent(model), "go", session=session)
        assert model.calls == []
    finally:
        session.end_run()


def test_run_result_supports_pending_view() -> None:
    """pending 是 RunResult 的合法终态之一:挂起调用(待审批)挂在 result 上,
    与 finished 互斥——此时 message 必须为 None,防消费方误读双状态。
    """
    call = ToolCall(id="c1", name="delete", arguments="{}")
    result = RunResult(
        run_id="run_x",
        status="pending",
        pending=[PendingCall(call=call, reason="需要审批")],
    )

    assert result.status == "pending"
    assert result.message is None
    assert result.pending[0].call.id == "c1"
    assert result.pending[0].reason == "需要审批"


def test_runner_defaults_are_memory_implementations() -> None:
    """零配置可用是硬要求:默认装配全内存实现,且 session 共享 runner 同一 store
    (否则默认路径下的历史会各自为政)。
    """
    runner = Runner()
    assert isinstance(runner.checkpoint, MemoryCheckpoint)
    assert isinstance(runner.sink, ConsoleSink)
    assert isinstance(runner.store, MemoryStore)
    session = runner.session("s1")
    assert isinstance(session, Session)
    assert session.store is runner.store


class SlowStreamModel(ChatModel):
    """流式首个增量延迟返回,用于验证消费方提前退出时 Runner 取消任务。"""

    def __init__(self) -> None:
        super().__init__(
            profile=ModelProfile(model="slow-model", context_window=32000),
            provider=Provider(name="slow"),
        )

    async def chat(
        self, messages: list[Message], tools: list[ToolSpec], settings: ModelSettings
    ) -> ModelResponse:
        return _response("慢")

    async def stream(
        self, messages: list[Message], tools: list[ToolSpec], settings: ModelSettings
    ) -> AsyncIterator[StreamEvent]:
        await asyncio.sleep(0.05)
        yield StreamEvent(type="finish", finish_reason="stop")


async def test_stream_early_exit_cancels_run() -> None:
    """消费方提前 aclose 必须 cascade 取消内部 run 任务:不留后台僵尸循环。

    若取消缺失,本用例会以悬挂任务告警或事件泄漏的形式间接暴露。
    """
    runner = Runner(sink=ListSink())
    stream = runner.stream(_agent(SlowStreamModel()), "go")

    first = await anext(stream)
    assert first.type == "run_started"
    await stream.aclose()
    await asyncio.sleep(0)  # 让取消在事件循环内生效


async def test_list_input_and_parent_run_id() -> None:
    """消息列表输入直传(显式 id 不重排);parent_run_id 贯穿事件链,子 run 血缘可追溯。"""
    sink = ListSink()
    runner = Runner(sink=sink)
    model = TestModel([_response("ok")])
    agent = _agent(model)
    incoming = [Message(id="in-1", role="user", content="explicit")]

    result = await runner.run(agent, incoming, cfg=RunConfig(parent_run_id="parent-run"))

    assert result.message is not None
    assert model.calls[0].messages[-1].text_content() == "explicit"
    assert sink.events[0].parent_run_id == "parent-run"
    assert incoming[0].id == "in-1"


class NoFinishFrameModel(ChatModel):
    """模拟省略 finish 帧的兼容端点:首轮下发 tool_call 分片,次轮纯文本。"""

    def __init__(self) -> None:
        super().__init__(
            profile=ModelProfile(model="nofinish", context_window=8192, supports_tools=True),
            provider=Provider(name="stub"),
        )
        self.turns = 0

    async def chat(
        self, messages: list[Message], tools: list[ToolSpec], settings: ModelSettings
    ) -> ModelResponse:  # pragma: no cover - 本类只用于流式路径
        raise AssertionError("本用例只走 stream")

    async def stream(
        self, messages: list[Message], tools: list[ToolSpec], settings: ModelSettings
    ) -> AsyncIterator[StreamEvent]:
        self.turns += 1
        if self.turns == 1:
            yield StreamEvent(
                type="tool_call",
                tool_call=ToolCallDelta(index=0, id="c1", name="echo", arguments='{"text":"hi"}'),
            )
            return
        yield StreamEvent(type="text", text="完成")


def _echo_tool() -> Tool:
    @tool
    def echo(text: str) -> str:
        """原样返回。"""
        return text

    return echo


async def test_stream_tool_calls_survive_missing_finish_frame() -> None:
    """F1:末帧缺失时工具调用不得被静默丢弃(§2.4 聚合器以聚合结果为准)。"""
    sink = ListSink()
    runner = Runner(sink=sink)
    model = NoFinishFrameModel()
    agent = _agent(model, tools=[_echo_tool()])

    types: list[str] = []
    async for event in runner.stream(agent, "调用 echo"):
        types.append(event.type)

    assert model.turns == 2  # 第一轮工具 → 第二轮收尾,循环没有被提前结束
    assert "tool_call" in types
    tool_event = sink.of_type("tool_call")[0]
    assert tool_event.payload["name"] == "echo"
    assert tool_event.payload["result"]["is_error"] is False
    assert "hi" in tool_event.payload["result"]["content"]
    assert sink.of_type("run_finished")[0].payload["finish_reason"] == "stop"


async def test_tool_calls_with_truncated_finish_are_backfilled_not_dropped() -> None:
    """F1:finish_reason 非 tool_calls 时工具不执行,但必须回填 is_error,不留悬空调用。"""
    sink = ListSink()
    runner = Runner(sink=sink)
    model = TestModel(
        [_response("", tool_calls=[_tool_call("echo", {"text": "hi"})], finish="length")]
    )
    agent = _agent(model, tools=[_echo_tool()])
    session = runner.session("truncated")

    result = await runner.run(agent, "调用 echo", session=session)

    assert result.finish_reason == "stop"
    assert len(model.calls) == 1  # 截断后不再追问,按 §2.4 length→stop 收尾
    tool_event = sink.of_type("tool_call")[0]
    assert tool_event.payload["result"]["is_error"] is True
    assert "截断" in tool_event.payload["result"]["content"]

    history = await session.load()
    assistant = history[-2]
    tool_message = history[-1]
    assert assistant.tool_calls[0].id == "c1"
    assert tool_message.role == "tool"
    assert tool_message.tool_call_id == "c1"  # 每个 tool_call 都有对应 tool result
    assert tool_message.tool_is_error is True


async def test_profile_without_tool_support_rejects_tools_at_run_time() -> None:
    """F2:能力降级守卫在运行路径生效,缺工具能力时明确报错而非撞 provider 500。"""
    model = TestModel(
        [_response("ok")],
        profile=ModelProfile(model="no-tools", context_window=8192, supports_tools=False),
    )
    agent = _agent(model, tools=[_echo_tool()])

    with pytest.raises(UnsupportedCapability):
        await Runner(sink=ListSink()).run(agent, "hi")


async def test_profile_soft_capabilities_are_downgraded_for_the_step() -> None:
    """F2:并行工具 / reasoning 属软需求,降级后交本步实际使用。"""
    model = TestModel(
        [_response("ok")],
        profile=ModelProfile(
            model="serial-only",
            context_window=8192,
            supports_tools=True,
            supports_parallel_tool_calls=False,
            supports_reasoning=False,
        ),
    )
    agent = Agent(
        name="demo",
        instructions="",
        model=model,
        model_settings=ModelSettings(parallel_tool_calls=True, reasoning_effort="high"),
    )

    result = await Runner(sink=ListSink()).run(agent, "hi")

    assert result.finish_reason == "stop"
    used = model.calls[0].settings
    assert used.parallel_tool_calls is False
    assert used.reasoning_effort is None
