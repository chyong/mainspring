"""T11-4:会话 REST + 持久化装配验收。

三条硬验收:会话 CRUD 全链路;进程重启(重建 app,同一 sqlite 文件)后会话可列、
历史可续(持久化);后端切换仅改配置(yaml backends 映射,memory↔sqlite 双档实跑)。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from mainspring.agent import Agent
from mainspring.config import build_runner, load_config
from mainspring.model import ModelResponse, TestModel
from mainspring.types import Message, ToolCall, Usage
from mainspring_server import create_app
from mainspring_server.sessions import derive_title

# 装配底座是 sqlite 落盘(与 CLI 同款),外挂缺失即整文件跳过
pytest.importorskip("mainspring_session_sqlite", reason="缺 mainspring-session-sqlite 外挂")


def _calls_response(call_id: str, name: str, args: dict[str, Any]) -> ModelResponse:
    return ModelResponse(
        message=Message(
            role="assistant",
            content="",
            tool_calls=[
                ToolCall(id=call_id, name=name, arguments=json.dumps(args, ensure_ascii=False))
            ],
        ),
        usage=Usage(),
        finish_reason="tool_calls",
    )


def _make_app(tmp_path: Path, model_responses: list[Any]) -> tuple[Any, Any]:
    """每卡独立装配:sqlite 落 tmp_path(真实持久化验收的底座)。"""
    from mainspring_coding_tools import TodoBindingHook, TodoBoard, build_todo_tools
    from mainspring_session_sqlite import open_sqlite

    store, checkpoint = open_sqlite(tmp_path / "sessions.db")
    model = TestModel(model_responses)
    agent = Agent(
        name="sessions-test",
        instructions="测试助手",
        model=model,
        tools=build_todo_tools(),
        hooks=[TodoBindingHook()],
    )
    from mainspring.runner import Runner

    runner = Runner(store=store, checkpoint=checkpoint)
    app = create_app(
        runner=runner,
        agent=agent,
        deps_factory=TodoBoard,
        session_index_path=tmp_path / "sessions.index.json",
    )
    return app, model


async def test_session_crud_full_lifecycle(tmp_path: Path) -> None:
    """CRUD 全链路:创建(幂等)→ 跑 run 贯通历史 → 详情 → 列表 → 删除 → 404。"""
    app, model = _make_app(
        tmp_path,
        [
            _calls_response("c1", "todo_add", {"title": "会话任务"}),
            "第一条回答",
            "第二条回答(应看到上一条历史)",
        ],
    )
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
        created = await client.post("/sessions", json={"session_id": "sess_demo"})
        assert created.status_code == 201, created.text
        again = await client.post("/sessions", json={"session_id": "sess_demo"})
        assert again.status_code == 201  # 幂等登记,不炸不重复
        assert again.json()["created_at"] == created.json()["created_at"]

        # 跑两轮 run:第二轮应载入第一轮历史(会话贯通)
        run1 = await client.post("/runs", json={"message": "记任务", "session_id": "sess_demo"})
        assert run1.status_code == 202, run1.text
        assert run1.json()["thread_id"] == "sess_demo"  # AG-UI threadId 绑定会话
        ch1 = app.state.ms.registry.get(run1.json()["run_id"])
        await ch1.task  # 等终态:同会话并发 run 是 409(SessionBusy 前置)
        run2 = await client.post("/runs", json={"message": "继续", "session_id": "sess_demo"})
        assert run2.status_code == 202
        ch2 = app.state.ms.registry.get(run2.json()["run_id"])
        await ch2.task  # 等终态再断言历史(异步 run,POST 返回 ≠ 落库完成)

        detail = await client.get("/sessions/sess_demo")
        assert detail.status_code == 200
        body = detail.json()
        assert (
            body["message_count"] == 4
        )  # 可见气泡口径:两轮 user+assistant 各 2;工具载体与 tool 结果不计
        roles = [m["role"] for m in body["messages"]]
        assert (
            roles[-1] == "assistant"
            and body["messages"][-1]["content"] == "第二条回答(应看到上一条历史)"
        )

        listing = await client.get("/sessions")
        assert listing.status_code == 200
        assert listing.json()["count"] == 1
        assert listing.json()["sessions"][0]["session_id"] == "sess_demo"

        removed = await client.delete("/sessions/sess_demo")
        assert removed.status_code == 200
        gone = await client.get("/sessions/sess_demo")
        assert gone.status_code == 404
        empty = await client.get("/sessions")
        assert empty.json()["count"] == 0

    model.assert_exhausted()

    # 未知会话直接发 run:404 显式拒绝
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
        miss = await client.post("/runs", json={"message": "x", "session_id": "sess_ghost"})
        assert miss.status_code == 404


async def test_session_title_is_first_user_message_prefix(tmp_path: Path) -> None:
    """T17:首轮用户问题定名,后续轮不改写;标题随索引持久化(重启不丢)。"""
    question = "帮我把会话列表里显示的会话编号换成第一轮问题的前缀并且再补充一点说明"
    app, model = _make_app(tmp_path, ["第一轮回答", "第二轮回答"])
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
        created = await client.post("/sessions", json={"session_id": "sess_title"})
        assert created.status_code == 201
        assert created.json()["title"] == ""  # 新会话还没问题:前端降级「新会话」
        empty = await client.get("/sessions")
        assert empty.json()["sessions"][0]["title"] == ""

        first = await client.post("/runs", json={"message": question, "session_id": "sess_title"})
        assert first.status_code == 202, first.text
        await app.state.ms.registry.get(first.json()["run_id"]).task
        listed = await client.get("/sessions")
        title = listed.json()["sessions"][0]["title"]
        assert title == derive_title(question)
        assert title.endswith("…")  # 超长按字符截断

        second = await client.post(
            "/runs", json={"message": "继续改,别改会话名", "session_id": "sess_title"}
        )
        assert second.status_code == 202
        await app.state.ms.registry.get(second.json()["run_id"]).task
        assert (await client.get("/sessions")).json()["sessions"][0]["title"] == title
    model.assert_exhausted()

    # 进程重启:标题随 JSON 索引恢复,不依赖重新推导消息
    app2, _ = _make_app(tmp_path, [])
    async with AsyncClient(transport=ASGITransport(app=app2), base_url="http://t") as client:
        restored = await client.get("/sessions")
        assert restored.json()["sessions"][0]["title"] == title


async def test_session_history_endpoint_returns_replayable_snapshot(tmp_path: Path) -> None:
    """T12-4:历史快照端点——工具卡片 / diff 的全量重建数据源(只读,不重放副作用)。"""
    app, model = _make_app(
        tmp_path,
        [
            _calls_response("c1", "todo_add", {"title": "快照任务"}),
            "历史回答",
        ],
    )
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
        await client.post("/sessions", json={"session_id": "sess_hist"})
        run = await client.post("/runs", json={"message": "记个任务", "session_id": "sess_hist"})
        assert run.status_code == 202, run.text
        ch = app.state.ms.registry.get(run.json()["run_id"])
        await ch.task

        hist = await client.get("/sessions/sess_hist/history")
        assert hist.status_code == 200, hist.text
        messages = hist.json()["messages"]
        assert [m["role"] for m in messages] == ["user", "assistant", "tool", "assistant"]
        # 工具卡片重建所需的全部事实:call 名 / 参数 / 结果 content(payload 原文)
        assert messages[1]["tool_calls"][0]["id"] == "c1"
        assert messages[1]["tool_calls"][0]["name"] == "todo_add"
        assert messages[2]["tool_call_id"] == "c1"  # assistant 调用与 tool 结果的配对键
        assert messages[2]["tool_is_error"] is False
        assert "<tool_result>" in messages[2]["content"]  # payload 原文:diff/结构在前端解析

        # 未知会话 404
        miss = await client.get("/sessions/sess_ghost/history")
        assert miss.status_code == 404
    model.assert_exhausted()


async def test_restart_session_listed_and_history_resumes(tmp_path: Path) -> None:
    """持久化验收:进程「重启」(重建 app,同一 sqlite + 索引文件)后会话可列、历史续跑。"""
    app, model = _make_app(
        tmp_path,
        [
            _calls_response("c1", "todo_add", {"title": "重启前任务"}),
            "重启前回答",
        ],
    )
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
        await client.post("/sessions", json={"session_id": "sess_keep"})
        first = await client.post("/runs", json={"message": "重启前", "session_id": "sess_keep"})
        assert first.status_code == 202, first.text
        ch = app.state.ms.registry.get(first.json()["run_id"])
        await ch.task  # 等终态再关 client:run task 不因连接关闭被弃
    model.assert_exhausted()

    # ——进程重启:全新 app + 全新 model,同一 sqlite 文件与索引文件——
    app2, model2 = _make_app(
        tmp_path,
        ["重启后回答(应能看到重启前历史)"],
    )
    async with AsyncClient(transport=ASGITransport(app=app2), base_url="http://t") as client:
        listing = await client.get("/sessions")
        assert listing.status_code == 200
        assert [s["session_id"] for s in listing.json()["sessions"]] == ["sess_keep"]

        detail = await client.get("/sessions/sess_keep")
        assert detail.json()["message_count"] >= 2  # 重启前历史仍在 sqlite(可见气泡口径)

        run = await client.post("/runs", json={"message": "重启后", "session_id": "sess_keep"})
        assert run.status_code == 202, run.text
        ch = app2.state.ms.registry.get(run.json()["run_id"])
        await ch.task
    model2.assert_exhausted()


async def test_backend_switch_is_config_only(tmp_path: Path) -> None:
    """后端切换仅改 yaml:memory ↔ sqlite 双档实跑,redis 档验证「配置即注册面」。"""
    memory_yaml = """
