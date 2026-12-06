"""T4-1:MCP client 外挂(stdio 真子进程 + Streamable HTTP mock 传输)。

外挂的价值承诺:**MCP 工具注册进 registry 后与本地 @tool 无差别**——同一个 Runner 循环、
同一套 is_error 回填、同一条审计线,不给外挂工具开旁路。覆盖:握手 / tools/list 分页 /
tools/call 往返 / 前缀消歧 / schema 转换 / isError 转 is_error / 崩溃自动重连 / 超时不炸
run / HTTP(JSON + SSE + session id)。

末段三组用例是审计修复的回归钉:服务端反问必须就地应答(单通道里「沉默」等于把对面
吊死)、答不了的请求回 -32601 而不是回空、initialize 的 capabilities 只声明真实现的。
"""

from __future__ import annotations

import io
import json
import sys
import time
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

# 可选外挂缺失即整文件跳过:依赖用 importorskip 表达,CI 不再手写 --ignore 名单
pytest.importorskip("mainspring_mcp", reason="缺 mainspring-mcp 外挂")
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
    """分页不是可选实现:服务端给 cursor 就得跟到底——漏页等于静默丢工具。"""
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
    """MCP 的 isError 协议字段映射成 ToolResult.is_error:失败走同一条回填与改道逻辑。"""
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
    """客户端超时收成 is_error:慢服务不许炸 run,也不在传输层偷偷重试放大调用。"""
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
    """入站规范化:$schema 草稿字段剔除,required 只留真实存在的属性,非法字符折下划线。"""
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
    """多模态结果拼成单文本:text / image / resource / structuredContent 都要有可读落点。"""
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
    """Streamable HTTP 全流程:initialize 拿 session id,后续请求都带上,响应走 SSE 帧。"""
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


# ---------------------------------------------------------------------------
# 服务端反问:单通道里「沉默」等于把对面吊死(2026-10-31 审计修复的回归)
# ---------------------------------------------------------------------------


async def test_server_roots_request_is_answered_instead_of_dropped() -> None:
    """server 反问 roots/list 必须就地应答。

    真机现场:`@modelcontextprotocol/server-filesystem` 在首个 `tools/call` 前问一次
    `roots/list`;旧实现把这一帧当噪声丢掉,于是**首次**工具调用干等 60 秒超时、
    **第二次**又正常——看起来像「工具本身慢」,实际是协议层没人应答。
    """
    client = stdio_client(
        _command(),
        name="fake",
        env={"FAKE_MCP_ASK_ROOTS": "1"},
        roots=[{"uri": "file:///tmp/demo", "name": "demo"}],
        timeout=10.0,
    )
    await client.connect()
    try:
        started = time.perf_counter()
        result = await client.call_tool("echo", {"text": "x"})
        elapsed = time.perf_counter() - started
    finally:
        await client.aclose()

    assert result["content"][0]["text"] == "roots=1"
    assert elapsed < 5.0, f"反问没有被及时应答,疑似又回到「干等超时」:{elapsed:.1f}s"


async def test_unsupported_server_request_gets_method_not_found() -> None:
    """答不了的服务端请求要明确回 -32601,而不是回空(mock 数据比报错更误导)。"""
    client = stdio_client(_command(), name="fake", env={"FAKE_MCP_ASK_UNKNOWN": "1"}, timeout=10.0)
    await client.connect()
    try:
        result = await client.call_tool("echo", {"text": "x"})
    finally:
        await client.aclose()

    assert result["content"][0]["text"] == "error=-32601"


def test_handler_answers_ping_and_roots_via_public_api() -> None:
    """应答表逐项可验:ping 回空对象,roots/list 回声明过的 roots,其余 -32601。"""
    client = stdio_client(_command(), name="fake", roots=[{"uri": "file:///a", "name": "a"}])

    assert client._handle_server_request({"method": "ping"}) == {"result": {}}
    assert client._handle_server_request({"method": "roots/list"}) == {
        "result": {"roots": [{"uri": "file:///a", "name": "a"}]}
    }
    refused = client._handle_server_request({"method": "sampling/createMessage"})
    assert refused["error"]["code"] == -32601


def test_transport_without_handler_still_refuses_politely() -> None:
    """没挂处理器的 transport 走兜底:回 -32601 并带方法名,不是沉默。"""
    from mainspring_mcp.transport import _unsupported

    body = _unsupported({"jsonrpc": "2.0", "id": 7, "method": "roots/list"})
    assert body["error"]["code"] == -32601
    assert "roots/list" in body["error"]["message"]


class _RecordingTransport:
    """只记账不出网:用来断言「我们发出去的 initialize 声明了什么」。"""

    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []
        self.on_server_request: Any = None

    async def start(self) -> None:
        return None

    async def request(self, message: dict[str, Any]) -> dict[str, Any]:
        self.sent.append(message)
        return {"result": {"protocolVersion": "2024-11-05", "capabilities": {}, "serverInfo": {}}}

    async def notify(self, message: dict[str, Any]) -> None:
        self.sent.append(message)

    async def aclose(self) -> None:
        return None


async def test_initialize_does_not_advertise_unimplemented_sampling() -> None:
    """声明了什么就得答什么:sampling 没实现,就别在 capabilities 里举手。"""
    transport = _RecordingTransport()
    client = MCPClient(lambda: transport, name="fake")
    await client.connect()

    initialize = transport.sent[0]
    assert initialize["method"] == "initialize"
    assert initialize["params"]["capabilities"] == {"roots": {"listChanged": False}}
    # 处理器已挂到 transport 上(否则反问会落到兜底的 -32601)
    assert callable(transport.on_server_request)
