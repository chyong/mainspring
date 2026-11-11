"""mainspring-memory 语义检索档(⑫):向量召回装饰器,keyword 后端的可选升级。

设计不变量(与外挂整体纪律同源):

- **零依赖默认不绑架**:本模块不引任何 embedding SDK / numpy——``Embedder``
  是 Protocol,向量由宿主注入(OpenAI 兼容 embeddings 端点、本地模型、测试
  桩均可);不配 embedder 就继续用 keyword 后端,库行为一字不变。
- **装饰器而非新后端**:`SemanticBackend` 包任意 ``MemoryBackend``(InMemory /
  SQLite / 宿主自实现),存储与 scope 隔离全部复用内层,本层只管向量缓存与
  相似度排序——后端契约(add 幂等 / search 全词元命中 / list 写入序)不变。
- **向量侧栏进程内存放,惰性回填**:重启或库存里先于 embedder 存在的记录,
  首次 search 时按 scope 批量补算(一次 embed 调用),之后命中缓存;记忆库
  典型规模(百条级)下补算成本可忽略,不做向量落库持久化(那是 v2 换真向量
  后端时的事,不在装饰器里复刻一份存储)。
- **失败不静默**:embedder 异常一律向上抛(add / search 都如此)——检索质量
  静默劣化成 keyword 比显式失败更难排查;要韧性的宿主自己包 embedder。

用法::

    backend = SemanticBackend(SqliteBackend(path), embedder=my_embedder)
    agent = attach_memory(agent, backend)   # remember 工具与 MemoryRecall 原样可用
"""

from __future__ import annotations

import math
from typing import Protocol, runtime_checkable

from .backend import MemoryBackend, MemoryRecord, MemoryScope

__all__ = ["Embedder", "SemanticBackend"]


@runtime_checkable
class Embedder(Protocol):
    """文本 → 向量:宿主注入的嵌入实现(异步,批量接口)。

    契约:返回向量数与输入数一致、维度一致且有限;实现方自行负责限流与重试
    (本层不代管——见模块 docstring「失败不静默」)。
    """

    async def embed(self, texts: list[str]) -> list[list[float]]: ...


def _cosine(a: list[float], b: list[float]) -> float:
    """余弦相似度:纯 Python(零 numpy);零向量相似度记 0(无法定向)。"""
    if len(a) != len(b):
        raise ValueError(f"向量维度不一致:{len(a)} vs {len(b)}(embedder 换档了?)")
    dot = sum(x * y for x, y in zip(a, b, strict=False))  # 长度已在上显式校验
    norm_a = math.sqrt(sum(x * x for x in a))
    norm_b = math.sqrt(sum(x * x for x in b))
    if norm_a == 0.0 or norm_b == 0.0:
        return 0.0
    return dot / (norm_a * norm_b)


class SemanticBackend:
    """MemoryBackend 的语义检索装饰器:add 存向量,search 按余弦排序。

    keyword 后端的契约全部透传保持:同 id 幂等先写者胜(inner.add)、空查询
    退化为「该 scope 最近 k 条」(直接委托 inner.search)、list 写入序、delete
    静默。差异只在**非空查询的排序口径**:keyword 是全词元命中,这里是余弦
    相似度倒序(同分按 updated_at 倒序,与内层时间序口径一致)。
    """

    def __init__(self, inner: MemoryBackend, embedder: Embedder) -> None:
        self.inner = inner
        self.embedder = embedder
        self._vectors: dict[str, list[float]] = {}  # record_id → 向量(进程内侧栏)

    async def add(self, record: MemoryRecord) -> MemoryRecord:
        """写入并缓存内容向量;向量缺失不阻塞写入(首次 search 惰性补算)。"""
        stored = await self.inner.add(record)
        vectors = await self.embedder.embed([stored.content])
        self._vectors[stored.id or ""] = _checked(vectors, 1)[0]
        return stored

    async def search(self, scope: MemoryScope, query: str, *, k: int = 5) -> list[MemoryRecord]:
        """非空查询 = 余弦相似度倒序 top-k;空 / 空白查询委托内层(最近 k 条)。

        相似度 ≤ 0 的记录不算命中(零向量 / 正交 / 负相似 = 没有召回信号),
        与「零命中不注入」的召回口径一致,不让无信号记录挤占 k 个名额。
        """
        if k <= 0:
            return []
        if not query.strip():
            return await self.inner.search(scope, query, k=k)
        records = await self.inner.list(scope)
        await self._ensure_vectors(records)  # 重启 / 历史记录批量补算
        query_vec = _checked(await self.embedder.embed([query]), 1)[0]
        scored = sorted(
            ((_cosine(query_vec, self._vectors[record.id or ""]), record) for record in records),
            key=lambda pair: (-pair[0], -pair[1].updated_at),  # 同分回退时间序,与 keyword 口径一致
        )
        return [record.model_copy(deep=True) for score, record in scored[:k] if score > 0.0]

    async def list(self, scope: MemoryScope) -> list[MemoryRecord]:
        return await self.inner.list(scope)

    async def delete(self, record_id: str) -> None:
        await self.inner.delete(record_id)
        self._vectors.pop(record_id, None)

    async def _ensure_vectors(self, records: list[MemoryRecord]) -> None:
        """缺向量的记录一次 embed 调用批量补齐(重启 / 先于 embedder 的库存)。"""
        missing = [record for record in records if (record.id or "") not in self._vectors]
        if not missing:
            return
        vectors = _checked(
            await self.embedder.embed([record.content for record in missing]), len(missing)
        )
        for record, vector in zip(missing, vectors, strict=False):  # 条数已在 _checked 校验
            self._vectors[record.id or ""] = vector


def _checked(vectors: list[list[float]], expected: int) -> list[list[float]]:
    """embedder 返回值守卫:条数一致即放行,否则显式报错(不静默吞维度漂移)。"""
    if len(vectors) != expected:
        raise ValueError(f"embedder 返回 {len(vectors)} 条向量,期望 {expected} 条")
    return vectors
