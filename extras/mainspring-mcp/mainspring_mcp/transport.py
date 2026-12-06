"""MCP 传输层:stdio(子进程 JSONL)与 Streamable HTTP(JSON-RPC over POST / SSE)。

设计要点(T4-1 设计小节):

1. **传输只负责一收一发,不持有会话状态**:`request(message)` 发一条 JSON-RPC 并返回
   `id` 匹配的那条响应;协议握手、重连、超时全部由 `client.py` 管——transport 保持
   可替换,stdio 与 HTTP 两条路径共用同一套 client 逻辑;但**服务端发起的请求必须就地问答**
   (见 5),这一条没法上移给 client:单通道里读循环在 transport 手上;
2. **stdio 用换行分隔 JSON**(MCP 规范),不是 LSP 的 Content-Length 头;stderr 异步
   收集尾部文本,子进程崩溃时能把原因带进异常消息;
3. **Streamable HTTP 同时接受 JSON 与 SSE 响应**:服务端可回 `application/json`,
   也可回 `text/event-stream`(逐事件 `data:`),两种都按 JSON-RPC `id` 匹配;
4. 连接生命周期与 session 的关系:**MCP session 绑定 transport**,transport 死了就等于
   session 没了;`client` 在传输错误时重建 transport 并重新 initialize,超时不重连
   (超时的那次调用可能已经产生副作用,重放不安全);
5. **服务端请求(带 `method` 且带 `id`)必须应答,不能当噪声丢掉**:MCP 不是单向管道,
   server 会反问 client(`roots/list` / `sampling/createMessage` / `ping`)。丢掉的下场是
   「对面在等回答,我们在等响应」——2026-10-31 审计实测:@modelcontextprotocol/server-filesystem
   在首次 `tools/call` 前问一次 `roots/list`,旧实现直接丢帧,于是每次首个工具调用都要
   干等 60 秒超时,而**第二个调用又正常**,看起来像「工具本身慢」而不是协议 bug。
   没有 `id` 的帧才是通知(`notifications/*`),按规范丢弃即可。
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import sys
from collections.abc import Callable, Mapping, Sequence
from typing import Any, Protocol, runtime_checkable

import httpx

__all__ = [
    "HttpTransport",
    "MCPTransportError",
    "ServerRequestHandler",
    "StdioTransport",
    "Transport",
]

# 服务端请求处理器的返回体:直接给 {"result": ...} 或 {"error": {...}},由 transport 补 id
ServerRequestHandler = Callable[[dict[str, Any]], dict[str, Any]]


def _unsupported(frame: dict[str, Any]) -> dict[str, Any]:
    """未挂处理器时的兜底:明确回 -32601,而不是沉默。"""
    return {
        "error": {
            "code": -32601,
            "message": f"未实现的服务端请求:{frame.get('method')}",
        }
    }


class MCPTransportError(RuntimeError):
    """传输层失败(连接断开 / 子进程退出 / HTTP 传输错误);client 据此触发重连。"""


@runtime_checkable
class Transport(Protocol):
    """一条 MCP 传输:启动、请求、关闭;不持有会话状态,可被 client 随时重建。

    request 返回 None 表示本次调用无响应体(如 HTTP 202);`on_server_request` 是
    Protocol 之外的可选扩展点——支持服务端反问的传输自己挂上,不支持的不挂
    (见模块 docstring 第 1 / 5 条)。
    """

    async def start(self) -> None: ...

    async def request(self, message: dict[str, Any]) -> dict[str, Any] | None: ...

    async def notify(self, message: dict[str, Any]) -> None: ...

    async def aclose(self) -> None: ...


class StdioTransport:
    """stdio 传输:子进程 stdin / stdout 上跑换行分隔的 JSON-RPC。"""

    def __init__(
        self,
        command: Sequence[str],
        *,
        env: Mapping[str, str] | None = None,
        cwd: str | None = None,
        on_server_request: ServerRequestHandler | None = None,
    ) -> None:
        if not command:
            raise ValueError("stdio transport 需要非空的启动命令")
        self.command = list(command)
        self.env = dict(env or {})
        self.cwd = cwd
        # client 在 _start_transport 里挂上;未挂时兜底回 -32601,永不沉默
        self.on_server_request: ServerRequestHandler | None = on_server_request
        self._process: asyncio.subprocess.Process | None = None
        self._stderr_task: asyncio.Task[None] | None = None
        self._stderr_tail: list[str] = []

    async def start(self) -> None:
        if self._process is not None:
            return
        # stdio 帧按协议一律 UTF-8。Windows 上 Python 子进程的 stdout 默认跟随控制台
        # 代码页(cp1252 / cp936),写非 ASCII 就 UnicodeEncodeError——实测在默认
        # en-US 的 CI 上,空想的中文结果让整条 stdio 通道以「退出码 1」告终。
        # 这里给子进程钉住 PYTHONIOENCODING;显式传入的 env 仍可覆盖。
        environment = {**os.environ, "PYTHONIOENCODING": "utf-8", **self.env}
        command = _windows_command(self.command)
        self._process = await asyncio.create_subprocess_exec(
            *command,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=environment,
            cwd=self.cwd,
        )
        self._stderr_task = asyncio.create_task(self._drain_stderr())

    async def _drain_stderr(self) -> None:
        """持续排空 stderr,防止管道写满阻塞服务端;只保留尾部 20 行供报错。"""
        process = self._process
        if process is None or process.stderr is None:
            return
        while True:
            line = await process.stderr.readline()
            if not line:
                return
            self._stderr_tail.append(line.decode("utf-8", "replace").rstrip())
            del self._stderr_tail[:-20]

    async def request(self, message: dict[str, Any]) -> dict[str, Any] | None:
        await self._write(message)
        expected = message.get("id")
        while True:
            frame = await self._read()
            if "method" in frame:
                # 服务端发起的请求 / 通知:单通道,必须就地问答(通知无 id 自然丢弃)
                await self._serve(frame)
                continue
            if frame.get("id") != expected:
                continue  # 别的调用的迟到响应:按 id 丢弃
            return frame

    async def _serve(self, frame: dict[str, Any]) -> None:
        """应答服务端请求:有 id 必须回,没有 id 是通知(按规范丢弃)。

        沉默的代价是双向死等(见模块 docstring 第 5 条),所以连处理器抛异常都要回一帧
        -32603——宁可让对面看到「这个能力不支持」,也不能让它挂在那里等超时。
        """
        request_id = frame.get("id")
        if request_id is None:
            return
        handler = self.on_server_request
        if handler is None:
            body = _unsupported(frame)
        else:
            try:
                body = handler(frame)
            except Exception as exc:
                body = {"error": {"code": -32603, "message": f"处理服务端请求失败:{exc}"}}
        await self._write({"jsonrpc": "2.0", "id": request_id, **body})

    async def notify(self, message: dict[str, Any]) -> None:
        await self._write(message)

    async def _write(self, message: dict[str, Any]) -> None:
        process = self._process
        if process is None or process.stdin is None:
            raise MCPTransportError("stdio transport 未启动")
        line = json.dumps(message, ensure_ascii=False, separators=(",", ":"))
        process.stdin.write((line + "\n").encode("utf-8"))
        try:
            await process.stdin.drain()
        except (BrokenPipeError, ConnectionResetError) as exc:
            raise MCPTransportError(self._dead_message()) from exc

    async def _read(self) -> dict[str, Any]:
        process = self._process
        if process is None or process.stdout is None:
            raise MCPTransportError("stdio transport 未启动")
        line = await process.stdout.readline()
        if not line:
            await self._await_exit()
            raise MCPTransportError(self._dead_message())
        try:
            payload = json.loads(line)
        except json.JSONDecodeError as exc:
            raise MCPTransportError(f"MCP server 输出了非 JSON 行:{line[:200]!r}") from exc
        if not isinstance(payload, dict):
            raise MCPTransportError(f"MCP server 输出了非对象 JSON:{line[:200]!r}")
        return payload

    def _dead_message(self) -> str:
        code = self._process.returncode if self._process is not None else None
        tail = " | ".join(self._stderr_tail[-5:])
        detail = f"退出码 {code}" if code is not None else "连接已关闭"
        return f"MCP stdio 服务不可用({detail})" + (f";stderr: {tail}" if tail else "")

    async def _await_exit(self) -> None:
        process = self._process
        if process is None:
            return
        try:
            await asyncio.wait_for(process.wait(), timeout=1.0)
        except TimeoutError:
            return

    async def aclose(self) -> None:
        """关闭顺序:停 stderr 收集 → 关 stdin(EOF 让 server 自行退出)→ terminate,
        2 秒不退才 kill——尽量给 server 优雅退出的机会,而不是上来就杀。
        """
        process, self._process = self._process, None
        if self._stderr_task is not None:
            self._stderr_task.cancel()
            self._stderr_task = None
        if process is None:
            return
        if process.stdin is not None:
            process.stdin.close()
        if process.returncode is None:
            process.terminate()
            try:
                await asyncio.wait_for(process.wait(), timeout=2.0)
            except TimeoutError:
                process.kill()
                await process.wait()


class HttpTransport:
    """Streamable HTTP 传输:POST JSON-RPC,响应可为 JSON 或 SSE;支持 Mcp-Session-Id。

    已知限制(与 stdio 的差别,如实记下而不是假装对称):stdio 是**全双工长连接**,
    服务端请求能就地回一帧;HTTP 这边一个 `request()` 只有一次 POST 的响应通道,
    SSE 里若夹带服务端请求,只能记下来当作「未支持的能力」——所以 client 在 initialize
    里**不再声明 `sampling`**,少一个声明就少一次被反问的机会。
    """

    def __init__(
        self,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        client: httpx.AsyncClient | None = None,
        protocol_version: str = "2024-11-05",
        on_server_request: ServerRequestHandler | None = None,
    ) -> None:
        self.url = url
        self.headers = dict(headers or {})
        self._client = client
        self._owns_client = client is None
        self.session_id: str | None = None
        self.protocol_version = protocol_version
        self.on_server_request = on_server_request

    async def start(self) -> None:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=httpx.Timeout(30.0))
            self._owns_client = True

    def _request_headers(self) -> dict[str, str]:
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            **self.headers,
        }
        if self.session_id:
            headers["Mcp-Session-Id"] = self.session_id
        return headers

    async def request(self, message: dict[str, Any]) -> dict[str, Any] | None:
        client = self._client
        if client is None:
            raise MCPTransportError("HTTP transport 未启动")
        try:
            response = await client.post(self.url, json=message, headers=self._request_headers())
        except httpx.TransportError as exc:
            raise MCPTransportError(f"MCP HTTP 传输失败:{type(exc).__name__}: {exc}") from exc
        session_id = response.headers.get("Mcp-Session-Id")
        if session_id:
            self.session_id = session_id
        if response.status_code == 202:
            return None
        if response.status_code >= 400:
            raise MCPTransportError(
                f"MCP HTTP 服务返回 {response.status_code}:{response.text[:200]}"
            )
        content_type = response.headers.get("content-type", "")
        if "text/event-stream" in content_type:
            return _match_sse(response.text, message.get("id"))
        payload = response.json()
        if isinstance(payload, list):
            for item in payload:
                if isinstance(item, dict) and item.get("id") == message.get("id"):
                    return item
            return None
        return payload if isinstance(payload, dict) else None

    async def notify(self, message: dict[str, Any]) -> None:
        await self.request(message)

    async def aclose(self) -> None:
        client, self._client = self._client, None
        if client is not None and self._owns_client:
            await client.aclose()


def _windows_command(command: Sequence[str]) -> list[str]:
    """Windows 下解析 PATH 中的 `npx` / `uvx`(:`.cmd` 需要经 cmd.exe 启动)。

    这是 T4-1 G12(Windows runner)的现实坑:`create_subprocess_exec` 不走 PATHEXT,
    直接传 `npx` 会 WinError 2;`.cmd` / `.bat` 也不能被 CreateProcess 直接执行。
    """
    parts = list(command)
    if not parts or sys.platform != "win32":
        return parts
    if os.path.isabs(parts[0]) and os.path.exists(parts[0]):
        resolved = parts[0]
    else:
        resolved = shutil.which(parts[0]) or parts[0]
    if resolved.lower().endswith((".cmd", ".bat")):
        comspec = os.environ.get("COMSPEC", "cmd.exe")
        return [comspec, "/c", resolved, *parts[1:]]
    return [resolved, *parts[1:]]


def _match_sse(text: str, request_id: Any) -> dict[str, Any] | None:
    """从 SSE 文本中取 id 匹配的 JSON-RPC 响应;非 JSON 的 data 行跳过。

    事件按空行分界(连续 `data:` 行拼接成一个事件);没有 id 匹配的响应就返回 None——
    流里还可能是通知、进度事件或别的调用迟到的响应,一律不算本次调用的结果。
    """
    data_lines: list[str] = []
    events: list[str] = []
    for line in text.splitlines():
        if line.startswith("data:"):
            data_lines.append(line[5:].lstrip())
        elif line == "" and data_lines:
            events.append("\n".join(data_lines))
            data_lines.clear()
    if data_lines:
        events.append("\n".join(data_lines))
    for event in events:
        try:
            payload = json.loads(event)
        except json.JSONDecodeError:
            continue
        if isinstance(payload, dict) and payload.get("id") == request_id:
            return payload
    return None
