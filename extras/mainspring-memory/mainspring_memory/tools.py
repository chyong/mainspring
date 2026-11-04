"""mainspring-memory 写入路径(T6-3):remember 工具工厂 + 调用方直写 API。

两条显式写入通道,行为对调用方全可见;LLM 自动抽取(run 后从 Session 提炼)明确
不进 v1——「宿主拿到 Session 历史自行 backend.add」就是它的 v2 接口位。

- 工具通道:`build_memory_tools(backend)` 返回的 remember 工具进 `Agent.tools`,
  模型在 run 中自主调用写入;T2 管控对它一视同仁(allowed_tools / 审批 / Hook)。
- 调用方通道:宿主代码直接 `backend.add(MemoryRecord(...))`(见 README 示例)。
"""

from __future__ import annotations

from typing import Any

from mainspring.tool import Tool, tool

from .backend import MemoryBackend, MemoryRecord, MemoryScope

__all__ = ["build_memory_tools"]


def build_memory_tools(
    backend: MemoryBackend,
    *,
    scope: MemoryScope | None = None,
    name: str = "remember",
) -> list[Tool]:
    """记忆写入工具工厂:返回可进 `Agent.tools` 的 remember 工具(v1 就一个)。

    scope 在工厂期定死(多租户场景按 run 构建工具集,或用默认空命名空间);
    工具结果只回固定确认文案、不回显记录 id——id 由后端分配,回显随机值会进
    请求指纹,录制回放 strict 比对必误报(T5-2 deep_research 句柄教训同款)。
    """
    resolved_scope = scope or MemoryScope()

    async def remember(content: str, metadata: dict[str, Any] | None = None) -> str:
        """把一条长期记忆写入记忆库,之后的会话可以召回它。

        content 要写成一句完整、自包含的陈述(例如「用户偏好深色主题」),
        不要写代词或只有你知道上下文的缩写;metadata 可选,放结构化标签。
        """
        record = MemoryRecord(content=content, metadata=metadata or {}, scope=resolved_scope)
        await backend.add(record)
        return "已记住:这条记忆会在之后的会话中自动可用。"

    return [tool(remember, name=name)]
