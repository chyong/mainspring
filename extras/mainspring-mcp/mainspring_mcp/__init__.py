"""mainspring-mcp:MCP 工具接入外挂(T4-1)。

依赖方向只有 extras → core:本包把外部 MCP server 的工具适配成 core 的 Tool /
ToolRegistry,core 对 MCP 零感知(ADR-011),整目录删除即完成卸载。

用法:

    from mainspring_mcp import register_mcp_tools, stdio_client

    client = stdio_client(["npx", "-y", "@modelcontextprotocol/server-filesystem", "."],
                          name="filesystem")
    await client.connect()
    await register_mcp_tools(registry, client)   # 工具名默认 filesystem__read_file

关键不变量(细节见各模块 docstring):传输只负责一收一发,client 管握手 / 超时 / 重连;
重连仅发生在传输断开时且只试一次,超时不重放(慢调用可能已有副作用,重放不安全)。
stdio 用换行分隔 JSON,HTTP 接受 JSON 或 SSE;工具名加前缀消歧;schema 只清洗不重建;
server 崩溃由 core 的 Tool 管道转 is_error,不炸 run。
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
