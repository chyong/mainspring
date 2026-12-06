"""⑫ 语义检索档验收:SemanticBackend 装饰器(Embedder 宿主注入,测试桩零出网)。

硬验收线:语义命中可以与词面完全不相交(同义改写也能召回——keyword 后端
查不到的,语义档能召回);相似度 ≤ 0 不算命中(零向量 / 正交不占 k 名额);
内层契约(幂等 / 空 query 退化最近 k 条 / scope 隔离 / delete 静默)逐条
透传保持;embedder 故障与返回形状漂移一律显式抛,不静默劣化。向量侧栏进程
内存放,重启后首次 search 批量惰性回填。
"""

from __future__ import annotations

import pytest

# 可选外挂缺失即整文件跳过:依赖用 importorskip 表达,CI 不再手写 --ignore 名单
pytest.importorskip("mainspring_memory", reason="缺 mainspring-memory 外挂")
from mainspring_memory import (
    Embedder,
    InMemoryBackend,
    MemoryBackend,
    MemoryRecord,
    MemoryScope,
    SemanticBackend,
)


class ScriptedEmbedder:
    """确定性测试 embedder:文本按语义组关键词映射到单位向量,未命中为零向量。"""

    def __init__(self, groups: dict[str, list[float]], *, fail: bool = False) -> None:
        self.groups = groups
        self.fail = fail
        self.calls: list[list[str]] = []

    async def embed(self, texts: list[str]) -> list[list[float]]:
        self.calls.append(list(texts))
        if self.fail:
            raise RuntimeError("embedding 服务不可用")
        return [self._one(text) for text in texts]

    def _one(self, text: str) -> list[float]:
        for keyword, vector in self.groups.items():
            if keyword in text:
                return list(vector)
        return [0.0, 0.0]


# 语义组:「主题 / 配色」同向(同义改写),「日程」另一向——测试桩模拟嵌入空间
_GROUPS = {"主题": [1.0, 0.0], "配色": [1.0, 0.0], "日程": [0.0, 1.0]}


@pytest.fixture
def embedder() -> ScriptedEmbedder:
    return ScriptedEmbedder(_GROUPS)


@pytest.fixture
async def backend(embedder: ScriptedEmbedder) -> SemanticBackend:
    return SemanticBackend(InMemoryBackend(), embedder)


def _record(content: str, **overrides: object) -> MemoryRecord:
    return MemoryRecord(content=content, **overrides)  # type: ignore[arg-type]


async def test_satisfies_backend_protocol(backend: SemanticBackend) -> None:
    """结构性契约:装饰器仍是 MemoryBackend,可直接交给 attach_memory / MemoryRecall。"""
    assert isinstance(backend, MemoryBackend)
    assert isinstance(backend.embedder, Embedder)  # runtime_checkable Protocol


async def test_semantic_recall_without_lexical_overlap(backend: SemanticBackend) -> None:
    """硬验收:查询与记录零词面交集也能召回——keyword 检索查不到,语义档排第一。"""
    scope = MemoryScope(agent_id="agent")
    await backend.add(_record("用户喜欢深色主题", id="theme", scope=scope))
    await backend.add(_record("每天早上九点开站会", id="schedule", scope=scope))

    keyword = await backend.inner.search(scope, "配色偏好")  # 内层 keyword:全词元 AND,零命中
    assert keyword == []
    hits = await backend.search(scope, "配色偏好")  # 语义:「配色」与「主题」同组
    assert [r.id for r in hits] == ["theme"]


async def test_ranking_prefers_similarity_then_recency(backend: SemanticBackend) -> None:
    """排序口径:余弦倒序,同分回退 updated_at 倒序;异组与零向量不算命中。"""
    scope = MemoryScope(agent_id="agent")
    await backend.add(_record("用户偏好深色主题", id="old", updated_at=1.0, scope=scope))
    await backend.add(_record("屏幕配色选了深色", id="new", updated_at=2.0, scope=scope))
    await backend.add(_record("每天早上九点开日程站会", id="other", updated_at=3.0, scope=scope))

    assert [r.id for r in await backend.search(scope, "主题配色")] == ["new", "old"]
    assert [r.id for r in await backend.search(scope, "主题配色", k=1)] == ["new"]
    assert [r.id for r in await backend.search(scope, "日程安排")] == ["other"]  # 换组只召回异组


async def test_zero_similarity_is_not_a_hit(backend: SemanticBackend) -> None:
    """零向量 / 无信号记录不占 k 名额:查询无语义信号时返回空,而非最近 k 条。"""
    await backend.add(_record("用户偏好深色主题", id="a"))
    hits = await backend.search(MemoryScope(), "完全无关的量子计算问题")
    assert hits == []  # 查询零向量:没有任何记录同向,零命中不注入


async def test_blank_query_delegates_to_inner_recent_k(
    backend: SemanticBackend, embedder: ScriptedEmbedder
) -> None:
    """空 / 空白查询委托内层(最近 k 条),不为查询调用 embedder。"""
    scope = MemoryScope(agent_id="agent")
    await backend.add(_record("第一条", id="a", updated_at=1.0, scope=scope))
    await backend.add(_record("第二条", id="b", updated_at=2.0, scope=scope))

    hits = await backend.search(scope, "   ")
    assert [r.id for r in hits] == ["b", "a"]
    assert embedder.calls == [["第一条"], ["第二条"]]  # 只有写入时的两次,无查询调用


