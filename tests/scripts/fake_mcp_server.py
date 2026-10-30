"""测试用 MCP stdio server(T4-1):模拟 tools/list 分页、isError、崩溃与慢调用。

独立进程运行,只做协议最小面:initialize / notifications/initialized /
tools/list(可按 FAKE_MCP_PAGINATE=1 分页)/ tools/call(echo / add / fail / crash / slow)。
"""

from __future__ import annotations

import json
import os
import sys
import time
from typing import Any

_TOOLS_ALL = [
    {
        "name": "echo",
        "description": "回显输入的文本",
        "inputSchema": {
            "type": "object",
            "properties": {"text": {"type": "string", "description": "要回显的文本"}},
            "required": ["text"],
        },
    },
    {
        "name": "add",
        "description": "两数相加",
        "inputSchema": {
            "type": "object",
            "properties": {"a": {"type": "number"}, "b": {"type": "number"}},
            "required": ["a", "b"],
        },
    },
    {
        "name": "fail",
        "description": "总是返回 isError=true",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "crash",
        "description": "直接杀掉服务进程,模拟 server 崩溃",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "slow",
        "description": "睡眠 seconds 秒后返回",
        "inputSchema": {
            "type": "object",
            "properties": {"seconds": {"type": "number"}},
            "required": ["seconds"],
        },
    },
]


def _tool_pages() -> list[list[dict[str, Any]]]:
    if os.environ.get("FAKE_MCP_PAGINATE") == "1":
        return [_TOOLS_ALL[:2], _TOOLS_ALL[2:]]
    return [_TOOLS_ALL]


def _handle(message: dict[str, Any]) -> dict[str, Any] | None:
    method = message.get("method")
    if method == "initialize":
        return {
            "protocolVersion": message.get("params", {}).get("protocolVersion", "2024-11-05"),
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": "fake-mcp", "version": "1.0.0"},
        }
    if method == "notifications/initialized":
        return None
    if method == "tools/list":
        pages = _tool_pages()
        cursor = message.get("params", {}).get("cursor")
        index = int(cursor) if isinstance(cursor, str) else 0
        result: dict[str, Any] = {"tools": pages[index]}
        if index + 1 < len(pages):
            result["nextCursor"] = str(index + 1)
        return result
    if method == "tools/call":
        params = message.get("params", {})
        name = params.get("name")
        arguments = params.get("arguments", {})
        if name == "echo":
            return {"content": [{"type": "text", "text": str(arguments.get("text", ""))}]}
        if name == "add":
            total = float(arguments.get("a", 0)) + float(arguments.get("b", 0))
            return {"content": [{"type": "text", "text": str(total)}]}
        if name == "fail":
            return {
                "content": [{"type": "text", "text": "boom:测试用失败"}],
                "isError": True,
            }
        if name == "crash":
            os._exit(1)
        if name == "slow":
            time.sleep(float(arguments.get("seconds", 5)))
            return {"content": [{"type": "text", "text": "终于好了"}]}
        return None
    return None


def main() -> None:
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(message, dict) or "id" not in message:
            _handle(message)  # 通知:执行但不应答
            continue
        result = _handle(message)
        response: dict[str, Any] = {"jsonrpc": "2.0", "id": message["id"]}
        if result is None:
            response["error"] = {"code": -32601, "message": f"未知方法:{message.get('method')}"}
        else:
            response["result"] = result
        sys.stdout.write(json.dumps(response, ensure_ascii=False) + "\n")
        sys.stdout.flush()


if __name__ == "__main__":
    main()
