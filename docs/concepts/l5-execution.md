# L5 执行层:一个循环,一种事件,一条快照路径

`core/agent.py` 是声明,`core/runner.py` 是执行。Runner 本身**无状态**:一次 run 的全部状态
都在事件与快照里,所以同一套循环能承载同步 / 异步 / 流式 / 挂起恢复四种入口。

## 循环做什么

```text
组装(含 session 历史)→ ToolSpec 交给模型 → ChatModel.chat / stream
    → finish_reason 分支:
        终答 → run_finished(带 total_usage)
        tool_calls → Hook 裁决 → 执行 → 回填 tool 消息 → 下一步
    → 预算 / 无进展 / 轮数触顶 → 优雅终态
```

**循环体自 M0 冻结**:之后加的权限、预算、HITL、并行工具全部走声明位 + 事件 + 检查点。
守卫是「循环函数行数上限 + 结构快照测试」,不是自觉。

## 四个入口

```python
result = runner.run_sync(agent, "问题")          # 脚本 / Notebook(有事件循环时自动开线程)
result = await runner.run(agent, "问题")          # async
async for event in runner.stream(agent, "问题"):  # 流式:逐个产 RunEvent
    ...
```

`run_sync` 在已有事件循环的线程(Jupyter 单元格)里会启独立线程 + 独立事件循环执行,
主线程 Ctrl+C 请求取消循环内全部任务。

## 预算四件套:超限都是优雅终态

```python
RunConfig(
    max_turns=None,        # None = 用 Agent.max_turns;显式值覆盖
    token_budget=None,     # 总 token 口径 = input + output + cache(creation / read)
    wall_clock=None,       # 如 timedelta(seconds=300);超时取消在途工具并回填 is_error
    no_progress_steps=5,   # 连续 N 步工具调用名称序列相同即停
)
```

任一超限都**不抛异常**:`status="finished"`,用 `finish_reason` 说明耗尽口径:

| `finish_reason` | 含义 |
|---|---|
| `stop` | 模型正常终答(含 `length` 截断,截断事实靠 usage 回溯) |
| `max_turns` | 轮数硬上限 |
| `token_budget` | token 预算耗尽 |
| `wall_clock` | 墙钟预算耗尽 |
| `no_progress` | 连续 N 步无进展(另带 `escalate_to_human=True`) |
| `guardrail` | 触发出站护栏 / 模型 `content_filter` |
| `cancelled` | 被取消(Shutdown / Ctrl+C) |

异常走 `run_failed` 事件并向上抛,不占词表。

## 挂起与恢复:一条快照路径

```python
result = await runner.run(agent, "给这批用户退款", cfg=RunConfig(approval_ttl=...))
if result.status == "pending":
    for pending_call in result.pending:      # 待审批只读视图
        ...
    await runner.approve(result.run_id, agent=agent, call_ids=[...])
    # 或 await runner.deny(result.run_id, agent=agent, reason="...")
```

- 挂起 = 最后一步快照 + `pending` 集合;审批通过从快照重建循环,不重跑已执行的工具;
- `resume` 接受 `running` / `pending` / `cancelled` 快照,但 `pending` 例外:未裁定的审批
  不能被绕过续跑;
- 崩溃恢复与 HITL 共用 `RunCheckpoint` 底座;`shutdown()` 会为每个在途 run 落最后一次快照并把
  终态置 `cancelled`,重启后 `resume()` 从该快照续跑。**信号处理器要宿主自己挂**:框架不装
  SIGTERM handler(不同宿主的事件循环 / 线程模型不同,库替宿主注册信号是越界),标准做法是
  `signal.signal(SIGTERM, lambda *_: asyncio.create_task(runner.shutdown()))` 后再退出;
- 审批拒绝与 Hook `deny` 走同一条回填管道,对模型同貌。

细节见 [HITL 与审批](../guides/hitl.md)。

## 并行工具

`ModelProfile.supports_parallel_tool_calls`(或 `ModelSettings.parallel_tool_calls=True`)时,
同批工具用 `asyncio.gather` 并发执行,结果**按声明序回填**(不按完成序),单工具失败不影响同批。
并行模式下整批先裁决:Hook `require_approval` 会让整批挂起、一个都不执行——避免「一半执行了、
一半等审批」这种无法审计的中间态。

## 事件

每一步发 `RunEvent`,全局序 `(step_id, seq)`:

`run_started` / `llm_call` / `llm_delta` / `tool_call` / `context_compact` / `guardrail` /
`hook` / `model_fallback` / `approval_pending` / `approval_resolved` / `run_finished` / `run_failed`

`llm_call` 在调用完成时发一次并回填 `usage`(流式在聚合结束后发),`attempts` 如实记录重试次数。
多 agent 场景靠 `parent_run_id` 归集成本与 span 父子(workflow 外挂使用)。
