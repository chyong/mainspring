"""T4-1:MCP client 外挂(stdio 真子进程 + Streamable HTTP mock 传输)。

覆盖:握手 / tools/list 分页 / tools/call 往返 / 前缀消歧 / schema 转换 /
isError 转 is_error / 崩溃自动重连 / 超时不炸 run / HTTP(JSON + SSE + session id)。
"""

from __future__ import annotations

import io
import json
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest
from mainspring.agent import Agent
from mainspring.model import TestModel
from mainspring.runner import Runner
from mainspring.tool import ToolRegistry
from mainspring.tracing import ConsoleSink
from mainspring.types import Message, ModelResponse, RunConfig, ToolCall, Usage
from mainspring_mcp import (
    HttpTransport,
    MCPClient,
    MCPError,
    MCPToolCallError,
    format_tool_result,
    register_mcp_tools,
    stdio_client,
    tool_spec_from_mcp,
)

SCRIPT = Path(__file__).parent / "scripts" / "fake_mcp_server.py"


def _command() -> list[str]:
    return [sys.executable, str(SCRIPT)]


async def _client(**kwargs: Any) -> MCPClient:
    client = stdio_client(_command(), name="fake", timeout=kwargs.pop("timeout", 10.0), **kwargs)
    await client.connect()
    return client


async def test_stdio_handshake_and_list_tools() -> None:
    client = await _client()
    try:
        assert client.server_info["serverInfo"]["name"] == "fake-mcp"
        names = [tool["name"] for tool in await client.list_tools()]
        assert names == ["echo", "add", "fail", "crash", "slow"]
    finally:
        await client.aclose()


async def test_list_tools_follows_cursor() -> None:
    client = stdio_client(_command(), name="fake", env={"FAKE_MCP_PAGINATE": "1"})
    await client.connect()
    try:
        names = [tool["name"] for tool in await client.list_tools()]
        assert names == ["echo", "add", "fail", "crash", "slow"]
    finally:
        await client.aclose()


async def test_register_tools_prefixes_and_converts_schema() -> None:
    client = await _client()
    try:
        registry = ToolRegistry()
        tools = await register_mcp_tools(registry, client, prefix="fs")
        names = [tool.spec.name for tool in tools]
        assert "fs__echo" in names
        echo = registry.get("fs__echo")
        assert echo is not None
        schema = echo.spec.parameters
        assert schema["type"] == "object"
        assert schema["required"] == ["text"]
        assert schema["properties"]["text"]["type"] == "string"
    finally:
        await client.aclose()


async def test_tool_execution_roundtrip_through_registry() -> None:
    client = await _client()
    try:
        registry = ToolRegistry()
        await register_mcp_tools(registry, client, prefix="fake")
        result = await registry.execute(
            ToolCall(id="c1", name="fake__echo", arguments='{"text":"你好"}')
        )
        assert not result.is_error
        assert "你好" in result.content
        added = await registry.execute(
            ToolCall(id="c2", name="fake__add", arguments='{"a":1,"b":2}')
        )
        assert "3.0" in added.content
    finally:
        await client.aclose()


async def test_mcp_is_error_becomes_is_error_result() -> None:
    client = await _client()
    try:
        registry = ToolRegistry()
        await register_mcp_tools(registry, client, prefix="fake")
        result = await registry.execute(ToolCall(id="c1", name="fake__fail", arguments="{}"))
        assert result.is_error
        assert "boom" in result.content
    finally:
        await client.aclose()


async def test_server_crash_reconnects_and_run_survives() -> None:
    client = await _client()
    try:
        registry = ToolRegistry()
        await register_mcp_tools(registry, client, prefix="fake")
        crashed = await registry.execute(ToolCall(id="c1", name="fake__crash", arguments="{}"))
        assert crashed.is_error
        # 崩溃后下一次调用自动重连(新进程 + 重新握手),工具仍可用
        recovered = await registry.execute(
            ToolCall(id="c2", name="fake__echo", arguments='{"text":"回来了"}')
        )
        assert not recovered.is_error
        assert "回来了" in recovered.content

        # run 层验证:工具崩溃只产生 is_error 回填,循环继续到终答
        crash_tool = registry.get("fake__crash")
        assert crash_tool is not None
        model = TestModel(
            [
                ModelResponse(
                    message=Message(
                        role="assistant",
                        tool_calls=[ToolCall(id="c3", name="fake__crash", arguments="{}")],
                    ),
                    finish_reason="tool_calls",
                    usage=Usage(),
                ),
                "工具崩了,但 run 还活着",
            ]
        )
        agent = Agent(
            name="mcp-agent",
            instructions="用工具回答问题",
            model=model,
            tools=[crash_tool],
        )
        runner = Runner(sink=ConsoleSink(stream=io.StringIO()))
        outcome = await runner.run(agent, "试试崩溃工具")
        assert outcome.finish_reason == "stop"
        assert outcome.message is not None
        assert "run 还活着" in outcome.message.text_content()
    finally:
        await client.aclose()


