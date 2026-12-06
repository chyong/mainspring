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

会话标题(T17):索引登记 ``title``,取**第一轮用户问题**的前缀(derive_title),
首轮 POST /runs 时定名,之后不再改写;旧档与迁移进来的老会话
在 GET /sessions 时按 store 首条 user 消息懒回填。

计数口径 v2:``message_count`` 只数聊天框可见气泡(visible_message_count)。
v1 旧档(JSON version=1 / pg 无 ms_meta 标记)的计数是全量 len,虚高——载入时
自动迁移:计数全量标脏,第一次列表用新口径重算并落盘,之后零 store 读的 T18
语义保持不变。

列表元数据(T18):``message_count`` 一并登记在索引,``None`` = 待重算(旧档 /
写路径失效)。列表只读索引即可出侧栏,不再为每个会话全量 load store(O(总消息数)
→ O(会话数));POST /runs 与 approve/deny 把对应会话标脏,终态后第一次列表只
重算这一个并批量落盘。JSON 档批量落盘一次(此前逐会话全量写是 O(N²))。

恢复语义对齐内核:deps 不落库,server 每次 POST /runs 显式重注入
(deps_factory);pending 的显式恢复走 T11-5 的 approve / deny。
"""

from __future__ import annotations

import asyncio
import json
import re
import time
import uuid
from collections.abc import Sequence
from pathlib import Path
from typing import Any

__all__ = [
    "SESSIONS_SCHEMA",
    "SESSIONS_UPGRADES",
    "SessionIndex",
    "derive_title",
    "visible_message_count",
]

# 索引版本(T18=1 → 可见气泡计数口径=2):v2 起 ``message_count`` 只数聊天框
# 可见气泡(``visible_message_count``);v1 旧档的计数是全量 len(把工具调用的
# 中间 assistant 载体与 tool 结果都数了进去,虚高),读入时自动迁移——计数全部
# 标脏(待重算),第一次列表用新口径重算落盘。旧 v1 不再启动失败,而是就地升级。
INDEX_VERSION = 2

# pg 档的同款迁移标记:pg 表没有版本字段,口径版本记在 ms_meta 里;无标记 =
# 旧库(v1 口径),load 时全量标脏并写标记,之后重启不再重算(T18 零读语义保持)。
META_VERSION_KEY = "sessions_meta_version"
META_SCHEMA = """
CREATE TABLE IF NOT EXISTS ms_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""

# 侧栏标题长度:按 Unicode 字符(中文一字算一字),超出截断加省略号。
TITLE_MAX_CHARS = 24
# 前端附件消息拼的协议性前缀([附件: uploads/a.png、uploads/b.png]),不进标题。
_ATTACHMENT_PREFIX = re.compile(r"^\[附件:[^\]]*\]\s*")

# apps 层私有表:与 ms_messages / ms_runs / ms_memories 同库(T15-⑭ 一个 pg 装全部状态)
# message_count 故意不设 DEFAULT:新会话由 create() 显式写 0,旧表 ALTER 补列后
# 已有行全是 NULL(= 展示元数据待重算),正好把「旧数据」与「新数据」区分开。
SESSIONS_SCHEMA = """
CREATE TABLE IF NOT EXISTS ms_sessions (
    session_id TEXT PRIMARY KEY,
    created_at DOUBLE PRECISION NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    message_count INTEGER
);
"""
# 逐条幂等:ALTER 管 T15-⑭b 已建好的旧表补列。分开执行(而非多语句拼串)
# 避免依赖驱动的 simple-query 多语句行为。
SESSIONS_UPGRADES = (
    "ALTER TABLE ms_sessions ADD COLUMN IF NOT EXISTS title TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE ms_sessions ADD COLUMN IF NOT EXISTS message_count INTEGER",
)


def visible_message_count(messages: Sequence[Any]) -> int:
    """侧栏「x 条」的口径:只数聊天框里可见的气泡。

    store 里的消息还包含模型调工具的中间 assistant 消息(只有 tool_calls,无正文)
    与 tool 结果消息——按全量 len 计数会把「1 问 1 答 + 2 次工具往返」显示成
    6 条,用户视角就是错的。可见气泡 = user 消息 + 有正文的 assistant 消息;
    带 tool_calls 的 assistant 若同时有正文(工具调用前的说明文字)也可见,照数。
    """
    return sum(
        1
        for message in messages
        if message.role == "user"
        or (message.role == "assistant" and bool((message.content or "").strip()))
    )


