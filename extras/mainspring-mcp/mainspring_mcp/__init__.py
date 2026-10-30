"""mainspring-mcp:MCP client 外挂(T4-1)。

装了就把 MCP 工具注册进 core 的 ToolRegistry,core 对 MCP 零感知(ADR-011):

    from mainspring_mcp import register_mcp_tools, stdio_client

    client = stdio_client(["npx", "-y", "@modelcontextprotocol/server-filesystem", "."],
                          name="filesystem")
    await client.connect()
    await register_mcp_tools(registry, client)   # 工具名默认 filesystem__read_file

设计小节见 `transport.py` 模块头:传输只负责一收一发,client 管握手 / 超时 / 重连;
重连仅发生在传输断开时,超时不重放。stdio 用换行分隔 JSON,HTTP 接受 JSON 或 SSE;
工具名前缀消歧;schema 只清洗不重建;server 崩溃由 core 的 Tool 管道转 is_error。
"""

from __future__ import annotations

from .client import MCPClient, MCPError, MCPToolCallError, http_client, stdio_client
from .tools import MCPToolBridge, format_tool_result, register_mcp_tools, tool_spec_from_mcp
from .transport import HttpTransport, MCPTransportError, StdioTransport

__all__ = [
    "HttpTransport",
    "MCPClient",
    "MCPError",
    "MCPToolBridge",
    "MCPToolCallError",
    "MCPTransportError",
    "StdioTransport",
    "format_tool_result",
    "http_client",
    "register_mcp_tools",
    "stdio_client",
    "tool_spec_from_mcp",
]
