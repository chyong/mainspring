"""mainspring-memory Postgres 存储档(T15-⑭):MemoryBackend 的 asyncpg 实现。

与 backend.py 的 SqliteBackend 同一套契约(条文见 ``MemoryBackend`` docstring):
add 按 id 幂等(同 id 跳过,先写者胜)/ search 全词元命中 / list 写入序 /
delete 静默;返回值一律新建对象,改动不污染库存。

设计要点:

- **可选依赖**:asyncpg 不进 mainspring-memory 基础依赖(extras 零第三方纪律),
  声明在 ``[project.optional-dependencies] postgres``——宿主不点 pg 档就永不 import
  本模块,零依赖默认不绑架;
- **检索档位**:ILIKE 逐词元 AND,语义对齐 SQLite 的 LIKE 回退档(ILIKE 大小写
  不敏感 ≡ LIKE 配 casefold 后的 content_tsv);不引 pg_trgm / FTS 扩展,
  交付零扩展依赖的契约达标档;
- **连接池懒初始化**:构造只存 DSN,首次读写才建池建表——装配阶段不要求 Postgres
  在线(与 session-postgres 外挂同口径);
- **table_prefix**:默认 ``ms_``;测试与多租户共用一库时给独立前缀即可表级隔离,
  契约测试用它做每次用例的临时表(用毕即弃)。
"""

from __future__ import annotations

import asyncio
import json
import os
import uuid
from typing import Any

from .backend import MemoryRecord, MemoryScope, _tokenize

__all__ = ["DEFAULT_DSN", "ENV_DSN", "PostgresBackend"]

DEFAULT_DSN = "postgresql://mainspring:mainspring@127.0.0.1:5432/mainspring"
ENV_DSN = "MAINSPRING_MEMORY_POSTGRES_DSN"

_COLUMNS = "id, agent_id, user_id, content, metadata, created_at, updated_at"


def _schema(table: str) -> str:
    """建表 DDL:seq 承载写入序(list 契约),id 唯一约束承载幂等。"""
    return f"""
    CREATE TABLE IF NOT EXISTS {table} (
        seq        BIGSERIAL PRIMARY KEY,
        id         TEXT NOT NULL UNIQUE,
        agent_id   TEXT NOT NULL,
        user_id    TEXT NOT NULL,
        content    TEXT NOT NULL,
        metadata   TEXT NOT NULL,
        created_at DOUBLE PRECISION NOT NULL,
        updated_at DOUBLE PRECISION NOT NULL
    );
    CREATE INDEX IF NOT EXISTS idx_{table}_scope ON {table} (agent_id, user_id);
    """


def _ilike_pattern(token: str) -> str:
    """词元 → ILIKE 模式:通配符转义后两端加 %(子串命中,与 LIKE 档同款)。"""
    escaped = token.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


class PostgresBackend:
    """MemoryBackend 的 Postgres 实现:唯一约束幂等写 + ILIKE 全词元检索。"""

    def __init__(self, dsn: str | None = None, *, table_prefix: str = "ms_") -> None:
        self.dsn = dsn or os.environ.get(ENV_DSN) or DEFAULT_DSN
        self._table = f"{table_prefix}memories"
        self._pool: Any = None
        self._lock = asyncio.Lock()

    async def _acquire(self) -> Any:
        """取池化连接;首次调用建池建表(双重检查,并发首访只建一次)。"""
        if self._pool is None:
            async with self._lock:
                if self._pool is None:
                    import asyncpg

                    pool = await asyncpg.create_pool(self.dsn, min_size=1, max_size=10)
                    async with pool.acquire() as connection:
                        await connection.execute(_schema(self._table))
                    self._pool = pool
        return await self._pool.acquire()

    async def _release(self, connection: Any) -> None:
        """归还连接:asyncpg 的 Pool.release 是协程,必须 await(否则连接悬挂,
        池 close 时会等满 60 秒超时)。"""
        if self._pool is not None:
            await self._pool.release(connection)

    async def aclose(self) -> None:
        """关闭连接池;短期进程退出可不管(连接随进程消亡),长期驻留建议显式收口。"""
        if self._pool is not None:
            await self._pool.close()
            self._pool = None

    @staticmethod
    def _row_to_record(row: Any) -> MemoryRecord:
        return MemoryRecord(
            id=row["id"],
            scope=MemoryScope(agent_id=row["agent_id"], user_id=row["user_id"]),
            content=row["content"],
            metadata=json.loads(row["metadata"]),
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    async def add(self, record: MemoryRecord) -> MemoryRecord:
        assigned = record.id if record.id is not None else uuid.uuid4().hex
        connection = await self._acquire()
        try:
            # 唯一约束 + ON CONFLICT DO NOTHING = 幂等(同 id 跳过,先写者胜)
            await connection.execute(
                f"INSERT INTO {self._table} ({_COLUMNS}) "
                "VALUES ($1, $2, $3, $4, $5, $6, $7) ON CONFLICT (id) DO NOTHING",
                assigned,
                record.scope.agent_id,
                record.scope.user_id,
                record.content,
                json.dumps(record.metadata, ensure_ascii=False),
                record.created_at,
                record.updated_at,
            )
            row = await connection.fetchrow(
                f"SELECT {_COLUMNS} FROM {self._table} WHERE id = $1", assigned
            )
        finally:
            await self._release(connection)
        assert row is not None  # 刚写入必在;断言收窄 Optional
        return self._row_to_record(row)

    async def search(self, scope: MemoryScope, query: str, *, k: int = 5) -> list[MemoryRecord]:
        if k <= 0:
            return []
        tokens = _tokenize(query).split()
        patterns = [_ilike_pattern(token) for token in tokens]
        # 空 / 空白查询退化为最近 k 条;非空 = 逐词元 ILIKE AND(全词元命中),
        # updated_at 倒序 + seq 稳定序,与 SQLite 两档完全一致
        sql = f"SELECT {_COLUMNS} FROM {self._table} WHERE agent_id = $1 AND user_id = $2"
        for index in range(len(patterns)):
            sql += f" AND content ILIKE ${index + 3} ESCAPE '\\'"
        sql += f" ORDER BY updated_at DESC, seq LIMIT ${len(patterns) + 3}"
        connection = await self._acquire()
        try:
            rows = await connection.fetch(sql, scope.agent_id, scope.user_id, *patterns, k)
        finally:
            await self._release(connection)
        return [self._row_to_record(row) for row in rows]

    async def list(self, scope: MemoryScope) -> list[MemoryRecord]:
        connection = await self._acquire()
        try:
            rows = await connection.fetch(
                f"SELECT {_COLUMNS} FROM {self._table} "
                "WHERE agent_id = $1 AND user_id = $2 ORDER BY seq",
                scope.agent_id,
                scope.user_id,
            )
        finally:
            await self._release(connection)
        return [self._row_to_record(row) for row in rows]

    async def delete(self, record_id: str) -> None:
        connection = await self._acquire()
        try:
            await connection.execute(f"DELETE FROM {self._table} WHERE id = $1", record_id)
        finally:
            await self._release(connection)
