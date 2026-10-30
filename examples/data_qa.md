# 数据问答:只读查询 + HITL 审批(T5-2)

分析师让 agent 统计 Q3 销售额,并顺手清理临时表。查数只读、随问随查;清理临时表不可逆,
所以被 `ApprovalRequired` Hook 升级为 `require_approval`——run 在**工具执行前**挂起,快照
落库、待审批清单打印出来,临时表一个字节都没删。人工裁决后从同一条快照恢复。

脚本:[data_qa.py](data_qa.py) · 夹具:[fixtures/data_qa.json](fixtures/data_qa.json)

## 运行

```bash
uv sync
uv run python examples/data_qa.py            # 默认 replay:零 API,走「批准」路径
```

| 参数 | 说明 |
|---|---|
| `--mode replay` | 默认。回放夹具,CI 冒烟用 |
| `--mode live` | 本机 Ollama 真跑(`qwen3:14b`) |
| `--mode record` | 真跑并重录夹具 |

## 预期输出

```
== 挂起现场(工具尚未执行)==
run_id=run_5abf1e8c9f1647cdae57d7ecee0b1c24
  tool_call query_sales
  tool_call query_sales
  hook      approval-required → require_approval
 挂起      待审批 call_74it1m6x

== 人工裁决 ==
  待审批: purge_temp_table({"name":"tmp_q3"})
  挂起理由: 删除临时表不可逆,需人工确认表名
  裁决      approve
  tool_call purge_temp_table

== 恢复后的终态 ==
status=finished finish_reason=stop
usage={'input_tokens': 709, 'output_tokens': 769, ...}

回答:
Q3华东大区销售额1,284万元（环比+6.2%），华南大区销售额968万元（环比+3.8%）。临时表tmp_q3已成功清理。
```

注意顺序:`query_sales` 两次成功 → `purge_temp_table` 只走到**裁决**,恢复后才真正执行。
挂起点在工具执行前,这是 HITL 的核心语义:危险动作执行与不执行之间有一个可持久化的停顿。

## 代码走读

```python
class ApprovalRequired:
    name = "approval-required"

    async def pre_tool_use(self, call: ToolCall, ctx: RunContext[Any]) -> HookVerdict:
        if call.name in self.tools:
            return HookVerdict(action="require_approval", reason=self.reason)
        return HookVerdict(action="allow")
```

Hook 只表达「这个动作要人批」,不负责挂起、不快照、不恢复——那些是 Runner 的职责。
`HookVerdict` 是三态(allow / deny / require_approval),新增策略只改 `Agent.hooks`,循环体不动。

```python
result = await runner.run(agent, PROMPT)
if result.status == "pending":
    ...  # result.pending 是只读清单:call + reason
    resumed = await runner.approve(run_id, call_id, agent, reason="已核对表名与备份")
```

`status="pending"` 时 run 没结束:Session 保持 active,快照已落库。`approve` 从快照恢复,
把原始工具调用接着执行;`deny` 则按理由回填 `is_error`,模型改道走替代路径。两者都不重跑
Hook——verdict 是时点决策,快照才是权威。

## 复用为脚手架

1. `query_sales` 接真实数仓 / BI;`purge_temp_table` 换成你的高危动作(删表、发钱、发版、
   群发消息);
2. 把动作名加入 `ApprovalRequired.tools`,理由写成审批人**能据此判断**的一句话;
3. 生产上把 `Runner` 的 checkpoint 换成 SQLite 外挂(`mainspring-session-sqlite`),审批人
   就能在另一个进程里裁决,挂起的 run 不会随进程消亡。

多 pending 时逐个裁决,全部 resolved 才恢复:`_approve_all` 里的循环就是这个节奏。

## 重录夹具

```bash
ollama serve && ollama pull qwen3:14b
uv run python examples/data_qa.py --mode record
uv run python examples/data_qa.py
```

`--mode record` 只录模型响应,审批调用仍是本地同步完成的;夹具里不含任何人工裁决痕迹。
