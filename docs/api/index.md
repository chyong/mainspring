# API 参考

每条公开 API 都有类型签名文档:页面由 `scripts/gen_api_docs.py` 读取模块 `__all__`
自动生成,与 `tests/test_public_api.py` 的公开 API 快照同源。
符号增删必须两处同时改,否则 CI 变红。

| 模块 | 内容 | 公开符号数 |
|---|---|---|
| [`mainspring.agent`](agent.md) | Agent 声明面与 SystemFragmentSource 装配点 | 3 |
| [`mainspring.config`](config.md) | yaml 配置装载与 Agent / Runner 装配 | 22 |
| [`mainspring.context`](context.md) | 上下文压缩策略与实现 | 4 |
| [`mainspring.errors`](errors.md) | 异常层级与错误分类表(可重试 / 可降级) | 11 |
| [`mainspring.guardrails`](guardrails.md) | 输入 / 输出护栏与并行 fail-fast 管道 | 7 |
| [`mainspring.hooks`](hooks.md) | Hook Protocol、裁决与最小权限白名单 | 6 |
| [`mainspring.logconf`](logconf.md) | 运维日志:RunEvent → logging 桥接、命名空间配置与关联前缀(T21) | 3 |
| [`mainspring.model`](model.md) | ChatModel 抽象、模型设置、Provider 注册与包装器(降级 / 限流 / 测试替身) | 16 |
| [`mainspring.output`](output.md) | 结构化输出三策略(原生 json_schema / prompt 校验 / 工具折叠) | 11 |
| [`mainspring.providers`](providers.md) | provider 方言注册表与装配入口 | 6 |
| [`mainspring.runner`](runner.md) | Runner 执行循环、终止条件与 HITL 恢复入口 | 3 |
| [`mainspring.session`](session.md) | 会话存储 Protocol、内存后端与 RunCheckpoint | 5 |
| [`mainspring.testing`](testing.md) | 测试替身:录制回放、请求摘要与 CI 禁网 | 12 |
| [`mainspring.tokens`](tokens.md) | token 计数器(字符估算 / tiktoken) | 5 |
| [`mainspring.tool`](tool.md) | @tool 装饰器、工具注册表与统一执行管道 | 6 |
| [`mainspring.tracing`](tracing.md) | TracingSink、ConsoleSink 与事件脱敏 | 4 |
| [`mainspring.types`](types.md) | 统一词汇表:Message / Usage / RunEvent / 工具三件套 / 检查点与运行配置 | 22 |

## 顶层重导出(≤20 符号)

日常调用只需要 `from mainspring import ...`:

```python
from mainspring import Agent, Runner, Message, ToolCall, ToolResult, Usage, tool
```

完整清单见 [`mainspring.__all__`](../concepts/l1-vocabulary.md) 的「顶层重导出预算」一节。
