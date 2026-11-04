"""mainspring-memory 存储层(T6-1):数据模型 + MemoryBackend 抽象 + 两个后端。

ADR-002:记忆不进 core,以外挂交付;召回装配(MemoryRecall)见 recall.py。

    MemoryScope     记忆命名空间:agent_id + user_id 二元组
    MemoryRecord    一条长期记忆:id / scope / content / metadata / created_at / updated_at
    MemoryBackend   存储抽象 Protocol:add / search / list / delete
    InMemoryBackend 进程内实现(测试与参照实现,同 core MemoryStore / ConsoleSink 定位)
    SqliteBackend   SQLite 实现:FTS5 全文检索,无 FTS5 自动回退 LIKE

设计要点:

- 幂等语义与 core SessionStore 完全一致:同 id 跳过(first write wins),id=None 照写;
- 检索语义两后端一致:查询切词后「所有词元都命中」才算命中(FTS 隐式 AND / LIKE 逐词),
  按 updated_at 倒序取前 k 条;空查询退化为「该 scope 最近 k 条」;
- 中文逐字切词(unicode61 对连续汉字只出一个词元,必须自己拆),不引 jieba;
- 读返回深拷贝:调用方改记录不污染库存(同 core MemoryStore 纪律);
- 无锁:InMemoryBackend 方法体内没有 await,单事件循环下天然原子;SqliteBackend 所有
  sqlite3 调用走 `asyncio.to_thread` 串行执行,取消路径 `asyncio.shield` 等在途写收尾
  (T2-6 / F9 竞态结论,不在这里重蹈);
- MemoryBackend 命名刻意避开 core 已占用的 MemoryStore(session.py,ADR-002 漂移的根源)。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import re
import sqlite3
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any, Protocol, TypeVar, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field

__all__ = [
    "InMemoryBackend",
    "MemoryBackend",
    "MemoryRecord",
    "MemoryScope",
    "SqliteBackend",
]

DEFAULT_PATH = "mainspring-memory.db"

T = TypeVar("T")

# FTS5 的 unicode61 把连续汉字当单个词元,检索等于匹配整串——必须入库前逐字拆开。
# 范围:平假名 / 片假名 + CJK 统一表意 + 扩展 A + 兼容表意,全部逐字。
_CJK = re.compile(r"([\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff])")


def _tokenize(text: str) -> str:
    """检索文本统一变换:全小写 + 汉字逐字拆开,FTS 索引与查询共用,保证词元对齐。"""
    spaced = _CJK.sub(r" \1 ", text.casefold())
    return " ".join(spaced.split())


class MemoryScope(BaseModel):
    """记忆命名空间:agent_id + user_id 二元组,两个维度都参与隔离。

    默认全空 = 单 agent 单租户的最简用法;多 agent / 多用户时各自独立,互不可见。
    """

    model_config = ConfigDict(frozen=True)

    agent_id: str = ""
    user_id: str = ""


class MemoryRecord(BaseModel):
    """一条长期记忆。id=None 交由后端分配;有 id 时按 id 幂等(同 id 跳过)。"""

    id: str | None = None
    scope: MemoryScope = Field(default_factory=MemoryScope)
    content: str
    metadata: dict[str, Any] = Field(default_factory=dict)
    created_at: float = Field(default_factory=time.time)
    updated_at: float = Field(default_factory=time.time)


@runtime_checkable
class MemoryBackend(Protocol):
    """记忆存储抽象(T6-1);InMemory / SQLite 实现在本外挂,向量后端留 v2 接口位。

    契约:add 按 id 幂等,同 id 跳过并返回库存里的既有记录(先写者胜),id=None 分配
    新 id;search 只返回「查询全部词元都命中」的记录,按 updated_at 倒序取前 k 条,
    空 / 空白查询退化为最近 k 条;k<=0 返回空列表;delete 按 id 删除,不存在时静默;
    list 返回 scope 内全部记录(按写入序)。返回值一律深拷贝,改动不污染库存。
    """

    async def add(self, record: MemoryRecord) -> MemoryRecord: ...

    async def search(self, scope: MemoryScope, query: str, *, k: int = 5) -> list[MemoryRecord]: ...

    async def list(self, scope: MemoryScope) -> list[MemoryRecord]: ...

    async def delete(self, record_id: str) -> None: ...


def _matched(records: list[MemoryRecord], query: str, k: int) -> list[MemoryRecord]:
    """InMemory 与 LIKE 回退共用的匹配核:全词元命中 + updated_at 倒序 + k 截断。"""
    if k <= 0:
        return []
    tokens = _tokenize(query).split()
    hits = [
        record for record in records if all(token in _tokenize(record.content) for token in tokens)
    ]
    hits.sort(key=lambda record: -record.updated_at)  # 稳定排序:同刻保持写入序
    return hits[:k]


class InMemoryBackend:
    """进程内 MemoryBackend(零依赖,同 core MemoryStore 定位)。

    无锁:方法体内没有 await,单事件循环下天然原子;跨进程 / 多事件循环不保证
    (与 core MemoryStore 同一单进程边界)。
    """

    def __init__(self) -> None:
        self._records: dict[str, MemoryRecord] = {}

    async def add(self, record: MemoryRecord) -> MemoryRecord:
        if record.id is not None and record.id in self._records:
            return self._records[record.id].model_copy(deep=True)  # 幂等:先写者胜
        stored = record.model_copy(deep=True)
        if stored.id is None:
            stored.id = uuid.uuid4().hex
        self._records[stored.id] = stored
        return stored.model_copy(deep=True)

    async def search(self, scope: MemoryScope, query: str, *, k: int = 5) -> list[MemoryRecord]:
        in_scope = [record for record in self._records.values() if record.scope == scope]
        return [record.model_copy(deep=True) for record in _matched(in_scope, query, k)]

    async def list(self, scope: MemoryScope) -> list[MemoryRecord]:
        return [
            record.model_copy(deep=True)
            for record in self._records.values()
            if record.scope == scope
        ]

    async def delete(self, record_id: str) -> None:
        self._records.pop(record_id, None)

    def __len__(self) -> int:
        """当前持有的记忆条数(跨 scope 求和);测试与观测用。"""
        return len(self._records)


class SqliteBackend:
    """MemoryBackend 的 SQLite 实现:FTS5 全文检索,无 FTS5 环境自动回退 LIKE。

    并发不变量沿用 T2-6 / F9 的结论:单连接 + 串行执行;取消打在落库途中时等在途
    操作收尾再放锁,杜绝「后到的写覆盖先前的写」。use_fts=False 可强制走 LIKE
    (FTS 与 LIKE 契约用例双跑即一致性证明)。
    """

    def __init__(self, path: str | Path, *, use_fts: bool = True) -> None:
        self._db = _Database(path, use_fts=use_fts)

    async def add(self, record: MemoryRecord) -> MemoryRecord:
        assigned = record.id if record.id is not None else uuid.uuid4().hex
        await self._db.add_row(record, assigned)
        stored = await self._db.get(assigned)
        assert stored is not None  # 刚写入必在;断言收窄 Optional
        return stored

    async def search(self, scope: MemoryScope, query: str, *, k: int = 5) -> list[MemoryRecord]:
        if k <= 0:
            return []
        return await self._db.search(scope, query, k)

    async def list(self, scope: MemoryScope) -> list[MemoryRecord]:
        return await self._db.list(scope)

    async def delete(self, record_id: str) -> None:
        await self._db.delete(record_id)


_COLUMNS = "id, agent_id, user_id, content, metadata, created_at, updated_at"


class _Database:
    """单连接 SQLite 封装(与 session-sqlite 的 _Database 同款;外挂独立不可互 import)。

    `check_same_thread=False`:连接在事件循环线程创建,操作经 to_thread 落到任意工作
    线程,线程归属检查必须关掉;安全完全靠 `_lock` 串行化——同一时刻至多一个线程持有
    连接,这是取消不变量的前提。
    """

    def __init__(self, path: str | Path, *, use_fts: bool) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._use_fts = use_fts
        self._fts_ready = False  # 首次连接时尝试建虚拟表,失败即永久降级 LIKE
        self._connection: sqlite3.Connection | None = None
        self._lock = asyncio.Lock()

    _SCHEMA = """
    CREATE TABLE IF NOT EXISTS memories (
        seq         INTEGER PRIMARY KEY AUTOINCREMENT,
        id          TEXT NOT NULL UNIQUE,
        agent_id    TEXT NOT NULL,
        user_id     TEXT NOT NULL,
        content     TEXT NOT NULL,
        metadata    TEXT NOT NULL,
        created_at  REAL NOT NULL,
        updated_at  REAL NOT NULL,
        content_tsv TEXT NOT NULL
    );
    CREATE INDEX IF NOT EXISTS idx_memories_scope ON memories (agent_id, user_id);
    """

    async def run(self, operation: Callable[[sqlite3.Connection], T]) -> T:
        async with self._lock:  # 串行不变量:单连接同一时刻只被一个线程使用
            task = asyncio.create_task(asyncio.to_thread(self._execute, operation))
            try:
                return await asyncio.shield(task)
            except asyncio.CancelledError:
                # 取消打在落库途中:等在途写收尾再放锁(F9 竞态同款收口),否则下一个
                # 操作挤上同一连接,提交顺序未定义
                while not task.done():
                    with contextlib.suppress(asyncio.CancelledError):
                        await task
                raise

    def _execute(self, operation: Callable[[sqlite3.Connection], T]) -> T:
        connection = self._connect()
        with connection:  # 单次操作独立事务:成功提交、异常回滚
            return operation(connection)

    def _connect(self) -> sqlite3.Connection:
        if self._connection is None:
            connection = sqlite3.connect(self.path, check_same_thread=False)
            connection.execute("PRAGMA journal_mode=WAL")
            connection.executescript(self._SCHEMA)
            self._connection = connection
        assert self._connection is not None
        if self._use_fts and not self._fts_ready:
            try:
                self._connection.execute(
                    "CREATE VIRTUAL TABLE IF NOT EXISTS memories_fts USING fts5(content_tsv)"
                )
                self._fts_ready = True
            except sqlite3.OperationalError:  # 编译期未启用 FTS5:永久降级 LIKE
                self._fts_ready = False
        return self._connection

    def _row_to_record(self, row: tuple[Any, ...]) -> MemoryRecord:
        return MemoryRecord(
            id=row[0],
            scope=MemoryScope(agent_id=row[1], user_id=row[2]),
            content=row[3],
            metadata=json.loads(row[4]),
            created_at=row[5],
            updated_at=row[6],
        )

    # -- 行级操作(同步函数,在 _execute 的事务里跑) -----------------------------

    async def add_row(self, record: MemoryRecord, assigned: str) -> None:
        def operation(connection: sqlite3.Connection) -> None:
            tsv = _tokenize(record.content)
            cursor = connection.execute(
                "INSERT OR IGNORE INTO memories (id, agent_id, user_id, content, metadata,"
                " created_at, updated_at, content_tsv) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    assigned,
                    record.scope.agent_id,
                    record.scope.user_id,
                    record.content,
                    json.dumps(record.metadata, ensure_ascii=False),
                    record.created_at,
                    record.updated_at,
                    tsv,
                ),
            )
            if cursor.rowcount == 1 and self._fts_ready:
                connection.execute(
                    "INSERT INTO memories_fts(rowid, content_tsv) VALUES (?, ?)",
                    (cursor.lastrowid, tsv),
                )

        await self.run(operation)

    async def get(self, record_id: str) -> MemoryRecord | None:
        def operation(connection: sqlite3.Connection) -> MemoryRecord | None:
            row = connection.execute(
                f"SELECT {_COLUMNS} FROM memories WHERE id = ?", (record_id,)
            ).fetchone()
            return None if row is None else self._row_to_record(row)

        return await self.run(operation)

    async def search(self, scope: MemoryScope, query: str, k: int) -> list[MemoryRecord]:
        def operation(connection: sqlite3.Connection) -> list[MemoryRecord]:
            params: list[Any] = [scope.agent_id, scope.user_id]
            sql = f"SELECT {_COLUMNS} FROM memories WHERE agent_id = ? AND user_id = ?"
            match_expr = _fts_match_expr(query)
            if match_expr is not None and self._fts_ready:
                sql += " AND seq IN (SELECT rowid FROM memories_fts WHERE memories_fts MATCH ?)"
                params.append(match_expr)
            elif match_expr is not None:  # LIKE 回退:逐词元 AND
                for token in _tokenize(query).split():
                    sql += " AND content_tsv LIKE ? ESCAPE '\\'"
                    params.append(_like_pattern(token))
            sql += " ORDER BY updated_at DESC, seq LIMIT ?"
            params.append(k)
            rows = connection.execute(sql, params).fetchall()
            return [self._row_to_record(row) for row in rows]

        return await self.run(operation)

    async def list(self, scope: MemoryScope) -> list[MemoryRecord]:
        def operation(connection: sqlite3.Connection) -> list[MemoryRecord]:
            rows = connection.execute(
                f"SELECT {_COLUMNS} FROM memories WHERE agent_id = ? AND user_id = ? ORDER BY seq",
                (scope.agent_id, scope.user_id),
            ).fetchall()
            return [self._row_to_record(row) for row in rows]

        return await self.run(operation)

    async def delete(self, record_id: str) -> None:
        def operation(connection: sqlite3.Connection) -> None:
            row = connection.execute(
                "SELECT seq FROM memories WHERE id = ?", (record_id,)
            ).fetchone()
            if row is None:
                return
            if self._fts_ready:
                connection.execute("DELETE FROM memories_fts WHERE rowid = ?", (row[0],))
            connection.execute("DELETE FROM memories WHERE id = ?", (record_id,))

        await self.run(operation)


def _fts_match_expr(query: str) -> str | None:
    """查询 → FTS5 MATCH 表达式;空 / 空白查询返回 None(退化为最近 k 条)。

    词元逐个双引号包起(内部引号翻倍转义),空格连接 = FTS5 隐式 AND,
    与 LIKE 回退的「全词元命中」语义一致。
    """
    tokens = _tokenize(query).split()
    if not tokens:
        return None
    return " ".join('"' + token.replace('"', '""') + '"' for token in tokens)


def _like_pattern(token: str) -> str:
    """词元 → LIKE 模式:通配符按 ESCAPE '\\' 规则转义后两端加 %。"""
    escaped = token.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"
