# 专题:HITL 与审批

不可逆的动作(退款、转账、删库、发对外消息)不该由模型单独决定。HITL(Human-in-the-loop)
在这里的做法是:**在工具执行前挂起 run,把待审批清单交给外部系统,裁决后从同一条快照恢复**。

完整可运行示例:[`examples/hitl_approval.py`](https://github.com/mainspring-dev/mainspring/blob/main/examples/hitl_approval.py)。

## 1. 把工具升级为「需审批」

写一个 `pre_tool_use` 返回 `require_approval` 的 Hook:

```python
from mainspring.types import HookVerdict, RunContext, ToolCall, ToolResult

class ApprovalRequired:
    name = "approval-required"

    def __init__(self, tools: set[str], reason: str) -> None:
        self.tools = tools
        self.reason = reason

    async def pre_tool_use(self, call: ToolCall, ctx: RunContext[object]) -> HookVerdict:
        if call.name in self.tools:
            return HookVerdict(action="require_approval", reason=self.reason)
        return HookVerdict(action="allow")

    async def post_tool_use(self, call, result, ctx) -> None:
        return None

agent.hooks = [ApprovalRequired({"refund"}, "退款是不可逆的资金动作,需人工确认订单与金额")]
```

**挂起点在工具执行前**:模型已经决定调 `refund`,但一分钱都还没动。

## 2. 挂起:status="pending"

```python
result = await runner.run(agent, "给订单 A1001 退款 299 元", cfg=build_run_config(config.run))
assert result.status == "pending"
assert result.message is None                  # 终答还不存在
for item in result.pending:                    # 只读清单
    print(item.call.name, item.call.arguments, item.reason)
```

此时 `RunCheckpoint` 里已经落了一份快照(全量消息 + 步号 + pending 集合 + 原 run 配置)。
`approval_pending` 事件带 `call_id` 与 `reason`,外部系统可以据此提醒审批人。

## 3. 裁决:approve / deny 单个调用

```python
call_id = result.pending[0].call.id

# 批准:立即执行该工具并回填,然后从快照继续循环
resumed = await runner.approve(run_id, call_id, agent, reason="已核对订单")

# 拒绝:按 Hook deny 同一语义转 is_error 回填,模型据此改道
resumed = await runner.deny(run_id, call_id, agent, reason="金额需财务复核")
```

- 返回 `None` 表示**还有其它待审批调用**,run 保持挂起;逐个裁决后再返回终态 `RunResult`;
- 拒绝不是「重试」:被拒调用转 `is_error=True` 回填,模型看到理由后会改道(比如先查订单再申请);
- 批准与拒绝都发 `approval_resolved` 事件(`decision` / `reason`),随后该调用的 `tool_call`
  事件带执行结果;
- `agent` 必须显式传入:Runner 无状态,不缓存 Agent。

## 4. 挂起不重跑 Hook

裁决是**时点决策**:挂起 / 恢复不重新执行 `pre_tool_use`。快照才是权威——恢复时该调用要么
已有 tool 结果(批准),要么已回填拒绝结果(deny),不会再被裁决一次。

多条待审批调用的语义:

- **串行模式**:按序处理,首个 `require_approval` 即挂起,其后未考察的调用恢复后继续考察;
- **并行模式**:整批先裁决,`deny` 回填、`allow` 立即执行、`require_approval` 收进 pending
  后整批挂起;**一个都不执行**——避免「一半执行了、一半等审批」这种无法审计的中间态。

## 5. 跨进程:换持久化后端

内存检查点只在本进程有效。生产上把 `checkpoint` 换成 SQLite(或 Redis / Postgres 的
会话后端 + 同一套快照契约):

```yaml
session:
  backend: sqlite
  path: ./mainspring.sqlite3
```

挂起后进程可以退出,审批人换一个进程 `load_run` 拿到快照,再 `approve` 恢复。
挂起理由随快照落库,因此审批上下文不会丢。

## 6. 超时:TTL 到点按拒绝处理

```python
RunConfig(approval_ttl=timedelta(hours=2))
```

超过 TTL 仍未裁决的调用按 `deny` 处理,理由记为 `ttl_expired`——不新增事件类型,
审批人睡着不会让 run 永远挂着。

## 7. 审计要点

一次完整的审批链路在事件流里长这样:

```text
tool_call? 不——挂起前没有 tool_call 事件(工具没执行)
approval_pending   {call_id, reason}
approval_resolved  {call_id, decision: "approve" | "deny", reason}
tool_call          {call_id, name, result}     ← 批准后才有
run_finished       {total_usage, finish_reason}
```

`hook` 事件记录「哪个 Hook 在何时给了 require_approval」,`approval_resolved` 记录「谁在何时
做了什么决定」。两者都带 `call_id`,不靠事件相邻性推断。

## 边界(v1)

- 审批只发生在 `pre_tool_use`;**输出侧没有挂起点**(不进入 HITL 通道);
- 不支持参数改写(脱敏 / 修正):需要「改了再放行」时用 `deny + reason` 让模型改道自愈;
- 多审批人身份字段预留未启用(v1 单用户);跨进程并发由存储后端的条件写收口。