async def test_idempotent_add_first_write_wins(backend: SemanticBackend) -> None:
    """同 id 幂等透传:先写者胜,向量也跟着首条内容(不被后写覆盖)。"""
    await backend.add(_record("用户偏好深色主题", id="m1"))
    await backend.add(_record("每天早上九点开日程站会", id="m1"))
    assert len(await backend.list(MemoryScope())) == 1
    hits = await backend.search(MemoryScope(), "主题配色")
    assert [r.id for r in hits] == ["m1"]  # 向量仍对应首条(主题组)


async def test_scope_isolation_passthrough(backend: SemanticBackend) -> None:
    """scope 双维隔离由内层保证,装饰器不放大可见范围。"""
    await backend.add(_record("用户偏好深色主题", id="a", scope=MemoryScope(agent_id="agent-a")))
    await backend.add(
        _record("每天早上九点开日程站会", id="b", scope=MemoryScope(agent_id="agent-b"))
    )

    hits = await backend.search(MemoryScope(agent_id="agent-a"), "日程安排")
    assert hits == []  # b 的日程对 agent-a 不可见;a 在同 scope 下也语义不同组
    assert [r.id for r in await backend.search(MemoryScope(agent_id="agent-b"), "日程安排")] == [
        "b"
    ]


async def test_lazy_backfill_after_restart(embedder: ScriptedEmbedder) -> None:
    """重启口径:新装饰器实例向量侧栏为空,首次 search 一次 embed 批量补齐。"""
    scope = MemoryScope(agent_id="agent")
    inner = InMemoryBackend()
    await inner.add(_record("用户偏好深色主题", id="a", scope=scope))
    await inner.add(_record("每天早上九点开日程站会", id="b", scope=scope))

    fresh = SemanticBackend(inner, embedder)
    hits = await fresh.search(scope, "主题配色")
    assert [r.id for r in hits] == ["a"]
    assert len(embedder.calls) == 2  # 第一支:存量回填(2 条一批),第二支:查询
    assert len(embedder.calls[0]) == 2  # 批量,不是逐条


async def test_embedder_failure_is_loud(embedder: ScriptedEmbedder) -> None:
    """失败不静默:embedder 异常从 add / search 原样上抛,不劣化成 keyword。

    add 是「先落库后算向量」:向量缺失不回滚写入(记录已持久,下次 embed
    成功的 search 惰性补算即恢复语义召回)——但调用方必须看到失败。
    """
    backend = SemanticBackend(InMemoryBackend(), embedder)
    embedder.fail = True
    with pytest.raises(RuntimeError, match="embedding"):
        await backend.add(_record("用户偏好深色主题", id="durable"))
    assert [r.id for r in await backend.list(MemoryScope())] == ["durable"]  # 写入已持久

    embedder.fail = False
    hits = await backend.search(MemoryScope(), "主题配色")  # 回填 + 查询,召回恢复
    assert [r.id for r in hits] == ["durable"]

    embedder.fail = True
    with pytest.raises(RuntimeError, match="embedding"):
        await backend.search(MemoryScope(), "日程安排")  # search 失败同样显式


async def test_embedder_count_mismatch_is_explicit(embedder: ScriptedEmbedder) -> None:
    """embedder 返回条数漂移(批量回填路径):显式报错,不静默吞掉错位向量。"""

    class WrongCount(ScriptedEmbedder):
        async def embed(self, texts: list[str]) -> list[list[float]]:
            self.calls.append(list(texts))
            return [[1.0, 0.0]] * max(1, len(texts) - 1)  # 少回一条

    inner = InMemoryBackend()
    scope = MemoryScope()
    await inner.add(_record("用户偏好深色主题", id="a", scope=scope))
    await inner.add(_record("每天早上九点开日程站会", id="b", scope=scope))
    backend = SemanticBackend(inner, WrongCount(_GROUPS))
    with pytest.raises(ValueError, match="向量"):
        await backend.search(scope, "主题配色")  # 回填 2 条只拿到 1 条向量


async def test_delete_and_k_zero_contract(backend: SemanticBackend) -> None:
    """delete 静默 + 向量侧栏同步清理;k<=0 契约为空。"""
    await backend.add(_record("用户偏好深色主题", id="a"))
    await backend.delete("a")
    await backend.delete("missing")  # 不存在静默
    assert await backend.list(MemoryScope()) == []
    assert await backend.search(MemoryScope(), "主题", k=0) == []


async def test_feeds_memory_recall_end_to_end(embedder: ScriptedEmbedder) -> None:
    """装配面冒烟:语义后端直接供 MemoryRecall 使用,同义改写查询注入记忆。"""
    from mainspring_memory import MemoryRecall

    scope = MemoryScope(agent_id="agent")
    inner = InMemoryBackend()
    await inner.add(_record("用户偏好深色主题", id="a", scope=scope))
    backend = SemanticBackend(inner, embedder)
    recall = MemoryRecall(backend, scope=scope, query="配色偏好")

    fragments = await recall.resolve(None)  # type: ignore[arg-type]  # scope/query 均为静态值
    assert len(fragments) == 1
    assert "用户偏好深色主题" in fragments[0]
