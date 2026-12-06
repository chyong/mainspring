"""T4-3:会话后端接口契约(SQLite / Redis / Postgres 共用同一套用例)。

本地复现:docker compose up -d redis postgres;redis / postgres 不可用时对应参数跳过,
SQLite 始终可跑。连接串可用 MAINSPRING_TEST_REDIS_URL / MAINSPRING_TEST_POSTGRES_DSN 覆盖。
"""

from __future__ import annotations

import asyncio
import os
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import asyncpg
import pytest
import redis.asyncio as redis_asyncio
from mainspring.config import build_store, load_config
from mainspring.errors import UnsupportedCapability
from mainspring.session import RunCheckpoint, SessionStore
from mainspring.types import Message, PendingCall, RunConfig, RunSnapshot, ToolCall, Usage

# 三后端契约一致性用例:任意外挂缺失即整文件跳过(依赖用 importorskip 表达,
# CI 的 extras-isolation 不再手写 --ignore 名单)
pytest.importorskip("mainspring_session_postgres", reason="缺 mainspring-session-postgres 外挂")
pytest.importorskip("mainspring_session_redis", reason="缺 mainspring-session-redis 外挂")
pytest.importorskip("mainspring_session_sqlite", reason="缺 mainspring-session-sqlite 外挂")
from mainspring_session_postgres import (
    PostgresSessionStore,
    open_postgres,
)
from mainspring_session_postgres import (
    backend_factory as postgres_factory,
)
from mainspring_session_redis import (
    RedisSessionStore,
    open_redis,
)
from mainspring_session_redis import (
    backend_factory as redis_factory,
)
from mainspring_session_sqlite import open_sqlite

REDIS_URL = os.environ.get("MAINSPRING_TEST_REDIS_URL", "redis://:mainspring@127.0.0.1:6379/15")
POSTGRES_DSN = os.environ.get(
    "MAINSPRING_TEST_POSTGRES_DSN",
    "postgresql://mainspring:mainspring@127.0.0.1:5432/mainspring",
)


@dataclass
class Backend:
    """一套同源 store / checkpoint(SQLite 无资源可关,Redis / Postgres 由夹具关闭)。"""

    name: str
    store: SessionStore
    checkpoint: Any

    def session_id(self) -> str:
        return f"{self.name}-{uuid.uuid4().hex}"

    def run_id(self) -> str:
        return f"{self.name}-{uuid.uuid4().hex}"


async def _require_redis() -> None:
    client = redis_asyncio.from_url(REDIS_URL, socket_connect_timeout=1, socket_timeout=1)
    try:
        await client.ping()
    except Exception as exc:  # 服务未起:跳过而非失败,SQLite 契约仍可跑
        pytest.skip(f"Redis 不可用({exc});请先 docker compose up -d redis")
    finally:
        await client.aclose()


async def _require_postgres() -> None:
    try:
        connection = await asyncpg.connect(POSTGRES_DSN, timeout=2)
    except Exception as exc:
        pytest.skip(f"Postgres 不可用({exc});请先 docker compose up -d postgres")
        return
    await connection.close()


@pytest.fixture(params=["sqlite", "redis", "postgres"])
async def backend(request: pytest.FixtureRequest, tmp_path: Path) -> AsyncIterator[Backend]:
    if request.param == "sqlite":
        store, checkpoint = open_sqlite(tmp_path / "session.db")
        yield Backend("sqlite", store, checkpoint)
        return
    if request.param == "redis":
        await _require_redis()
        store, checkpoint = open_redis(REDIS_URL)
        try:
            yield Backend("redis", store, checkpoint)
        finally:
            await store.aclose()
        return
    await _require_postgres()
    store, checkpoint = open_postgres(POSTGRES_DSN)
    try:
        yield Backend("postgres", store, checkpoint)
    finally:
        await store.aclose()


