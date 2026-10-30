# mainspring-mcp

MCP client 外挂(T4-1):装了就把 MCP 工具注册进 core 的 `ToolRegistry`,core 对 MCP 零感知。

## 设计小节

1. 传输只负责一收一发,协议握手 / 超时 / 重连全在 `client.py`;stdio 与 HTTP 共用一套 client。
2. MCP session 绑定 transport:传输断开才重建并重新握手(只重试一次);**超时不重放**——慢调用可能已有副作用。
3. stdio 用换行分隔 JSON(MCP 规范),stderr 异步排空并保留尾部,崩溃原因随异常带出。
4. Streamable HTTP 同时接受 `application/json` 与 `text/event-stream`,`Mcp-Session-Id` 自动续带。
5. 工具名 `{prefix}__{name}` 消歧,provider 安全字符清洗 + 64 字符截断(短哈希后缀)。
6. schema 只清洗不重建(补 `type: object`、剔除幽灵 `required`),参数模型宽松透传,MCP server 是 schema 权威。
7. 结果 content 拼文本,`isError=true` 抛 `MCPToolCallError` → core Tool 管道转 `is_error`,run 不炸。

## 用法

```python
from mainspring.tool import ToolRegistry
from mainspring_mcp import register_mcp_tools, stdio_client

client = stdio_client(
    ["npx", "-y", "@modelcontextprotocol/server-filesystem", "."],
    name="filesystem",
)
await client.connect()
registry = ToolRegistry()
await register_mcp_tools(registry, client)      # 工具名: filesystem__read_file ...
```

HTTP(Streamable)同理:`http_client("https://server/mcp", name="fetch")`。

## 验收与边界

- 本机用例跑 stdio 真子进程(filesystem / fetch 这类社区 server 需本机有 `npx` 与网络,未纳入 CI);
- `server 崩溃 → is_error`、崩溃后自动重连、慢调用超时均为自动化用例;
- core 零 MCP import 由 import-linter「core 不 import 任何外挂」契约守护。
