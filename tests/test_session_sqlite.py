"""T2-6:SQLite 会话后端 + RunCheckpoint 落库(extras 外挂)。

覆盖:消息 append 幂等(Message.id 去重)/ id=NULL 不去重 / load 顺序 / delete;
快照八要素 + schema_version + agent_name 完整 roundtrip、pending 的 reason 跨实例可读;
同一文件两个实例互相可见(等价于「进程重启」);save_step 覆盖写;
接口只依赖 core 的两个 Protocol(Redis / Postgres 可平滑替换);
yaml 装配路径:session.backend=sqlite 经注入的后端工厂解析。
"""

from __future__ import annotations

from pathlib import Path

import pytest
from mainspring.config import build_runner, build_store, load_config
from mainspring.session import RunCheckpoint, SessionStore
from mainspring.types import (
    Message,
    PendingCall,
    RunConfig,
    RunSnapshot,
    ToolCall,
    Usage,
)
from mainspring_session_sqlite import (
    SQLiteCheckpoint,
    SQLiteSessionStore,
    backend_factory,
    open_sqlite,
)


def _db(tmp_path: Path) -> Path:
    return tmp_path / "nested" / "session.db"


async def test_store_append_is_idempotent_by_message_id(tmp_path: Path) -> None:
    store = SQLiteSessionStore(_db(tmp_path))
    first = Message(id="m1", role="user", content="你好")
    second = Message(id="m2", role="assistant", content="在的")

    await store.append("s1", [first, second])
    await store.append("s1", [first, second])  # 重复 append 被唯一索引挡掉

    loaded = await store.load("s1")
    assert [(message.id, message.content) for message in loaded] == [("m1", "你好"), ("m2", "在的")]


async def test_store_keeps_messages_without_id(tmp_path: Path) -> None:
    store = SQLiteSessionStore(_db(tmp_path))
    await store.append("s1", [Message(role="user", content="一次")])
    await store.append("s1", [Message(role="user", content="一次")])  # id=None 照写不去重

    assert len(await store.load("s1")) == 2


async def test_store_loads_only_its_own_session_and_can_delete(tmp_path: Path) -> None:
    store = SQLiteSessionStore(_db(tmp_path))
    await store.append("s1", [Message(id="a", role="user", content="A")])
    await store.append("s2", [Message(id="b", role="user", content="B")])

    assert [message.id for message in await store.load("s1")] == ["a"]
    await store.delete("s1")
    assert await store.load("s1") == []
    assert [message.id for message in await store.load("s2")] == ["b"]
    await store.append("s1", [])  # 空列表短路,不改库
    assert await store.load("s1") == []


async def test_checkpoint_roundtrip_keeps_all_eight_fields(tmp_path: Path) -> None:
    path = _db(tmp_path)
    checkpoint = SQLiteCheckpoint(path)
    snapshot = RunSnapshot(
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

    await checkpoint.save_step("run-1", snapshot)
    # 另一个实例读同一文件 = 「进程重启」
    restored = await SQLiteCheckpoint(path).load_run("run-1")

    assert restored is not None
    assert restored.schema_version == snapshot.schema_version
    assert restored.agent_name == "demo" and restored.session_id == "s1"
    assert restored.step_id == 3 and restored.status == "pending"
    assert restored.saved_at == 1234.5
    assert restored.usage.input_tokens == 10
    assert restored.config.token_budget == 100
    assert restored.no_progress == ["add", "add"]
    assert restored.pending[0].call.id == "c1"
    assert restored.pending[0].reason == "需确认"  # 挂起理由跨进程仍可读
    assert restored.messages[0].content == "hi"


async def test_checkpoint_save_step_overwrites(tmp_path: Path) -> None:
    path = _db(tmp_path)
    checkpoint = SQLiteCheckpoint(path)
    base = RunSnapshot(agent_name="demo", messages=[], step_id=1, config=RunConfig())
    await checkpoint.save_step("run-1", base.model_copy(update={"status": "running", "step_id": 3}))
    await checkpoint.save_step(
        "run-1", base.model_copy(update={"status": "finished", "step_id": 9})
    )

    restored = await checkpoint.load_run("run-1")
    assert restored is not None
    assert (restored.status, restored.step_id) == ("finished", 9)


async def test_missing_run_returns_none(tmp_path: Path) -> None:
    assert await SQLiteCheckpoint(_db(tmp_path)).load_run("nope") is None


def test_implementations_satisfy_core_protocols(tmp_path: Path) -> None:
    store, checkpoint = open_sqlite(_db(tmp_path))
    assert isinstance(store, SessionStore)  # runtime_checkable Protocol
    assert isinstance(checkpoint, RunCheckpoint)
    assert isinstance(backend_factory(type("Cfg", (), {"path": None})()), SQLiteSessionStore)


def test_yaml_assembly_resolves_sqlite_backend(tmp_path: Path) -> None:
    config = load_config(
        f"""
model:
  provider: ollama
  model: qwen3:14b
session:
  backend: sqlite
  path: {(_db(tmp_path)).as_posix()}
"""
    )
    store = build_store(config.session, backends={"sqlite": backend_factory})
    assert isinstance(store, SQLiteSessionStore)
    # build_runner 走同一条装配路径(checkpoint 由调用方注入,与 store 同源)
    _, checkpoint = open_sqlite(config.session.path)
    runner = build_runner(config, backends={"sqlite": backend_factory}, checkpoint=checkpoint)
    assert isinstance(runner.checkpoint, SQLiteCheckpoint)


def test_unknown_backend_without_factory_reports_hint() -> None:
    config = load_config(
        """
model:
  provider: ollama
  model: qwen3:14b
session:
  backend: redis
"""
    )
    with pytest.raises(Exception, match="未装配"):
        build_store(config.session)
