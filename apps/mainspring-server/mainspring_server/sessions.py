"""会话索引与 REST 端点支撑(T11-4,T15-⑭b pg 化)。

SessionIndex 是 **apps 层的持久化索引**:core 的 SessionStore 协议只有
load / append / delete,没有 list 能力——往 core 加方法会破 M-1 红线,而索引
(id + 创建时间)本来就是应用层数据,自行持久化。会话内容(历史消息 / 快照)
仍在 core store 与 checkpoint 里,后端可经 yaml 切换,索引只登记
「server 曾创建过哪些会话」。

持久化档位(T15-⑭b):
- **dsn 给定(session backend=postgres)→ ms_sessions 表**:写路径先落 pg 再更新
  内存(读权威始终是内存 dict,list_ids / get 保持同步签名,调用方零改动);
  启动时经 ``load()`` 全量拉回(重启后侧栏列表不丢);
- **path 给定(其余后端)→ JSON 文件**:单机底线档,行为同 T15-②a;
- **两者都无 → 纯内存**(--memory-sessions,测试档)。

恢复语义对齐内核:deps 不落库,server 每次 POST /runs 显式重注入
(deps_factory);pending 的显式恢复走 T11-5 的 approve / deny。
"""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from pathlib import Path
from typing import Any

__all__ = ["SESSIONS_SCHEMA", "SessionIndex"]

INDEX_VERSION = 1

# apps 层私有表:与 ms_messages / ms_runs / ms_memories 同库(T15-⑭ 一个 pg 装全部状态)
SESSIONS_SCHEMA = """
CREATE TABLE IF NOT EXISTS ms_sessions (
    session_id TEXT PRIMARY KEY,
    created_at DOUBLE PRECISION NOT NULL
);
"""


class SessionIndex:
    """持久化会话索引:pg 表(session backend=postgres)/ JSON 文件 / 纯内存三档。

    读权威是内存 dict(list_ids / get 同步零锁);写路径 create / delete 先落
    持久层(pg 或 JSON)成功后再更新内存,失败即向上抛,不产生内存与库存的漂移。
    """

    def __init__(self, path: Path | None = None, *, dsn: str | None = None) -> None:
        self._path = path
        self._dsn = dsn
        self._pool: Any = None
        self._lock = asyncio.Lock()
        self._sessions: dict[str, dict[str, Any]] = {}
        if dsn is None and path is not None and path.exists():
            data = json.loads(path.read_text(encoding="utf-8"))
            if data.get("version") != INDEX_VERSION:
                raise ValueError(f"会话索引版本不兼容:{path} (version={data.get('version')})")
            self._sessions = dict(data.get("sessions", {}))

    @property
    def dsn(self) -> str | None:
        """pg 档连接串(装配断言 / 诊断用;None = JSON / 内存档)。"""
        return self._dsn

    async def load(self) -> None:
        """pg 模式启动恢复:全量拉登记进内存(JSON / 内存模式 no-op)。

        ``_serve`` 在起服前调用一次;之后的 create / delete 增量落 pg,内存即权威。
        全程持 _lock:与 create / delete 写路径互斥,恢复不被并发登记撕裂。
        """
        if self._dsn is None:
            return
        async with self._lock:
            pool = await self._ensure_pool()
            rows = await pool.fetch("SELECT session_id, created_at FROM ms_sessions")
            self._sessions = {
                row["session_id"]: {
                    "session_id": row["session_id"],
                    "created_at": row["created_at"],
                }
                for row in rows
            }

    async def _ensure_pool(self) -> Any:
        """pg 模式懒建池 + 建表;JSON / 内存模式返回 None。

        **调用方必须已持有 _lock**(create / delete / load 三条入口全持锁):
        asyncio.Lock 不可重入,这里再拿锁会永久自锁——这是踩过的坑,别"加固"回去。
        """
        if self._dsn is None:
            return None
        if self._pool is None:
            import asyncpg

            pool = await asyncpg.create_pool(self._dsn, min_size=1, max_size=2)
            async with pool.acquire() as connection:
                await connection.execute(SESSIONS_SCHEMA)
            self._pool = pool
        return self._pool

    async def aclose(self) -> None:
        """收口 pg 连接池;server 进程退出统一调用。"""
        if self._pool is not None:
            await self._pool.close()
            self._pool = None

    def _persist_locked(self) -> None:
        """JSON 档落盘(调用方须持有 _lock);内存档跳过。"""
        if self._path is None:
            return
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._path.write_text(
            json.dumps({"version": INDEX_VERSION, "sessions": self._sessions}, ensure_ascii=False),
            encoding="utf-8",
        )

    async def create(self, session_id: str | None) -> dict[str, Any]:
        """登记新会话(幂等:已存在的 id 原样返回,不重复登记)。"""
        async with self._lock:
            sid = session_id or f"sess_{uuid.uuid4().hex}"
            record = self._sessions.get(sid)
            if record is not None:
                return dict(record)
            record = {"session_id": sid, "created_at": time.time()}
            pool = await self._ensure_pool()
            if pool is not None:
                # 先落 pg(唯一约束 + ON CONFLICT 幂等)成功后才进内存:两层面不漂移
                await pool.execute(
                    "INSERT INTO ms_sessions (session_id, created_at) VALUES ($1, $2) "
                    "ON CONFLICT (session_id) DO NOTHING",
                    sid,
                    record["created_at"],
                )
            else:
                self._sessions[sid] = record
                self._persist_locked()
            return dict(self._sessions.setdefault(sid, record))

    async def delete(self, session_id: str) -> bool:
        """移除登记;返回是否确有此会话(内容删除由 store 层完成)。"""
        async with self._lock:
            pool = await self._ensure_pool()
            if pool is not None:
                removed = await pool.fetchval(
                    "DELETE FROM ms_sessions WHERE session_id = $1 RETURNING session_id",
                    session_id,
                )
                if removed is None:
                    return False
                self._sessions.pop(session_id, None)  # pg 已删,内存同步
                return True
            if session_id not in self._sessions:
                return False
            del self._sessions[session_id]
            self._persist_locked()
            return True

    def list_ids(self) -> list[str]:
        """已登记会话 id(创建序)。"""
        return sorted(self._sessions, key=lambda sid: self._sessions[sid]["created_at"])

    def get(self, session_id: str) -> dict[str, Any] | None:
        record = self._sessions.get(session_id)
        return dict(record) if record is not None else None
