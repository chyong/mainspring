"""mainspring-session-sqlite:SQLite 会话后端 + RunCheckpoint 实现(T2-6)。

实现 core 的两个 Protocol,接口不变即可平滑替换 Redis / Postgres(§2.6 / §2.9):

    SQLiteSessionStore   SessionStore:load / append / delete,append 按 Message.id 幂等去重
    SQLiteCheckpoint     RunCheckpoint:load_run / save_step,快照整包落库
    open_sqlite(path)    便捷工厂:一次拿到同源的 store + checkpoint(§2.9 store 同源规则)
    backend_factory      供 core.config 注入的后端工厂(session.backend: sqlite)

设计要点:

- 单文件 SQLite + WAL:进程被 kill 后数据完整,重启 resume 同一 run 从最后快照继续;
- 幂等去重靠唯一索引 `(session_id, message_id)`:Message.id 为 NULL 时照写不去重
  (SQLite 唯一索引允许多个 NULL),与 MemoryStore 语义一致(§2.9);
- 快照整包 JSON 落库:契约只要求 load_run 返回全量快照,增量存储是可选优化;
- 所有 sqlite3 调用走 `asyncio.to_thread` 串行执行,不阻塞事件循环、不跨线程并发用连接;
- 后端不自带信号处理:停机快照由 Runner.shutdown() 统一驱动(§2.6)。
"""

from __future__ import annotations

import asyncio
import contextlib
import sqlite3
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import TypeVar

from mainspring.session import SessionStore
from mainspring.types import Message, RunSnapshot

__all__ = ["SQLiteCheckpoint", "SQLiteSessionStore", "backend_factory", "open_sqlite"]

T = TypeVar("T")

DEFAULT_PATH = "mainspring-session.db"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS messages (
    seq        INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    message_id TEXT,
    payload    TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_messages_dedupe
    ON messages (session_id, message_id);
CREATE INDEX IF NOT EXISTS idx_messages_session
    ON messages (session_id, seq);
CREATE TABLE IF NOT EXISTS runs (
    run_id   TEXT PRIMARY KEY,
    status   TEXT NOT NULL,
    saved_at REAL NOT NULL,
    payload  TEXT NOT NULL
);
"""


class _Database:
    """最小异步 SQLite 封装:单连接 + 串行访问,pragma / 建表在首次使用时完成。"""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._connection: sqlite3.Connection | None = None
        self._lock = asyncio.Lock()

    async def run(self, operation: Callable[[sqlite3.Connection], T]) -> T:
        async with self._lock:  # 串行:单连接不跨线程并发写
            task = asyncio.create_task(asyncio.to_thread(self._execute, operation))
            try:
                return await asyncio.shield(task)
            except asyncio.CancelledError:
                # 取消不提前放锁:等在途操作收尾再交出连接。否则锁已释放而工作线程仍在
                # 写——下一个操作将并发使用同一连接且提交顺序未定义,取消收口落的
                # cancelled 快照可能被先前 in-flight 的 running 快照覆盖(T2-6 崩溃恢复
                # 竞态,回归用例见 tests/test_resume.py)。
                while not task.done():
                    with contextlib.suppress(asyncio.CancelledError):
                        await task
                raise

    def _execute(self, operation: Callable[[sqlite3.Connection], T]) -> T:
        connection = self._connect()
        with connection:
            return operation(connection)

    def _connect(self) -> sqlite3.Connection:
        if self._connection is None:
            connection = sqlite3.connect(self.path, check_same_thread=False)
            connection.execute("PRAGMA journal_mode=WAL")
            connection.executescript(_SCHEMA)
            self._connection = connection
        return self._connection


class SQLiteSessionStore:
    """SessionStore 的 SQLite 实现:append 幂等(靠 Message.id 唯一索引)。"""

    def __init__(self, path: str | Path) -> None:
        self._db = _Database(path)

    async def load(self, session_id: str) -> list[Message]:
        def operation(connection: sqlite3.Connection) -> list[Message]:
            rows = connection.execute(
                "SELECT payload FROM messages WHERE session_id = ? ORDER BY seq",
                (session_id,),
            ).fetchall()
            return [Message.model_validate_json(row[0]) for row in rows]

        return await self._db.run(operation)

    async def append(self, session_id: str, messages: Sequence[Message]) -> None:
        rows = [(session_id, message.id, message.model_dump_json()) for message in messages]
        if not rows:
            return

        def operation(connection: sqlite3.Connection) -> None:
            # INSERT OR IGNORE + 唯一索引 = 幂等去重(message_id 为 NULL 时不去重)
            connection.executemany(
                "INSERT OR IGNORE INTO messages (session_id, message_id, payload) VALUES (?, ?, ?)",
                rows,
            )

        await self._db.run(operation)

    async def delete(self, session_id: str) -> None:
        def operation(connection: sqlite3.Connection) -> None:
            connection.execute("DELETE FROM messages WHERE session_id = ?", (session_id,))

        await self._db.run(operation)


class SQLiteCheckpoint:
    """RunCheckpoint 的 SQLite 实现:快照整包落库,save_step 覆盖式写入。"""

    def __init__(self, path: str | Path) -> None:
        self._db = _Database(path)

    async def load_run(self, run_id: str) -> RunSnapshot | None:
        def operation(connection: sqlite3.Connection) -> RunSnapshot | None:
            row = connection.execute(
                "SELECT payload FROM runs WHERE run_id = ?", (run_id,)
            ).fetchone()
            return None if row is None else RunSnapshot.model_validate_json(row[0])

        return await self._db.run(operation)

    async def save_step(self, run_id: str, step: RunSnapshot) -> None:
        payload = step.model_dump_json()

        def operation(connection: sqlite3.Connection) -> None:
            connection.execute(
                "INSERT INTO runs (run_id, status, saved_at, payload) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(run_id) DO UPDATE SET "
                "status = excluded.status, saved_at = excluded.saved_at, "
                "payload = excluded.payload",
                (run_id, step.status, step.saved_at, payload),
            )

        await self._db.run(operation)

    async def save_step_if(self, run_id: str, step: RunSnapshot, *, expected_status: str) -> bool:
        """条件写(CAS):仅当已存的 status 等于 expected_status 时覆盖,返回是否写入。

        T4-3 并发契约的扩展能力(Redis / Postgres 同样提供):approve / deny 跨进程竞态的
        收口点——两个进程同时裁决同一挂起 run 时,只有一方能把快照从 pending 推进。
        """

        def operation(connection: sqlite3.Connection) -> bool:
            cursor = connection.execute(
                "UPDATE runs SET status = ?, saved_at = ?, payload = ? "
                "WHERE run_id = ? AND status = ?",
                (step.status, step.saved_at, step.model_dump_json(), run_id, expected_status),
            )
            return cursor.rowcount == 1

        return await self._db.run(operation)


def open_sqlite(path: str | Path) -> tuple[SQLiteSessionStore, SQLiteCheckpoint]:
    """同源工厂:store 与 checkpoint 指向同一文件(§2.9 store 同源规则的落库形态)。"""
    return SQLiteSessionStore(path), SQLiteCheckpoint(path)


def backend_factory(config: object) -> SessionStore:
    """供 core.config 注入的后端工厂:读取 session.path(缺省 ./mainspring-session.db)。"""
    path = getattr(config, "path", None) or DEFAULT_PATH
    return SQLiteSessionStore(path)
