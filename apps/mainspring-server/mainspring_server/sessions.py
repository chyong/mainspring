"""会话索引与 REST 端点支撑(T11-4)。

SessionIndex 是 **apps 层的持久化索引**:core 的 SessionStore 协议只有
load / append / delete,没有 list 能力——往 core 加方法会破 M-1 红线,而索引
(id + 创建时间 + 后端名)本来就是应用层数据,自持久化为 JSON 文件。会话内容
(历史消息 / 快照)仍在 core store 与 checkpoint 里,后端可经 yaml 切换,
索引只登记「server 曾创建过哪些会话」。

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

__all__ = ["SessionIndex"]

INDEX_VERSION = 1


class SessionIndex:
    """持久化会话索引:server 创建过的会话登记表(JSON 文件,单机底线)。"""

    def __init__(self, path: Path | None = None) -> None:
        self._path = path
        self._lock = asyncio.Lock()
        self._sessions: dict[str, dict[str, Any]] = {}
        if path is not None and path.exists():
            data = json.loads(path.read_text(encoding="utf-8"))
            if data.get("version") != INDEX_VERSION:
                raise ValueError(f"会话索引版本不兼容:{path} (version={data.get('version')})")
            self._sessions = dict(data.get("sessions", {}))

    def _persist_locked(self) -> None:
        """调用方须持有 _lock;缺 path(纯内存档,测试用)时跳过落盘。"""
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
            if record is None:
                record = {"session_id": sid, "created_at": time.time()}
                self._sessions[sid] = record
                self._persist_locked()
            return dict(record)

    async def delete(self, session_id: str) -> bool:
        """移除登记;返回是否确有此会话(内容删除由 store 层完成)。"""
        async with self._lock:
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
