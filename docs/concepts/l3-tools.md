# L3 工具系统:签名即 schema,执行统一收口

`core/tool.py` 做三件事:把函数变成工具、把同名工具收进注册表、把执行结果统一成 `ToolResult`。

## 签名即 schema

```python
from mainspring import tool

@tool
def search_docs(query: str, limit: int = 10) -> str:
    """在知识库中检索,返回最相关的若干片段。"""
    ...
```

- 参数类型注解是 JSON Schema 的**唯一事实源**,不写第二份;
- docstring 就是给模型看的工具说明;
- 不支持 `*args` / `**kwargs` / 绑定方法;
- 同名注册冲突显式报错(不同名才可以)。

`@tool` 的可选项:

| 参数 | 默认 | 作用 |
|---|---|---|
| `name` | 函数名 | 模型看到的工具名 |
| `description` | docstring | 模型看到的说明 |
| `timeout` | 60s | 单工具墙钟;超时转 `is_error` 回填,不拖死 run |
| `strict` | False | 按 OpenAI strict 规则清洗 schema(`additionalProperties=False`、全部 required) |
| `idempotent` | False | 声明幂等才允许 `ToolRetryError` 触发 `RetryPolicy` 退避重试 |
| `untrusted` | False | 标记结果来源不可信(网页 / 文件),护栏可据此收紧策略 |
| `retry` | `RetryPolicy()` | 幂等工具的重试策略 |

## 执行管道:错误不炸 run

`ToolRegistry.execute` 对每次调用统一处理:

```text
JSON 解析 → 参数校验 → 调用(同步工具走 to_thread / 异步直接 await)
   ↓ 失败
结构化错误回填(is_error=True):字段路径 + 原因 + 修正提示
```

- 参数校验失败、未知工具名(模型幻觉)、工具抛异常、超时——全部变成 `is_error=True` 的
  工具结果回填给模型,让它改道自愈;
- 工具结果用 `<tool_result>` 标记包裹,闭合标记做转义(防注入第一道防线);
- 单工具失败不影响同批其它工具;唯一例外是取消:并行批次里的 `CancelledError` 原样上抛。

## 多模态工具结果

v1 工具结果只有文本(`ToolResult.content`)。超长结果由上下文管理器(T3-7)截断为
「头部 + 尾部 + 句柄」,句柄在 run 内可取回原文;跨 run 取回留待后续版本。

## 注册表怎么来的

Runner 内部把 `Agent.tools` 收进 `ToolRegistry`,并把 `ToolSpec` 列表交给模型。你也可以
直接操作:

```python
from mainspring.tool import ToolRegistry

registry = ToolRegistry([add, search_docs])
result = await registry.execute(tool_call)
```

外挂(如 `mainspring-mcp`)向同一张注册表注册工具——这是「工具源可插拔」的唯一接口。
写工具时的取舍与反模式见[工具设计纪律](../guides/tool-design.md)。

## 外部工具源(MCP 外挂)

装了 `mainspring-mcp` 就能把社区 MCP server 的工具注册进同一张表,core 对 MCP 零感知:

```python
from mainspring_mcp import register_mcp_tools, stdio_client

client = stdio_client(["npx", "-y", "@modelcontextprotocol/server-filesystem", "."],
                      name="filesystem")
await client.connect()
await register_mcp_tools(registry, client)   # 工具名带前缀:filesystem__read_file
```

三个容易被忽略的口径:

- **前缀消歧**:多个 server 都可能叫 `read_file`,注册时统一加 `<server>__` 前缀;
- **崩溃与超时都转 `is_error`**:server 进程退出后 client 重建 transport 并重新握手,
  下一次调用自动恢复;超时**不重放**(慢调用可能已有副作用);
- **服务端反问必须应答**:MCP 不是单向管道,server 会问 `roots/list` / `ping`。client 会
  就地应答(roots 默认回空表),答不了的回 `-32601`。**沉默的代价是双向死等**——
  文件系统 server 在首次 `tools/call` 前问一次 `roots/list`,不应答就会一直等到超时,
  表现为「第一个工具调用特别慢、后面又正常」。

真机复现:`uv run python scripts/smoke_mcp.py`(filesystem + fetch,零 API key);
协议取舍见 [ADR-011](../adr/ADR-011-orchestration-and-mcp.md)。
