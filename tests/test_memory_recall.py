"""T6-2:记忆召回装配——MemoryRecall(T7-2 正名,原 MemorySkill)注入 system 常量区,
压缩之下永不丢失。

单元线:协议满足 / 片段格式 / 零命中不注入 / k 与单条截断 / scope·query 动态求值。
集成线(压缩用例口径):压缩确实发生的前提下,每一步模型请求的 system 都带着记忆
片段——keep_system 待遇是结构性的(system 每步重建、不进可压缩消息列表)。
"""

from __future__ import annotations

from typing import Any

import pytest
from mainspring.agent import Agent, StaticSkill, SystemFragmentSource
from mainspring.context import ContextPolicy
from mainspring.model import ModelProfile, TestModel
from mainspring.runner import RunConfig, Runner
from mainspring.tool import tool
from mainspring.types import Message, ModelResponse, RunContext, ToolCall, Usage

# 可选外挂缺失即整文件跳过:依赖用 importorskip 表达,CI 不再手写 --ignore 名单
pytest.importorskip("mainspring_memory", reason="缺 mainspring-memory 外挂")
from mainspring_memory import (
    InMemoryBackend,
    MemoryRecall,
    MemoryRecord,
    MemoryScope,
)

HEADER = "以下是关于当前用户的长期记忆,供回答时参考:"


def _ctx(deps: Any = None) -> RunContext[Any]:
    return RunContext(run_id="r1", deps=deps, usage=Usage())


async def _backend_with(*contents: str) -> InMemoryBackend:
    backend = InMemoryBackend()
    for content in contents:
        await backend.add(MemoryRecord(content=content))
    return backend


async def test_memory_recall_satisfies_fragment_source_protocol() -> None:
    recall = MemoryRecall(InMemoryBackend())
    assert isinstance(recall, SystemFragmentSource)  # runtime_checkable Protocol
    assert recall.name == "memory"


async def test_resolve_formats_hits_as_bullets_in_backend_order() -> None:
    """命中 → 单片段:首行 header,之后每条一个 `- ` 行,顺序 = 后端排序(updated_at 倒序)。"""
    backend = InMemoryBackend()
    await backend.add(MemoryRecord(content="早的偏好", id="old", updated_at=1.0))
    await backend.add(MemoryRecord(content="新的偏好", id="new", updated_at=2.0))

    fragments = await MemoryRecall(backend).resolve(_ctx())

    assert fragments == [f"{HEADER}\n- 新的偏好\n- 早的偏好"]


async def test_resolve_returns_empty_on_zero_hits_or_blank_backend() -> None:
    """零命中 / 空库 → 返回 [](不注入,不是错误)——SystemFragmentSource 契约原文语义。"""
    assert await MemoryRecall(InMemoryBackend()).resolve(_ctx()) == []

    backend = await _backend_with("用户偏好深色主题")
    assert await MemoryRecall(backend, query="不存在的词").resolve(_ctx()) == []


async def test_k_and_max_chars_bound_the_injection() -> None:
    """k 截断条数;单条折叠空白后截断到 max_chars——注入量结构性上界 k x (max_chars+开销)。"""
    backend = InMemoryBackend()
    for index in range(7):
        await backend.add(MemoryRecord(content=f"记忆{index} " * 200, updated_at=float(index)))

    fragments = await MemoryRecall(backend, k=3, max_chars=100).resolve(_ctx())
    lines = fragments[0].splitlines()

    assert len(lines) == 4  # header + 3 条(k 截断,只留最近的)
    assert "记忆6" in lines[1] and "记忆4" in lines[3]
    assert all(len(line) <= 100 + len("- ") + len("…") for line in lines[1:])
    assert all("\n" not in line for line in lines[1:])  # 空白折叠,不破坏 bullet 结构


async def test_dynamic_scope_and_query_read_from_deps() -> None:
    """scope / query 回调按 ctx.deps 动态求值(deps 是用户上下文的正规通道),
    同步与异步回调都支持。"""

    class Tenant:
        user_id = "u1"
        topic = "深色"

    backend = InMemoryBackend()
    await backend.add(
        MemoryRecord(content="用户喜欢深色主题", scope=MemoryScope(agent_id="a", user_id="u1"))
    )
    await backend.add(
        MemoryRecord(content="别家的记忆", scope=MemoryScope(agent_id="a", user_id="u2"))
    )

    recall = MemoryRecall(
        backend,
        scope=lambda ctx: MemoryScope(agent_id="a", user_id=ctx.deps.user_id),
        query=_async_query,
    )
    fragments = await recall.resolve(_ctx(Tenant()))

    assert "用户喜欢深色主题" in fragments[0]
    assert "别家的记忆" not in fragments[0]


async def _async_query(ctx: RunContext[Any]) -> str:
    return ctx.deps.topic


def _window_profile(window: int) -> ModelProfile:
    return ModelProfile(model="small", context_window=window, supports_tools=True)


@tool
def dump() -> str:
    """返回一段长数据,把会话顶过压缩阈值(混合文本,重复串会被 tokenizer 压扁)。"""
    return "数据行 12345 " * 100


class ListSink:
    def __init__(self) -> None:
        self.events: list[Any] = []

    async def emit(self, event: Any) -> None:
        self.events.append(event)

    def of_type(self, event_type: str) -> list[Any]:
        return [event for event in self.events if event.type == event_type]


async def test_memory_fragment_lands_in_system_and_survives_compaction() -> None:
    """集成(keep_system 口径):压缩真实发生的前提下,每步请求的 system 都带着记忆
    片段;system 常量区按 instructions → system_sources 声明序拼接,记忆片段落尾部。"""
    backend = await _backend_with("用户偏好深色主题")
    # 单轮会话压不出事件(轮次单元 = user 或 assistant+tools 组,keep_turns=2 时
    # 切点落在 0、无旧内容可摘要)——6 轮工具交换保证第 2 轮后既有超阈又有旧轮次
    model = TestModel(
        [
            *[
                ModelResponse(
                    message=Message(
                        role="assistant",
                        content="",
                        tool_calls=[ToolCall(id=f"c{index}", name="dump", arguments="{}")],
                    ),
                    usage=Usage(),
                    finish_reason="tool_calls",
                )
                for index in range(6)
            ],
            "完成",
        ],
        profile=_window_profile(1000),
    )
    sink = ListSink()
    agent = Agent(
        name="mem",
        instructions="必须用中文回答",
        model=model,
        tools=[dump],
        system_sources=[StaticSkill(name="rule", text="静态规则"), MemoryRecall(backend)],
        context_policy=ContextPolicy(compact_threshold=0.8, keep_recent_turns=2),
    )

    await Runner(sink=sink).run(agent, "开始", cfg=RunConfig(no_progress_steps=100))

    assert len(sink.of_type("context_compact")) >= 1  # 压缩确实发生过,断言不是空转
    model.assert_exhausted()
    for call in model.calls:
        system = call.messages[0]
        assert system.role == "system"
        assert "必须用中文回答" in system.content
        assert "静态规则" in system.content
        assert "用户偏好深色主题" in system.content  # keep_system:压缩打不掉记忆
    content = model.last_call.messages[0].content
    positions = [content.find(marker) for marker in ["必须用中文回答", "静态规则", HEADER]]
    assert -1 not in positions
    assert positions == sorted(positions)  # 声明序:instructions → system_sources 按声明序落尾部