def _snapshot(**overrides: Any) -> RunSnapshot:
    base = RunSnapshot(
        agent_name="demo",
        session_id="s1",
        messages=[Message(id="m1", role="user", content="hi")],
        step_id=3,
        usage=Usage(input_tokens=10, output_tokens=5),
        pending=[PendingCall(call=ToolCall(id="c1", name="add", arguments="{}"), reason="需确认")],
        config=RunConfig(token_budget=100, no_progress_steps=2),
        no_progress=["add", "add"],
        status="pending",
        saved_at=1234.5,
    )
    return base.model_copy(update=overrides)


async def test_append_is_idempotent_by_message_id(backend: Backend) -> None:
    """幂等键契约在三后端一致:同 id 重复 append 是 no-op 而非报错或翻倍
    ——上层靠这一点安全做全量重放,不用维护「写到哪里了」的偏移量。
    """
    session_id = backend.session_id()
    first = Message(id="m1", role="user", content="你好")
    second = Message(id="m2", role="assistant", content="在的")

    await backend.store.append(session_id, [first, second])
    await backend.store.append(session_id, [first, second])  # 重复 append 被幂等键挡掉

    loaded = await backend.store.load(session_id)
    assert [(message.id, message.content) for message in loaded] == [
        ("m1", "你好"),
        ("m2", "在的"),
    ]


async def test_store_keeps_messages_without_id(backend: Backend) -> None:
    """无 id 消息照收:幂等是「有身份才去重」,后端不得拿 None 当键吞掉消息。"""
    session_id = backend.session_id()
    await backend.store.append(session_id, [Message(role="user", content="一次")])
    await backend.store.append(session_id, [Message(role="user", content="一次")])
    assert len(await backend.store.load(session_id)) == 2


async def test_sessions_are_isolated_and_deletable(backend: Backend) -> None:
    """会话隔离与删除:delete 只清目标会话,相邻会话不受牵连;空 append 必须短路。"""
    s1, s2 = backend.session_id(), backend.session_id()
    await backend.store.append(s1, [Message(id="a", role="user", content="A")])
    await backend.store.append(s2, [Message(id="b", role="user", content="B")])

    assert [message.id for message in await backend.store.load(s1)] == ["a"]
    await backend.store.delete(s1)
    assert await backend.store.load(s1) == []
    assert [message.id for message in await backend.store.load(s2)] == ["b"]
    await backend.store.append(s1, [])  # 空列表短路,不改库
    assert await backend.store.load(s1) == []


async def test_checkpoint_roundtrip_keeps_all_eight_fields(backend: Backend) -> None:
    """快照八要素(消息 / step / usage / config / no_progress / pending / 状态 / 时间)
    逐项保真:任何一列被后端悄悄降级(浮点精度、嵌套 config 拍平),
    都会在恢复路径上变成错误行为。
    """
    run_id = backend.run_id()
    snapshot = _snapshot()

    await backend.checkpoint.save_step(run_id, snapshot)
    restored = await backend.checkpoint.load_run(run_id)

    assert restored is not None
    assert restored.schema_version == snapshot.schema_version
    assert restored.agent_name == "demo" and restored.session_id == "s1"
    assert restored.step_id == 3 and restored.status == "pending"
    assert restored.saved_at == 1234.5
    assert restored.usage.input_tokens == 10
    assert restored.config.token_budget == 100
    assert restored.no_progress == ["add", "add"]
    assert restored.pending[0].call.id == "c1"
    assert restored.pending[0].reason == "需确认"
    assert restored.messages[0].content == "hi"


async def test_save_step_overwrites(backend: Backend) -> None:
    """覆盖写语义:同 run_id 以最新快照为权威——checkpoint 是状态不是追加日志。"""
    run_id = backend.run_id()
    await backend.checkpoint.save_step(run_id, _snapshot(status="running", step_id=3, pending=[]))
    await backend.checkpoint.save_step(run_id, _snapshot(status="finished", step_id=9, pending=[]))

    restored = await backend.checkpoint.load_run(run_id)
    assert restored is not None
    assert (restored.status, restored.step_id) == ("finished", 9)


async def test_missing_run_returns_none(backend: Backend) -> None:
    """查无此 run 返回 None 而非抛错:调用方据此区分「不可恢复」与「存储故障」。"""
    assert await backend.checkpoint.load_run(backend.run_id()) is None


