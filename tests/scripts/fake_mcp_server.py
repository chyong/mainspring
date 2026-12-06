"""测试用 MCP stdio server(T4-1):模拟 tools/list 分页、isError、崩溃与慢调用。

独立进程运行,只做协议最小面:initialize / notifications/initialized /
tools/list(可按 FAKE_MCP_PAGINATE=1 分页)/ tools/call(echo / add / fail / crash / slow)。

还能**反问 client**(2026-10-31 审计补的复现开关):
    FAKE_MCP_ASK_ROOTS=1    echo 之前先问 roots/list,把回给自己的 roots 条数写进结果
    FAKE_MCP_ASK_UNKNOWN=1  问一个 client 不可能支持的方法,把错误码写进结果
真机上 @modelcontextprotocol/server-filesystem 就是这么干的:旧 client 把反问当噪声丢掉,
于是首次工具调用干等 60 秒超时——这个开关让那类回归在 CI 里必然变红。
"""

from __future__ import annotations

import json
import os
import sys
import time
from typing import Any

# 协议帧按协议一律 UTF-8:测试替身也照协议写,不吃控制台代码页的亏
# (CI 的 Windows runner 是 cp1252,写中文直接 UnicodeEncodeError 退出 1)
sys.stdout.reconfigure(encoding="utf-8", newline="\n")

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


def _ask_client(method: str) -> dict[str, Any]:
    """反问 client:发一条带 id 的请求,读到同 id 的响应急为止。

    这也是「沉默会让对面等到超时」的另一半:测试 server 若拿不到回应就会一直读 stdin,
    用例只能等工具的 60 秒超时 —— 所以回归必须能被用例抓住,而不是靠人肉真机。
    """
    request_id = f"srv-{method.replace('/', '-')}"
    sys.stdout.write(
        json.dumps(
            {"jsonrpc": "2.0", "id": request_id, "method": method, "params": {}},
            ensure_ascii=False,
        )
        + "\n"
    )
    sys.stdout.flush()
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(message, dict) and message.get("id") == request_id:
            return message
    return {}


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
        # 分页协议:每次只回一页,还有下一页时必须带 nextCursor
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
            if os.environ.get("FAKE_MCP_ASK_ROOTS") == "1":
                reply = _ask_client("roots/list")
                roots = reply.get("result", {}).get("roots", [])
                return {"content": [{"type": "text", "text": f"roots={len(roots)}"}]}
            if os.environ.get("FAKE_MCP_ASK_UNKNOWN") == "1":
                reply = _ask_client("sampling/createMessage")
                return {
                    "content": [
                        {
                            "type": "text",
                            "text": f"error={reply.get('error', {}).get('code')}",
                        }
                    ]
                }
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
            os._exit(1)  # 立即死亡、不做任何清理,模拟真实 server 进程崩溃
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
