"""mainspring-session-redis:Redis 会话后端 + RunCheckpoint 实现(T4-3)。

与 SQLite 外挂共用同一套接口契约测试(tests/test_session_backends.py),接口不变即可平滑替换
(§2.6 / §2.9):

    RedisSessionStore   SessionStore:load / append / delete,append 按 Message.id 幂等去重
    RedisCheckpoint     RunCheckpoint:load_run / save_step,快照整包存 hash
    open_redis(url)     便捷工厂:一次拿到同源的 store + checkpoint(§2.9 store 同源规则)
    backend_factory      供 core.config 注入的后端工厂(session.backend: redis)

设计要点:

- **幂等 append 用 Lua 脚本原子收口**:一次往返内完成「查 Message.id 是否已存在 + 追加」,
  多 worker 并发写同一 session 时不会出现检查与写入之间的竞态(与 SQLite 唯一索引等价);
  Message.id 为 NULL 时照写不去重(与 MemoryStore 语义一致,§2.9);
- **run 快照存 hash**:payload / status / saved_at 三字段,`save_step` 整包覆盖;
- **条件写 `save_step_if`**:带期望状态的 CAS(比较当前 status 再覆盖),用于 approve / deny
  跨进程竞态收口(T4-3 验收;RunCheckpoint 契约之外的扩展能力,SQLite / Postgres 同样提供);
- **key 结构带 hash tag** `{session_id}` / `{run_id}`:同一会话/运行的多把 key 落同一 slot,
  Redis Cluster 下 Lua 脚本仍然合法;
- **客户端懒连接**:`open_redis` 只构造客户端,首次读写才建连——yaml 装配阶段不依赖 Redis 在线;
- 后端不自带信号处理:停机快照由 Runner.shutdown() 统一驱动(§2.6)。
"""

from __future__ import annotations

import os
from collections.abc import Sequence
from typing import Any

from mainspring.session import SessionStore
from mainspring.types import Message, RunSnapshot
from redis.asyncio import Redis, from_url

__all__ = [
    "DEFAULT_URL",
    "RedisCheckpoint",
    "RedisSessionStore",
    "backend_factory",
    "open_redis",
]

DEFAULT_URL = "redis://:mainspring@127.0.0.1:6379/0"
ENV_URL = "MAINSPRING_SESSION_REDIS_URL"

# 原子幂等追加:ARGV 按 (flag, payload) 成对传入;flag = "0" 表示 Message.id 为 NULL,
# 否则为 "1" + id。SADD 返回值 1 表示首次出现——只有首次出现才 RPUSH。
_APPEND_SCRIPT = """
local list_key = KEYS[1]
local ids_key = KEYS[2]
local count = #ARGV / 2
for i = 1, count do
  local flag = ARGV[2 * i - 1]
  local payload = ARGV[2 * i]
  if flag == '0' then
    redis.call('RPUSH', list_key, payload)
  elseif redis.call('SADD', ids_key, flag) == 1 then
    redis.call('RPUSH', list_key, payload)
  end
end
return 1
"""

# 条件写:当前 status 必须等于期望值才覆盖;run 不存在(HGET 返回 false)同样不覆盖。
_CAS_SCRIPT = """
if redis.call('HGET', KEYS[1], 'status') ~= ARGV[1] then
  return 0
end
redis.call('HSET', KEYS[1], 'status', ARGV[2], 'saved_at', ARGV[3], 'payload', ARGV[4])
return 1
"""


def _text(value: Any) -> str:
    """统一 bytes / str 客户端差异(调用方可能自带 decode_responses=False 的客户端)。"""
    return value.decode("utf-8") if isinstance(value, bytes) else str(value)


def _messages_key(prefix: str, session_id: str) -> str:
    return f"{prefix}:session:{{{session_id}}}:messages"


def _ids_key(prefix: str, session_id: str) -> str:
    return f"{prefix}:session:{{{session_id}}}:ids"


def _run_key(prefix: str, run_id: str) -> str:
    return f"{prefix}:run:{{{run_id}}}"


class RedisSessionStore:
    """SessionStore 的 Redis 实现:append 由 Lua 脚本原子去重。"""

    def __init__(self, client: Redis, *, prefix: str = "mainspring") -> None:
        self._client = client
        self._prefix = prefix

    async def load(self, session_id: str) -> list[Message]:
        payloads = await self._client.lrange(_messages_key(self._prefix, session_id), 0, -1)
        return [Message.model_validate_json(_text(payload)) for payload in payloads]

    async def append(self, session_id: str, messages: Sequence[Message]) -> None:
        if not messages:
            return
        arguments: list[str] = []
        for message in messages:
            flag = "0" if message.id is None else f"1{message.id}"
            arguments.extend((flag, message.model_dump_json()))
        await self._client.eval(
            _APPEND_SCRIPT,
            2,
            _messages_key(self._prefix, session_id),
            _ids_key(self._prefix, session_id),
            *arguments,
        )

    async def delete(self, session_id: str) -> None:
        await self._client.delete(
            _messages_key(self._prefix, session_id),
            _ids_key(self._prefix, session_id),
        )

    async def aclose(self) -> None:
        """关闭共享客户端(store 与 checkpoint 同源时调用任一即可)。"""
        await self._client.aclose()


class RedisCheckpoint:
    """RunCheckpoint 的 Redis 实现:快照整包存 hash,支持带期望状态的条件写。"""

    def __init__(self, client: Redis, *, prefix: str = "mainspring") -> None:
        self._client = client
        self._prefix = prefix

    async def load_run(self, run_id: str) -> RunSnapshot | None:
        data = await self._client.hgetall(_run_key(self._prefix, run_id))
        if not data:
            return None
        # 兼容 decode_responses=False 的外部客户端:hash 键可能是 bytes 而非 str
        payload = _text(data.get("payload", data.get(b"payload", b"")))
        return RunSnapshot.model_validate_json(payload)

    async def save_step(self, run_id: str, step: RunSnapshot) -> None:
        await self._client.hset(
            _run_key(self._prefix, run_id),
            mapping={
                "status": step.status,
                "saved_at": str(step.saved_at),
                "payload": step.model_dump_json(),
            },
        )

    async def save_step_if(self, run_id: str, step: RunSnapshot, *, expected_status: str) -> bool:
        """条件写(CAS):仅当已存的 status 等于 expected_status 时覆盖,返回是否写入。"""
        applied = await self._client.eval(
            _CAS_SCRIPT,
            1,
            _run_key(self._prefix, run_id),
            expected_status,
            step.status,
            str(step.saved_at),
            step.model_dump_json(),
        )
        return bool(applied)

    async def aclose(self) -> None:
        await self._client.aclose()


def open_redis(
    url: str | None = None, *, prefix: str = "mainspring"
) -> tuple[RedisSessionStore, RedisCheckpoint]:
    """同源工厂:store 与 checkpoint 共享一个客户端(§2.9 store 同源规则)。"""
    client = from_url(url or DEFAULT_URL, decode_responses=True)
    return RedisSessionStore(client, prefix=prefix), RedisCheckpoint(client, prefix=prefix)


def backend_factory(config: object) -> SessionStore:
    """供 core.config 注入的后端工厂:读 session.url,缺省取环境变量或 compose 默认地址。"""
    url = getattr(config, "url", None) or os.environ.get(ENV_URL) or DEFAULT_URL
    store, _ = open_redis(url)
    return store
