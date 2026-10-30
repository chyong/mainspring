"""T1-7:Session / SessionStore / MemoryStore / RunCheckpoint / MemoryCheckpoint。"""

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
    store = MemoryStore()
    await store.append("s1", [_message("user", "a", mid="m1")])
    await store.append("s1", [_message("user", "a-again", mid="m1")])
    assert [message.text_content() for message in await store.load("s1")] == ["a"]

    # id=None 的内存态消息照写不去重(§2.1 / §2.9)
    await store.append("s1", [_message("user", "n1"), _message("user", "n2")])
    texts = [message.text_content() for message in await store.load("s1")]
    assert texts == ["a", "n1", "n2"]


async def test_memory_store_returns_isolated_copies() -> None:
    store = MemoryStore()
    original = _message("user", "hi", mid="m1")
    await store.append("s1", [original])

    original.content = "mutated-after-append"
    loaded = await store.load("s1")
    loaded[0].content = "mutated-after-load"

    assert (await store.load("s1"))[0].text_content() == "hi"


async def test_session_carries_history_across_runs() -> None:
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
    store: SessionStore = MemoryStore()
    assert hasattr(store, "load")
    assert hasattr(store, "append")
    assert hasattr(store, "delete")


async def test_memory_checkpoint_roundtrip_and_isolation() -> None:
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
