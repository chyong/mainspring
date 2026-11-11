"""T15-②a 状态持久化验收:会话索引跨进程重启不丢。

默认装配(``--session-index`` 默认 ``.mainspring/sessions.json``)下,侧栏
会话登记表落 JSON;server 重启(= 新建 app 指向同一文件)后列表照常恢复,
历史消息仍由 core store 读回。会话内容与登记分离:内容在 store,登记在
apps 层索引——本文件同时锁这条边界(重启后 store 为空,列表仍在,消息数为 0)。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from httpx import ASGITransport, AsyncClient
from mainspring.agent import Agent
from mainspring.model import TestModel
from mainspring.runner import Runner
from mainspring_server import create_app
from mainspring_server.__main__ import DEFAULT_SESSION_INDEX


def _make_app(index_path: Path | None) -> Any:
    """最小对话装配:默认 dev 装配的会话登记行为与工具无关,纯对话即可。"""
    agent = Agent(
        name="persistence-test",
        instructions="测试助手",
        model=TestModel(["回答"]),
    )
    return create_app(runner=Runner(), agent=agent, session_index_path=index_path)


async def test_default_session_index_constant_is_persistent_path() -> None:
    """默认装配口径:索引默认指向 .mainspring/sessions.json(非 None = 落盘)。"""
    assert Path(".mainspring") / "sessions.json" == DEFAULT_SESSION_INDEX


async def test_session_index_survives_restart(tmp_path: Path) -> None:
    """重启等价模拟:app1 登记两个会话 → 释放 → app2 同路径恢复列表。"""
    index_path = tmp_path / ".mainspring" / "sessions.json"
    app1 = _make_app(index_path)
    async with AsyncClient(transport=ASGITransport(app=app1), base_url="http://t") as client:
        first = await client.post("/sessions", json={"session_id": "sess_a"})
        assert first.status_code == 201
        await client.post("/sessions", json={"session_id": "sess_b"})
        listed = await client.get("/sessions")
        assert listed.json()["count"] == 2
    # app1 释放(进程退出),文件必须已在磁盘上
    assert index_path.exists()

    # 「重启」:同一路径新建 server
    app2 = _make_app(index_path)
    async with AsyncClient(transport=ASGITransport(app=app2), base_url="http://t") as client2:
        after = await client2.get("/sessions")
        assert after.status_code == 200
        sessions = after.json()["sessions"]
        assert [s["session_id"] for s in sessions] == ["sess_a", "sess_b"]  # 创建序保留
        # 登记与内容分离:app2 的 store 是全新内存后端,历史为空但登记仍在
        assert all(s["message_count"] == 0 for s in sessions)
        # 恢复后的会话可直接续用:再次登记幂等,创建时间不重置
        again = await client2.post("/sessions", json={"session_id": "sess_a"})
        assert again.status_code == 201
        assert again.json()["created_at"] == sessions[0]["created_at"]


async def test_memory_sessions_opt_out_keeps_in_memory(tmp_path: Path) -> None:
    """--memory-sessions 语义 = session_index_path=None:不落盘。"""
    app = _make_app(None)
    assert app.state.ms.session_index._path is None
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
        await client.post("/sessions", json={"session_id": "sess_x"})
        assert (await client.get("/sessions")).json()["count"] == 1
    # 无文件产生
    assert not (tmp_path / ".mainspring").exists()
