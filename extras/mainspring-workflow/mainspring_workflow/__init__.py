"""mainspring-workflow:图编排 / 多 agent 按需上(T4-2)。

依赖方向 extras → core:本包不实现新的 core Protocol,而是用 core 的 Runner / Session /
Hook / Tracing 组合出编排层,不另建第二套运行时;core 对「工作流」概念零感知,整目录
删除即卸载。用法:

    from mainspring_workflow import Workflow, agent_as_tool, handoff_tool, Supervisor

    wf = Workflow(runner=runner)
    wf.add_agent(planner)
    wf.add_agent(writer)
    wf.add_function("review", lambda state: state["output"].upper())  # 或用条件边分流
    result = await wf.run("写一段产品文案")
    print(result.output, result.usage)

关键不变量(细节见各模块 docstring):
- 根 run 虚拟(`wf_<hex>`),子 run 用 `RunConfig.parent_run_id` 挂回根 → OTel 父子 / 用量归集;
- fan-out 分支各拿浅拷贝 state,reducer 按声明顺序聚合,`max_concurrency` 默认 50;
- agents-as-tools 是委托(结果回填),handoff 是控制权转移(调用者终答作废);
- 子 agent 独立上下文:新鲜会话、只带自己的工具面。
"""

from __future__ import annotations

from .context import (
    WorkflowContext,
    WorkflowError,
    WorkflowResult,
    agent_as_tool,
    current_context,
    handoff_tool,
    text_of,
    with_tools,
)
from .graph import AgentNode, FunctionNode, NodeOutcome, ParallelNode, Workflow
from .supervisor import Supervisor, SupervisorResult

__all__ = [
    "AgentNode",
    "FunctionNode",
    "NodeOutcome",
    "ParallelNode",
    "Supervisor",
    "SupervisorResult",
    "Workflow",
    "WorkflowContext",
    "WorkflowError",
    "WorkflowResult",
    "agent_as_tool",
    "current_context",
    "handoff_tool",
    "text_of",
    "with_tools",
]
