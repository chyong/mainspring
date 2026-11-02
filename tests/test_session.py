"""T1-7:Session / SessionStore / MemoryStore / RunCheckpoint / MemoryCheckpoint。

守护的架构面:会话层是运行循环的「可恢复记忆」,本文件钉住它的四条契约——
① Message.id 是幂等键:同 id 重复 append 保留首次,上层因此可以安全做全量 append
   而不产生重复行或历史空洞(§2.9);id=None 是未定身份的内存态,不参与去重;
② store 是数据所有者:append / load 出入都走隔离副本,调用方的原地修改不得泄漏进库;
③ run 互斥按 session_id 计,跨 Session 实例同样生效;
④ checkpoint 按 run_id 覆盖写、以最新快照为权威;load 返回 None 表示「无可恢复」。

MemoryStore / MemoryCheckpoint 是这套契约的参考实现:行为在所有后端间必须同构
(参数化契约见 test_session_backends.py)。
"""

import pytest
from mainspring.errors import SessionBusy
from mainspring.session import (
    MemoryCheckpoint,
    MemoryStore,
    Session,
    SessionStore,
)
from mainspring.types import Message, RunConfig, RunSnapshot, Usage


def _message(role: str, content: str, *, mid: str | None = None) -> Message:
    return Message(id=mid, role=role, content=content)  # type: ignore[arg-type]


async def test_memory_store_append_load_delete() -> None:
    """内存实现的保底三件套:append 追加、load 按序读取、delete 清空——后端契约的基线形态。"""
    store = MemoryStore()
    await store.append("s1", [_message("user", "hi", mid="m1")])
    history = await store.load("s1")
    assert [message.text_content() for message in history] == ["hi"]
    assert len(store) == 1

    await store.append("s1", [_message("assistant", "hello", mid="m2")])
    assert [message.text_content() for message in await store.load("s1")] == ["hi", "hello"]

    await store.delete("s1")
    assert await store.load("s1") == []
    assert len(store) == 0


async def test_memory_store_dedupes_by_message_id() -> None:
    """Message.id 是幂等键:同 id 重放保留首次写入——「全量 append 不留空洞」的另一半。

    id=None 的消息没有身份可作键,照写不去重(§2.1 / §2.9):去重只对「已定身份」生效。
    """
    store = MemoryStore()
    await store.append("s1", [_message("user", "a", mid="m1")])
    await store.append("s1", [_message("user", "a-again", mid="m1")])
    assert [message.text_content() for message in await store.load("s1")] == ["a"]

    # id=None 的内存态消息照写不去重(§2.1 / §2.9)
    await store.append("s1", [_message("user", "n1"), _message("user", "n2")])
    texts = [message.text_content() for message in await store.load("s1")]
    assert texts == ["a", "n1", "n2"]


async def test_memory_store_returns_isolated_copies() -> None:
    """防共享可变状态:append 后改原件、load 后改副本都不得影响库内数据
    ——store 是所有者,不是引用透传。
    """
    store = MemoryStore()
    original = _message("user", "hi", mid="m1")
    await store.append("s1", [original])

    original.content = "mutated-after-append"
    loaded = await store.load("s1")
    loaded[0].content = "mutated-after-load"

    assert (await store.load("s1"))[0].text_content() == "hi"


async def test_session_carries_history_across_runs() -> None:
    """会话身份 = (session_id, store):同身份的新实例自动携带全部历史,
    append / delete 作用于共享真相,两个实例看到一致视图。
    """
    store = MemoryStore()
    first = Session("s1", store)
    await first.append([_message("user", "first", mid="m1")])

    # 二次 run 用同一 store + session_id:自动携带历史
    second = Session("s1", store)
    history = await second.load()
    assert [message.text_content() for message in history] == ["first"]

    await second.append([_message("assistant", "second", mid="m2")])
    assert [message.text_content() for message in await first.load()] == ["first", "second"]

    await second.delete()
    assert await first.load() == []


def test_session_defaults_to_memory_store() -> None:
    session = Session("s1")
    assert isinstance(session.store, MemoryStore)


def test_session_concurrent_run_raises_busy() -> None:
    """互斥按 session_id 计:同 id 的两个 Session 实例也冲突;不同 session 与
    end_run 后的复用不受影响。
    """
    first = Session("s1")
    second = Session("s1")
    other = Session("s2")
    try:
        first.begin_run()
        assert first.is_active is True
        with pytest.raises(SessionBusy, match="已有活跃 run"):
            second.begin_run()

        other.begin_run()  # 不同 session 不受影响
        other.end_run()

        first.end_run()
        assert first.is_active is False
        second.begin_run()  # 释放后可再次启动
        second.end_run()
    finally:
        first.end_run()
        second.end_run()
        other.end_run()


def test_session_store_protocol_memory_store_shape() -> None:
    """SessionStore 是 runtime_checkable Protocol:后端按结构匹配,无需继承任何基类。"""
    store: SessionStore = MemoryStore()
    assert hasattr(store, "load")
    assert hasattr(store, "append")
    assert hasattr(store, "delete")


async def test_memory_checkpoint_roundtrip_and_isolation() -> None:
    """checkpoint 的最小契约:未存返回 None、往返保真、load 给隔离副本、
    同 run_id 覆盖写以最新为权威。
    """
    checkpoint = MemoryCheckpoint()
    assert await checkpoint.load_run("r1") is None

    snapshot = RunSnapshot(
        agent_name="demo",
        messages=[_message("user", "hi", mid="m1")],
        step_id=2,
        usage=Usage(input_tokens=10, output_tokens=4),
        config=RunConfig(max_turns=3),
        status="pending",
        saved_at=123.0,
    )
    await checkpoint.save_step("r1", snapshot)

    loaded = await checkpoint.load_run("r1")
    assert loaded is not None
    assert loaded.agent_name == "demo"
    assert loaded.step_id == 2
    assert loaded.status == "pending"
    assert loaded.usage.input_tokens == 10

    loaded.messages[0].content = "mutated"
    again = await checkpoint.load_run("r1")
    assert again is not None
    assert again.messages[0].text_content() == "hi"

    # 覆盖写:同一 run_id 以最新快照为权威
    snapshot.step_id = 5
    await checkpoint.save_step("r1", snapshot)
    latest = await checkpoint.load_run("r1")
    assert latest is not None
    assert latest.step_id == 5
