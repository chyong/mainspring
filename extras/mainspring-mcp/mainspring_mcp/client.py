"""MCP client:握手、工具发现 / 调用、超时与重连。

协议面只做 MCP 稳定子集(T4-1):

    initialize / notifications/initialized   会话握手(protocolVersion + clientInfo)
    tools/list                               工具发现(支持 cursor 分页)
    tools/call                               工具调用(content / isError / structuredContent)

**反方向也要答**:服务端会主动问 client(`roots/list` / `ping`,以及需要显式声明才来的
`sampling/createMessage`)。`roots/list` 回当前声明的 roots(默认空表),`ping` 回 `{}`,
其余一律 `-32601`——沉默会让对面等到超时(2026-10-31 审计实测,见 `transport.py` 第 5 条)。

连接生命周期(设计小节的核心结论):

- MCP session 与 transport 同生共死:transport 断开 = session 消失,client 下次请求时
  重建 transport 并重新握手(只重试一次,防雪崩);
- **超时不重连**:慢调用可能已经产生副作用,重放不安全;超时直接报错,由工具层转 is_error;
- 传输错误(子进程退出 / HTTP 连接断开)才重连,因为此时请求确定没有完成。
"""

from __future__ import annotations

import asyncio
import itertools
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from .transport import HttpTransport, MCPTransportError, StdioTransport, Transport

__all__ = [
    "MCPClient",
    "MCPError",
    "MCPToolCallError",
    "http_client",
    "stdio_client",
]

_CLIENT_VERSION = "0.1.2"
_PROTOCOL_VERSION = "2024-11-05"


class MCPError(RuntimeError):
    """MCP 协议 / 连接错误(JSON-RPC error、握手失败、服务不可用)。"""


class MCPToolCallError(MCPError):
    """工具返回 isError=true:由 Tool 执行管道转成 is_error 回填,run 不炸。"""