def derive_title(message: str) -> str:
    """首轮用户问题 → 侧栏标题。

    折叠全部空白(含换行)、剥离开头的附件标记、截断到 ``TITLE_MAX_CHARS``;
    纯附件消息没有正文时退回原文,空白消息返回空串(由前端降级为「新会话」)。
    """
    text = message.strip()
    plain = _ATTACHMENT_PREFIX.sub("", text)
    normalized = " ".join(plain.split()) or " ".join(text.split())
    if not normalized:
        return ""
    if len(normalized) > TITLE_MAX_CHARS:
        return normalized[:TITLE_MAX_CHARS].rstrip() + "…"
    return normalized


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
            version = data.get("version")
            if version not in (1, INDEX_VERSION):
                raise ValueError(f"会话索引版本不兼容:{path} (version={version})")
            self._sessions = dict(data.get("sessions", {}))
            for record in self._sessions.values():
                # v1 旧档:标题按未命名、计数按待重算处理
                record.setdefault("title", "")
                record.setdefault("message_count", None)
            if version == 1:
                # v1 计数是旧口径(全量 len,虚高):全部标脏,就地升级落盘成 v2,
                # 下次启动不再重迁移(迁移只发生一次,列表零读语义不受影响)
                for record in self._sessions.values():
                    record["message_count"] = None
                self._persist_locked()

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
            rows = await pool.fetch(
                "SELECT session_id, created_at, title, message_count FROM ms_sessions"
            )
            self._sessions = {
                row["session_id"]: {
                    "session_id": row["session_id"],
                    "created_at": row["created_at"],
                    "title": row["title"] or "",
                    "message_count": row["message_count"],
                }
                for row in rows
            }
            marker = await pool.fetchval(
                "SELECT value FROM ms_meta WHERE key = $1", META_VERSION_KEY
            )
            if marker is None:
                # 旧库(无口径标记):message_count 是 v1 全量 len 口径,全部标脏,
                # 第一次列表用可见气泡口径重算落盘;写标记定稿,之后重启不再重算
                for record in self._sessions.values():
                    record["message_count"] = None
                await pool.execute(
                    "INSERT INTO ms_meta (key, value) VALUES ($1, $2) "
                    "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value",
                    META_VERSION_KEY,
                    str(INDEX_VERSION),
                )

    async def _ensure_pool(self) -> Any:
        """pg 模式懒建池 + 建表;JSON / 内存模式返回 None。

        **调用方必须已持有 _lock**(create / delete / load 三条入口全持锁):
        asyncio.Lock 不可重入,这里再拿锁会永久自锁——这是踩过的坑,别"加固"回去。
        """
        if self._dsn is None:
            return None
        if self._pool is None:
            import asyncpg

            # 建池带连通性上限:对端接了 TCP 却不回包(见 mainspring.yaml session.url
            # 的 IPv6 说明)时 asyncpg 默认要等满 60s,起服表现就是「Waiting for
            # application startup」静默挂死。回环毫秒级可达,10s 足够;超时抛
            # TimeoutError = 起服硬失败,守住「连接失败即红,不静默降级」。
            pool = await asyncpg.create_pool(self._dsn, min_size=1, max_size=2, timeout=10.0)
            async with pool.acquire() as connection:
                await connection.execute(SESSIONS_SCHEMA)
                await connection.execute(META_SCHEMA)
                for statement in SESSIONS_UPGRADES:
                    await connection.execute(statement)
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
            record = {
                "session_id": sid,
                "created_at": time.time(),
                "title": "",
                "message_count": 0,  # 新建即已知 0 条:列表不必为它读 store
            }
            pool = await self._ensure_pool()
            if pool is not None:
                # 先落 pg(唯一约束 + ON CONFLICT 幂等)成功后才进内存:两层面不漂移
                # title 走列默认值 '';新会话尚无用户问题,不预置标题
                await pool.execute(
                    "INSERT INTO ms_sessions (session_id, created_at, message_count) "
                    "VALUES ($1, $2, 0) ON CONFLICT (session_id) DO NOTHING",
                    sid,
                    record["created_at"],
                )
            else:
                self._sessions[sid] = record
                self._persist_locked()
            return dict(self._sessions.setdefault(sid, record))

    async def set_title(self, session_id: str, title: str) -> bool:
        """首问定名:**只在标题为空时写一次**,返回是否确实写入。

        与 create / delete 同纪律:先落持久层(pg UPDATE / JSON 全量写)再改内存,
        失败即向上抛,不产生内存与库存的漂移。已命名、空标题、未知会话都不写。
        """
        if not title:
            return False
        async with self._lock:
            record = self._sessions.get(session_id)
            if record is None or record.get("title"):
                return False
            pool = await self._ensure_pool()
            if pool is not None:
                await pool.execute(
                    "UPDATE ms_sessions SET title = $2 WHERE session_id = $1",
                    session_id,
                    title,
                )
            record["title"] = title
            self._persist_locked()  # pg 档 _path=None,此调用是 no-op
            return True

    async def invalidate_meta(self, session_id: str) -> None:
        """写路径标脏:消息数置 ``None``,终态后第一次列表只重算这一个会话。

        所有会往 store 追加消息的入口(POST /runs、approve / deny)都调它;
        run 仍活跃时列表读到的只是瞬时值,不落盘,脏标记会一直留到终态。
        """
        async with self._lock:
            record = self._sessions.get(session_id)
            if record is None:
                return
            pool = await self._ensure_pool()
            if pool is not None:
                await pool.execute(
                    "UPDATE ms_sessions SET message_count = NULL WHERE session_id = $1",
                    session_id,
                )
            record["message_count"] = None
            self._persist_locked()

    async def apply_meta(self, updates: dict[str, tuple[str, int | None]]) -> None:
        """列表读面批量落盘展示元数据:``(title, message_count)``,count 为 None 保持待重算。

        一次持锁、pg 一条 executemany、JSON 一次全量写——旧档首轮回填不再逐会话
        写盘(此前 N 次全量写是 O(N²))。与其余写路径同纪律:先落库再改内存。
        """
        if not updates:
            return
        async with self._lock:
            rows = [
                (sid, title, count)
                for sid, (title, count) in updates.items()
                if sid in self._sessions
            ]
            if not rows:
                return
            pool = await self._ensure_pool()
            if pool is not None:
                await pool.executemany(
                    "UPDATE ms_sessions SET title = $2, message_count = $3 WHERE session_id = $1",
                    rows,
                )
            for sid, title, count in rows:
                self._sessions[sid]["title"] = title
                self._sessions[sid]["message_count"] = count
            self._persist_locked()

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
