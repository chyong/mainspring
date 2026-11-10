"""录制审批流的 AG-UI 事件流(T12-3)。

剧本:write_file 挂起 → approve → 再次挂起 → deny(附理由,模型下一轮可见并改道
回答)。经真实 HTTP 链路(POST /runs / GET pending / POST approve / POST deny)
采集 SSE 帧,存 JSON 给前端 vitest 断言「挂起 → 裁决 → 继续的端到端回放」。
运行:uv run python apps/web/scripts/record_approval_fixture.py
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from httpx import ASGITransport, AsyncClient
from mainspring.agent import Agent
from mainspring.model import ModelResponse, TestModel
from mainspring.types import Message, ToolCall, Usage

ROOT = Path(__file__).resolve().parents[3]
OUT = Path(__file__).resolve().parents[1] / "src" / "testdata" / "approval-flow.json"


def _calls_response(call_id: str, name: str, args: dict) -> ModelResponse:
    return ModelResponse(
        message=Message(
            role="assistant",
            content="",
            tool_calls=[ToolCall(id=call_id, name=name, arguments=json.dumps(args))],
        ),
        usage=Usage(),
        finish_reason="tool_calls",
    )


async def _collect_sse(client: AsyncClient, url: str) -> list[dict]:
    frames: list[dict] = []
    async with client.stream("GET", url) as response:
        async for line in response.aiter_lines():
            if line.startswith("id:"):
                frame_id = int(line.removeprefix("id:").strip())
            elif line.startswith("event:"):
                frame_event = line.removeprefix("event:").strip()
            elif line.startswith("data:"):
                frames.append(
                    {"id": frame_id, "event": frame_event, "data": json.loads(line[5:].strip())}
                )
    return frames


async def main() -> None:
    from mainspring.runner import Runner
    from mainspring_coding_tools import ApprovalHook, SafetyPolicy, build_write_tools
    from mainspring_server import create_app

    with TemporaryDirectory() as tmp:
        policy = SafetyPolicy(Path(tmp))
        model = TestModel(
            [
                _calls_response(
                    "c-write-1", "write_file", {"path": "a.txt", "content": "第一份\n"}
                ),
                _calls_response(
                    "c-write-2", "write_file", {"path": "b.txt", "content": "第二份\n"}
                ),
                "好的,第二次写入已按你的意见跳过。",
            ]
        )
        agent = Agent(
            name="approval-recorder",
            instructions="审批录制助手",
            model=model,
            tools=build_write_tools(policy),
            hooks=[ApprovalHook(["write_file"])],
        )
        runner = Runner()
        app = create_app(runner=runner, agent=agent)

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
            run = await client.post("/runs", json={"message": "写两个文件"})
            assert run.status_code == 202, run.text
            run_id = run.json()["run_id"]
            channel = app.state.ms.registry.get(run_id)
            assert channel is not None and channel.task is not None
            await channel.task  # 第一次挂起:task 正常结束(status=pending)

            pending1 = await client.get(f"/runs/{run_id}/pending")
            assert pending1.status_code == 200, pending1.text

            approved = await client.post(f"/runs/{run_id}/approve", json={"call_id": "c-write-1"})
            assert approved.status_code == 200, approved.text
            assert approved.json()["status"] == "pending"  # 第二次挂起

            pending2 = await client.get(f"/runs/{run_id}/pending")
            assert pending2.status_code == 200, pending2.text

            denied = await client.post(
                f"/runs/{run_id}/deny",
                json={"call_id": "c-write-2", "reason": "这个文件不用写"},
            )
            assert denied.status_code == 200, denied.text
            assert denied.json()["status"] == "finished"

            frames = await _collect_sse(client, f"/runs/{run_id}/events?cursor=0")

    model.assert_exhausted()
    # deny 理由回填模型(T12-3 验收②的内核事实:最后一条 tool 消息含理由,录进 fixture 附言)
    assert "这个文件不用写" in model.calls[-1].messages[-1].text_content()

    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(
        json.dumps(
            {"frames": frames, "pending_previews": [pending1.json(), pending2.json()]},
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    print(f"已录制 {len(frames)} 帧 -> {OUT.relative_to(ROOT)}")


if __name__ == "__main__":
    asyncio.run(main())