class MCPClient:
    """一次 MCP 会话:transport 由工厂创建,传输断开后自动重建并重握手(仅一次)。

    契约:connect() → list_tools / call_tool → aclose();未 connect 或已关闭时发请求
    抛 MCPError。并发约束:本类不内置请求串行化——stdio 单通道按行读,并发在途请求的
    响应帧可能被对方的读循环读走(按 id 丢弃),真正的主人干等到超时;需要并发时按顺序
    await,或每个并发任务各建一个 client。
    """

    def __init__(
        self,
        transport_factory: Callable[[], Transport],
        *,
        name: str = "mcp",
        timeout: float = 60.0,
        reconnect: bool = True,
        roots: Sequence[Mapping[str, str]] = (),
    ) -> None:
        self._transport_factory = transport_factory
        self.name = name
        self.timeout = timeout
        self.reconnect = reconnect
        # 上报给 server 的 roots(空表 = 「我不暴露目录」,不是「我没实现」)
        self.roots: tuple[dict[str, str], ...] = tuple(dict(root) for root in roots)
        self._transport: Transport | None = None
        self._ids = itertools.count(1)
        self._closed = False
        self._ever_connected = False
        self.server_info: dict[str, Any] = {}

    # ---------------------------------------------------------------- 生命周期

    async def connect(self) -> dict[str, Any]:
        """建立会话:启动 transport + initialize 握手 + initialized 通知。

        返回 server 的 initialize 结果(存入 server_info);重复调用会再建一条 transport
        且旧的不关闭——重连是传输错误路径的职责,正常流程只调一次。
        """
        if self._closed:
            raise MCPError("MCPClient 已关闭")
        await self._start_transport()
        result = await self._request(
            "initialize",
            {
                "protocolVersion": _PROTOCOL_VERSION,
                # 只声明我们真会答的能力:声明 sampling 却不实现,server 一开口就撞 -32601
                "capabilities": {"roots": {"listChanged": False}},
                "clientInfo": {"name": self.name, "version": _CLIENT_VERSION},
            },
        )
        self.server_info = dict(result)
        await self._notify("notifications/initialized", {})
        self._ever_connected = True
        return self.server_info

    async def _start_transport(self) -> None:
        transport = self._transport_factory()
        self._transport = transport
        # 把「怎么答服务端请求」交给 transport 的读循环:它才知道手里这一帧是不是反问。
        # 自定义 transport 若不支持反问则不挂,由它自己兜底(不强制实现)。
        if hasattr(transport, "on_server_request"):
            transport.on_server_request = self._handle_server_request  # type: ignore[attr-defined]
        try:
            await transport.start()
        except Exception:
            self._transport = None
            await transport.aclose()
            raise

    def _handle_server_request(self, frame: dict[str, Any]) -> dict[str, Any]:
        """服务端反问的应答表:只答我们真能答的,其余明确 -32601。

        为什么不像「一律回空」那样偷懒:`roots/list` 回空表是「我没有暴露目录」的**真实**
        语义,而 `sampling/createMessage` 回空会被对面当成「模型返回了空内容」。能力没实现
        就说没实现,别制造假数据。
        """
        method = frame.get("method")
        if method == "ping":
            return {"result": {}}
        if method == "roots/list":
            return {"result": {"roots": [dict(root) for root in self.roots]}}
        return {
            "error": {
                "code": -32601,
                "message": f"mainspring-mcp 不支持服务端请求:{method}",
            }
        }

    async def aclose(self) -> None:
        self._closed = True
        transport, self._transport = self._transport, None
        if transport is not None:
            await transport.aclose()

    async def __aenter__(self) -> MCPClient:
        await self.connect()
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()

    # ---------------------------------------------------------------- 协议方法

    async def list_tools(self) -> list[dict[str, Any]]:
        """tools/list 全量拉取(跟随 nextCursor 分页)。"""
        tools: list[dict[str, Any]] = []
        cursor: str | None = None
        while True:
            params: dict[str, Any] = {} if cursor is None else {"cursor": cursor}
            result = await self._request("tools/list", params)
            for item in result.get("tools", []):
                if isinstance(item, dict):
                    tools.append(item)
            cursor = result.get("nextCursor")
            if not isinstance(cursor, str) or not cursor:
                return tools

    async def call_tool(self, name: str, arguments: Mapping[str, Any] | None = None) -> Any:
        """tools/call:返回 MCP result 对象原样(content / isError / structuredContent)。

        本方法不解释 isError——把它转成 MCPToolCallError 是 tools.py 桥接层的职责
        (结果统一收口);直接用 client 的调用方要自己检查 isError。
        """
        return await self._request("tools/call", {"name": name, "arguments": dict(arguments or {})})

    # ---------------------------------------------------------------- 请求内核

    async def _notify(self, method: str, params: Mapping[str, Any]) -> None:
        if self._transport is None:
            await self._ensure_connected()
        transport = self._ensure_transport()
        message = {"jsonrpc": "2.0", "method": method, "params": dict(params)}
        try:
            async with _timeout(self.timeout):
                await transport.notify(message)
        except TimeoutError as exc:
            raise MCPError(f"MCP 通知超时(>{self.timeout}s):{method}") from exc
        except MCPTransportError as exc:
            raise MCPError(str(exc)) from exc

    async def _request(self, method: str, params: Mapping[str, Any]) -> dict[str, Any]:
        message = {
            "jsonrpc": "2.0",
            "id": next(self._ids),
            "method": method,
            "params": dict(params),
        }
        attempts = 2 if self.reconnect else 1
        last_error: Exception | None = None
        for attempt in range(attempts):
            if self._transport is None:
                await self._ensure_connected()
            transport = self._ensure_transport()
            try:
                async with _timeout(self.timeout):
                    response = await transport.request(message)
            except TimeoutError as exc:
                # 超时不重放:慢调用可能已产生副作用(设计小节)
                raise MCPError(f"MCP 请求超时(>{self.timeout}s):{method}") from exc
            except MCPTransportError as exc:
                last_error = exc
                await self._reset_transport()
                if attempt + 1 < attempts:
                    await self._connect_after_reset()
                    continue
                raise MCPError(str(exc)) from exc
            if response is None:
                raise MCPError(f"MCP 请求 {method} 没有收到响应")
            error = response.get("error")
            if isinstance(error, dict):
                code = error.get("code")
                detail = error.get("message", "")
                data = error.get("data")
                suffix = f"(data: {data})" if data not in (None, "") else ""
                raise MCPError(f"MCP JSON-RPC error[{code}]:{detail}{suffix}")
            result = response.get("result")
            if not isinstance(result, dict):
                raise MCPError(f"MCP 响应缺少 result 对象:{method}")
            return result
        raise MCPError(str(last_error) if last_error is not None else "MCP 请求失败")

    def _ensure_transport(self) -> Transport:
        if self._closed:
            raise MCPError("MCPClient 已关闭")
        if self._transport is None:
            raise MCPError("MCPClient 尚未 connect")
        return self._transport

    async def _ensure_connected(self) -> None:
        """transport 缺失时的补建:首次需显式 connect,断开后允许自动重连一次。"""
        if self._closed:
            raise MCPError("MCPClient 已关闭")
        if not self._ever_connected or not self.reconnect:
            raise MCPError("MCPClient 尚未 connect")
        await self._connect_after_reset()

    async def _reset_transport(self) -> None:
        transport, self._transport = self._transport, None
        if transport is not None:
            await transport.aclose()

    async def _connect_after_reset(self) -> None:
        """传输断开后重建并重新握手:仅用于传输错误路径(超时不走这里)。"""
        await self._start_transport()
        await self._request(
            "initialize",
            {
                "protocolVersion": _PROTOCOL_VERSION,
                # 只声明我们真会答的能力:声明 sampling 却不实现,server 一开口就撞 -32601
                "capabilities": {"roots": {"listChanged": False}},
                "clientInfo": {"name": self.name, "version": _CLIENT_VERSION},
            },
        )
        await self._notify("notifications/initialized", {})
        self._ever_connected = True


