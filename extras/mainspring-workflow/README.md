# mainspring-workflow

图编排与多 agent 外挂(T4-2):条件节点、并行 fan-out + reducer、supervisor、
agents-as-tools(委托)与 handoff(控制权转移)。只复用 core 的 Runner / Session / Hook / Tracing。

## 设计小节

1. 工作流不是第二套 runtime:节点准备输入 → 调 core `Runner.run`;会话/Hook/追踪全部随 Agent 与 Runner 走。
2. 根 run 虚拟 `wf_<hex>`;子 run 用 `RunConfig.parent_run_id` 挂回根,OTel 父子与用量归集的唯一接缝。
3. fan-out 分支各拿浅拷贝 state,`asyncio.gather` + 信号量(默认 50),reducer 按声明顺序聚合。
4. 路由优先级:节点显式 next > 条件边 router > 静态边 > 隐式插入顺序;`max_steps` 防死循环。
5. agents-as-tools = 委托取结果(专家独立会话、只带自己的工具,结论回填主线)。
6. handoff = 控制权转移(工具只登记,编排层执行目标并丢弃调用者终答)。
7. 子 agent 挂起(待审批)时工作流显式报错,不把 pending 当结论。

## fan-out + reducer

```python
from mainspring_workflow import FunctionNode, Workflow

wf = Workflow(runner=runner)
wf.add_parallel(
    "research",
    [FunctionNode(f"source-{i}", lambda state, i=i: state["input"] + f" via {i}") for i in range(50)],
    reducer=lambda outs: "\n".join(outs),
)
result = await wf.run("调研主题")
print(result.usage)          # 所有分支用量归集到根
```

## supervisor

```python
from mainspring_workflow import Supervisor

result = await Supervisor(dispatcher, [search_agent, writer_agent], runner=runner, max_rounds=5).run(task)
# result.worker_runs / result.handoffs 可审计;调度 agent 的终答只在它不再转交时生效
```

## 委托与 handoff

```python
from mainspring_workflow import agent_as_tool, handoff_tool

parent = Agent(..., tools=[agent_as_tool(expert)])          # 委托:结论回到主线
caller = Agent(..., tools=[handoff_tool(expert)])           # 转移:调用者终答作废
```

验收覆盖(`tests/test_workflow.py`):条件路由、50 路并发 barrier、Session/Hook/Tracing 复用、
parent_run_id 全事件注入、Usage 归集、专家上下文隔离、handoff 覆盖终答、supervisor 轮次、循环护栏。