async def test_tool_timeout_returns_is_error_without_retry() -> None:
    client = await _client(timeout=0.2)
    try:
        registry = ToolRegistry()
        await register_mcp_tools(registry, client, prefix="fake")
        result = await registry.execute(
            ToolCall(id="c1", name="fake__slow", arguments='{"seconds":3}')
        )
        assert result.is_error
        assert "超时" in result.content
    finally:
        await client.aclose()


def test_tool_spec_from_mcp_cleans_schema() -> None:
    spec = tool_spec_from_mcp(
        {
            "name": "read file",
            "description": "读文件",
            "inputSchema": {
                "$schema": "http://json-schema.org/draft-07/schema#",
                "type": "object",
                "properties": {"path": {"type": "string"}},
                "required": ["path", "ghost"],
            },
        },
        prefix="fs server",
    )
    assert spec.name == "fs_server__read_file"
    assert spec.parameters["required"] == ["path"]
    assert "$schema" not in spec.parameters
    assert spec.timeout == 60.0


def test_prefixed_name_truncates_with_hash() -> None:
    raw = "a" * 80
    spec = tool_spec_from_mcp({"name": raw, "inputSchema": {}}, prefix="p")
    assert len(spec.name) <= 64
    assert spec.name.startswith("p__")


def test_format_tool_result_collects_text_and_structured() -> None:
    text = format_tool_result(
        {
            "content": [
                {"type": "text", "text": "第一段"},
                {"type": "image", "mimeType": "image/png", "data": "..."},
                {"type": "resource", "resource": {"text": "资源正文"}},
            ],
            "structuredContent": {"answer": 42},
        }
    )
    assert "第一段" in text
    assert "[图像内容:image/png" in text
    assert "资源正文" in text
    assert '"answer": 42' in text


def test_windows_command_resolves_cmd_shim(monkeypatch: pytest.MonkeyPatch) -> None:
    """G12:Windows 下 `npx` 解析为 `.CMD` 后必须经 cmd.exe 启动。"""
    from mainspring_mcp import transport

    monkeypatch.setattr(transport.sys, "platform", "win32")
    monkeypatch.setattr(transport.shutil, "which", lambda name: r"C:\node\npx.CMD")
    command = transport._windows_command(["npx", "-y", "@scope/server"])
    assert command[0].lower().endswith("cmd.exe")
    assert command[1] == "/c"
    assert command[2] == r"C:\node\npx.CMD"


async def test_http_transport_json_and_sse() -> None:
    seen_headers: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        seen_headers.append(dict(request.headers))
        method = payload.get("method")
        if method == "initialize":
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": payload["id"],
                    "result": {
                        "protocolVersion": "2024-11-05",
                        "capabilities": {"tools": {}},
                        "serverInfo": {"name": "http-mcp", "version": "1"},
                    },
                },
                headers={"Mcp-Session-Id": "sess-1"},
            )
        if method == "notifications/initialized":
            return httpx.Response(202)
        if method == "tools/list":
            assert request.headers["Mcp-Session-Id"] == "sess-1"
            body = json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": payload["id"],
                    "result": {"tools": [{"name": "echo", "inputSchema": {"type": "object"}}]},
                }
            )
            return httpx.Response(
                200,
                text=f"event: message\ndata: {body}\n\n",
                headers={"content-type": "text/event-stream"},
            )
        return httpx.Response(404)

    shared = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    client = MCPClient(lambda: HttpTransport("http://mcp.test/mcp", client=shared), name="http")
    await client.connect()
    try:
        tools = await client.list_tools()
        assert tools[0]["name"] == "echo"
        assert any(item.get("mcp-session-id") == "sess-1" for item in seen_headers)
    finally:
        await client.aclose()
        await shared.aclose()


async def test_http_error_response_is_mcp_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text="server boom")

    shared = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    client = MCPClient(lambda: HttpTransport("http://mcp.test/mcp", client=shared), reconnect=False)
    try:
        with pytest.raises(MCPError, match="500"):
            await client.connect()
    finally:
        await client.aclose()
        await shared.aclose()


async def test_call_tool_raises_jsonrpc_error() -> None:
    client = await _client()
    try:
        with pytest.raises(MCPError, match="JSON-RPC error"):
            await client.call_tool("不存在", {})
    finally:
        await client.aclose()


def test_mcp_tool_call_error_is_mcp_error() -> None:
    assert issubclass(MCPToolCallError, MCPError)


async def test_runner_cfg_parent_run_id_reaches_events() -> None:
    """T4-2 的注入通道在 core 已就绪:cfg.parent_run_id 落到每条事件。"""
    stream = io.StringIO()
    model = TestModel(["完成"])
    agent = Agent(name="child", instructions="子 agent", model=model)
    runner = Runner(sink=ConsoleSink(stream=stream))
    result = await runner.run(agent, "hi", cfg=RunConfig(parent_run_id="run_parent"))
    assert result.finish_reason == "stop"
    records = [json.loads(line) for line in stream.getvalue().splitlines()]
    assert {record["parent_run_id"] for record in records} == {"run_parent"}