def stdio_client(
    command: Sequence[str],
    *,
    name: str = "mcp",
    env: Mapping[str, str] | None = None,
    cwd: str | None = None,
    timeout: float = 60.0,
    reconnect: bool = True,
    roots: Sequence[Mapping[str, str]] = (),
) -> MCPClient:
    """stdio MCP client 便捷构造:本地子进程跑 MCP server,stdin / stdout 走 JSONL。

    command 是完整启动命令(Windows 上 `npx` / `uvx` 这类 `.cmd` 会被解析并经 cmd.exe
    启动,见 transport._windows_command);env 追加覆盖到当前环境,不是整体替换;
    其余参数透传 MCPClient。
    """

    def factory() -> Transport:
        return StdioTransport(command, env=env, cwd=cwd)

    return MCPClient(factory, name=name, timeout=timeout, reconnect=reconnect, roots=roots)


def http_client(
    url: str,
    *,
    name: str = "mcp",
    headers: Mapping[str, str] | None = None,
    timeout: float = 60.0,
    reconnect: bool = True,
    roots: Sequence[Mapping[str, str]] = (),
) -> MCPClient:
    """Streamable HTTP MCP client 便捷构造:POST JSON-RPC,响应可为 JSON 或 SSE。

    headers 用于鉴权等自定义头;HTTP 单通道无法就地应答服务端反问(HttpTransport
    类头有说明),所以 client 握手时不声明 sampling;其余参数透传 MCPClient。
    """

    def factory() -> Transport:
        return HttpTransport(url, headers=headers)

    return MCPClient(factory, name=name, timeout=timeout, reconnect=reconnect, roots=roots)


class _timeout:
    """asyncio.timeout 的薄封装(Python 3.11 起可用)。"""

    def __init__(self, seconds: float) -> None:
        self._seconds = seconds
        self._scope: asyncio.Timeout | None = None

    async def __aenter__(self) -> None:
        self._scope = asyncio.timeout(self._seconds)
        await self._scope.__aenter__()

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        assert self._scope is not None
        await self._scope.__aexit__(exc_type, exc, tb)
