"""录制五类工具卡片的 AG-UI 事件流(T12-2 视觉回归 fixtures)。

零 API 零网络:TestModel 剧本驱动真工具(read/grep/glob/bash/edit)实跑,
经 server SSE 路径采集 AG-UI 帧,存 JSON 给前端 vitest 结构回归断言。
运行:uv run python apps/web/scripts/record_fixtures.py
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
OUT = Path(__file__).resolve().parents[1] / "src" / "testdata" / "five-cards.json"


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
        build_file_tools,
        build_search_tools,
        build_shell_tools,
    )
    from mainspring_server import create_app

    with TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / "src").mkdir()
        (root / "notes").mkdir()
        (root / "src" / "app.py").write_text(
            "def greet(name):\n    return 'hello ' + name\n\ndef farewell():\n    return 'bye'\n",
            encoding="utf-8",
        )
        (root / "notes" / "todo.md").write_text("# 待办\n- 写卡片\n- 渲染 diff\n", encoding="utf-8")

        policy = SafetyPolicy(root)
        model = TestModel(
            [
                _calls_response("c-read", "read_file", {"path": "src/app.py"}),
                _calls_response("c-grep", "grep", {"pattern": "def ", "mode": "content"}),
                _calls_response("c-glob", "glob", {"pattern": "**/*.md"}),
                _calls_response("c-bash", "bash", {"command": "echo record-ok"}),
                _calls_response(
                    "c-edit",
                    "edit_file",
                    {"path": "src/app.py", "old_string": "'hello '", "new_string": "'hi, '"},
                ),
                _text_response("五个工具都跑完了,任务完成。"),
            ]
        )
        agent = Agent(
            name="card-recorder",
            instructions="工具卡片录制助手",
            model=model,
            tools=[
                *build_file_tools(policy),
                *build_search_tools(policy),
                *build_shell_tools(policy),
            ],
        )
        runner = Runner()
        app = create_app(runner=runner, agent=agent)

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
            run = await client.post("/runs", json={"message": "把五类工具各跑一遍"})
            assert run.status_code == 202, run.text
            frames = await _collect_sse(client, run.json()["events_url"])

    model.assert_exhausted()
    types = [frame["event"] for frame in frames]
    for expected in ("TEXT_MESSAGE_START", "TOOL_CALL_RESULT", "RUN_FINISHED"):
        assert expected in types, f"录制缺 {expected}:{types}"
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(frames, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"已录制 {len(frames)} 帧 -> {OUT.relative_to(ROOT)}")


if __name__ == "__main__":
    asyncio.run(main())