async def test_implementations_satisfy_core_protocols(backend: Backend) -> None:
    assert isinstance(backend.store, SessionStore)  # runtime_checkable Protocol
    assert isinstance(backend.checkpoint, RunCheckpoint)


async def test_concurrent_append_same_message_is_idempotent(backend: Backend) -> None:
    """并发下的幂等:两路 gather 写同一批消息,结果仍恰好一份——唯一约束必须扛住并发重放,
    不能只在串行时成立。
    """
    session_id = backend.session_id()
    messages = [Message(id=f"m{index}", role="user", content=str(index)) for index in range(5)]

    await asyncio.gather(
        backend.store.append(session_id, messages),
        backend.store.append(session_id, messages),
    )

    assert [message.id for message in await backend.store.load(session_id)] == [
        "m0",
        "m1",
        "m2",
        "m3",
        "m4",
    ]


async def test_concurrent_save_step_same_run_keeps_snapshot_intact(backend: Backend) -> None:
    """并发覆盖写:快照必须作为原子整体落库——不允许两个 save_step 交织出
    「A 的 status + B 的 messages」的缝合怪;谁后提交谁生效,但不存在中间态。
    """
    run_id = backend.run_id()
    await backend.checkpoint.save_step(run_id, _snapshot(status="running", pending=[]))

    await asyncio.gather(
        backend.checkpoint.save_step(run_id, _snapshot(status="running", step_id=7, pending=[])),
        backend.checkpoint.save_step(run_id, _snapshot(status="finished", step_id=8, pending=[])),
    )

    restored = await backend.checkpoint.load_run(run_id)
    assert restored is not None
    assert restored.step_id in {7, 8}
    assert restored.messages[0].content == "hi"


async def test_conditional_write_has_single_winner(backend: Backend) -> None:
    """approve / deny 跨进程竞态的收口:两个写者同带 expected_status=pending,只一个成功。"""
    run_id = backend.run_id()
    await backend.checkpoint.save_step(run_id, _snapshot(status="pending"))

    approved = _snapshot(status="running", step_id=4, saved_at=1.0, pending=[])
    denied = _snapshot(status="finished", step_id=4, saved_at=2.0, pending=[])

    first, second = await asyncio.gather(
        backend.checkpoint.save_step_if(run_id, approved, expected_status="pending"),
        backend.checkpoint.save_step_if(run_id, denied, expected_status="pending"),
    )

    assert [first, second].count(True) == 1
    restored = await backend.checkpoint.load_run(run_id)
    assert restored is not None
    assert restored.status in {"running", "finished"}
    assert restored.step_id == 4


def test_yaml_assembly_resolves_redis_backend() -> None:
    """yaml session.backend 经工厂表解析;工厂必须显式装配(backends=...),
    防止核心包硬编码依赖可选后端实现。
    """
    config = load_config(
        """
model:
  provider: ollama
  model: qwen3:14b
session:
  backend: redis
  url: redis://localhost:6379/15
"""
    )
    store = build_store(config.session, backends={"redis": redis_factory})
    assert isinstance(store, RedisSessionStore)


def test_yaml_assembly_resolves_postgres_backend() -> None:
    config = load_config(
        """
model:
  provider: ollama
  model: qwen3:14b
session:
  backend: postgres
  url: postgresql://mainspring:mainspring@localhost:5432/mainspring
"""
    )
    store = build_store(config.session, backends={"postgres": postgres_factory})
    assert isinstance(store, PostgresSessionStore)


def test_unknown_backend_without_factory_reports_hint() -> None:
    """配置写了 backend 但工厂未装配:显式报 UnsupportedCapability,绝不静默退回内存——
    「以为在持久化、实际在内存」是会话层最危险的静默降级。
    """
    config = load_config(
        """
model:
  provider: ollama
  model: qwen3:14b
session:
  backend: redis
"""
    )
    with pytest.raises(UnsupportedCapability, match="未装配"):
        build_store(config.session)
