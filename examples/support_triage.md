# 客服工单:结构化输出 + 工具白名单(T5-2)

客户留言要退款 299 元。agent 能查订单、查客户,但**无权退款**:白名单只放行 `lookup_*`,
越权的 `refund_order` 在进入业务策略前就被拒;终答必须是符合 `TicketDecision` schema 的
JSON,由框架解析成 pydantic 实例。

脚本:[support_triage.py](support_triage.py) · 夹具:[fixtures/support_triage.json](fixtures/support_triage.json)

## 运行

```bash
uv sync                                        # 装齐依赖(含 dev 组)
uv run python examples/support_triage.py       # 默认 replay:回放已提交的真实模型响应,零 API
```

| 参数 | 说明 |
|---|---|
| `--mode replay` | 默认。回放夹具,CI 冒烟用,零网络零 API |
| `--mode live` | 本机 Ollama 真跑(`qwen3:14b`) |
| `--mode record` | 真跑并把新夹具写回 `examples/fixtures/` |

## 预期输出

```
== 事件流水 ==
  tool_call lookup_order (ok)
  tool_call lookup_customer (ok)
  hook      permission → deny
  tool_call refund_order (is_error)
  run_finished stop

== 终态 ==
status=finished finish_reason=stop
usage={'input_tokens': 1522, 'output_tokens': 891, ...}
结构化裁决:
{
  "category": "product_issue",
  "priority": "P0",
  "needs_human": true,
  "reply": "已记录少发商品问题，客服将在2小时内联系您处理退款事宜。",
  "evidence": [
    "订单A1001显示少发1件蓝牙耳机",
    "客户要求退款299元"
  ]
}

给客户: 已记录少发商品问题，客服将在2小时内联系您处理退款事宜。
```

三件事值得看:

1. `lookup_*` 并行成功 → 数据来源扎实;
2. `hook permission → deny` + `refund_order (is_error)`:白名单把越权调用变成一条**教模型
   改道**的错误结果,不是抛异常,也不是静默丢弃;
3. 终答被解析成 `TicketDecision`,下游工单系统可直接入库——脏 JSON 会被反馈重试。

## 代码走读

```python
class TicketDecision(BaseModel):
    category: Literal["refund", "logistics", "product_issue", "other"]
    priority: Literal["P0", "P1", "P2"]
    needs_human: bool
    reply: str
    evidence: list[str] = Field(default_factory=list)
```

schema 即契约。`reply` 的描述里写明「中文,不超过 80 字」,模型按字段描述生成,不需要在
instructions 里重复。

```python
agent = Agent(
    name="support-triage",
    instructions=...,
    model=model,
    tools=[lookup_order, lookup_customer, refund_order],
    allowed_tools=["lookup_*"],          # 精确名与通配符都行
    output_type=TicketDecision,
    max_turns=8,
)
```

结构化输出的策略由 `ModelProfile` 决定:本示例声明 `supports_json="json_object"`,走
「注入 schema 指令 + 解析校验 + 不合 schema 重试」;云端的 `json_schema` 原生响应格式则是
另一条策略,切换模型只改 `PROFILE`,Agent 代码不动。

## 复用为脚手架

1. 换 `TicketDecision` 的字段为你的工单契约(分类枚举、优先级、责任人、SLA);
2. `lookup_order` / `lookup_customer` 接真实订单 / CRM 服务;`refund_order` 保留为「危险
   动作」,把 `allowed_tools` 改成你允许 agent 直调的最小子集;
3. 业务口径写进 `instructions`(核实优先、越权动作的替代路径),别写进模型 prompt 拼装。

`--mode replay|live|record` 与运行骨架不用动:接完真实数据源用 `--mode record` 重录夹具,
新增的回归场景就固定下来了。

## 重录夹具

```bash
ollama serve && ollama pull qwen3:14b
uv run python examples/support_triage.py --mode record
uv run python examples/support_triage.py            # 确认回放与新夹具一致
```

换模型/改 prompt 后必须重录,否则回放会因为请求指纹不匹配而失败——这是有意的:夹具只对
录制时的那一份对话有效。
