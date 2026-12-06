"""T17:会话标题(首轮用户问题前缀)的纯函数与索引三档验收。

标题是 apps 层索引的展示字段:core 零改动、AG-UI 事件 wire 零改动。
覆盖 derive_title 的空白折叠 / 附件头剥离 / 按字符截断 / 空串降级,
以及 SessionIndex 的 JSON(含 v1 旧档)/ 内存 / pg 三档写一次语义与
「先落库再改内存」的失败不漂移纪律。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from mainspring.types import Message
from mainspring_server.sessions import SessionIndex, derive_title

TITLE = "帮我重构消息模块"


class _FakePool:
    """pg 档最小替身:只记录 execute / 回放 fetch,不连真库(CI 禁网)。"""

    def __init__(self, rows: list[dict[str, Any]] | None = None) -> None:
        self.executed: list[tuple[str, tuple[Any, ...]]] = []
        self.rows = rows or []

    async def execute(self, sql: str, *args: Any) -> str:
        self.executed.append((sql, args))
        return "OK"

    async def executemany(self, sql: str, rows: list[tuple[Any, ...]]) -> str:
        self.executed.append((sql, tuple(rows)))
        return "OK"

    async def fetch(self, sql: str) -> list[dict[str, Any]]:
        self.executed.append((sql, ()))
        return self.rows

    async def fetchval(self, sql: str, *args: Any) -> Any:
        self.executed.append((sql, args))
        return "2"  # 口径标记已存在(ms_meta):v2 计数原样信任,不触发迁移

    async def close(self) -> None:
        return None


class _FailingUpdatePool(_FakePool):
    """UPDATE 失败替身:验证写路径失败时内存不先被改脏。"""

    async def execute(self, sql: str, *args: Any) -> str:
        if sql.startswith("UPDATE"):
            raise RuntimeError("pg down")
        return await super().execute(sql, *args)


def _patch_pool(monkeypatch: pytest.MonkeyPatch, pool: _FakePool) -> None:
    """跳过真实连接池创建(DDL 由真机 pg 冒烟覆盖),只替换写路径依赖。"""

    async def fake_ensure_pool(_self: SessionIndex) -> Any:
        return pool

    monkeypatch.setattr(SessionIndex, "_ensure_pool", fake_ensure_pool)


def test_derive_title_folds_whitespace_and_strips_attachment_header() -> None:
    """首行附件标记是前端拼的协议性前缀,标题应取后面的真实问题。"""
    assert derive_title("  帮我把\n这段\t代码  改好  ") == "帮我把 这段 代码 改好"
    assert (
        derive_title("[附件: uploads/a.png、uploads/b.png]\n看看这个报错\n第二行")
        == "看看这个报错 第二行"
    )


def test_derive_title_truncates_by_unicode_characters() -> None:
    """中文一字算一字:超长截断加省略号,不按字节切、不留半个代理对。"""
    long_text = "把会话列表里显示的会话编号换成第一轮问题的前缀并且再加一点补充说明"
    result = derive_title(long_text)
    assert len(result) == 25  # 24 字 + 省略号
    assert result.endswith("…")
    assert result == long_text[:24] + "…"
    assert derive_title(TITLE) == TITLE  # 短标题原样,不加省略号


def test_derive_title_blank_and_attachment_only() -> None:
    """纯附件消息退回原文(至少有信息),全空白返回空串交给前端降级。"""
    assert derive_title("[附件: uploads/a.png]") == "[附件: uploads/a.png]"
    assert derive_title("   \n\t ") == ""


async def test_index_title_json_roundtrip_and_write_once(tmp_path: Path) -> None:
    """JSON 档:定名落盘、重启可读;已命名 / 空标题 / 未知会话都不写。"""
    path = tmp_path / "sessions.index.json"
    index = SessionIndex(path)
    created = await index.create("sess_a")
    assert created["title"] == ""
    assert await index.set_title("sess_a", "") is False  # 空标题不写
    assert await index.set_title("sess_ghost", "孤魂") is False
    assert await index.set_title("sess_a", TITLE) is True
    assert await index.set_title("sess_a", "第二轮想改名") is False
    assert index.get("sess_a") == {**created, "title": TITLE}

    disk = json.loads(path.read_text(encoding="utf-8"))
    assert disk["version"] == 2  # 新档直接落 v2 口径;v1 旧档由迁移逻辑就地升级
    assert disk["sessions"]["sess_a"]["title"] == TITLE
    assert SessionIndex(path).get("sess_a") is not None
    assert SessionIndex(path).get("sess_a")["title"] == TITLE


async def test_index_title_memory_tier_and_legacy_v1_json(tmp_path: Path) -> None:
    """内存档无落盘动作;v1 旧索引(无 title 字段)读取后按未命名补全。"""
    memory = SessionIndex()
    await memory.create("sess_m")
    assert await memory.set_title("sess_m", TITLE) is True
    assert memory.get("sess_m")["title"] == TITLE

    path = tmp_path / "legacy.index.json"
    path.write_text(
        json.dumps(
            {
                "version": 1,
                "sessions": {"sess_old": {"session_id": "sess_old", "created_at": 1.0}},
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    legacy = SessionIndex(path)
    assert legacy.get("sess_old")["title"] == ""
    assert await legacy.set_title("sess_old", "老会话首问") is True
    assert json.loads(path.read_text(encoding="utf-8"))["sessions"]["sess_old"]["title"] == (
        "老会话首问"
    )


async def test_index_title_pg_branch_updates_once_and_load_restores(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """pg 档:INSERT 走列默认,定名只发一条 UPDATE,load() 恢复 title(NULL 按空串)。"""
    pool = _FakePool(
        [
            {"session_id": "sess_a", "created_at": 1.0, "title": TITLE, "message_count": 3},
            {"session_id": "sess_b", "created_at": 2.0, "title": None, "message_count": None},
        ]
    )
    _patch_pool(monkeypatch, pool)
    index = SessionIndex(dsn="postgresql://fake")
    await index.create("sess_a")
    assert await index.set_title("sess_a", TITLE) is True
    assert await index.set_title("sess_a", "不该覆盖") is False
    updates = [sql for sql, _ in pool.executed if sql.startswith("UPDATE")]
    assert len(updates) == 1
    assert pool.executed[1] == (
        "UPDATE ms_sessions SET title = $2 WHERE session_id = $1",
        ("sess_a", TITLE),
    )

    restored = SessionIndex(dsn="postgresql://fake")
    await restored.load()
    assert restored.get("sess_a")["title"] == TITLE
    assert restored.get("sess_a")["message_count"] == 3
    assert restored.get("sess_b")["title"] == ""
    assert restored.get("sess_b")["message_count"] is None  # 旧表补列后待重算
    assert any(sql.startswith("SELECT session_id, created_at, title") for sql, _ in pool.executed)
    await restored.aclose()


async def test_index_title_pg_failure_does_not_drift_memory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """UPDATE 抛错时内存仍是未命名:读权威与库存不漂移(同 create 的纪律)。"""
    pool = _FailingUpdatePool()
    _patch_pool(monkeypatch, pool)
    index = SessionIndex(dsn="postgresql://fake")
    await index.create("sess_a")
    with pytest.raises(RuntimeError, match="pg down"):
        await index.set_title("sess_a", TITLE)
    assert index.get("sess_a")["title"] == ""


async def test_legacy_index_backfills_title_from_first_user_message(tmp_path: Path) -> None:
    """GET /sessions 对无 title 的老会话按 store 首条 user 消息懒回填并落盘。"""
    from httpx import ASGITransport, AsyncClient
    from mainspring_server import create_app

    pytest.importorskip("mainspring_session_sqlite", reason="缺 mainspring-session-sqlite 外挂")
    from mainspring_session_sqlite import open_sqlite

    store, checkpoint = open_sqlite(tmp_path / "sessions.db")
    await store.append(
        "sess_legacy",
        [Message(role="user", content="老会话首问\n第二行内容", id="m1")],
    )
    from mainspring.runner import Runner

    index_path = tmp_path / "sessions.index.json"
    index_path.write_text(
        json.dumps(
            {
                "version": 1,
                "sessions": {"sess_legacy": {"session_id": "sess_legacy", "created_at": 1.0}},
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    app = create_app(
        runner=Runner(store=store, checkpoint=checkpoint), session_index_path=index_path
    )
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
        listed = await client.get("/sessions")
        assert listed.status_code == 200
        assert listed.json()["sessions"][0]["title"] == "老会话首问 第二行内容"
        # 回填是持久化动作:下次新进程不必再推导
        disk = json.loads(index_path.read_text(encoding="utf-8"))
        assert disk["sessions"]["sess_legacy"]["title"] == "老会话首问 第二行内容"
        again = await client.get("/sessions")
        assert again.json()["sessions"][0]["title"] == "老会话首问 第二行内容"
