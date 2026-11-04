# 六层总览

mainspring 把「一次 agent run」拆成六层。**依赖只能向下**:上层组合下层,下层永远不知道
上层的存在。看懂这六层,就基本看懂了框架的全部概念。

```mermaid
graph TD
    L6["L6 会话与观测<br/>session / tracing / tokens"] --> L5
    L5["L5 执行层<br/>Runner 循环 / 预算 / HITL"] --> L4
    L4["L4 策略层<br/>hooks / guardrails / output / context"] --> L3
    L3["L3 工具系统<br/>@tool / ToolRegistry / 执行管道"] --> L2
    L2["L2 模型方言<br/>ChatModel / ModelProfile / Provider"] --> L1
    L1["L1 词汇表<br/>Message / Usage / RunEvent / ToolResult"]
    CFG["装配入口<br/>config.py + mainspring.yaml"] -.装配.-> L4
    CFG -.装配.-> L5
    CFG -.装配.-> L6
    EX["extras 外挂<br/>mcp / workflow / session-* / otel"] -.只向上依赖 core.-> L5
```

| 层 | 一句话 | 主要模块 | 读这一页 |
|---|---|---|---|
| L1 词汇表 | 全框架只说一套话:消息、用量、事件、工具结果 | `types.py`、`errors.py` | [L1 词汇表](l1-vocabulary.md) |
| L2 模型方言 | 把同一份请求翻译成各厂商协议,把能力差异变成显式降级 | `model.py`、`providers/` | [L2 模型方言](l2-models.md) |
| L3 工具系统 | 类型注解即 schema,执行管道统一收口异常与注入 | `tool.py` | [L3 工具系统](l3-tools.md) |
| L4 策略层 | 权限、护栏、结构化输出、上下文压缩——全是声明位 | `hooks.py`、`guardrails.py`、`output.py`、`context.py` | [L4 策略层](l4-policies.md) |
| L5 执行层 | 一个循环、一种事件、一条快照路径 | `runner.py`、`agent.py` | [L5 执行层](l5-execution.md) |
| L6 会话与观测 | 历史可续、过程可看、结果可回放 | `session.py`、`tracing.py`、`tokens.py`、`testing.py` | [L6 会话与观测](l6-state-observability.md) |

## 三条贯穿全框架的不变量

1. **循环体冻结**:L5 的循环只在 M0 写过一次。之后新增的权限、预算、HITL、并行工具都通过
   `Agent` 声明位 + 事件 + 检查点接入,不改循环结构。
2. **能力看 Profile,不看厂商**:L2 的 `ModelProfile` 声明「这个模型会不会工具 / 视觉 / 并行 /
   reasoning / 结构化输出」;硬需求缺失在发请求前抛 `UnsupportedCapability`,软需求缺失降级并留 warning。
3. **事件是唯一事实源**:每一步都发 `RunEvent`(按 `(step_id, seq)` 定序),审计、成本、span 树、
   回放都从同一串事件读,不各自另存一份。

## 装配入口

`core/config.py` 把 yaml 变成对象:`build_agent` / `build_runner` / `build_store` / `build_sink` /
`build_run_config`。代码里的对象(工具、Hook、护栏、SystemFragmentSource)不走 yaml,由装配器注入——
这是「配置切换层」与「运行时声明」的边界。
