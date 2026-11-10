"""录制会话恢复的端到端 fixtures(T12-4)。

零 API 零网络:TestModel 剧本驱动真工具(read/edit/todo)实跑,同一会话里
同时采集两路数据——直播 AG-UI 帧(SSE 路径)与 history 快照(持久化投影路径),
存 JSON 给前端 vitest 断言「重建条目与直播条目的事实一致」。

运行:uv run python apps/web/scripts/record_history_fixture.py
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from httpx import ASGITransport, AsyncClient
from mainspring.agent import Agent
from mainspring.model import ModelResponse, TestModel
from mainspring.types import Message, ToolCall, Usage

ROOT = Path(__file__).resolve().parents[3]
OUT = Path(__file__).resolve().parents[1] / "src" / "testdata" / "history-restore.json"


def _calls_response(call_id: str, name: str, args: dict[str, Any]) -> ModelResponse:
    return ModelResponse(
        message=Message(
            role="assistant",
            content="",
            tool_calls=[ToolCall(id=call_id, name=name, arguments=json.dumps(args))],
        ),
        usage=Usage(),
        finish_reason="tool_calls",
    )


def _text_response(text: str) -> ModelResponse:
    return ModelResponse(
        message=Message(role="assistant", content=text),
        usage=Usage(),
        finish_reason="stop",
    )


async def _collect_sse(client: AsyncClient, url: str) -> list[dict[str, Any]]:
    """消费 SSE 直到流关闭,返回 [{id, event, data}](data 已解析为 dict)。"""
    frames: list[dict[str, Any]] = []
    async with client.stream("GET", url) as response:
        async for line in response.aiter_lines():
            if line.startswith("id:"):
                frame_id = int(line.removeprefix("id:").strip())
            elif line.startswith("event:"):
                frame_event = line.removeprefix("event:").strip()
            elif line.startswith("data:"):
                frames.append(
                    {
                        "id": frame_id,
                        "event": frame_event,
                        "data": json.loads(line.removeprefix("data:").strip()),
                    }
                )
    return frames


async def main() -> None:
    from mainspring.runner import Runner
    from mainspring_coding_tools import (
        SafetyPolicy,
        TodoBindingHook,
        TodoBoard,
        build_file_tools,
        build_search_tools,
        build_todo_tools,
    )
    from mainspring_server import create_app
    from mainspring_session_sqlite import open_sqlite

    with TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / "src").mkdir()
        (root / "src" / "app.py").write_text(
            "def greet(name):\n    return 'hello ' + name\n",
            encoding="utf-8",
        )

        policy = SafetyPolicy(root)
        model = TestModel(
            [
                _calls_response("c-read", "read_file", {"path": "src/app.py"}),
                _calls_response(
                    "c-edit",
                    "edit_file",
                    {"path": "src/app.py", "old_string": "'hello '", "new_string": "'hi, '"},
                ),
                _calls_response("c-todo", "todo_add", {"title": "恢复后继续写测试"}),
                _text_response("读完了、改好了、任务也记上了。"),
            ]
        )
        store, checkpoint = open_sqlite(root / "sessions.db")
        agent = Agent(
            name="restore-recorder",
            instructions="会话恢复录制助手",
            model=model,
            tools=[
                *build_file_tools(policy),
                *build_search_tools(policy),
                *build_todo_tools(),
            ],
            hooks=[TodoBindingHook()],
        )
        runner = Runner(store=store, checkpoint=checkpoint)
        app = create_app(
            runner=runner,
            agent=agent,
            deps_factory=TodoBoard,
            session_index_path=root / "sessions.index.json",
        )

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
            created = await client.post("/sessions", json={"session_id": "sess_restore"})
            assert created.status_code == 201, created.text
            run = await client.post(
                "/runs",
                json={
                    "message": "读一下 app.py,把打招呼改掉,再记个任务",
                    "session_id": "sess_restore",
                },
            )
            assert run.status_code == 202, run.text
            frames = await _collect_sse(client, run.json()["events_url"])
            hist = await client.get("/sessions/sess_restore/history")
            assert hist.status_code == 200, hist.text
            messages = hist.json()["messages"]

        # sqlite 连接无公开 close(T11-6 面向常驻服务装配,进程退出即释放);
        # 本脚本是短命进程 + Windows 文件锁,退出 TemporaryDirectory 前手动释放,
        # 否则 WAL 残留句柄让 tempfile 清理炸 PermissionError。
        # store/checkpoint 都包一层 _Database:连接真正挂在 _db._connection。
        for obj in (store, checkpoint):
            database = getattr(obj, "_db", obj)
            connection = getattr(database, "_connection", None)
            if connection is not None:
                connection.close()

    model.assert_exhausted()
    # 录制自检:工具事实两路都要齐
    types = [frame["event"] for frame in frames]
    for expected in ("TOOL_CALL_START", "TOOL_CALL_RESULT", "RUN_FINISHED"):
        assert expected in types, f"直播帧缺 {expected}:{types}"
    assert messages[0]["role"] == "user", "快照须以 user 开头"
    assert messages[-1]["role"] == "assistant" and messages[-1]["content"], "快照须以最终回答收尾"
    tool_messages = [m for m in messages if m["role"] == "tool"]
    assert [m["tool_call_id"] for m in tool_messages] == ["c-read", "c-edit", "c-todo"], (
        f"配对键不符:{[m['tool_call_id'] for m in tool_messages]}"
    )
    assert any("unified_diff" in m["content"] for m in messages), "快照缺 diff payload 原文"
    assert any("todo_add" in m["content"] and '"items"' in m["content"] for m in messages), (
        "快照缺 todo payload(items 全量清单)"
    )

    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(
        json.dumps({"frames": frames, "history": messages}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    print(f"已录制 {len(frames)} 帧 + {len(messages)} 条快照 -> {OUT.relative_to(ROOT)}")


if __name__ == "__main__":
    asyncio.run(main())
