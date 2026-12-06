"""M15 补口:Web 全链路「保存文本为本地 txt」集成验收。

此前 write → 审批 → 落盘只在工具层(test_coding_write_tools)与 CLI 回放轨
(test_coding_e2e)有断言,**HTTP 链路无任何测试**——M15 默认装配一度只注入
tools 而漏挂审批 Hook,写操作会绕过 require_approval 直接落盘,正是这个断口
让它漏网。本文件经 ASGITransport 走真实 REST,装配直接用 ``build_general_agent``
(server 的真实通用装配函数,TestModel 注入):

    POST /runs → 轮询 GET pending(写挂起,diff 预览)→ POST approve →
    GET SSE(全量缓冲,ASGITransport 下流有终态才交付)→ **磁盘内容断言**;
    deny 分支断言文件不存在(「审批前工具未执行」不变量在 web 层复验)。

注:挂起 run 的 SSE 流在真实服务器下保持打开,ASGITransport 是缓冲式交付
(整个响应要等流结束),故审批等待用轮询 pending 快照而非订阅流——帧序列
的权威断言在 test_server_agui.py 编码器快照,这里只验「协议终点 + 磁盘结果」。
全程禁网(ASGITransport 不走 socket,conftest 的 block_network 兜底)。
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from mainspring.config import MainspringConfig, ModelConfig
from mainspring.model import ModelResponse, TestModel
from mainspring.runner import Runner
from mainspring.types import Message, ToolCall, Usage
from mainspring_coding_tools import SafetyPolicy
from mainspring_server import create_app

# 装配入口注入 sandbox 引擎:外挂缺失即整文件跳过,不再手写 --ignore 名单
pytest.importorskip("mainspring_sandbox", reason="缺 mainspring-sandbox 外挂")
from mainspring_server.__main__ import build_general_agent

CONTENT = "def add(a, b):\n    return a + b\n"
WRITE_PATH = "out/snippet.txt"


def _calls_response(*specs: tuple[str, str, dict[str, Any]]) -> ModelResponse:
    return ModelResponse(
        message=Message(
            role="assistant",
            content="",
            tool_calls=[
                ToolCall(id=call_id, name=name, arguments=json.dumps(args, ensure_ascii=False))
                for call_id, name, args in specs
            ],
        ),
        usage=Usage(),
        finish_reason="tool_calls",
    )


def _text(text: str) -> ModelResponse:
    return ModelResponse(
        message=Message(role="assistant", content=text),
        usage=Usage(),
        finish_reason="stop",
    )


def _make_app(responses: list[Any], root: Path) -> tuple[Any, TestModel]:
    """真实通用装配(build_general_agent)+ 真实编码工具,仅模型换 TestModel。"""
    policy = SafetyPolicy(root)
    config = MainspringConfig(model=ModelConfig(provider="openai", model="test-model"))
    model = TestModel(responses)
    agent, previewer = build_general_agent(config, policy=policy, model=model)
    return create_app(runner=Runner(), agent=agent, previewer=previewer), model


async def _post_run(client: AsyncClient, message: str, session_id: str | None = None) -> str:
    response = await client.post("/runs", json={"message": message, "session_id": session_id})
    assert response.status_code == 202, response.text
    return response.json()["run_id"]


async def _wait_pending(client: AsyncClient, run_id: str) -> dict[str, Any]:
    """轮询审批快照:写类工具挂起后 checkpoint 才有 pending 快照。"""
    for _ in range(100):
        response = await client.get(f"/runs/{run_id}/pending")
        if response.status_code == 200:
            return response.json()
        await asyncio.sleep(0.02)
    pytest.fail("审批快照未在超时内出现")


async def _sse_events(client: AsyncClient, run_id: str) -> list[dict[str, Any]]:
    """取全量 SSE 帧并解析(缓冲式交付,流绑定 run 终态,连接即完整)。"""
    response = await client.get(f"/runs/{run_id}/events")
    assert response.status_code == 200, response.text
    events: list[dict[str, Any]] = []
    for frame in response.text.split("\n\n"):
        for line in frame.split("\n"):
            if line.startswith("event: "):
                events.append({"event": line[7:]})
            elif line.startswith("data: ") and events:
                events[-1]["data"] = json.loads(line[6:])
    return events


async def test_write_file_approval_persists_txt(tmp_path: Path) -> None:
    """批准链:HTTP 触发 → 审批 → 落盘逐字断言;payload 与历史含可取回全文。"""
    app, model = _make_app(
        [
            _calls_response(("c1", "write_file", {"path": WRITE_PATH, "content": CONTENT})),
            _text("已保存到 out/snippet.txt"),
        ],
        tmp_path,
    )
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
        session = await client.post("/sessions", json={})
        assert session.status_code == 201
        session_id = session.json()["session_id"]

        run_id = await _post_run(client, "把这段代码保存为 out/snippet.txt", session_id)
        pending = await _wait_pending(client, run_id)
        calls = pending["calls"]
        assert [call["call_id"] for call in calls] == ["c1"]
        assert calls[0]["name"] == "write_file"
        # 审批预览:previewer 注入生效,新文件显示全新增 diff
        assert calls[0]["preview"] is not None
        assert "+def add(a, b):" in calls[0]["preview"]["unified_diff"]

        approved = await client.post(f"/runs/{run_id}/approve", json={"call_id": "c1"})
        assert approved.status_code == 200, approved.text

        events = await _sse_events(client, run_id)
        types = [event["event"] for event in events]
        assert "CUSTOM" in types  # 审批挂起帧进了流(前端弹卡的数据源)
        assert types[-1] == "RUN_FINISHED"

        # 历史快照:写入随 tool 消息落库,刷新页面后仍可取回
        history = await client.get(f"/sessions/{session_id}/history")
        assert history.status_code == 200
        tool_messages = [m for m in history.json()["messages"] if m["role"] == "tool"]
        assert tool_messages and WRITE_PATH in tool_messages[0]["content"]

    model.assert_exhausted()  # 两轮模型调用都发生:write → 收尾文本

    # 硬验收:磁盘内容逐字一致(UTF-8 + LF),父目录自动创建
    target = tmp_path / "out" / "snippet.txt"
    assert target.read_text(encoding="utf-8") == CONTENT

    # 结果 payload:前端下载按钮的数据源(after = 写入后全文);
    # tool 消息 content 由内核包 <tool_result> 围栏,剥掉后是 payload JSON
    results = [event["data"] for event in events if event["event"] == "TOOL_CALL_RESULT"]
    assert results, "写文件没有 TOOL_CALL_RESULT 帧"
    raw = results[0]["content"]
    assert raw.startswith("<tool_result>") and raw.endswith("</tool_result>")
    payload = json.loads(raw[len("<tool_result>") : -len("</tool_result>")])
    assert payload["path"] == WRITE_PATH and payload["after"] == CONTENT
    assert payload["created"] is True


async def test_write_file_deny_keeps_disk_untouched(tmp_path: Path) -> None:
    """拒绝链:文件必须不存在(「审批前工具未执行」不变量在 web 层复验)。"""
    app, model = _make_app(
        [
            _calls_response(("c1", "write_file", {"path": WRITE_PATH, "content": CONTENT})),
            _text("好的,已按你的意见跳过保存。"),
        ],
        tmp_path,
    )
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
        run_id = await _post_run(client, "把这段代码保存为 out/snippet.txt")
        pending = await _wait_pending(client, run_id)
        assert pending["calls"][0]["call_id"] == "c1"

        denied = await client.post(
            f"/runs/{run_id}/deny", json={"call_id": "c1", "reason": "不要写这个文件"}
        )
        assert denied.status_code == 200, denied.text

        events = await _sse_events(client, run_id)
        assert [event["event"] for event in events][-1] == "RUN_FINISHED"
        resolved = [
            event["data"]
            for event in events
            if event["event"] == "CUSTOM"
            and event["data"].get("name") == "mainspring.approval_resolved"
        ]
        assert resolved and resolved[0]["value"]["decision"] == "deny"

    model.assert_exhausted()  # deny 后模型收到理由并改道收尾
    assert not (tmp_path / "out").exists(), "deny 后不该有任何落盘"
