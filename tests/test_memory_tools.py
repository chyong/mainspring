"""T6-3:记忆写入路径——remember 工具经 Runner 全链路写入,T2 管控一视同仁。

放行 / 拦截两路各有专测:白名单命中照常入库;越权被 PermissionHook 前置拒绝、
库保持空(最小权限默认下,写记忆也是要申请的权限)。
"""

from __future__ import annotations

import pytest
from mainspring.agent import Agent
from mainspring.model import TestModel
from mainspring.runner import Runner
from mainspring.types import Message, ModelResponse, RunEvent, ToolCall, Usage

# 可选外挂缺失即整文件跳过:依赖用 importorskip 表达,CI 不再手写 --ignore 名单
pytest.importorskip("mainspring_memory", reason="缺 mainspring-memory 外挂")
from mainspring_memory import (
    InMemoryBackend,
    MemoryScope,
    build_memory_tools,
)


class ListSink:
    def __init__(self) -> None:
        self.events: list[RunEvent] = []

    async def emit(self, event: RunEvent) -> None:
        self.events.append(event)

    def of_type(self, event_type: str) -> list[RunEvent]:
        return [event for event in self.events if event.type == event_type]


def _remember_call(content: str = "用户偏好深色主题", call_id: str = "c1") -> ToolCall:
    return ToolCall(
        id=call_id,
        name="remember",
        arguments=f'{{"content": "{content}", "metadata": {{"tag": "pref"}}}}',
    )


def _response(text: str, *, calls: list[ToolCall] | None = None) -> ModelResponse:
    return ModelResponse(
        message=Message(role="assistant", content=text, tool_calls=calls or []),
        usage=Usage(),
        finish_reason="tool_calls" if calls else "stop",
    )


def _agent(backend: InMemoryBackend, allowed: list[str] | None) -> Agent:
    return Agent(
        name="mem",
        instructions="记住用户告诉你的偏好。",
        model=TestModel([_response("", calls=[_remember_call()]), _response("好的,已记住。")]),
        tools=build_memory_tools(backend),
        allowed_tools=allowed,
    )


async def test_remember_tool_writes_via_runner() -> None:
    """模型自主调用 remember → 记录落库:content / metadata / 默认 scope 全对。"""
    backend = InMemoryBackend()
    sink = ListSink()

    result = await Runner(sink=sink).run(_agent(backend, None), "我喜欢深色主题")

    assert result.status == "finished"
    records = await backend.list(MemoryScope())
    assert len(records) == 1
    assert records[0].content == "用户偏好深色主题"
    assert records[0].metadata == {"tag": "pref"}
    tool_event = sink.of_type("tool_call")[0]
    assert tool_event.payload["result"]["is_error"] is False
    assert "已记住" in tool_event.payload["result"]["content"]


async def test_remember_denied_by_whitelist_keeps_backend_empty() -> None:
    """越权写入被前置拒绝:hook deny 审计 + is_error 回填,库保持空——写记忆也是权限。"""
    backend = InMemoryBackend()
    sink = ListSink()

    result = await Runner(sink=sink).run(_agent(backend, ["lookup_*"]), "记住我的偏好")

    assert result.status == "finished"  # run 正常收尾,被拒不炸 run
    assert await backend.list(MemoryScope()) == []
    hook_event = sink.of_type("hook")[0]
    assert hook_event.payload["hook_name"] == "permission"
    assert hook_event.payload["verdict"] == "deny"
    assert sink.of_type("tool_call")[0].payload["result"]["is_error"] is True


async def test_remember_allowed_by_wildcard() -> None:
    """白名单命中(通配符 remem*):写入照常执行,权限层零损耗。"""
    backend = InMemoryBackend()
    sink = ListSink()

    await Runner(sink=sink).run(_agent(backend, ["remem*"]), "记住偏好")

    assert len(await backend.list(MemoryScope())) == 1
    assert sink.of_type("tool_call")[0].payload["result"]["is_error"] is False


async def test_factory_scope_routes_records() -> None:
    """工厂期定死的 scope 是写入归属:同后端多命名空间互不串。"""
    backend = InMemoryBackend()
    tenant_a = MemoryScope(agent_id="agent-a", user_id="u1")
    tools = build_memory_tools(backend, scope=tenant_a)

    agent = Agent(
        name="mem",
        instructions="记住。",
        model=TestModel([_response("", calls=[_remember_call()]), _response("好")]),
        tools=tools,
    )
    await Runner().run(agent, "记住")

    assert len(await backend.list(tenant_a)) == 1
    assert await backend.list(MemoryScope()) == []  # 默认命名空间没被污染
