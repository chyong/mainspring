"""mainspring-memory 召回装配(T6-2;T7-2 正名 MemorySkill → MemoryRecall):
core SystemFragmentSource 的记忆领域包装。

core 零改动的关键:召回天然就是「system 片段源」的形态——run 开始时 `_build_system`
对每个 source 求值一次,片段落 system 常量区尾部、按声明序拼接,随之享受 keep_system
永不压缩(core/context.py policy.keep_system)。写入路径见 tools.py(T6-3)。

命名纪律(ADR-005 修订决议):机制名(SystemFragmentSource)讲机制,领域包装类名
讲领域——记忆不是 skill,类名不带「Skill」后缀。

query 来源的契约:

- 默认 None → 空查询 → 后端退化为「该 scope 最近 k 条」(backend 契约的兜底行为);
- 需要按本轮输入检索时传 `query`:静态字符串,或(异步)回调。回调从 `ctx.deps` 取
  当前用户输入——RunContext 不携带 messages(六轮终审口径),deps 是用户上下文的
  唯一正规通道,不要试图从 ctx 里挖对话原文。

scope 同理:静态 `MemoryScope`,或(异步)回调按 ctx 动态取(多租户按 deps 路由)。
"""

from __future__ import annotations

import inspect
from collections.abc import Awaitable, Callable
from typing import Any, TypeVar

from mainspring.types import RunContext

from .backend import MemoryBackend, MemoryScope

__all__ = ["MemoryRecall"]

DEFAULT_K = 5
DEFAULT_MAX_CHARS = 500
DEFAULT_HEADER = "以下是关于当前用户的长期记忆,供回答时参考:"

ValueT = TypeVar("ValueT")

ScopeSource = (
    MemoryScope
    | Callable[[RunContext[Any]], MemoryScope]
    | Callable[[RunContext[Any]], Awaitable[MemoryScope]]
)
QuerySource = str | Callable[[RunContext[Any]], str] | Callable[[RunContext[Any]], Awaitable[str]]


async def _resolve_value(
    source: ValueT | Callable[[RunContext[Any]], ValueT | Awaitable[ValueT]] | None,
    ctx: RunContext[Any],
    default: ValueT,
) -> ValueT:
    """静态值 / 同步回调 / 异步回调三态求值;None 落默认值。"""
    if source is None:
        return default
    value = source(ctx) if callable(source) else source
    if inspect.isawaitable(value):
        value = await value
    return value  # type: ignore[no-any-return]


class MemoryRecall:
    """SystemFragmentSource 的记忆领域包装:resolve(ctx) 时检索记忆库,注入 system 常量区。

    契约(对齐 SystemFragmentSource 原文):零命中返回 `[]`(不注入,不是错误);命中时返回
    一个片段——首行 header,之后每条记忆一个 `- ` 行(按后端排序,即相关度 / 时间
    倒序);单条 content 折叠空白后截断到 max_chars,防止长记忆吃穿 system 预算。
    注入量结构性上界 = k x (max_chars + 列表开销),k=5、max_chars=500 是默认护栏,
    条目多了吃 system token——调用方自行权衡(文档页详述)。
    """

    def __init__(
        self,
        backend: MemoryBackend,
        *,
        name: str = "memory",
        scope: ScopeSource | None = None,
        query: QuerySource | None = None,
        k: int = DEFAULT_K,
        max_chars: int = DEFAULT_MAX_CHARS,
        header: str = DEFAULT_HEADER,
    ) -> None:
        self.backend = backend
        self.name = name
        self._scope = scope
        self._query = query
        self.k = k
        self.max_chars = max_chars
        self.header = header

    async def resolve(self, ctx: RunContext[Any]) -> list[str]:
        scope = await _resolve_value(self._scope, ctx, MemoryScope())
        query = await _resolve_value(self._query, ctx, "")
        records = await self.backend.search(scope, query, k=self.k)
        if not records:
            return []
        lines = [self.header]
        for record in records:
            content = " ".join(record.content.split())
            if len(content) > self.max_chars:
                content = content[: self.max_chars] + "…"
            lines.append(f"- {content}")
        return ["\n".join(lines)]
