"""T3-7:上下文管理器——阈值触发 / 工具结果截断 / 旧轮次摘要 / 长会话不爆窗 / golden set 对照。

四条验收线:

① **20 轮长会话不撞窗口**:窗口 2000 token 的模型跑 20 轮工具,每步请求的估算占用都被
   压回阈值以内(直接数 TestModel 记录下来的 messages,不看「有没有报错」这种间接信号);
② **摘要不静默丢关键事实**:golden set 里 6 条关键事实,压缩后必须存活 5 条,且唯一丢失的
   那条必须是**设计已知**的中段截断损失——劣化是「可解释的」,不是「碰运气」;
③ **压缩动作可见**:`context_compact` 事件带 before / after / threshold,能从 trace 复盘;
④ **策略可整体关闭**:`Agent.context_policy=None` 时一条事件都不发、消息一字不改。
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from mainspring.agent import Agent
from mainspring.context import (
    CompactResult,
    ContextManager,
    ContextPolicy,
    extractive_summary,
)
from mainspring.model import ModelProfile, TestModel
from mainspring.runner import RunConfig, Runner
from mainspring.tokens import CharEstimateCounter, default_counter
from mainspring.tool import TOOL_RESULT_CLOSE, TOOL_RESULT_OPEN, tool
from mainspring.types import Message, ModelResponse, RunEvent, ToolCall, Usage

# 管理器单元测试用固定的估算器(与实现无关,便于算准);
# Runner 集成断言必须用 default_counter() —— 与 Runner 实际建管理器时同源,
# 否则「实现按 tiktoken 判定、测试按字符估算判定」会各说各话
COUNTER = CharEstimateCounter()
WINDOW_COUNTER = default_counter()


class ListSink:
    def __init__(self) -> None:
        self.events: list[RunEvent] = []

    async def emit(self, event: RunEvent) -> None:
        self.events.append(event)

    def of_type(self, event_type: str) -> list[RunEvent]:
        return [event for event in self.events if event.type == event_type]


def _reply(text: str) -> ModelResponse:
    return ModelResponse(
        message=Message(role="assistant", content=text), usage=Usage(), finish_reason="stop"
    )


def _tool_reply(call: ToolCall) -> ModelResponse:
    return ModelResponse(
        message=Message(role="assistant", content="", tool_calls=[call]),
        usage=Usage(),
        finish_reason="tool_calls",
    )


def _dump(text: str) -> Message:
    return Message(role="tool", content=f"{TOOL_RESULT_OPEN}\n{text}\n{TOOL_RESULT_CLOSE}")


def _manager(*, window: int = 1000, **policy: Any) -> ContextManager:
    return ContextManager(ContextPolicy(**policy), context_window=window, counter=COUNTER)


async def _fit(manager: ContextManager, system: str, messages: list[Message]) -> CompactResult:
    return await manager.fit(system, messages)


# ---------------------------------------------------------------- 策略与校验


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("compact_threshold", 0.0),
        ("compact_threshold", 1.5),
        ("keep_recent_turns", 0),
        ("tool_result_max_chars", 0),
    ],
)
def test_policy_rejects_nonsense_values(field: str, value: Any) -> None:
    """非法策略值(阈值出界、轮次/截断上限为 0)构造期即拒,不带病进入运行期。"""
    with pytest.raises(ValueError, match=field):
        ContextPolicy(**{field: value})


def test_manager_rejects_non_positive_window() -> None:
    """窗口 ≤ 0 会让预算失去意义,与策略校验同属构造期防线。"""
    with pytest.raises(ValueError, match="context_window"):
        ContextManager(ContextPolicy(), context_window=0)


def test_budget_is_window_times_threshold() -> None:
    """预算 = 窗口 * 阈值:压缩线是窗口的一部分,不是一份独立配额。"""
    manager = _manager(window=1000, compact_threshold=0.8)
    assert manager.budget == 800
    assert manager.count("", [Message(role="user", content="你好")]) > 0


# ---------------------------------------------------------------- 不触发


async def test_short_context_is_left_untouched() -> None:
    """远低于阈值时零误伤:不压缩、消息原样返回、不留句柄——空闲路径不得有副作用。"""
    manager = _manager(window=100_000)
    messages = [
        Message(role="user", content="问题"),
        Message(role="assistant", content="回答"),
    ]

    result = await _fit(manager, "系统指令", messages)

    assert result.compacted is False
    assert result.messages == messages
    assert result.before_tokens == result.after_tokens
    assert manager.handles == {}


# ---------------------------------------------------------------- 工具结果截断


async def test_long_tool_result_is_truncated_with_handle() -> None:
    manager = _manager(window=200, tool_result_max_chars=100)
    long_text = "头" * 60 + "中段事实" * 30 + "尾" * 60
    messages = [
        Message(role="user", content="查一下"),
        Message(
            role="assistant", content="", tool_calls=[ToolCall(id="c1", name="x", arguments="{}")]
        ),
        _dump(long_text),
    ]

    result = await _fit(manager, "", messages)

    tool_message = result.messages[-1]
    assert result.truncated_tool_results == 1
    assert tool_message.tool_handle is not None
    assert tool_message.text_content().count(TOOL_RESULT_OPEN) == 1  # 标记不许套两层
    assert "已截断" in tool_message.text_content()
    assert "头" * 20 in tool_message.text_content()  # 头部保留
    assert "尾" * 20 in tool_message.text_content()  # 尾部保留
    # 句柄在 run 内能取回原文(全文检索不再依赖模型上下文)
    assert long_text in manager.handles[tool_message.tool_handle]


# ---------------------------------------------------------------- 旧轮次摘要


async def test_old_turns_are_summarized_but_recent_kept_verbatim() -> None:
    manager = _manager(window=500, keep_recent_turns=1, tool_result_max_chars=10_000)
    # 每条旧消息都远超摘要摘录上限(200 字符),压缩才真的省下 token
    messages = [
        Message(role="user", content="第一轮:订单号 ORD-7788。" + "背景" * 200),
        Message(role="assistant", content="第一轮回答:已记录。" + "说明" * 200),
        Message(role="user", content="第二轮:再问问。" + "追问" * 200),
        Message(role="assistant", content="第二轮回答:好的。" + "补充" * 200),
        Message(role="user", content="最近一轮:用表格输出"),
    ]

    result = await _fit(manager, "", messages)

    assert result.compacted is True
    assert result.summarized_messages == 4  # 最近一轮之前的四条消息进了摘要
    assert result.messages[-1].text_content() == "最近一轮:用表格输出"  # 最近轮次原文保留
    assert result.messages[0].role == "user"
    assert "历史摘要" in result.messages[0].text_content()
    assert "ORD-7788" in result.messages[0].text_content()  # 关键事实进摘要
    assert result.summary is not None


async def test_keep_recent_turns_shrinks_until_budget_met() -> None:
    """保留轮次先按配置来,压不下去才逐步收紧到 1 —— 能多留就多留。"""
    manager = _manager(window=4200, keep_recent_turns=4, tool_result_max_chars=10_000)
    messages: list[Message] = []
    for index in range(6):
        messages.append(Message(role="user", content=f"第{index}轮问题:" + "长" * 500))
        messages.append(Message(role="assistant", content=f"第{index}轮回答:" + "答" * 500))

    result = await _fit(manager, "", messages)

    assert result.compacted is True
    # keep 从 4 一路收到 1 才达标:能多留就多留,但绝不允许「为了多留而超窗」
    assert result.summarized_messages == 10
    assert result.after_tokens <= manager.budget


async def test_no_turn_boundary_means_nothing_to_summarize() -> None:
    """历史里没有 user / 工具轮的切点时:不硬切,原样返回(compacted=False)。"""
    manager = _manager(window=60, keep_recent_turns=3, tool_result_max_chars=10_000)
    messages = [Message(role="assistant", content="孤立回答:" + "长" * 200)]

    result = await _fit(manager, "", messages)

    assert result.summarized_messages == 0
    assert result.compacted is False
    assert result.messages == messages


async def test_summary_is_deterministic_and_keeps_tool_calls() -> None:
    """不给 summarizer 时用确定性摘录:工具名与参数开头必须留下(事实常藏在参数里)。"""
    messages = [
        Message(
            role="assistant",
            content="",
            tool_calls=[ToolCall(id="c1", name="query_weather", arguments='{"city": "上海"}')],
        ),
        Message(role="tool", content="上海:23.5 度"),
    ]

    text = extractive_summary(messages)

    assert "query_weather" in text and "上海" in text
    assert text == extractive_summary(messages)  # 幂等:同一输入同一摘要


async def test_custom_summarizer_wins_over_extraction() -> None:
    async def summarizer(messages: list[Message]) -> str:
        return f"自定义摘要:{len(messages)} 条"

    manager = ContextManager(
        ContextPolicy(keep_recent_turns=1, tool_result_max_chars=10_000),
        context_window=120,
        counter=COUNTER,
        summarizer=summarizer,
    )
    messages = [
        Message(role="user", content="旧问题:" + "长" * 40),
        Message(role="assistant", content="旧回答:" + "长" * 40),
        Message(role="user", content="新问题"),
    ]

    result = await _fit(manager, "", messages)

    assert result.summary == "自定义摘要:2 条"


# ---------------------------------------------------------------- golden set 对照

SYSTEM = "你是助手。必须用中文回答,回答要简短。"
# 关键事实:(事实, 预期压缩后是否存活)
GOLDEN_CASES: tuple[tuple[str, bool], ...] = (
    ("ORD-7788", True),  # 用户消息头部 → 摘要摘录保留
    ("必须用中文回答", True),  # system 常量区 → keep_system 不压
    ("库存 42 件", True),  # 工具结果头部 → 截断保留头部
    ("最后更新 2026-10-30", True),  # 工具结果尾部 → 截断保留尾部
    ("批次号 B-999", False),  # 工具结果**中段** → 设计已知的截断损失
    ("用表格输出", True),  # 最近轮次 → 原文保留
)


def _golden_history() -> list[Message]:
    head = "库存 42 件,门店 3 家。"
    middle = "批次号 B-999,仓库 B 区。"
    tail = "最后更新 2026-10-30。"
    long_tool = head + "流水明细 " * 200 + middle + "备注 " * 200 + tail
    return [
        Message(role="user", content="第一轮:订单号 ORD-7788,帮我盯着"),
        Message(role="assistant", content="收到,已记下订单号"),
        Message(
            role="assistant",
            content="",
            tool_calls=[ToolCall(id="c1", name="dump", arguments="{}")],
        ),
        _dump(long_tool),
        Message(role="user", content="第二轮:库存还有多少"),
        Message(role="assistant", content="库存充足"),
        Message(role="user", content="最后一轮:用表格输出"),
    ]


def _survives(messages: list[Message], system: str, fact: str) -> bool:
    return fact in system or any(fact in message.text_content() for message in messages)


async def test_golden_set_survives_compaction_except_known_blind_spot() -> None:
    """压缩前后对照:6 条事实压缩前全在,压缩后 5 条在,唯一丢失的是工具结果中段。"""
    history = _golden_history()
    policy = ContextPolicy(tool_result_max_chars=600, keep_recent_turns=2)
    manager = ContextManager(policy, context_window=900, counter=COUNTER)

    before = {fact: _survives(history, SYSTEM, fact) for fact, _ in GOLDEN_CASES}
    assert all(before.values()), "构造有误:压缩前理应 6 条事实都在"

    result = await _fit(manager, SYSTEM, history)
    after = {fact: _survives(result.messages, SYSTEM, fact) for fact, _ in GOLDEN_CASES}

    kept = sum(after.values())
    assert result.compacted is True
    assert kept == 5, f"关键事实存活 {kept}/6,低于预期"
    survivors = {fact for fact, ok in after.items() if ok}
    expected_survivors = {fact for fact, ok in GOLDEN_CASES if ok}
    assert survivors == expected_survivors  # 丢失项只能是「工具结果中段」
    assert result.truncated_tool_results == 1


# ---------------------------------------------------------------- Runner 集成


@tool
def dump(n: int = 0) -> str:
    """返回一段长数据(带序号,便于逐轮区分)。"""
    return f"第{n}轮:" + "数据行 " * 400


def _long_agent(model: TestModel, policy: ContextPolicy | None) -> Agent:
    return Agent(
        name="long",
        instructions="",
        model=model,
        tools=[dump],
        context_policy=policy,
        max_turns=40,
    )


def _window_profile(window: int) -> ModelProfile:
    return ModelProfile(model="small", context_window=window, supports_tools=True)


async def test_twenty_round_session_stays_inside_window() -> None:
    """验收①:20 轮工具会话,每步请求的估算占用都被压回阈值以内。"""
    window = 2000
    script: list[ModelResponse] = [
        _tool_reply(ToolCall(id=f"c{index}", name="dump", arguments=json.dumps({"n": index})))
        for index in range(20)
    ]
    script.append(_reply("完成"))
    model = TestModel(script, profile=_window_profile(window))
    sink = ListSink()
    policy = ContextPolicy(compact_threshold=0.8, keep_recent_turns=2, tool_result_max_chars=400)

    # 20 轮都用同一个工具,无进展检测会先收口(那是另一条防线,与本卡无关)
    result = await Runner(sink=sink).run(
        _long_agent(model, policy), "开始", cfg=RunConfig(no_progress_steps=100)
    )

    assert result.finish_reason == "stop"
    assert model.calls and len(model.calls) == 21
    for call in model.calls:
        assert WINDOW_COUNTER.count_messages(call.messages) <= int(window * 0.8)
    assert len(sink.of_type("context_compact")) > 10  # 压缩确实在反复发生


async def test_disabled_policy_changes_nothing_and_emits_nothing() -> None:
    """验收④:策略整体关闭 —— 不发事件、消息一字不改(长历史会直接超窗)。"""
    window = 2000
    script: list[ModelResponse] = [
        _tool_reply(ToolCall(id=f"c{index}", name="dump", arguments=json.dumps({"n": index})))
        for index in range(5)
    ]
    script.append(_reply("完成"))
    model = TestModel(script, profile=_window_profile(window))
    sink = ListSink()

    await Runner(sink=sink).run(
        _long_agent(model, None), "开始", cfg=RunConfig(no_progress_steps=100)
    )

    assert sink.of_type("context_compact") == []
    assert WINDOW_COUNTER.count_messages(model.calls[-1].messages) > window  # 没压缩,自然超窗


async def test_compact_event_carries_before_after_and_threshold() -> None:
    window = 800
    script: list[ModelResponse] = [
        _tool_reply(ToolCall(id=f"c{index}", name="dump", arguments=json.dumps({"n": index})))
        for index in range(3)
    ]
    script.append(_reply("完成"))
    model = TestModel(script, profile=_window_profile(window))
    sink = ListSink()

    await Runner(sink=sink).run(
        _long_agent(model, ContextPolicy(tool_result_max_chars=300)), "开始"
    )

    payload = sink.of_type("context_compact")[0].payload
    assert payload["context_window"] == window
    assert payload["threshold"] == int(window * 0.8)
    assert payload["before_tokens"] > payload["after_tokens"]
    assert payload["truncated_tool_results"] >= 1


async def test_session_history_keeps_original_messages() -> None:
    """压缩只作用于请求视图:会话里存的仍是原文(§2.9),摘要不可逆丢失不发生在存储层。"""
    window = 800
    script: list[ModelResponse] = [
        _tool_reply(ToolCall(id=f"c{index}", name="dump", arguments=json.dumps({"n": index})))
        for index in range(3)
    ]
    script.append(_reply("完成"))
    model = TestModel(script, profile=_window_profile(window))
    runner = Runner(sink=ListSink())
    session = runner.session("compact")

    await runner.run(
        _long_agent(model, ContextPolicy(tool_result_max_chars=200)), "开始", session=session
    )

    history = await session.load()
    tool_messages = [message for message in history if message.role == "tool"]
    assert tool_messages, "会话里应有工具结果"
    assert all("已截断" not in message.text_content() for message in tool_messages)
    assert all(message.tool_handle is None for message in tool_messages)  # 句柄不进存储
