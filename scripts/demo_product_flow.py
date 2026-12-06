"""产品动线联调(T12-6):完整验收动线脚本,M12 发版门禁复用。

动线:新建会话 → 布置写文件任务(工具卡片 + 审批挂起)→ 中断连接 → 断线重连
(``?cursor=N`` 续读,无重复无空洞)→ 审批恢复 → 完成第二 turn → 侧栏恢复数据源
(history 快照)核对 → 红线复检(前端零业务逻辑 / 无密钥)。

两种模式:
- 默认 mock:测试模型剧本驱动真工具(read/write)实跑,零网络零 API——CI
  examples 冒烟可跑,动线结构回归;
- ``--live``:本机 Ollama(mainspring.yaml 同款装配,qwen3:14b)真实模型跑同一
  动线,真机冒烟口径(模型自由决定何时调工具,断言只锁协议面不锁内容)。

运行:uv run python scripts/demo_product_flow.py [--live]
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

import httpx
import uvicorn
from mainspring.agent import Agent
from mainspring.config import build_model, load_config_file
from mainspring.model import ModelResponse, TestModel
from mainspring.runner import Runner
from mainspring.types import Message, ToolCall, Usage

ROOT = Path(__file__).resolve().parents[1]

MOCK_TODO = "# 待办\n- 写卡片\n- 渲染 diff\n"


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


def _build_app(root: Path, live: bool) -> tuple[Any, TestModel | None]:
    """装配 server:mock 剧本 / live Ollama;工具与审批 hook 两模式同构。"""
    from mainspring_coding_tools import (
        ApprovalHook,
        SafetyPolicy,
        build_file_tools,
        preview_diff_payload,
    )
    from mainspring_server import create_app

    policy = SafetyPolicy(root)
    model: Any
    instructions: str
    if live:
        config = load_config_file(ROOT / "mainspring.yaml")
        model = build_model(config.model)
        instructions = (
            "你是编码助手。收到任务后:先用 read_file 读文件,再用 write_file 完成修改,"
            "写文件工具需要人工审批,等待期间不要重复调用。修改完成后用一句话向用户确认。"
        )
        test_model = None
    else:
        model = TestModel(
            [
                _calls_response("c-read", "read_file", {"path": "notes/todo.md"}),
                _calls_response(
                    "c-write",
                    "write_file",
                    {"path": "notes/todo.md", "content": MOCK_TODO + "- 验收完成\n"},
                ),
                _text_response("文件已更新,验收完成。"),
                _calls_response("c-read2", "read_file", {"path": "notes/todo.md"}),
                _text_response("确认过了,追加行已在文件里。"),
            ]
        )
        instructions = "编码联调助手"
        test_model = model

    agent = Agent(
        name="demo",
        instructions=instructions,
        model=model,
        tools=build_file_tools(policy),
        hooks=[ApprovalHook(["write_file"])],
    )
    app = create_app(
        runner=Runner(),
        agent=agent,
        previewer=lambda call: preview_diff_payload(policy, call),
    )
    return app, test_model


def _serve(app: Any) -> tuple[threading.Thread, int]:
    """起 uvicorn 于随机回环端口,阻塞至 started,返回(线程,端口)。"""
    config = uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 15.0
    while not server.started:
        if time.monotonic() > deadline or not thread.is_alive():
            raise RuntimeError("uvicorn 启动失败")
        time.sleep(0.05)
    port = server.servers[0].sockets[0].getsockname()[1]
    return thread, port


class SseCollector:
    """SSE 帧采集:解析 id:/data:,游标记录最后帧 id。"""

    def __init__(self) -> None:
        self.frames: list[tuple[int, dict[str, Any]]] = []
        self.last_id = -1

    def feed(self, line: str) -> dict[str, Any] | None:
        if line.startswith("id:"):
            self.last_id = int(line.removeprefix("id:").strip())
        elif line.startswith("data:"):
            data = json.loads(line.removeprefix("data:").strip())
            self.frames.append((self.last_id, data))
            return data
        return None

    def types(self) -> list[str]:
        return [data["type"] for _, data in self.frames]

    def custom_names(self) -> list[str]:
        return [str(data.get("name")) for _, data in self.frames if data["type"] == "CUSTOM"]


async def _stream_until(
    client: httpx.AsyncClient,
    events_url: str,
    cursor: int,
    collector: SseCollector,
    stop_types: frozenset[str],
) -> None:
    """从 cursor 续读 SSE,遇到 stop_types 任一终帧后关闭连接(模拟前端断开)。"""
    async with client.stream("GET", f"{events_url}?cursor={cursor}") as response:
        assert response.status_code == 200, response.status_code
        async for line in response.aiter_lines():
            data = collector.feed(line)
            if data is not None and data["type"] in stop_types:
                return  # 直接退出 with:连接断开,server 侧运行不受影响(断开即停推)


async def run_flow(live: bool) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / "notes").mkdir()
        (root / "notes" / "todo.md").write_text(MOCK_TODO, encoding="utf-8")

        app, test_model = _build_app(root, live)
        _, port = _serve(app)
        base = f"http://127.0.0.1:{port}"
        timeout = httpx.Timeout(connect=10.0, read=240.0, write=10.0, pool=240.0)
        # trust_env=False:回环驱动永不走系统代理(T12-1 vite 代理污染同根因——
        # 沙箱代理对 keep-alive 复用的请求改写为绝对 URL 目标,server 路由必 404)
        async with httpx.AsyncClient(base_url=base, timeout=timeout, trust_env=False) as client:
            # 1. 新建会话
            created = await client.post("/sessions", json={"session_id": "demo"})
            assert created.status_code == 201, created.text

            # 2. 布置多文件任务(写文件需审批):挂起即弹审批,事件流保持打开
            run = await client.post(
                "/runs",
                json={
                    "message": "读一下 notes/todo.md,然后在文件末尾追加一行「验收完成」",
                    "session_id": "demo",
                },
            )
            assert run.status_code == 202, run.text
            run_id = run.json()["run_id"]
            events_url = run.json()["events_url"]

            # 3. 首段流:看到审批挂起后主动断开(中断)
            collector = SseCollector()
            await _stream_until(client, events_url, 0, collector, frozenset({"CUSTOM"}))
            assert "mainspring.approval_pending" in collector.custom_names(), collector.types()
            pending_id = collector.last_id
            call_id = next(
                str(data.get("value", {}).get("call_id"))
                for _, data in collector.frames
                if data.get("name") == "mainspring.approval_pending"
            )
            print(f"  挂起:call_id={call_id} @ cursor={pending_id}(帧数 {len(collector.frames)})")

            # 4. 断线重连:?cursor=last+1 续读,挂起期间流保持打开(挂起不终止 run)
            collector2 = SseCollector()
            async with client.stream("GET", f"{events_url}?cursor={pending_id + 1}") as response:
                assert response.status_code == 200, response.status_code
                # 5. 处理审批:approve 后同一 run 续跑,续跑事件从同一流到达
                decision = await client.post(f"/runs/{run_id}/approve", json={"call_id": call_id})
                assert decision.status_code == 200, decision.text
                finished = False
                async for line in response.aiter_lines():
                    data = collector2.feed(line)
                    if data is not None and data["type"] == "RUN_FINISHED":
                        finished = True
                        break
            assert finished, collector2.types()
            # 续读语义:无重复(cursor 之后的帧 id 严格递增,从断点 +1 起)
            ids = [fid for fid, _ in collector2.frames]
            assert ids == list(range(pending_id + 1, pending_id + 1 + len(ids))), ids
            assert "mainspring.approval_resolved" in collector2.custom_names()
            assert "TOOL_CALL_RESULT" in collector2.types()
            print(f"  恢复:续读 {len(collector2.frames)} 帧,游标 {pending_id + 1} 起无重复无空洞")

            # 6. 完成第二 turn(恢复后继续干活)
            run2 = await client.post(
                "/runs",
                json={"message": "再读一遍文件确认改动在", "session_id": "demo"},
            )
            assert run2.status_code == 202, run2.text
            async with client.stream("GET", f"{run2.json()['events_url']}?cursor=0") as response:
                collector3 = SseCollector()
                async for line in response.aiter_lines():
                    data = collector3.feed(line)
                    if data is not None and data["type"] == "RUN_FINISHED":
                        break
            assert collector3.types()[0] == "RUN_STARTED"
            print(f"  第二 turn:{len(collector3.frames)} 帧,终态 RUN_FINISHED")

            # 7. 侧栏恢复数据源:history 快照核对(工具卡片 + diff 全量重建的事实)
            hist = await client.get("/sessions/demo/history")
            assert hist.status_code == 200, hist.text
            messages = hist.json()["messages"]
            tool_contents = [m["content"] for m in messages if m["role"] == "tool"]
            assert any("unified_diff" in content for content in tool_contents), "快照缺 diff"
            assert any("验收完成" in content for content in tool_contents), "快照缺写入内容"
            sessions = (await client.get("/sessions")).json()["sessions"]
            demo = next(s for s in sessions if s["session_id"] == "demo")
            # 侧栏计数口径(visible_message_count = user + 有正文的 assistant)定义在
            # server;示例不复制这条规则,只守住「两轮对话有计数、且不超过可见消息数」。
            # 早先写死的 ≥6 是按 v1 全量口径留的,口径改 v2 后就成了假红。
            assert 2 <= demo["message_count"] <= len(messages), (demo, len(messages))
            print(f"  快照:{len(messages)} 条消息,diff / 写入内容齐(恢复重建数据源 OK)")

    if test_model is not None:
        test_model.assert_exhausted()


async def redline_check() -> None:
    """红线复检:前端零业务逻辑 / 无密钥 / 一切经协议。

    鉴权头**_不是_**禁面:server 开鉴权时用户在界面填 Bearer 令牌(T11-6),`agui.ts`
    统一拼 `Authorization` 头正是产品行为,旧规矩把 `Bearer` / `Authorization` 也列进
    禁用词,是把「不硬编码密钥」误写成「不许出现鉴权头」。密钥一类按真实形态判
    (`sk-` 后面跟一长串),免得 `task-list` 这种词里的 `sk-` 子串再次误报。
    """
    src = ROOT / "apps" / "web" / "src"
    secret_shape = re.compile(r"sk-[A-Za-z0-9_-]{12,}")
    forbidden = ("api_key", "apiKey", "bcrypt")
    offenders: list[str] = []
    for path in src.rglob("*.ts*"):
        text = path.read_text(encoding="utf-8")
        if secret_shape.search(text):
            offenders.append(f"{path.name}:sk-<密钥形态>")
        for token in forbidden:
            if token in text:
                offenders.append(f"{path.name}:{token}")
    assert offenders == [], f"前端出现禁用面:{offenders}"
    # 全部通信走相对路径(vite 代理 → server):不允许硬编码上游地址进业务代码
    for path in src.glob("*.ts"):
        if path.name == "vite.config.ts":
            continue
        text = path.read_text(encoding="utf-8")
        assert "127.0.0.1" not in text and "localhost" not in text, f"{path.name} 硬编码上游"
    print("  红线:前端 src 零密钥 / 零硬编码上游(鉴权头属产品行为)")


async def main_async(live: bool) -> None:
    print(f"[T12-6 产品动线] 模式={'live(Ollama)' if live else 'mock(TestModel)'}")
    await redline_check()
    await run_flow(live)
    print("[T12-6 产品动线] PASS")


def main() -> None:
    parser = argparse.ArgumentParser(description="T12-6 产品动线联调")
    parser.add_argument("--live", action="store_true", help="真实模型(本机 Ollama)")
    args = parser.parse_args()
    asyncio.run(main_async(args.live))


if __name__ == "__main__":
    sys.exit(main())
