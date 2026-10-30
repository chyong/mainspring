# 全外挂联合演示(T4-6)

一条事件总线串起 M3 的三个外挂,证明它们是同一框架的扩展而不是三套并行系统:

```
MCP 工具(外部进程) → workflow 编排(多 agent) → OTel span 树 / 事件回放
```

脚本:[full_stack_demo.py](full_stack_demo.py)

## 运行

```bash
docker compose up -d jaeger      # Jaeger UI: http://127.0.0.1:16686
uv sync --all-extras
uv run --all-extras python examples/full_stack_demo.py
```

零外部依赖 / 无 Docker 时只跑本地部分:

```bash
uv run --all-extras python examples/full_stack_demo.py --no-jaeger
```

可选参数:

| 参数 | 说明 |
|---|---|
| `--jaeger-endpoint` | OTLP HTTP 端点,缺省 `http://127.0.0.1:4318/v1/traces` |
| `--no-jaeger` | 跳过 OTLP 导出与 Jaeger 回查,只做本地事件回放 |
| `--events PATH` | 事件流 JSONL 落盘位置,缺省临时目录 |

## 预期输出

```
MCP 注册工具: ['mcp__echo', 'mcp__add', 'mcp__fail', 'mcp__crash', 'mcp__slow']
工作流输出: 简报:17 加 25 等于 42。
子 run: 2 个 · 归集用量: {'input_tokens': 280, 'output_tokens': 100, ...}
成本汇总: $0.000102(未收录模型: 无)
事件流已落盘: <temp>/mainspring_full_stack_events.jsonl
回放 8 条事件(根 run wf_…,含子 run)→ 与原始 JSONL 逐行一致

Jaeger span 树(7 个 span):
├─ run wf_… synthetic=True
  ├─ run writer
    ├─ chat gpt-4o-mini step=1
  ├─ run analyst
    ├─ tool mcp__add step=1
    ├─ chat gpt-4o-mini step=1
    ├─ chat gpt-4o-mini step=2

M3 联合验收通过:MCP 工具 → workflow 编排 → OTel span 树 → 事件回放
```

## 三处细节

1. **MCP 用仓库自带的假 server**(`tests/scripts/fake_mcp_server.py`):stdio 协议最小面,
   `add` / `echo` 真跨进程调用,示例因此零网络、零 npx。换成真实 server 只需把
   `stdio_client([...])` 的命令换掉。
2. **workflow 根 run 是虚拟的**:`wf_<hex>` 只出现在子事件的 `parent_run_id`;
   OTel 侧用 `mainspring.synthetic=True` 的占位 span 承接,Jaeger 里才有一棵完整树。
   子 run 的用量归集到 `WorkflowResult.usage`,成本按 `(run_id, model)` 分开记账。
3. **回放与线上日志逐行一致**:JSONL 由 `ConsoleSink` 写成,回放器用同一个 sink 重放;
   脚本按根 run_id 过滤(自动带上子 run),再逐行比对,少数一条即失败。

## 自己查 Jaeger

```text
http://127.0.0.1:16686/search?service=mainspring
```

点进任意 trace:根 span 是合成 workflow 根,两个 `run analyst` / `run writer` 子 span,
其下分别是 `chat gpt-4o-mini` 与 `tool mcp__add`;每个 span 都带 `mainspring.run_id` /
`step_id`,与事件流里的 `(step_id, seq)` 对得上。

回放整次运行(CLI):

```bash
uv run mainspring-replay <temp>/mainspring_full_stack_events.jsonl --run-id wf_… --children
```
