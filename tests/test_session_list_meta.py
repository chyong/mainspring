"""T18:会话列表展示元数据(标题 / 消息数)的性能与一致性回归。

旧实现 GET /sessions 对每个会话全量 load store 只为取 len(messages),每次刷新
都重做——复杂度 O(总消息数),会话一多启动就卡;旧档标题回填还逐会话全量写盘。
本卡把元数据收进 apps 层索引,列表只读索引,写路径标脏后单会话重算。

硬验收:元数据已知时列表零 store 读(含进程重启);旧档只回填一次并批量落盘;
派生不出标题的空会话不重复读;POST /runs 终态后计数精确;core / wire 零改动。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from mainspring.agent import Agent
from mainspring.model import TestModel
from mainspring.runner import Runner
from mainspring.session import MemoryStore
from mainspring.types import Message
from mainspring_server import create_app
from mainspring_server.sessions import SessionIndex, visible_message_count


class _SpyStore:
    """SessionStore 替身:记录 load 调用,列表读面是否碰 store 是本卡核心回归点。"""

    def __init__(self) -> None:
        self._inner = MemoryStore()
        self.loads: list[str] = []

    async def load(self, session_id: str) -> list[Message]:
        self.loads.append(session_id)
        return await self._inner.load(session_id)

    async def append(self, session_id: str, messages: list[Message]) -> None:
        await self._inner.append(session_id, messages)

    async def delete(self, session_id: str) -> None:
        await self._inner.delete(session_id)

    async def seed(self, session_id: str, messages: list[Message]) -> None:
        await self._inner.append(session_id, messages)

    async def peek(self, session_id: str) -> list[Message]:
        """绕过 spy 读实况:用于核对列表计数与 store 一致。"""
        return await self._inner.load(session_id)


def _write_index(path: Path, sessions: dict[str, dict[str, Any]], *, version: int = 2) -> None:
    path.write_text(
        json.dumps({"version": version, "sessions": sessions}, ensure_ascii=False),
        encoding="utf-8",
    )


def _app(store: _SpyStore, index_path: Path, *, model: TestModel | None = None) -> Any:
    kwargs: dict[str, Any] = {"runner": Runner(store=store), "session_index_path": index_path}
    if model is not None:
        kwargs["agent"] = Agent(name="list-meta-test", instructions="测试助手", model=model)
    return create_app(**kwargs)


async def test_list_reads_index_only_when_meta_known_and_after_restart(tmp_path: Path) -> None:
    """启动后侧栏列表:元数据已落盘时零 store 读,重建 app(模拟重启)依然零读。"""
    store = _SpyStore()
    index_path = tmp_path / "sessions.index.json"
    _write_index(
        index_path,
        {
            "s1": {"session_id": "s1", "created_at": 1.0, "title": "会话一", "message_count": 7},
            "s2": {"session_id": "s2", "created_at": 2.0, "title": "会话二", "message_count": 0},
        },
    )
    await store.seed("s1", [Message(role="user", content="问题", id=f"m{i}") for i in range(7)])

    app = _app(store, index_path)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
        listed = await client.get("/sessions")
    assert listed.status_code == 200
    assert [item["message_count"] for item in listed.json()["sessions"]] == [7, 0]
    assert [item["title"] for item in listed.json()["sessions"]] == ["会话一", "会话二"]
    assert store.loads == []  # 一次 load 都不该有

    restarted = _app(store, index_path)
    async with AsyncClient(transport=ASGITransport(app=restarted), base_url="http://t") as client:
        again = await client.get("/sessions")
    assert again.json()["sessions"][0]["message_count"] == 7
    assert store.loads == []


async def test_legacy_index_backfills_once_and_batch_persists(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """v2 档缺字段旧记录(无 title / message_count):首次列表每个会话只读一次、
    批量落盘一次;之后再不读 store。真正的 v1 计数迁移由专项用例覆盖。"""
    store = _SpyStore()
    index_path = tmp_path / "sessions.index.json"
    _write_index(
        index_path,
        {
            "old1": {"session_id": "old1", "created_at": 1.0},
            "old2": {"session_id": "old2", "created_at": 2.0},
        },
    )
    await store.seed(
        "old1",
        [
            Message(role="user", content="老会话首问\n第二行", id="a1"),
            Message(role="assistant", content="回答", id="a2"),
        ],
    )
    await store.seed("old2", [Message(role="assistant", content="只有工具输出", id="b1")])

    writes: list[str] = []
    original = SessionIndex._persist_locked

    def _counting(self: SessionIndex) -> None:
        writes.append("write")
        original(self)

    monkeypatch.setattr(SessionIndex, "_persist_locked", _counting)

    app = _app(store, index_path)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
        first = await client.get("/sessions")
        assert sorted(store.loads) == ["old1", "old2"]
        assert len(writes) == 1  # 批量落盘一次,不是逐会话 O(N²) 全量写
        assert [x["message_count"] for x in first.json()["sessions"]] == [2, 1]
        assert [x["title"] for x in first.json()["sessions"]] == ["老会话首问 第二行", ""]

        disk = json.loads(index_path.read_text(encoding="utf-8"))
        assert disk["sessions"]["old1"]["message_count"] == 2
        assert disk["sessions"]["old2"]["message_count"] == 1
        assert disk["version"] == 2  # v2 档落盘保持版本号(v1→v2 迁移见专项用例)

        second = await client.get("/sessions")
        assert len(store.loads) == 2  # 没有新增 load
        assert [x["message_count"] for x in second.json()["sessions"]] == [2, 1]


async def test_blank_title_session_does_not_reload_forever(tmp_path: Path) -> None:
    """派生不出标题的空会话也必须标记「已算过」,否则每次列表都全量重读。"""
    store = _SpyStore()
    index_path = tmp_path / "sessions.index.json"
    _write_index(index_path, {"blank": {"session_id": "blank", "created_at": 1.0}})
    await store.seed("blank", [Message(role="assistant", content="纯工具输出", id="m1")])

    app = _app(store, index_path)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
        for _ in range(3):
            listed = await client.get("/sessions")
            assert listed.json()["sessions"][0]["title"] == ""
            assert listed.json()["sessions"][0]["message_count"] == 1
    assert store.loads == ["blank"]


async def test_run_invalidates_meta_then_list_recomputes_exactly(tmp_path: Path) -> None:
    """POST /runs 标脏;终态后第一次列表重算该会话,计数与 store 实况一致。"""
    store = _SpyStore()
    index_path = tmp_path / "sessions.index.json"
    app = _app(store, index_path, model=TestModel(["回答内容"]))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
        created = await client.post("/sessions", json={"session_id": "s1"})
        assert created.status_code == 201
        assert created.json()["message_count"] == 0  # 新会话已知 0 条

        before = await client.get("/sessions")
        assert before.json()["sessions"][0]["message_count"] == 0
        assert store.loads == []  # 新建即已知,不必读 store

        run = await client.post("/runs", json={"message": "第一轮问题", "session_id": "s1"})
        assert run.status_code == 202
        channel = app.state.ms.registry.get(run.json()["run_id"])
        await channel.task  # 等终态落库

        loads_before_list = len(store.loads)
        after = await client.get("/sessions")
        item = after.json()["sessions"][0]
        assert item["title"] == "第一轮问题"
        assert item["message_count"] == visible_message_count(await store.peek("s1"))
        assert item["message_count"] == 2  # 可见气泡口径:user + assistant 各 1
        assert len(store.loads) - loads_before_list == 1  # 只重算这一个会话

        settled = await client.get("/sessions")
        assert settled.json()["sessions"][0]["message_count"] == item["message_count"]
        assert len(store.loads) - loads_before_list == 1  # 定稿后不再读


async def test_index_meta_invalidate_and_batch_apply_json(tmp_path: Path) -> None:
    """索引原语:新会话 0 条、失效置 None、批量回填、未知 id no-op。"""
    index = SessionIndex(tmp_path / "sessions.index.json")
    created = await index.create("s1")
    assert created["message_count"] == 0
    await index.create("s2")

    await index.invalidate_meta("s1")
    assert index.get("s1")["message_count"] is None
    await index.invalidate_meta("ghost")  # 未知会话 no-op,不炸

    await index.apply_meta({"s1": ("标题一", 5), "s2": ("标题二", None), "ghost": ("x", 1)})
    assert index.get("s1")["title"] == "标题一"
    assert index.get("s1")["message_count"] == 5
    assert index.get("s2")["title"] == "标题二"
    assert index.get("s2")["message_count"] is None  # None = 保持待重算

    disk = json.loads((tmp_path / "sessions.index.json").read_text(encoding="utf-8"))
    assert disk["sessions"]["s1"]["message_count"] == 5
    assert "ghost" not in disk["sessions"]
    assert SessionIndex(tmp_path / "sessions.index.json").get("s1")["message_count"] == 5


async def test_index_meta_pg_branch_uses_one_batch_update(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """pg 档:失效一条 UPDATE,批量回填一条 executemany,不逐会话往返。"""
    executed: list[tuple[str, Any]] = []

    class _Pool:
        async def execute(self, sql: str, *args: Any) -> str:
            executed.append((sql, args))
            return "OK"

        async def executemany(self, sql: str, rows: list[tuple[Any, ...]]) -> str:
            executed.append((sql, tuple(rows)))
            return "OK"

        async def fetch(self, sql: str) -> list[dict[str, Any]]:
            return []

        async def close(self) -> None:
            return None

    pool = _Pool()

    async def _fake_ensure(_self: SessionIndex) -> Any:
        return pool

    monkeypatch.setattr(SessionIndex, "_ensure_pool", _fake_ensure)
    index = SessionIndex(dsn="postgresql://fake")
    await index.create("s1")
    await index.invalidate_meta("s1")
    await index.apply_meta({"s1": ("标题", 3)})

    invalidation = [e for e in executed if e[0].startswith("UPDATE ms_sessions SET message_count")]
    batch = [e for e in executed if e[0].startswith("UPDATE ms_sessions SET title")]
    assert len(invalidation) == 1
    assert len(batch) == 1
    assert batch[0][1] == (("s1", "标题", 3),)
    assert index.get("s1")["message_count"] == 3


def test_visible_message_count_only_counts_bubbles() -> None:
    """口径单元:只有 user 与有正文的 assistant 计数;工具载体与 tool 结果不计。"""
    messages = [
        Message(role="user", content="问题", id="m1"),
        Message(role="assistant", content="", id="m2"),  # 工具调用载体,无正文
        Message(role="tool", content="工具输出", id="m3"),
        Message(role="assistant", content="", id="m4"),  # 又一次工具调用
        Message(role="tool", content="工具输出2", id="m5"),
        Message(role="assistant", content="最终回答", id="m6"),
    ]
    # 旧口径(全量 len)会显示 6 条,用户视角只有 2 个气泡
    assert visible_message_count(messages) == 2
    assert visible_message_count([]) == 0
    # 工具调用前的说明文字也是可见气泡,照数
    assert visible_message_count([Message(role="assistant", content="我先查一下", id="m7")]) == 1


async def test_v1_index_migrates_counts_once(tmp_path: Path) -> None:
    """JSON v1 旧档(全量 len 口径,虚高):载入即标脏并就地升级成 v2,不拒启动。"""
    store = _SpyStore()
    index_path = tmp_path / "sessions.index.json"
    _write_index(
        index_path,
        {
            "old1": {
                "session_id": "old1",
                "created_at": 1.0,
                "title": "旧会话",
                "message_count": 6,  # v1 旧口径的全量 len
            }
        },
        version=1,
    )
    await store.seed(
        "old1",
        [
            Message(role="user", content="问题", id="a1"),
            Message(role="assistant", content="", id="a2"),
            Message(role="tool", content="工具输出", id="a3"),
            Message(role="assistant", content="回答", id="a4"),
        ],
    )

    index = SessionIndex(index_path)  # v1 不再启动失败
    assert index.get("old1")["message_count"] is None  # 旧值作废,待重算
    disk = json.loads(index_path.read_text(encoding="utf-8"))
    assert disk["version"] == 2  # 就地升级

    app = _app(store, index_path)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
        listed = await client.get("/sessions")
    item = listed.json()["sessions"][0]
    assert item["message_count"] == 2  # 新口径:user + 有正文的 assistant
    assert item["title"] == "旧会话"  # 已有标题不重算

    # 二次载入:已是 v2,不再标脏(迁移只发生一次)
    again = SessionIndex(index_path)
    assert again.get("old1")["message_count"] == 2


async def test_pg_legacy_store_migrates_once_via_marker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """pg 旧库(ms_meta 无标记):load 全量标脏 + 写标记;有标记则不动计数。"""
    executed: list[tuple[str, Any]] = []
    stored_rows = [
        {
            "session_id": "s1",
            "created_at": 1.0,
            "title": "旧会话",
            "message_count": 6,  # v1 口径的虚高值
        }
    ]

    class _Pool:
        async def execute(self, sql: str, *args: Any) -> str:
            executed.append((sql, args))
            return "OK"

        async def executemany(self, sql: str, rows: list[tuple[Any, ...]]) -> str:
            executed.append((sql, tuple(rows)))
            return "OK"

        async def fetch(self, sql: str) -> list[dict[str, Any]]:
            return [dict(r) for r in stored_rows]

        async def fetchval(self, sql: str, *args: Any) -> Any:
            executed.append((sql, args))
            return None if "ms_meta" in sql else 1  # 标记查询:首次无标记

        async def close(self) -> None:
            return None

    async def _fake_ensure(_self: SessionIndex) -> Any:
        return _Pool()

    monkeypatch.setattr(SessionIndex, "_ensure_pool", _fake_ensure)
    index = SessionIndex(dsn="postgresql://fake")
    await index.load()
    assert index.get("s1")["message_count"] is None  # 旧值标脏
    marker_writes = [
        e for e in executed if "INSERT INTO ms_meta" in e[0] and e[1][0] == "sessions_meta_version"
    ]
    assert len(marker_writes) == 1

    # 有标记的库:计数原样保留,不标脏
    executed.clear()

    class _PoolV2(_Pool):
        async def fetchval(self, sql: str, *args: Any) -> Any:
            executed.append((sql, args))
            return "2" if "ms_meta" in sql else 1

    async def _fake_ensure_v2(_self: SessionIndex) -> Any:
        return _PoolV2()

    monkeypatch.setattr(SessionIndex, "_ensure_pool", _fake_ensure_v2)
    index2 = SessionIndex(dsn="postgresql://fake")
    await index2.load()
    assert index2.get("s1")["message_count"] == 6  # v2 口径的值原样信任
    assert not [e for e in executed if "INSERT INTO ms_meta" in e[0]]
