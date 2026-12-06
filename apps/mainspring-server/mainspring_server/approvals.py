"""会话审批记录日志(T19):把审批挂起 / 裁决投影成可持久化的会话视图。

**为什么需要它**(复现结论):内核 checkpoint 已经持久化了「仍待裁决」的
RunSnapshot(含完整 PendingCall),但它是按 run_id 索引的执行权威,apps 层没有
「这个会话曾经发生过哪些审批」的读面;AG-UI 的 approval_pending / approval_resolved
是 CUSTOM 事件,只存在于进程内的 RunChannel.buffer。结果 GET /sessions/{id}/history
只投影 store 消息,前端恢复会话时拿不到任何审批卡——切走再回来、刷新页面、
server 重启都看不到,自然也无法在恢复态点「批准」。

**口径**:本日志是**展示投影**,不是裁决权威。裁决仍全权归内核 checkpoint
(GET /runs/{id}/pending 与 approve/deny),日志只记录「曾经挂起过 / 后来怎么裁决的」
并给前端提供 run_id,让恢复态的卡片能重新指向正确的 run。因此这里刻意不存
工具名 / 参数 / diff 预览:仍 pending 的详情由前端照旧拉 GET /runs/{id}/pending,
已裁决的卡片只需要 reason + 状态。

持久化档位与 SessionIndex 对齐(T15-⑭b):
- dsn 给定 → ``ms_approvals`` 表(与 ms_sessions 同库);
- 否则 path 给定 → 独立 JSON 文件(与会话索引同目录,不混进 sessions dict);
- 两者都无 → 纯内存(--memory-sessions / 测试档)。

写路径纪律同 SessionIndex:**先落持久层,成功后再改内存**;读权威是内存 dict。
``_ensure_pool`` 要求调用方已持有 ``_lock``(asyncio.Lock 不可重入)。
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from pathlib import Path
from typing import Any

from mainspring.logconf import run_prefix

__all__ = ["APPROVALS_INDEX", "APPROVALS_SCHEMA", "ApprovalLog"]

_logger = logging.getLogger("mainspring.server.approvals")

APPROVALS_VERSION = 1

# apps 层私有表:与 ms_sessions / ms_messages / ms_runs 同库。
# status: pending / resolved / expired;decision: approve / deny / NULL(未裁决)。
APPROVALS_SCHEMA = """
CREATE TABLE IF NOT EXISTS ms_approvals (
    call_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    run_id TEXT NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL,
    decision TEXT,
    created_at DOUBLE PRECISION NOT NULL,
    resolved_at DOUBLE PRECISION
);
"""
# 单条执行(与 SESSIONS_UPGRADES 同纪律:不依赖驱动的多语句 simple-query 行为)。
APPROVALS_INDEX = (
    "CREATE INDEX IF NOT EXISTS ms_approvals_session_idx ON ms_approvals (session_id, created_at)"
)


class ApprovalLog:
    """会话审批记录:pg 表 / JSON 文件 / 纯内存三档,内存 dict 为读权威。"""

    def __init__(self, path: Path | None = None, *, dsn: str | None = None) -> None:
        # pg 档忽略 JSON 路径:一个后端只有一份权威,避免双层漂移
        self._path = None if dsn is not None else path
        self._dsn = dsn
        self._pool: Any = None
        self._lock = asyncio.Lock()
        self._records: dict[str, dict[str, Any]] = {}
        if self._path is not None and self._path.exists():
            data = json.loads(self._path.read_text(encoding="utf-8"))
            if data.get("version") != APPROVALS_VERSION:
                raise ValueError(f"审批日志版本不兼容:{self._path} (version={data.get('version')})")
            self._records = {record["call_id"]: dict(record) for record in data.get("records", [])}

    async def load(self) -> None:
        """pg 模式启动恢复:全量拉记录进内存(JSON / 内存档 no-op)。"""
        if self._dsn is None:
            return
        async with self._lock:
            pool = await self._ensure_pool()
            rows = await pool.fetch(
                "SELECT call_id, session_id, run_id, reason, status, decision, "
                "created_at, resolved_at FROM ms_approvals"
            )
            self._records = {row["call_id"]: dict(row) for row in rows}

    async def _ensure_pool(self) -> Any:
        """pg 模式懒建池 + 建表;**调用方必须已持有 _lock**。"""
        if self._dsn is None:
            return None
        if self._pool is None:
            import asyncpg

            # 同 sessions.SessionIndex:建池给 10s 上限,连不上就硬失败而不是等满
            pool = await asyncpg.create_pool(self._dsn, min_size=1, max_size=2, timeout=10.0)
            async with pool.acquire() as connection:
                await connection.execute(APPROVALS_SCHEMA)
                await connection.execute(APPROVALS_INDEX)
            self._pool = pool
        return self._pool

    async def aclose(self) -> None:
        """收口 pg 连接池;server 进程退出统一调用。"""
        if self._pool is not None:
            await self._pool.close()
            self._pool = None

    def _persist_locked(self) -> None:
        """JSON 档落盘(调用方须持有 _lock);pg / 内存档 no-op。"""
        if self._path is None:
            return
        self._path.parent.mkdir(parents=True, exist_ok=True)
        records = sorted(self._records.values(), key=lambda record: record["created_at"])
        self._path.write_text(
            json.dumps({"version": APPROVALS_VERSION, "records": records}, ensure_ascii=False),
            encoding="utf-8",
        )

    async def record_pending(self, session_id: str, run_id: str, call_id: str, reason: str) -> bool:
        """审批挂起登记(按 call_id 幂等);返回是否确实新增。"""
        async with self._lock:
            if call_id in self._records:
                return False
            record: dict[str, Any] = {
                "call_id": call_id,
                "session_id": session_id,
                "run_id": run_id,
                "reason": reason,
                "status": "pending",
                "decision": None,
                "created_at": time.time(),
                "resolved_at": None,
            }
            pool = await self._ensure_pool()
            if pool is not None:
                await pool.execute(
                    "INSERT INTO ms_approvals (call_id, session_id, run_id, reason, status, "
                    "decision, created_at, resolved_at) VALUES ($1, $2, $3, $4, $5, $6, $7, $8) "
                    "ON CONFLICT (call_id) DO NOTHING",
                    call_id,
                    session_id,
                    run_id,
                    reason,
                    "pending",
                    None,
                    record["created_at"],
                    None,
                )
            self._records[call_id] = record
            self._persist_locked()
            return True

    async def record_resolved(self, run_id: str, call_id: str, decision: str, reason: str) -> bool:
        """裁决登记:按 (run_id, call_id) 收口,返回是否确实更新。

        找不到挂起记录时不凭空造记录——事件早于日志(不应发生:emit 先落盘后 publish)
        或日志已被删除都走这条保守分支,展示面宁可少一张卡也不伪造审批历史。
        ``reason == "ttl_expired"`` 是内核惰性过期的标记,投影成 expired 而非普通 deny。
        """
        async with self._lock:
            record = self._records.get(call_id)
            if record is None or record["run_id"] != run_id or record["status"] != "pending":
                # T21:这条 return 是「审批卡片不更新」的唯一解释点,以前完全静默。
                _logger.warning(
                    "%s 审批裁决未登记(无匹配挂起记录) call_id=%s decision=%s",
                    run_prefix(run_id),
                    call_id,
                    decision,
                )
                return False
            status = "expired" if reason == "ttl_expired" else "resolved"
            resolved_at = time.time()
            pool = await self._ensure_pool()
            if pool is not None:
                await pool.execute(
                    "UPDATE ms_approvals SET status = $2, decision = $3, resolved_at = $4 "
                    "WHERE call_id = $1",
                    call_id,
                    status,
                    decision,
                    resolved_at,
                )
            record.update(status=status, decision=decision, resolved_at=resolved_at)
            self._persist_locked()
            return True

    def list_for_session(self, session_id: str) -> list[dict[str, Any]]:
        """会话的审批记录(挂起序);返回副本,调用方改它不污染内存权威。"""
        records = (
            record for record in self._records.values() if record["session_id"] == session_id
        )
        return [dict(record) for record in sorted(records, key=lambda item: item["created_at"])]

    async def delete_session(self, session_id: str) -> None:
        """会话删除时一并清掉展示记录(store / checkpoint 由各自层清理)。"""
        async with self._lock:
            doomed = [cid for cid, r in self._records.items() if r["session_id"] == session_id]
            if not doomed:
                return
            pool = await self._ensure_pool()
            if pool is not None:
                await pool.execute("DELETE FROM ms_approvals WHERE session_id = $1", session_id)
            for cid in doomed:
                del self._records[cid]
            self._persist_locked()
