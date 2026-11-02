"""mainspring-session-postgres:Postgres 会话后端 + RunCheckpoint 实现(T4-3)。

与 SQLite 外挂共用同一套接口契约测试(tests/test_session_backends.py),接口不变(§2.6 / §2.9):

    PostgresSessionStore  SessionStore:load / append / delete
    PostgresCheckpoint    RunCheckpoint:load_run / save_step,快照整包存表
    open_postgres(dsn)    便捷工厂:一次拿到同源的 store + checkpoint(§2.9 store 同源规则)
    backend_factory        供 core.config 注入的后端工厂(session.backend: postgres)

设计要点:

- **幂等 append 靠唯一约束** `(session_id, message_id)` + `ON CONFLICT DO NOTHING`;
  Postgres 唯一索引对 NULL 不去重,与 MemoryStore / SQLite「id=None 照写」语义一致(§2.9);
- **run 快照存单表**:`INSERT ... ON CONFLICT (run_id) DO UPDATE` 整包覆盖,多 worker 并发写
  同一 run 由数据库唯一约束串行化,不会产生半截快照;
- **条件写 `save_step_if`**:`UPDATE ... WHERE status = 期望值` 带期望状态 CAS,用于 approve /
  deny 跨进程竞态收口(T4-3 验收;RunCheckpoint 契约之外的扩展能力,Redis / SQLite 同样提供);
- **表名带前缀** `ms_messages` / `ms_runs`:与同库其他业务表隔离,免命名冲突;
- **连接池懒初始化**:`open_postgres` 只构造对象,首次读写才建池并建表——yaml 装配阶段不依赖
  Postgres 在线;
- 后端不自带信号处理:停机快照由 Runner.shutdown() 统一驱动(§2.6)。
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import Sequence

import asyncpg
from mainspring.session import SessionStore
from mainspring.types import Message, RunSnapshot

__all__ = [
    "DEFAULT_DSN",
    "PostgresCheckpoint",
    "PostgresSessionStore",
    "backend_factory",
    "open_postgres",
]

DEFAULT_DSN = "postgresql://mainspring:mainspring@127.0.0.1:5432/mainspring"
ENV_DSN = "MAINSPRING_SESSION_POSTGRES_DSN"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS ms_messages (
    seq        BIGSERIAL PRIMARY KEY,
    session_id TEXT NOT NULL,
    message_id TEXT,
    payload    TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_ms_messages_dedupe
    ON ms_messages (session_id, message_id);
CREATE INDEX IF NOT EXISTS idx_ms_messages_session
    ON ms_messages (session_id, seq);
CREATE TABLE IF NOT EXISTS ms_runs (
    run_id   TEXT PRIMARY KEY,
    status   TEXT NOT NULL,
    saved_at DOUBLE PRECISION NOT NULL,
    payload  TEXT NOT NULL
);
"""


class _Database:
    """最小异步 Postgres 封装:懒建连接池 + 首次建表(建表只做一次)。"""

    def __init__(self, dsn: str) -> None:
        self.dsn = dsn
        self._pool: asyncpg.Pool | None = None
        self._lock = asyncio.Lock()

    async def pool(self) -> asyncpg.Pool:
        # 双重检查 + 锁:并发首次访问只建一次池、只跑一次建表
        if self._pool is None:
            async with self._lock:
                if self._pool is None:
                    pool = await asyncpg.create_pool(self.dsn, min_size=1, max_size=10)
                    async with pool.acquire() as connection:
                        await connection.execute(_SCHEMA)
                    self._pool = pool
        return self._pool

    async def aclose(self) -> None:
        if self._pool is not None:
            await self._pool.close()
            self._pool = None


class PostgresSessionStore:
    """SessionStore 的 Postgres 实现:append 由唯一索引 + ON CONFLICT 幂等去重。"""

    def __init__(self, database: _Database) -> None:
        self._db = database

    async def load(self, session_id: str) -> list[Message]:
        pool = await self._db.pool()
        rows = await pool.fetch(
            "SELECT payload FROM ms_messages WHERE session_id = $1 ORDER BY seq",
            session_id,
        )
        return [Message.model_validate_json(row["payload"]) for row in rows]

    async def append(self, session_id: str, messages: Sequence[Message]) -> None:
        if not messages:
            return
        pool = await self._db.pool()
        # 整批一个事务:要么全部入库要么全部回滚,配合 ON CONFLICT 幂等,失败重试整批安全
        async with pool.acquire() as connection, connection.transaction():
            for message in messages:
                await connection.execute(
                    "INSERT INTO ms_messages (session_id, message_id, payload) "
                    "VALUES ($1, $2, $3) ON CONFLICT DO NOTHING",
                    session_id,
                    message.id,
                    message.model_dump_json(),
                )

    async def delete(self, session_id: str) -> None:
        pool = await self._db.pool()
        await pool.execute("DELETE FROM ms_messages WHERE session_id = $1", session_id)

    async def aclose(self) -> None:
        await self._db.aclose()


class PostgresCheckpoint:
    """RunCheckpoint 的 Postgres 实现:快照整包落表,支持带期望状态的条件写。"""

    def __init__(self, database: _Database) -> None:
        self._db = database

    async def load_run(self, run_id: str) -> RunSnapshot | None:
        pool = await self._db.pool()
        row = await pool.fetchrow("SELECT payload FROM ms_runs WHERE run_id = $1", run_id)
        return None if row is None else RunSnapshot.model_validate_json(row["payload"])

    async def save_step(self, run_id: str, step: RunSnapshot) -> None:
        """整包覆盖写(INSERT ... ON CONFLICT):后写者胜;并发写同一 run 由主键串行化,
        不会产生半截快照。跨进程竞态收口用 save_step_if 的 CAS。
        """
        pool = await self._db.pool()
        await pool.execute(
            "INSERT INTO ms_runs (run_id, status, saved_at, payload) "
            "VALUES ($1, $2, $3, $4) "
            "ON CONFLICT (run_id) DO UPDATE SET "
            "status = excluded.status, saved_at = excluded.saved_at, payload = excluded.payload",
            run_id,
            step.status,
            step.saved_at,
            step.model_dump_json(),
        )

    async def save_step_if(self, run_id: str, step: RunSnapshot, *, expected_status: str) -> bool:
        """条件写(CAS):仅当已存的 status 等于 expected_status 时覆盖,返回是否写入。"""
        pool = await self._db.pool()
        applied = await pool.fetchval(
            "UPDATE ms_runs SET status = $2, saved_at = $3, payload = $4 "
            "WHERE run_id = $1 AND status = $5 RETURNING run_id",
            run_id,
            step.status,
            step.saved_at,
            step.model_dump_json(),
            expected_status,
        )
        return applied is not None

    async def aclose(self) -> None:
        await self._db.aclose()


def open_postgres(dsn: str | None = None) -> tuple[PostgresSessionStore, PostgresCheckpoint]:
    """同源工厂:store 与 checkpoint 共享一个连接池(§2.9 store 同源规则)。"""
    database = _Database(dsn or DEFAULT_DSN)
    return PostgresSessionStore(database), PostgresCheckpoint(database)


def backend_factory(config: object) -> SessionStore:
    """供 core.config 注入的后端工厂:读 session.url,缺省取环境变量或 compose 默认 DSN。"""
    dsn = getattr(config, "url", None) or os.environ.get(ENV_DSN) or DEFAULT_DSN
    store, _ = open_postgres(dsn)
    return store