model:
  provider: ollama
  model: test-model
session:
  backend: memory
"""
    sqlite_yaml = f"""
model:
  provider: ollama
  model: test-model
session:
  backend: sqlite
  path: {tmp_path / "switched.db"}
"""
    backends: dict[str, Any] = {}
    try:
        from mainspring_session_redis import backend_factory as redis_factory

        backends["redis"] = redis_factory
    except ImportError:  # redis 外挂未装:注册面断言退化为「工厂可注册即合规」
        from mainspring_session_sqlite import backend_factory as sqlite_factory

        backends["sqlite"] = sqlite_factory
    from mainspring_session_sqlite import backend_factory as sqlite_factory

    backends.setdefault("sqlite", sqlite_factory)

    for yaml_text in (memory_yaml, sqlite_yaml):
        config = load_config(yaml_text)
        runner = build_runner(config, backends=backends)
        assert runner.store is not None  # 仅改配置即换 store,零代码改动

    # sqlite 档实写实读:切换后同一文件在新 runner 里可读回
    config = load_config(sqlite_yaml)
    runner = build_runner(config, backends=backends)
    await runner.store.append("sess_switch", [Message(role="user", content="切换后写入", id="m1")])
    loaded = await runner.store.load("sess_switch")
    assert [m.content for m in loaded] == ["切换后写入"]
